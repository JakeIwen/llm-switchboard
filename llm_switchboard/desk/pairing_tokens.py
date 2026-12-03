"""Pairing and tokens on the hub (a `HubState` mixin; docs/voice-desk.md,
"Pairing"): the pairing codes a tablet starts and the operator confirms, the
tokens a confirmed claim issues, and the checks every token-bearing request
runs under the state's mutex (`authorized`, `token_in_use`), with `revoke`.
The mixin uses the state's `_mutex`, `_changed`, `_now`, `_token_bytes`,
`_pairings`, `_pair_starts`, `_tokens`, `_tokens_in_use` and
`revoke_wait_seconds`.
"""

import base64
import contextlib
import hashlib
import hmac
import re

from .model import (
    CROCKFORD_ALPHABET, MAX_PAIR_SECRET_FAILURES, MAX_PAIR_STARTS_PER_MINUTE, MAX_PENDING_PAIRINGS, MAX_TOKENS,
    PAIR_CODE_LENGTH, PAIR_ID_BYTES, PAIR_TTL_SECONDS, TOKEN_BYTES, TOKEN_ID_LENGTH, TOKEN_TTL_SECONDS, DeskError,
    Pairing, Revoked, Token,
)
from .refusals import Refusal

_HEX64 = re.compile(r"[0-9a-f]{64}")
_MAX_TOKEN_LENGTH = 128
_PAIR_RATE_WINDOW_SECONDS = 60
_CODE_FIXES = str.maketrans({"O": "0", "I": "1", "L": "1"})


def sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


class PairingTokens:
    # -- internal helpers (caller holds the mutex) ---------------------------

    def _token_valid(self, token_hash: str | None) -> bool:
        token = self._tokens.get(token_hash or "")
        return token is not None and self._now() < token.expires_at

    def _prune_pairings(self, now: float) -> None:
        for key in [k for k, p in self._pairings.items() if now >= p.expires_at]:
            del self._pairings[key]

    def _prune_tokens(self, now: float) -> bool:
        expired = [k for k, t in self._tokens.items() if now >= t.expires_at]
        for key in expired:
            del self._tokens[key]
        return bool(expired)

    def pair_start(self, secret_hash) -> dict:
        if not isinstance(secret_hash, str) or not _HEX64.fullmatch(secret_hash):
            raise DeskError(400, Refusal.BAD_SECRET_HASH)
        with self._mutex:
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
        """The operator typed the code the tablet shows."""
        if not isinstance(code, str):
            raise DeskError(400, Refusal.BAD_CODE)
        wanted = code.upper().replace("-", "").replace(" ", "").translate(_CODE_FIXES)
        if not wanted.isascii():
            raise DeskError(404, Refusal.NO_SUCH_PAIRING)
        with self._mutex:
            self._prune_pairings(self._now())
            for pairing in self._pairings.values():
                if hmac.compare_digest(pairing.code, wanted):
                    pairing.confirmed = True
                    return
            raise DeskError(404, Refusal.NO_SUCH_PAIRING)

    def pair_claim(self, pair_id, secret) -> dict:
        if not isinstance(pair_id, str) or not isinstance(secret, str) or not _HEX64.fullmatch(secret):
            raise DeskError(400, Refusal.BAD_PAIR_CLAIM)
        with self._mutex:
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
            del self._pairings[pair_id]
            return self._issue_token(now)

    def _issue_token(self, now: float) -> dict:
        self._prune_tokens(now)
        while len(self._tokens) >= MAX_TOKENS:
            oldest = min(self._tokens.values(), key=lambda t: t.created)
            del self._tokens[oldest.token_hash]
        token = b64url(self._token_bytes(TOKEN_BYTES))
        token_hash = sha256_hex(token)
        record = Token(token_hash[:TOKEN_ID_LENGTH], token_hash, now, now + TOKEN_TTL_SECONDS)
        self._tokens[token_hash] = record
        # Long-polls of a dropped token must see it gone.
        self._changed.notify_all()
        return {"token": token, "expires_at": record.expires_at}

    @staticmethod
    def token_hash(token) -> str | None:
        if not isinstance(token, str) or not token or len(token) > _MAX_TOKEN_LENGTH:
            return None
        return sha256_hex(token)

    def authenticate(self, token) -> bool:
        token_hash = self.token_hash(token)
        with self._mutex:
            return self._token_valid(token_hash)

    @contextlib.contextmanager
    def authorized(self, token):
        """Hold the state's mutex around a mutation and refuse it (401) unless
        `token` is valid now: a revoke can't race a request in flight."""
        token_hash = self.token_hash(token)
        with self._mutex:
            if not self._token_valid(token_hash):
                raise DeskError(401, Refusal.UNAUTHORIZED)
            yield

    @contextlib.contextmanager
    def token_in_use(self, token):
        """Refuse (401) unless `token` is valid now; then, without holding the
        mutex, keep a revoke of it waiting until the block ends."""
        token_hash = self.token_hash(token)
        with self._mutex:
            if not self._token_valid(token_hash):
                raise DeskError(401, Refusal.UNAUTHORIZED)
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
        """Delete the matching tokens (all when `token_id` is None), then wait,
        at most `revoke_wait_seconds`, for every acknowledgement still running
        on a matching token that is no longer valid: one this call deleted or
        an earlier revoke did. `settled` is False when the wait ran out, so an
        Enter may still follow."""
        with self._mutex:
            doomed = [k for k, t in self._tokens.items() if token_id is None or t.token_id == token_id]
            for key in doomed:
                del self._tokens[key]
            self._changed.notify_all()

            def running() -> bool:
                return any((token_id is None or key[:TOKEN_ID_LENGTH] == token_id) and key not in self._tokens
                           for key in self._tokens_in_use)
            settled = self._changed.wait_for(lambda: not running(), self.revoke_wait_seconds)
            return Revoked(len(doomed), settled)
