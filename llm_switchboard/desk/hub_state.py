"""The hub's in-memory state machine (docs/voice-desk.md, "Hub state").

No sockets, files, clock or randomness of its own: `now()` (the wall
clock, for timestamps and expiries), `elapsed()` (a clock no wall-clock
correction moves, for the conversation grant's lease) and `token_bytes(n)`
are injected, and the lock store is a collaborator with
`load()`, `add(lock)` (fsynced before it returns, raises `LockStoreError`)
and `remove(lock_id)`; the token store one with `load()` and `write(tokens)`
(raising `TokenStoreError`), read once here. One re-entrant mutex guards everything; a condition
on it plus the `version` counter lets long-polls sleep until something
visible changes.

A send runs in steps so the hub can recheck the channel's identity (I/O,
outside this module) between them: `begin_send` (pending) -> `hand_off`
(every routing rule checked again, the lock persisted, handed_off recorded
and the delivery marked in progress) -> the caller writes the event ->
`finish_write`; or `expire_request` when a check failed. The delivery stays
in progress (its lock can't be cleared) until that connection reports
`delivered` or `undeliverable` or answers: a socket write only means the
channel has the event, not that Claude does. A lock is cleared only on
positive evidence that no writer can still emit its event: that connection
reported on it, or nothing was ever written; otherwise (the connection went
away first, the write failed part way, or the lock is from an earlier hub
run) `clear_lock` asks the caller's `channel_process(pid, start)` about the
channel recorded in the lock, and only `GONE` clears. Pairing and
tokens are a mixin (pairing_tokens.py). HTTP callers
run their mutation inside `authorized(token)`, so a token revoked while the
request was in flight can't act. The startup acknowledgement can't hold the
mutex across its tmux calls, so it runs them inside `token_in_use(token)`
instead. `revoke` waits (bounded) for every one still running on a token
it matches, valid or already deleted (so a second revoke during the first
one's wait waits too), and says whether they all finished: only a settled
revoke means no Enter can follow on that token.
"""

from collections import OrderedDict, deque
import dataclasses
import threading
from typing import Callable

from .command_fence import FenceView
from .command_ops import CommandOps
from .model import (
    EPOCH_BYTES, HOST, LOCK_ID_BYTES, MAX_ENROLLED, MAX_LOCKS, MAX_REGISTRATIONS, MAX_REPLIES,
    MAX_REPLY_RING_BYTES, MAX_REQUEST_AGE_SECONDS, MAX_REQUESTS, MAX_TICKETS,
    OUTSTANDING_STATES, REQUEST_ID_RANDOM_BYTES, TICKET_RANDOM_BYTES, TICKET_TTL_SECONDS,
    STARTUP_REVOKE_WAIT_SECONDS, DeskError, Lock, LockStoreError, Pairing,
    ChannelProcess, Registration, RegistrationState, Reply, ReplyRefusal, Request, RequestState, Ticket, Token,
    is_desk_host, valid_channel_identity, valid_launch_id,
)
from .activity import Activity
from .enrollment_views import EnrollmentViews
from .grants import ConversationGrants
from .link_views import LinkViews
from .pairing_tokens import PairingTokens, b64url, sha256_hex
from .model import ConfirmMode
from .protocol import MAX_REPLY_TEXT_BYTES, MAX_SPOKEN_BYTES, event_content
from .refusals import Refusal
from .text_rule import check_text
from ..session_id import is_session_id

# Their former names, kept for callers.
CHANNEL_STILL_RUNNING = Refusal.CHANNEL_STILL_RUNNING
CHANNEL_UNVERIFIABLE = Refusal.CHANNEL_UNVERIFIABLE


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


class HubState(PairingTokens, ConversationGrants, LinkViews, EnrollmentViews, CommandOps):
    def __init__(self, lock_store, *, token_store, now: Callable[[], float], elapsed: Callable[[], float],
                 token_bytes: Callable[[int], bytes], epoch: str | None = None):
        # Re-entrant so `authorized()` can hold it around a method that takes it too.
        self._mutex = threading.RLock()
        self._changed = threading.Condition(self._mutex)
        self._now = now
        self._elapsed = elapsed
        self._token_bytes = token_bytes
        self.epoch = epoch or token_bytes(EPOCH_BYTES).hex()
        self._init_commands(FenceView(False, ()))
        self._lock_store = lock_store
        self._version = 1
        self._closed = False
        self._activity: dict[str, tuple[str, Activity, float]] = {}
        self._generation = 0
        self._registrations: dict[int, Registration] = {}
        self._tickets: dict[str, Ticket] = {}
        self._requests: OrderedDict[str, Request] = OrderedDict()
        self._replies: OrderedDict[str, Reply] = OrderedDict()
        self._locks: dict[str, Lock] = {}
        self._lock_error: str | None = None
        self._sends_enabled = False
        self._pairings: dict[str, Pairing] = {}
        self._pair_starts: deque[float] = deque()
        self._tokens: dict[str, Token] = {}
        self._load_tokens(token_store)
        # Token hash -> acknowledgements authorized with it and still running,
        # kept apart from `_tokens` so they outlive the token's deletion.
        self._tokens_in_use: dict[str, int] = {}
        self.revoke_wait_seconds = STARTUP_REVOKE_WAIT_SECONDS
        # Request id -> connection, for events the channel hasn't reported
        # emitted or refused yet; their locks can't be cleared.
        self._in_delivery: dict[str, int] = {}
        # Request ids whose writer can't emit any more: the channel reported
        # delivered or undeliverable, or the event was never written. In
        # memory only, so an earlier run's lock always gets the process check.
        self._writer_done: set[str] = set()
        self._labels: dict[str, tuple[str, str]] = {}
        try:
            self._locks = {lock.lock_id: lock for lock in lock_store.load()}
        except LockStoreError as exc:
            self._lock_error = str(exc.args[0] if exc.args else "lock store error")

    # -- internal helpers (caller holds the mutex) ---------------------------

    def _bump(self) -> None:
        self._prune_activity()
        self._version += 1
        self._changed.notify_all()

    def _registrations_for(self, session_id: str) -> list[Registration]:
        return [r for r in self._registrations.values() if r.session_id == session_id]

    def _routable(self, session_id: str) -> Registration:
        found = self._registrations_for(session_id)
        if not found:
            raise DeskError(409, Refusal.NOT_REGISTERED)
        if len(found) > 1:
            raise DeskError(409, Refusal.AMBIGUOUS)
        self._check_host(found[0])
        return found[0]

    def _locks_for(self, session_id: str) -> list[Lock]:
        return sorted((lock for lock in self._locks.values() if lock.session_id == session_id),
                      key=lambda lock: lock.since)

    def _blockers(self, keys, *, own=None) -> set[str]:
        """Busy destinations, never aliases. A pending send already reserves both
        keys; after handoff the persisted lock keeps them even if its socket goes."""
        self._prune_commands(self._elapsed())
        return {lock.session_id for lock in self._locks.values() if not keys.isdisjoint(lock.busy_keys)} | {
            r.session_id for r in self._requests.values() if r.request_id != own and r.state in OUTSTANDING_STATES
            and not keys.isdisjoint(r.busy_keys)}

    def _check_idle(self, registration, *, own=None) -> None:
        self._check_prompt_command_gate(registration)
        if self._blockers(registration.busy_keys, own=own):
            raise DeskError(409, Refusal.BUSY)

    def _store_error(self) -> str | None:
        if self._lock_error:
            return self._lock_error
        return Refusal.LOCK_FILE_FULL if len(self._locks) >= MAX_LOCKS else None

    def _earlier_run(self, lock: Lock) -> bool:
        return not lock.request_id.startswith(self.epoch + ".")

    def _finish(self, request: Request, state: RequestState) -> None:
        request.state = state
        request.finished = self._now()

    def _check_routing(self, session_id: str, *, sending: bool) -> None:
        """The rules every step of a send rechecks: sends on, a usable lock
        store, the target enrolled on one host (`_routable` and
        `_check_handoff` then check it is the registration's)."""
        if sending and not self._sends_enabled:
            raise DeskError(403, Refusal.SENDS_OFF)
        if self._store_error():
            raise DeskError(503, self._store_error())
        self._check_enrolled(session_id)

    def _prune_history(self, now: float) -> bool:
        old = [request_id for request_id, r in self._requests.items()
               if r.state not in OUTSTANDING_STATES and r.finished is not None
               and now - r.finished >= MAX_REQUEST_AGE_SECONDS]
        for request_id in old:
            del self._requests[request_id]
            self._replies.pop(request_id, None)
        return bool(old)

    def _prune_tickets(self, now: float) -> None:
        for key in [k for k, t in self._tickets.items() if now >= t.expires_at]:
            del self._tickets[key]

    # -- channel registrations ----------------------------------------------

    def register(self, conn_id: int, session_id: str, identity, *, host: str = HOST,
                 link_key: str | None = None, machine: str | None = None) -> int:
        """Record a verified channel connection; returns its generation. A
        Mac registration names its link's host, key fingerprint and machine,
        which its locks record."""
        with self._mutex:
            if len(self._registrations) >= MAX_REGISTRATIONS:
                raise DeskError(429, Refusal.TOO_MANY_REGISTRATIONS)
            launch_id = getattr(identity, "launch_id", None)
            registration = Registration(conn_id, session_id, self._generation + 1, identity, host=host,
                                        link_key=link_key, machine=machine, launch_id=launch_id)
            if launch_id is not None:
                if not valid_launch_id(host, session_id, launch_id):
                    raise DeskError(409, Refusal.CHANNEL_IDENTITY_UNUSABLE)
                self._check_host(registration)
            # Duplicate destinations register as ambiguous. A different destination
            # on the same launch must retry after the old connection is actually gone.
            if conn_id in self._registrations or any(
                    r.host == host == HOST and r.session_id != session_id
                    and not registration.busy_keys.isdisjoint(r.busy_keys) for r in self._registrations.values()):
                raise DeskError(409, Refusal.AMBIGUOUS)
            self._register_command_state(registration)
            self._generation = registration.generation
            self._registrations[conn_id] = registration
            self._bump()
            return self._generation

    def drop_registration(self, conn_id: int) -> list[str]:
        """The connection is gone or failed its recheck. Returns the ids of
        requests that became unknown (their locks stay)."""
        with self._mutex:
            if self._registrations.pop(conn_id, None) is None:
                return []
            # Unreported deliveries end without evidence: their locks get the process check.
            for request_id in [r for r, c in self._in_delivery.items() if c == conn_id]:
                del self._in_delivery[request_id]
            lost = []
            for request in self._requests.values():
                if request.conn_id != conn_id:
                    continue
                if request.state is RequestState.HANDED_OFF:
                    self._finish(request, RequestState.UNKNOWN)
                    lost.append(request.request_id)
                elif request.state is RequestState.PENDING:
                    self._finish(request, RequestState.EXPIRED)
            self._bump()
            return lost

    def registrations(self) -> list[Registration]:
        with self._mutex:
            return [dataclasses.replace(r) for r in self._registrations.values()]

    # -- tickets and sends ---------------------------------------------------

    def issue_ticket(self, session_id, generation, epoch, host=None) -> dict:
        """A ticket bound to the target's host; `host`, when given, must be it."""
        if not isinstance(session_id, str) or not is_session_id(session_id):
            raise DeskError(400, Refusal.BAD_SESSION_ID)
        if not _is_int(generation) or not isinstance(epoch, str):
            raise DeskError(400, Refusal.BAD_GENERATION_OR_EPOCH)
        if host is not None and not is_desk_host(host):
            raise DeskError(400, Refusal.BAD_HOST)
        with self._mutex:
            if epoch != self.epoch:
                raise DeskError(409, Refusal.STALE_EPOCH)
            self._check_routing(session_id, sending=False)
            registration = self._routable(session_id)
            if registration.generation != generation:
                raise DeskError(409, Refusal.STALE_GENERATION)
            if host is not None and host != registration.host:
                raise DeskError(409, Refusal.WRONG_HOST)
            self._check_idle(registration)
            now = self._now()
            self._prune_tickets(now)
            if len(self._tickets) >= MAX_TICKETS:
                raise DeskError(429, Refusal.TICKET_TABLE_FULL)
            ticket = f"{self.epoch}.{b64url(self._token_bytes(TICKET_RANDOM_BYTES))}"
            record = Ticket(sha256_hex(ticket), session_id, generation, now + TICKET_TTL_SECONDS,
                            host=registration.host)
            self._tickets[record.ticket_hash] = record
            return {"ticket": ticket, "expires_at": record.expires_at}

    def begin_send(self, ticket, text, token, confirm=ConfirmMode.TAP, grant=None) -> Request:
        """Validate and consume the ticket; the request starts pending and
        remembers which token sent it, and how it was confirmed (`confirm`
        omitted is a tap, null is refused; a voice send names its `grant`,
        desk/grants.py)."""
        with self._mutex:
            token_hash = self._resolve(token)
            if not self._sends_enabled:
                raise DeskError(403, Refusal.SENDS_OFF)
            if self._store_error():
                raise DeskError(503, self._store_error())
            reason = check_text(text)
            if reason:
                raise DeskError(400, reason)
            record = self._ticket_for_send(ticket)
            mode, grant_id = self._admit_send_mode(confirm, grant, token_hash, record, text)
            self._check_routing(record.session_id, sending=True)
            registration = self._routable(record.session_id)
            if registration.generation != record.generation:
                raise DeskError(409, Refusal.STALE_GENERATION)
            if registration.host != record.host:
                raise DeskError(409, Refusal.TARGET_CHANGED_NOT_SENT)
            self._check_idle(registration)
            self._make_room_for_request()
            record.consumed = True
            request = Request(
                request_id=f"{self.epoch}.{self._token_bytes(REQUEST_ID_RANDOM_BYTES).hex()}",
                session_id=record.session_id, generation=record.generation,
                conn_id=registration.conn_id, text=text, created=self._now(),
                ticket_hash=record.ticket_hash, token_hash=token_hash, activation=token.partition(".")[2],
                confirm=mode, grant_id=grant_id,
                host=registration.host, launch_id=registration.launch_id)
            self._requests[request.request_id] = request
            self._bump()
            return Request(**vars(request))

    def _ticket_for_send(self, ticket) -> Ticket:
        if not isinstance(ticket, str) or len(ticket) > 256:
            raise DeskError(400, Refusal.BAD_TICKET)
        epoch, dot, _ = ticket.partition(".")
        if not dot:
            raise DeskError(400, Refusal.BAD_TICKET)
        if epoch != self.epoch:
            raise DeskError(409, Refusal.STALE_EPOCH)
        record = self._tickets.get(sha256_hex(ticket))
        if record is None:
            raise DeskError(409, Refusal.UNKNOWN_TICKET)
        if self._now() >= record.expires_at:
            raise DeskError(409, Refusal.TICKET_EXPIRED)
        if record.consumed:
            raise DeskError(409, Refusal.TICKET_ALREADY_USED)
        return record

    def _make_room_for_request(self) -> None:
        if len(self._requests) < MAX_REQUESTS:
            return
        for request_id, request in self._requests.items():
            if request.state not in OUTSTANDING_STATES:
                del self._requests[request_id]
                self._replies.pop(request_id, None)
                return
        raise DeskError(429, Refusal.TOO_MANY_OUTSTANDING)

    def request_state(self, request_id: str) -> str | None:
        with self._mutex:
            request = self._requests.get(request_id)
            return request.state.value if request else None

    def expire_request(self, request_id: str) -> None:
        """The dispatch recheck failed before handoff: nothing was written."""
        with self._mutex:
            request = self._requests.get(request_id)
            if request and request.state is RequestState.PENDING:
                self._finish(request, RequestState.EXPIRED)
                self._bump()

    def hand_off(self, request_id: str) -> tuple[int, str]:
        """Recheck the sender's token and every routing rule, persist the
        target lock, record handed_off and mark the write in progress, then
        return the connection and event content the caller must now write
        (and report with `finish_write`). Any failed check expires the
        request: nothing was written."""
        with self._mutex:
            request = self._requests.get(request_id)
            if request is None or request.state is not RequestState.PENDING:
                raise DeskError(409, Refusal.REQUEST_NOT_PENDING)
            try:
                self._check_handoff(request)
            except DeskError:
                self._finish(request, RequestState.EXPIRED)
                self._bump()
                raise
            registration = self._registrations[request.conn_id]
            channel = registration.identity
            lock = Lock(lock_id=self._token_bytes(LOCK_ID_BYTES).hex(), host=registration.host,
                        session_id=request.session_id, request_id=request.request_id,
                        ticket_hash=request.ticket_hash, since=self._now(),
                        channel_pid=channel.channel_pid, channel_start=channel.channel_start,
                        link_key=registration.link_key, machine=registration.machine, launch_id=request.launch_id)
            try:
                self._lock_store.add(lock)
            except LockStoreError as exc:
                self._finish(request, RequestState.EXPIRED)
                reason = str(exc.args[0] if exc.args else "lock store error")
                if reason != "lock file full":
                    self._lock_error = reason
                self._bump()
                raise DeskError(503, reason) from exc
            self._recheck_voice_after_lock(request, lock)
            self._locks[lock.lock_id] = lock
            request.lock_id = lock.lock_id
            request.state = RequestState.HANDED_OFF
            self._in_delivery[request.request_id] = request.conn_id
            self._bump()
            return request.conn_id, event_content(request.text, request.request_id,
                                                  voice=request.confirm is ConfirmMode.VOICE)

    def _check_handoff(self, request: Request) -> None:
        if not self._token_valid(request.token_hash):
            raise DeskError(401, Refusal.UNAUTHORIZED)
        if not self._activation_current(request.token_hash, request.activation):
            raise DeskError(412, Refusal.STALE_PAGE)
        self._check_routing(request.session_id, sending=True)
        current = self._registrations.get(request.conn_id)
        others = self._registrations_for(request.session_id)
        if current is None or current.generation != request.generation or len(others) != 1:
            raise DeskError(409, Refusal.TARGET_CHANGED_NOT_SENT)
        self._check_host(current)
        self._check_idle(current, own=request.request_id)
        # The lock must name the writer, or it could never be cleared safely.
        identity = current.identity
        if not valid_channel_identity(getattr(identity, "channel_pid", None), getattr(identity, "channel_start", None)):
            raise DeskError(409, Refusal.CHANNEL_IDENTITY_UNUSABLE)
        self._check_voice_handoff(request)

    def finish_write(self, request_id: str, written: bool, *, attempted: bool = True) -> None:
        """The caller's socket write is over. A failed write makes the request
        unknown; its lock stays. When the write was attempted, part of the
        event may have reached the channel, so its lock gets the process
        check; `attempted=False` (no connection to write to) is evidence
        nothing can emit it. A written event stays in delivery until the
        channel reports on it."""
        with self._mutex:
            request = self._requests.get(request_id)
            if not written:
                self._in_delivery.pop(request_id, None)
                if not attempted:
                    self._writer_done.add(request_id)
                if request and request.state is RequestState.HANDED_OFF:
                    self._finish(request, RequestState.UNKNOWN)
            self._bump()

    def _release_delivery(self, conn_id: int, request_id) -> bool:
        if not isinstance(request_id, str) or self._in_delivery.get(request_id) != conn_id:
            return False
        del self._in_delivery[request_id]
        self._writer_done.add(request_id)
        return True

    def mark_delivered(self, conn_id: int, request_id) -> bool:
        """The channel wrote the event to Claude's stdin. Only the connection
        it was handed to counts. True when a delivery ended."""
        with self._mutex:
            if not self._release_delivery(conn_id, request_id):
                return False
            self._bump()
            return True

    def mark_undeliverable(self, conn_id: int, request_id) -> bool:
        """The channel refused to emit the event (its own last check failed,
        e.g. /clear changed the session). Nothing reached Claude as far as
        the channel knows, but the hub can't prove it, so the request becomes
        unknown and keeps its lock. True when a request changed."""
        with self._mutex:
            request = self._requests.get(request_id) if isinstance(request_id, str) else None
            if request is None or request.conn_id != conn_id or request.state is not RequestState.HANDED_OFF:
                return False
            self._release_delivery(conn_id, request_id)
            self._finish(request, RequestState.UNKNOWN)
            self._bump()
            return True

    # -- replies -------------------------------------------------------------

    def handle_reply(self, conn_id: int, request_id, text, spoken) -> ReplyRefusal | None:
        """None when this reply is accepted, else why it was dropped."""
        if not all(isinstance(value, str) for value in (request_id, text, spoken)):
            return ReplyRefusal.BAD_REPLY
        # Strict UTF-8, before any state changes: a lone surrogate can't be
        # stored, served or sized, so it is refused here, not after the lock is gone.
        try:
            text_bytes, spoken_bytes = len(text.encode("utf-8")), len(spoken.encode("utf-8"))
        except UnicodeEncodeError:
            return ReplyRefusal.NOT_UTF8
        if text_bytes > MAX_REPLY_TEXT_BYTES or spoken_bytes > MAX_SPOKEN_BYTES:
            return ReplyRefusal.TOO_LARGE
        with self._mutex:
            request = self._requests.get(request_id)
            if request is None:
                return ReplyRefusal.UNKNOWN_REQUEST
            if request.conn_id != conn_id or conn_id not in self._registrations:
                return ReplyRefusal.WRONG_CONNECTION
            if request.state is not RequestState.HANDED_OFF:
                return ReplyRefusal.NOT_OUTSTANDING
            if request.launch_id is not None:
                try:
                    self._check_host(self._registrations[conn_id])
                except DeskError:
                    return ReplyRefusal.SESSION_CHANGED
            if request.lock_id and request.lock_id in self._locks:
                try:
                    self._lock_store.remove(request.lock_id)
                except LockStoreError as exc:
                    self._lock_error = str(exc.args[0] if exc.args else "lock store error")
                    self._bump()
                    return ReplyRefusal.LOCK_STORE_ERROR
                del self._locks[request.lock_id]
            self._release_delivery(conn_id, request_id)
            self._finish(request, RequestState.ANSWERED)
            self._registrations[conn_id].replied = True
            self._remember_reply(Reply(request_id, text, spoken))
            self._bump()
            return None

    def _remember_reply(self, reply: Reply) -> None:
        self._replies[reply.request_id] = reply
        while len(self._replies) > MAX_REPLIES or \
                sum(r.size for r in self._replies.values()) > MAX_REPLY_RING_BYTES:
            self._replies.popitem(last=False)

    # -- locks ----------------------------------------------------------------

    def clear_lock(self, session_id, lock_id,
                   channel_process: Callable[[int, str], ChannelProcess] | None = None) -> None:
        """Jacob checked the session: release exactly the lock he saw, only
        when nothing can still emit its event. Refused while the delivery is
        in progress; without a report or proof nothing was written (and for
        every earlier run's lock), cleared only when `channel_process(pid,
        start)` for the lock's channel says `GONE`: 409 while it runs, 503
        when it can't be checked or no checker is given. The check is a short
        /proc read, done under the state's lock."""
        if not isinstance(session_id, str) or not isinstance(lock_id, str):
            raise DeskError(400, Refusal.BAD_LOCK_REF)
        with self._mutex:
            locks = self._locks_for(session_id)
            if not locks:
                raise DeskError(409, Refusal.NO_LOCK)
            lock = next((lock for lock in locks if lock.lock_id == lock_id), None)
            if lock is None:
                raise DeskError(409, Refusal.LOCK_ID_MISMATCH)
            if lock.request_id in self._in_delivery:
                raise DeskError(409, Refusal.DELIVERY_IN_PROGRESS)
            if lock.request_id not in self._writer_done:
                seen = (channel_process(lock.channel_pid, lock.channel_start) if channel_process
                        else ChannelProcess.UNVERIFIABLE)
                if seen is ChannelProcess.RUNNING:
                    raise DeskError(409, Refusal.CHANNEL_STILL_RUNNING)
                if seen is not ChannelProcess.GONE:
                    raise DeskError(503, Refusal.CHANNEL_UNVERIFIABLE)
            try:
                self._lock_store.remove(lock.lock_id)
            except LockStoreError as exc:
                self._lock_error = str(exc.args[0] if exc.args else "lock store error")
                self._bump()
                raise DeskError(503, self._lock_error) from exc
            del self._locks[lock.lock_id]
            self._writer_done.discard(lock.request_id)
            request = self._requests.get(lock.request_id)
            # Nobody waits for it any more, so a late reply is dropped.
            if request and request.state is RequestState.HANDED_OFF:
                self._finish(request, RequestState.UNKNOWN)
            self._bump()

    # -- settings fed by the hub ---------------------------------------------

    def set_sends_enabled(self, enabled: bool) -> None:
        with self._mutex:
            if self._sends_enabled != bool(enabled):
                self._sends_enabled = bool(enabled)
                self._bump()

    def set_labels(self, labels: dict[str, tuple[str, str]]) -> None:
        """Each target's (label, cwd), worked out by the hub off the request path."""
        labels = dict(labels)
        with self._mutex:
            if labels != self._labels:
                self._labels = labels
                self._bump()

    def target_session_ids(self) -> set[str]:
        with self._mutex:
            return self._target_ids()

    # -- display-only activity; never used in a routing or lock decision ----

    def _target_host(self, session_id, registrations, locks):
        if len(registrations) == 1:
            return registrations[0].host
        return locks[0].host if locks else self._enrollment.get(session_id, HOST)

    def _activity_host(self, session_id):
        return self._target_host(session_id, self._registrations_for(session_id), self._locks_for(session_id))

    def activity_targets(self):
        with self._mutex:
            return self._version, [(self._activity_host(sid), sid) for sid in sorted(self._target_ids())]

    def _activity_allowed(self, sid, host, value, targets):
        return (sid in targets and host == self._activity_host(sid)
                and (value is not Activity.CLOSED or not self._registrations_for(sid)))

    def _prune_activity(self):
        if self._activity:
            targets = self._target_ids()
            for sid, (host, value, _) in list(self._activity.items()):
                if not self._activity_allowed(sid, host, value, targets):
                    del self._activity[sid]

    def _emitted_activity(self):
        # All stored readings match the current targets; conflicts hide them.
        return {sid: value for sid, (_, value, _) in self._activity.items() if sid not in self._conflicts}

    def _settle_activity(self):
        before = self._emitted_activity()
        now = self._elapsed()
        self._activity = {sid: reading for sid, reading in self._activity.items() if reading[2] > now}
        if before != self._emitted_activity():
            self._bump()

    def set_activity(self, version, readings):
        with self._mutex:
            before = self._emitted_activity()
            if version == self._version:
                now, targets = self._elapsed(), self._target_ids()
                self._activity = {sid: (host, value, deadline) for host, sid, value, deadline in readings
                                  if value is not Activity.UNKNOWN and deadline > now
                                  and self._activity_allowed(sid, host, value, targets)}
            else:
                # An older observation can withdraw evidence but cannot renew it.
                confirmed = {(host, sid, value) for host, sid, value, _ in readings}
                self._activity = {sid: reading for sid, reading in self._activity.items()
                                  if (reading[0], sid, reading[1]) in confirmed}
            if before != self._emitted_activity():
                self._bump()

    def wait_for_change(self, after, bearer, timeout: float) -> None:
        """Sleep until the version differs from `after`, the bearer stops being
        current (a revoke, a newer page load), the hub closes, or `timeout`
        passes; then raise the bearer's refusal (`resolve_bearer`) if it has one."""
        def stale() -> bool:
            try:
                self._resolve(bearer)
            except DeskError:
                return True
            return False
        with self._changed:
            self._changed.wait_for(lambda: self._closed or self._version != after or stale(), timeout)
            self._resolve(bearer)

    def expire(self) -> None:
        """Housekeeping from the hub's recheck loop."""
        with self._mutex:
            now = self._now()
            self._prune_tickets(now)
            self._prune_pairings(now)
            self._prune_commands(self._elapsed())
            if self._prune_history(now):
                self._bump()
            locked_requests = {lock.request_id for lock in self._locks.values()}
            self._writer_done &= locked_requests
            self._settle_activity()

    def close(self) -> None:
        with self._mutex:
            self._closed = True
            self._changed.notify_all()

    # -- views ---------------------------------------------------------------

    def _target_ids(self) -> set[str]:
        return self._enrollment_ids() | {r.session_id for r in self._registrations.values()} \
            | {lock.session_id for lock in self._locks.values()}

    def snapshot(self, bearer=None) -> dict:
        """The state API body; with `bearer`, checked in the same hold that
        copies it, so a replaced page gets its refusal, never a snapshot."""
        with self._mutex:
            if bearer is not None:
                self._resolve(bearer)
            self._settle_activity()
            targets = [self._target(session_id) for session_id in sorted(self._target_ids())]
            requests = [self._request_view(r) for r in reversed(self._requests.values())]
            return {"version": self._version, "epoch": self.epoch, "run_id": self.run_id,
                    "sends_enabled": self._sends_enabled, "commands_enabled": self._commands_enabled,
                    "voice_confirm_enabled": self._voice_enabled, "pi_enrollment_cap": MAX_ENROLLED,
                    "lock_store_error": self._store_error(), "targets": targets, "requests": requests,
                    **self._link_fields(), **self._candidate_fields(folders=True)}

    @staticmethod
    def _registration_state(found):
        if not found:
            return RegistrationState.NONE
        if len(found) > 1:
            return RegistrationState.AMBIGUOUS
        return RegistrationState.REPLIED if found[0].replied else RegistrationState.REGISTERED

    def _target(self, session_id: str) -> dict:
        found = self._registrations_for(session_id)
        registration = self._registration_state(found)
        generation = found[0].generation if len(found) == 1 else None
        locks = self._locks_for(session_id)
        lock = None
        if locks:
            lock = {"lock_id": locks[0].lock_id, "request_id": locks[0].request_id,
                    "since": locks[0].since, "earlier_run": self._earlier_run(locks[0])}
        label, cwd = self._labels.get(session_id) or (session_id[:8], "")
        host = self._target_host(session_id, found, locks)
        reading = self._activity.get(session_id)
        activity = reading[1] if reading and reading[0] == host and session_id not in self._conflicts else Activity.UNKNOWN
        roots = {r.launch_id for r in found if r.launch_id is not None}
        blockers = self._blockers({session_id} | roots)
        recovery = {}
        if len(roots) == 1:
            recovery["launch_id"] = next(iter(roots))
        elif roots:
            # An ambiguous destination is unroutable, but removing *any* of
            # its kept launches still disconnects a registered dependent.
            recovery["launch_ids"] = sorted(roots)
        if len(blockers) == 1 and session_id not in blockers:
            recovery["blocked_by_session_id"] = next(iter(blockers))
        return {**recovery, "host": host, "session_id": session_id, "label": label, "cwd": cwd,
                "enrolled": session_id in self._enrollment, "enrolled_on_two_hosts": session_id in self._conflicts,
                "registration": registration.value, "generation": generation, "lock": lock,
                "activity": activity.value}

    def _request_view(self, request: Request) -> dict:
        reply = self._replies.get(request.request_id)
        return {"request_id": request.request_id, "host": request.host, "session_id": request.session_id,
                "state": request.state.value, "text": request.text, "created": request.created,
                "confirm": request.confirm.value,
                "reply": {"text": reply.text, "spoken": reply.spoken} if reply else None}

    def status(self) -> dict:
        """What `desk status` prints: ids, states and times, never text."""
        with self._mutex:
            now = self._now()
            self._prune_pairings(now)
            return {
                "epoch": self.epoch,
                "sends_enabled": self._sends_enabled,
                "lock_store_error": self._store_error(),
                "registrations": [
                    {"host": r.host, "session_id": r.session_id, "generation": r.generation,
                     "state": self._registration_state(self._registrations_for(r.session_id)).value}
                    for r in sorted(self._registrations.values(), key=lambda r: r.generation)],
                "locks": [self._lock_status(lock) for lock in sorted(self._locks.values(), key=lambda lock: lock.since)],
                **self._token_status(),
                **self._command_status(),
                "pending_pairings": len(self._pairings),
                **self._conversation_status(),
                **self._link_fields(),
                **self._candidate_fields(folders=False),
            }
