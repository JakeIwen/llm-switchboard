"""Pairing, tokens and page activations on the hub (a `HubState` mixin;
docs/voice-desk.md, "Pairing"): the pairing codes a tablet starts and the
operator confirms, the tokens a confirmed claim issues, each page load's
activation of its token, and the checks every token-bearing request runs
under the state's mutex (`resolve_bearer`, `authorized`, `token_in_use`),
with `revoke`.

A pairing lasts until `desk revoke`: tokens never expire. Their hashes are
kept in the token store (token_store.py), read once when the state is
built. A store that could not be read leaves the state *unreadable*: every
token-bearing request and every pairing call is 503, never 401, until a
hub restart reads it cleanly or `desk revoke` with no id empties it.

The stored token alone only activates. A page load reads `activation(token)`
(the opaque `prior`, this run's epoch and the token's count of activations)
and sends it back to `activate`, which replaces the token's activation only
when `prior` is still exact, so a destroyed page's late `activate` can
never take over from a newer page. Every other call sends the bearer
`<token>.<activation>`: an unknown token is 401, a known token with a
missing or replaced activation is 412. Activations live in memory only, so
a page from an earlier hub run is 412 on everything.

The mixin uses the state's `_mutex`, `_changed`, `_now`, `_token_bytes`,
`epoch`, `_pairings`, `_pair_starts`, `_tokens`, `_tokens_in_use`, `_grant`
and `revoke_wait_seconds`.
"""

import base64
import contextlib
import hashlib
import hmac
import re

from .model import (
    ACTIVATION_BYTES, CROCKFORD_ALPHABET, MAX_PAIR_SECRET_FAILURES, MAX_PAIR_STARTS_PER_MINUTE,
    MAX_PENDING_PAIRINGS, MAX_TOKENS, PAIR_CODE_LENGTH, PAIR_ID_BYTES, PAIR_TTL_SECONDS, TOKEN_BYTES,
    TOKEN_ID_LENGTH, DeskError, Pairing, Revoked, Token, TokenStoreError,
)
from .refusals import Refusal

_HEX64 = re.compile(r"[0-9a-f]{64}")
# A bearer is the token, a dot and the activation; anything longer is refused unread.
_MAX_BEARER_LENGTH = 128
_PAIR_RATE_WINDOW_SECONDS = 60
_CODE_FIXES = str.maketrans({"O": "0", "I": "1", "L": "1"})


def sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


class PairingTokens:
    # -- internal helpers (caller holds the mutex) ---------------------------

    def _load_tokens(self, token_store) -> None:
        """Called once, from the constructor: no running hub reads the file again."""
        self._token_store = token_store
        # The reason the file could not be read; set, nobody is known to be paired.
        self._tokens_unreadable: str | None = None
        # The last failed write, until a write succeeds.
        self._token_write_error: str | None = None
        # Token hash -> [activations this run, the current activation or None].
        self._activations: dict[str, list] = {}
        try:
            self._tokens = {token.token_hash: token for token in token_store.load()}
        except TokenStoreError as exc:
            self._tokens = {}
            self._tokens_unreadable = str(exc.args[0] if exc.args else "token store error")

    def _token_valid(self, token_hash: str | None) -> bool:
        return self._tokens_unreadable is None and (token_hash or "") in self._tokens

    def _known_token(self, token) -> str:
        """The paired token's hash: 503 while the store is unreadable, 401 when unknown."""
        if self._tokens_unreadable is not None:
            raise DeskError(503, Refusal.TOKEN_STORE_UNREADABLE)
        token_hash = self.token_hash(token)
        if not self._token_valid(token_hash):
            raise DeskError(401, Refusal.UNAUTHORIZED)
        return token_hash

    def _resolve(self, bearer) -> str:
        if not isinstance(bearer, str) or len(bearer) > _MAX_BEARER_LENGTH:
            bearer = ""
        token, _, activation = bearer.partition(".")
        token_hash = self._known_token(token)
        if not self._activation_current(token_hash, activation):
            raise DeskError(412, Refusal.STALE_PAGE)
        return token_hash

    def _activation_of(self, token_hash: str) -> str | None:
        entry = self._activations.get(token_hash)
        return entry[1] if entry else None

    def _activation_current(self, token_hash: str, activation) -> bool:
        current = self._activation_of(token_hash)
        # Bytes: compare_digest refuses a str that isn't ASCII, and the bearer is the caller's.
        return bool(current) and isinstance(activation, str) and hmac.compare_digest(
            current.encode(), activation.encode("utf-8", "surrogatepass"))

    def _prior(self, token_hash: str) -> str:
        return f"{self.epoch}.{self._activations.get(token_hash, [0, None])[0]}"

    def _write_tokens(self, tokens: list[Token]) -> bool:
        """The token store's one write; records or clears `_token_write_error`."""
        try:
            self._token_store.write(tokens)
        except TokenStoreError as exc:
            self._token_write_error = str(exc.args[0] if exc.args else "token store error")
            return False
        self._token_write_error = None
        return True

    def _check_tokens_readable(self) -> None:
        if self._tokens_unreadable is not None:
            raise DeskError(503, Refusal.TOKEN_STORE_UNREADABLE)

    def _prune_pairings(self, now: float) -> None:
        for key in [k for k, p in self._pairings.items() if now >= p.expires_at]:
            del self._pairings[key]

    # -- pairing ---------------------------------------------------------------

    def pair_start(self, secret_hash) -> dict:
        if not isinstance(secret_hash, str) or not _HEX64.fullmatch(secret_hash):
            raise DeskError(400, Refusal.BAD_SECRET_HASH)
        with self._mutex:
            self._check_tokens_readable()
            now = self._now()
            while self._pair_starts and now - self._pair_starts[0] >= _PAIR_RATE_WINDOW_SECONDS:
                self._pair_starts.popleft()
            if len(self._pair_starts) >= MAX_PAIR_STARTS_PER_MINUTE:
                raise DeskError(429, Refusal.TOO_MANY_PAIRING_ATTEMPTS)
            self._pair_starts.append(now)
            self._prune_pairings(now)
            if len(self._pairings) >= MAX_PENDING_PAIRINGS:
                raise DeskError(429, Refusal.TOO_MANY_PENDING_PAIRINGS)
            code = self._new_code()
            pairing = Pairing(self._token_bytes(PAIR_ID_BYTES).hex(), code, secret_hash,
                              now + PAIR_TTL_SECONDS)
            self._pairings[pairing.pair_id] = pairing
            return {"pair_id": pairing.pair_id, "code": f"{code[:3]}-{code[3:]}",
                    "expires_in": PAIR_TTL_SECONDS}

    def _new_code(self) -> str:
        taken = {p.code for p in self._pairings.values()}
        while True:
            code = "".join(CROCKFORD_ALPHABET[b % 32] for b in self._token_bytes(PAIR_CODE_LENGTH))
            if code not in taken:
                return code

    def pair_confirm(self, code) -> None:
        """The operator typed the code the tablet shows. At the cap nothing
        is evicted: the confirmation is refused until a pairing is revoked."""
        if not isinstance(code, str):
            raise DeskError(400, Refusal.BAD_CODE)
        wanted = code.upper().replace("-", "").replace(" ", "").translate(_CODE_FIXES)
        if not wanted.isascii():
            raise DeskError(404, Refusal.NO_SUCH_PAIRING)
        with self._mutex:
            self._check_tokens_readable()
            self._prune_pairings(self._now())
            for pairing in self._pairings.values():
                if hmac.compare_digest(pairing.code, wanted):
                    if len(self._tokens) >= MAX_TOKENS:
                        raise DeskError(409, Refusal.TABLETS_FULL)
                    pairing.confirmed = True
                    return
            raise DeskError(404, Refusal.NO_SUCH_PAIRING)

    def pair_claim(self, pair_id, secret) -> dict:
        if not isinstance(pair_id, str) or not isinstance(secret, str) or not _HEX64.fullmatch(secret):
            raise DeskError(400, Refusal.BAD_PAIR_CLAIM)
        with self._mutex:
            self._check_tokens_readable()
            now = self._now()
            self._prune_pairings(now)
            pairing = self._pairings.get(pair_id)
            if pairing is None:
                raise DeskError(404, Refusal.NO_SUCH_PAIRING)
            if not hmac.compare_digest(sha256_hex(secret), pairing.secret_hash):
                pairing.failures += 1
                if pairing.failures >= MAX_PAIR_SECRET_FAILURES:
                    del self._pairings[pair_id]
                raise DeskError(403, Refusal.WRONG_SECRET)
            if not pairing.confirmed:
                raise DeskError(409, Refusal.NOT_CONFIRMED)
            # No second page may hold a token while a conversation runs.
            self._refuse_claim_during_grant()
            if len(self._tokens) >= MAX_TOKENS:
                raise DeskError(409, Refusal.TABLETS_FULL)
            token = b64url(self._token_bytes(TOKEN_BYTES))
            token_hash = sha256_hex(token)
            record = Token(token_hash[:TOKEN_ID_LENGTH], token_hash, int(now))
            # Durable first: a token answered to the page must survive a restart.
            # On failure the confirmed pairing stays, so the page's next claim poll retries.
            if not self._write_tokens([*self._tokens.values(), record]):
                raise DeskError(503, Refusal.TOKEN_STORE_ERROR)
            self._tokens[token_hash] = record
            del self._pairings[pair_id]
            return {"token": token}

    # -- tokens and activations -------------------------------------------------

    @staticmethod
    def token_hash(token) -> str | None:
        if not isinstance(token, str) or not token or len(token) > _MAX_BEARER_LENGTH:
            return None
        return sha256_hex(token)

    def check_token(self, token) -> str:
        """The bare stored token, for `activation` and `activate` only."""
        with self._mutex:
            return self._known_token(token)

    def resolve_bearer(self, bearer) -> str:
        """The token hash a page's bearer (`<token>.<activation>`) stands for
        now: 503 while the store is unreadable, 401 for an unknown token, 412
        when its activation is missing or replaced. A slow protected read
        calls it again after its I/O, before answering."""
        with self._mutex:
            return self._resolve(bearer)

    def authenticate(self, bearer) -> bool:
        try:
            self.resolve_bearer(bearer)
        except DeskError:
            return False
        return True

    def activation(self, token) -> dict:
        """Where the token stands: `prior` to send back to `activate`."""
        with self._mutex:
            return {"prior": self._prior(self._known_token(token))}

    def activate(self, token, build_ok: bool, prior) -> dict:
        """Replace the token's activation, in one hold: the token paired,
        the page's build current, then `prior` exactly the present count.
        Ends a grant that token holds and wakes its long-polls."""
        with self._mutex:
            token_hash = self._known_token(token)
            if not build_ok:
                raise DeskError(403, Refusal.PAGE_OUT_OF_DATE)
            if prior != self._prior(token_hash):
                raise DeskError(409, Refusal.ACTIVATION_RACED)
            # Keep the old activation until the authorized write returns. Block
            # registration of a new writer for this token during the wait.
            if self._commands_for_token(token_hash):
                self._wait_for_command_activation(token_hash)
                token_hash = self._known_token(token)
                if prior != self._prior(token_hash):
                    raise DeskError(409, Refusal.ACTIVATION_RACED)
            count = self._activations.get(token_hash, [0, None])[0] + 1
            activation = self._token_bytes(ACTIVATION_BYTES).hex()
            self._activations[token_hash] = [count, activation]
            if self._grant is not None and self._grant.token_hash == token_hash:
                self._grant = None
            self._changed.notify_all()
            return {"activation": activation}

    @contextlib.contextmanager
    def authorized(self, bearer):
        """Hold the state's mutex around a mutation and refuse it (`resolve_bearer`)
        unless `bearer` is current now: a revoke or a newer page load can't race
        a request in flight."""
        with self._mutex:
            self._resolve(bearer)
            yield

    @contextlib.contextmanager
    def token_in_use(self, bearer):
        """Refuse unless `bearer` is current now; then, without holding the
        mutex, keep a revoke of its token waiting until the block ends (counted
        under the token, so a later activation of it doesn't release the wait)."""
        with self._mutex:
            token_hash = self._resolve(bearer)
            self._tokens_in_use[token_hash] = self._tokens_in_use.get(token_hash, 0) + 1
        try:
            yield
        finally:
            with self._mutex:
                left = self._tokens_in_use.pop(token_hash) - 1
                if left:
                    self._tokens_in_use[token_hash] = left
                self._changed.notify_all()

    def revoke(self, token_id: str | None = None) -> Revoked:
        """Delete the matching tokens (all when `token_id` is None) and their
        activations, now, whatever the disk does; then write the remaining
        set, matched or not, before the wait releases the mutex, so no later
        revoke's write can be overtaken by a stale set. A revoke with no id
        also makes an unreadable store known and empty and drops every
        pending pairing, confirmed or not. Then wait, at most
        `revoke_wait_seconds`, for every acknowledgement still running on a
        matching token that is no longer paired. `settled` is False when the
        wait ran out (an Enter may still follow), `stored` when the write
        failed (a revoked token may return at the next hub restart)."""
        with self._mutex:
            if token_id is None:
                self._tokens_unreadable = None
                self._pairings.clear()
            elif self._tokens_unreadable is not None:
                raise DeskError(503, Refusal.TOKEN_STORE_UNREADABLE)
            doomed = [k for k, t in self._tokens.items() if token_id is None or t.token_id == token_id]
            for key in doomed:
                del self._tokens[key]
                self._activations.pop(key, None)
            stored = self._write_tokens(list(self._tokens.values()))
            self._changed.notify_all()

            def running() -> bool:
                return any((token_id is None or key[:TOKEN_ID_LENGTH] == token_id) and key not in self._tokens
                           for key in self._tokens_in_use.keys() | self._command_writer_tokens())
            settled = self._changed.wait_for(lambda: not running(), self.revoke_wait_seconds)
            return Revoked(len(doomed), settled, stored)

    def _token_status(self) -> dict:
        """For `desk status`: ids and pairing times, never a hash."""
        return {"tokens": [{"token_id": t.token_id, "created": t.created}
                           for t in sorted(self._tokens.values(), key=lambda t: t.created)],
                "token_store_error": self._tokens_unreadable or self._token_write_error}
