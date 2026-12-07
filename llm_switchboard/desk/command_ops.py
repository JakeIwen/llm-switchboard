"""HubState's bounded command table, target claims and token writer accounting."""

from collections import deque
import contextlib
from dataclasses import dataclass, field
import threading
import time

from .command_fence import FenceEntry, FenceStatus, FenceView
from .command_protocol import CommandChannelState, CommandOpState, CommandReason, ModelSwitch, is_command_id
from .command_rule import CommandName, ParsedCommand
from .model import DeskError, HOST, Registration, TICKET_TTL_SECONDS, valid_channel_identity
from .refusals import Refusal

COMMAND_REQUEST_SECONDS = 8
COMMAND_PENDING_SECONDS = 5
COMMAND_WRITE_SECONDS = 5
COMMAND_INFLIGHT_WAIT_SECONDS = 6
INITIAL_STATE_SECONDS = 25
DELIVERY_SECONDS = 10
RESULT_SECONDS = 60
COMPACT_SECONDS = 15 * 60
MAX_COMMAND_RECORDS = 512
# Light id-only evidence lives for the run, independently of result storage.
# At the cap refuse new admissions rather than forgetting a possible execution.
MAX_SEEN_COMMAND_IDS = 65_536
_RATE_WINDOW = 60
_RATE_LIMIT = 20
_REPLY_POLL_SECONDS = 0.1
_PASSABLE = frozenset({CommandChannelState.READY, CommandChannelState.UNAVAILABLE})


class CommandRequestDeadline(DeskError):
    def __init__(self):
        super().__init__(503, CommandReason.TRY_AGAIN)


@dataclass(eq=False)
class CommandOp:
    op_id: str
    command: ParsedCommand
    registration: Registration
    parent: tuple[int, str]
    token_hash: str
    activation: str
    admitted: float
    deadline: float
    state: CommandOpState = CommandOpState.PENDING
    reservation: FenceEntry | None = None
    preparing: bool = False
    cancelled: str | None = None
    sent: float | None = None
    write_failed: bool = False
    settling: int = 0
    final_at: float | None = None
    result: dict | None = None
    finished: threading.Event = field(default_factory=threading.Event)

    @property
    def budget(self) -> int:
        return COMPACT_SECONDS if self.command.name is CommandName.COMPACT else RESULT_SECONDS


def registration_parent(registration: Registration) -> tuple[int, str]:
    identity = registration.identity
    return getattr(identity, "claude_pid", None), getattr(identity, "claude_start", None)


class CommandOps:
    def _init_commands(self, fence: FenceView | None) -> None:
        self.run_id = self.epoch
        self._commands_enabled = False
        self._commands: dict[str, CommandOp] = {}
        self._seen_command_ids: set[str] = set()
        self._command_tombstones: dict[str, float] = {}
        self._command_attempts: dict[str, tuple[str, deque]] = {}
        self._command_writers: set[CommandOp] = set()
        self._command_activation_waits: dict[str, int] = {}
        self._command_fence = fence

    def commands_enabled(self) -> bool:
        with self._mutex:
            return self._commands_enabled

    def set_commands_enabled(self, enabled: bool) -> None:
        with self._mutex:
            if self._commands_enabled != enabled:
                self._commands_enabled = enabled
                self._bump()

    def set_command_fence(self, view: FenceView | None) -> None:
        with self._mutex:
            if self._command_fence != view:
                self._command_fence = view
                self._bump()

    def _register_command_state(self, registration: Registration) -> None:
        if registration.host == HOST and registration.identity.mods:
            registration.command_state_deadline = self._elapsed() + INITIAL_STATE_SECONDS
        else:
            registration.command_state = CommandChannelState.UNAVAILABLE

    def cache_command_pane(self, registration, proof) -> None:
        with self._mutex:
            if self._registrations.get(registration.conn_id) is not registration:
                raise DeskError(409, Refusal.TARGET_CHANGED_NOT_SENT)
            registration.command_managed_pane = proof

    def command_label(self, session_id: str) -> tuple[str, str]:
        with self._mutex:
            return self._labels.get(session_id) or (session_id[:8], "")

    def command_registration(self, conn_id: int) -> Registration | None:
        with self._mutex:
            return self._registrations.get(conn_id)

    def update_command_state(self, conn_id: int, *, state: str, outstanding: str, claude_version: str) -> bool:
        with self._mutex:
            registration = self._registrations.get(conn_id)
            if registration is None or registration.host != HOST:
                return False
            if (registration.command_state_deadline is not None
                    and self._elapsed() >= registration.command_state_deadline):
                return False
            registration.command_state_deadline = None
            registration.command_state = CommandChannelState(state)
            registration.command_outstanding = outstanding
            registration.command_claude_version = claude_version
            self._bump()
            return True

    def _prune_commands(self, now: float) -> None:
        for op_id, op in list(self._commands.items()):
            if op.final_at is not None:
                if now - op.final_at >= COMPACT_SECONDS and op not in self._command_writers:
                    del self._commands[op_id]
                continue
            if op.state is CommandOpState.PENDING and now >= op.deadline:
                op.cancelled = op.cancelled or CommandReason.TIMED_OUT
                if not op.preparing and op.reservation is None:
                    self._finish_command(op, CommandOpState.REFUSED, reason=op.cancelled)
            elif op.sent is not None and not op.settling and (
                    op.write_failed or now >= op.sent + op.budget or (
                        op.state is CommandOpState.SENT and now >= op.sent + DELIVERY_SECONDS
                        and op.registration.conn_id in self._registrations)):
                self._finish_command(op, CommandOpState.UNKNOWN)
        for op_id, expires in list(self._command_tombstones.items()):
            if now >= expires:
                del self._command_tombstones[op_id]

    def expire_commands(self) -> tuple[CommandOp, ...]:
        with self._mutex:
            self._prune_commands(self._elapsed())
            return tuple(op for op in self._commands.values() if not op.state.final
                         and op.cancelled is not None and op.reservation is not None and not op.preparing)

    def _has_command_claim(self, registration: Registration, own: CommandOp | None) -> bool:
        self._prune_commands(self._elapsed())
        parent = registration_parent(registration)
        if self._command_fence is None or any(
                e.parent == parent or not registration.busy_keys.isdisjoint((e.launch_id, e.expected_session))
                for e in self._command_fence.entries if own is None or e != own.reservation):
            return True
        return any(op is not own and (not op.state.final or op in self._command_writers)
                   and op.command.name is not CommandName.STATUS
                   and (op.parent == parent or not op.registration.busy_keys.isdisjoint(registration.busy_keys))
                   for op in self._commands.values())

    def _check_prompt_command_gate(self, registration: Registration) -> None:
        if registration.host != HOST:
            return
        if (self._has_command_claim(registration, None) or registration.command_outstanding
                or registration.command_state not in _PASSABLE):
            raise DeskError(409, Refusal.BUSY)

    def command_target(self, ticket, op_id, bearer) -> Registration:
        """Preflight only: a later admission still validates the ticket and target."""
        with self._mutex:
            token_hash = self._resolve(bearer)
            self._command_rate(token_hash, bearer.partition(".")[2])
            self._check_new_command_id(op_id)
            record = self._ticket_for_send(ticket)
            registration = self._command_destination(record)
            return registration

    def _command_rate(self, token_hash, activation) -> None:
        now = self._elapsed()
        # A token owns at most one active page; retired activations have no bucket.
        for key in list(self._command_attempts):
            if key not in self._tokens:
                del self._command_attempts[key]
        prior, attempts = self._command_attempts.get(token_hash, (activation, deque()))
        if prior != activation:
            attempts = deque()
        while attempts and now - attempts[0] >= _RATE_WINDOW:
            attempts.popleft()
        if len(attempts) >= _RATE_LIMIT:
            raise DeskError(429, CommandReason.BUSY_RETRY)
        attempts.append(now)
        self._command_attempts[token_hash] = activation, attempts

    def _check_new_command_id(self, op_id) -> None:
        self._prune_commands(self._elapsed())
        if op_id in self._command_tombstones:
            raise DeskError(409, CommandReason.ALREADY_LOOKED_UP)
        if op_id in self._seen_command_ids:
            raise DeskError(409, "command already seen")
        if len(self._seen_command_ids) >= MAX_SEEN_COMMAND_IDS:
            raise DeskError(503, CommandReason.BUSY_RETRY)
        self._command_room()

    def _command_room(self) -> None:
        if len(self._commands) + len(self._command_tombstones) >= MAX_COMMAND_RECORDS:
            raise DeskError(503, CommandReason.BUSY_RETRY)

    def _command_destination(self, record) -> Registration:
        if record.host != HOST:
            raise DeskError(409, "terminal commands are only available for Pi sessions")
        self._check_command_routing(record.session_id)
        registration = self._routable(record.session_id)
        if registration.generation != record.generation or registration.host != record.host:
            raise DeskError(409, Refusal.TARGET_CHANGED_NOT_SENT)
        return registration

    def _check_command_routing(self, session_id) -> None:
        if not self._owners_known:
            raise DeskError(503, Refusal.ENROLLMENT_FILES_UNREADABLE)
        self._check_routing(session_id, sending=True)

    @staticmethod
    def _command_qualification(registration, command, qualifications) -> ModelSwitch:
        version = registration.command_claude_version
        record = qualifications.for_version(version) if qualifications is not None else None
        if not record or not record.commands:
            raise DeskError(409, f"Claude Code {version or '(unknown version)'} isn't qualified for desk commands yet; "
                                 "run llm-switchboard desk qualify-claude")
        if command.name in (CommandName.MODEL, CommandName.M) and not record.model:
            raise DeskError(409, "model switching isn't qualified for desk commands")
        return ModelSwitch.ALLOWED if record.model else ModelSwitch.TERMINAL

    def _check_command_policy(self, registration, command, qualifications, own=None) -> ModelSwitch:
        if not self._sends_enabled:
            raise DeskError(403, Refusal.SENDS_OFF)
        if error := self._store_error():
            raise DeskError(503, error)
        if not self._commands_enabled:
            raise DeskError(409, "terminal commands are off")
        if (self._has_command_claim(registration, own) or registration.command_outstanding
                or registration.command_state in (CommandChannelState.BUSY, CommandChannelState.UNSAFE)):
            raise DeskError(409, CommandReason.STILL_RUNNING)
        if registration.command_managed_pane is None or not valid_channel_identity(*registration_parent(registration)):
            raise DeskError(409, CommandReason.UNMANAGED)
        if registration.command_state != CommandChannelState.READY:
            raise DeskError(409, CommandReason.COMMAND_UNAVAILABLE)
        result = self._command_qualification(registration, command, qualifications)
        if self._blockers(registration.busy_keys):
            raise DeskError(409, Refusal.BUSY)
        return result

    def begin_command(self, ticket, op_id, bearer, registration, command, qualifications, deadline) -> CommandOp:
        with self._mutex:
            now = self._elapsed()
            if now >= deadline:
                raise DeskError(503, CommandReason.TRY_AGAIN)
            token_hash = self._resolve(bearer)
            record = self._ticket_for_send(ticket)
            if self._command_destination(record) is not registration:
                raise DeskError(409, Refusal.TARGET_CHANGED_NOT_SENT)
            self._check_new_command_id(op_id)
            self._check_command_policy(registration, command, qualifications)
            record.consumed = True
            op = CommandOp(op_id, command, registration, registration_parent(registration), token_hash,
                           bearer.partition(".")[2], now, deadline if command.name is CommandName.STATUS
                           else min(deadline, now + COMMAND_PENDING_SECONDS))
            self._commands[op_id] = op
            self._seen_command_ids.add(op_id)
            self._bump()
            return op

    def _check_command_handoff(self, op: CommandOp, qualifications) -> ModelSwitch:
        self._prune_commands(self._elapsed())
        if op.state is not CommandOpState.PENDING or op.cancelled is not None:
            raise DeskError(409, op.cancelled or CommandReason.TIMED_OUT)
        if (op.token_hash in self._command_activation_waits or not self._token_valid(op.token_hash)
                or not self._activation_current(op.token_hash, op.activation)):
            raise DeskError(409, Refusal.TARGET_CHANGED_NOT_SENT)
        reg = op.registration
        self._check_command_routing(reg.session_id)
        if self._routable(reg.session_id) is not reg:
            raise DeskError(409, Refusal.TARGET_CHANGED_NOT_SENT)
        switch = self._check_command_policy(reg, op.command, qualifications, own=op)
        if op.cancelled is not None or self._elapsed() >= op.deadline:
            raise DeskError(409, CommandReason.TIMED_OUT)
        return switch

    def prepare_command_reservation(self, op, qualifications) -> FenceEntry:
        with self._mutex:
            self._check_command_handoff(op, qualifications)
            reg = op.registration
            op.preparing = True
            op.reservation = FenceEntry(*op.parent, reg.launch_id or reg.session_id, op.op_id,
                                        op.command.name, reg.session_id, int(self._now()))
            return op.reservation

    def abandon_command_reservation(self, op) -> None:
        with self._mutex:
            op.reservation = None
            op.preparing = False

    def hand_off_command(self, op, qualifications) -> ModelSwitch:
        with self._mutex:
            model_switch = self._check_command_handoff(op, qualifications)
            if (not op.preparing or self._command_fence is None or op.reservation is None
                    or op.reservation not in self._command_fence.entries):
                raise DeskError(503, "command fence write not confirmed")
            op.preparing = False
            op.state = CommandOpState.SENT
            op.sent = self._elapsed()
            self._command_writers.add(op)
            self._bump()
            return model_switch

    def cancel_command_before_write(self, op, reason) -> FenceEntry | None:
        with self._mutex:
            if op.state is not CommandOpState.PENDING:
                return None
            op.preparing = False
            op.cancelled = op.cancelled or reason
            if op.reservation is None:
                self._finish_command(op, CommandOpState.REFUSED, reason=op.cancelled)
            return op.reservation

    def settle_command_before_write(self, op) -> None:
        with self._mutex:
            if op.state is CommandOpState.PENDING and op.cancelled:
                op.reservation = None
                self._finish_command(op, CommandOpState.REFUSED, reason=op.cancelled)

    def cancel_command_authority(self, op) -> None:
        """Only the dispatcher, when it never reached the writer."""
        with self._mutex:
            self._command_writers.discard(op)
            if not op.state.final:
                op.state = CommandOpState.PENDING
                op.sent = None
            self._changed.notify_all()

    def _commands_for_token(self, token_hash: str) -> bool:
        return any(op.token_hash == token_hash for op in self._command_writers)

    def _wait_for_command_activation(self, token_hash):
        self._command_activation_waits[token_hash] = self._command_activation_waits.get(token_hash, 0) + 1
        try:
            if not self._changed.wait_for(lambda: not self._commands_for_token(token_hash),
                                          COMMAND_INFLIGHT_WAIT_SECONDS):
                raise DeskError(503, CommandReason.TRY_AGAIN)
        finally:
            left = self._command_activation_waits.pop(token_hash) - 1
            if left:
                self._command_activation_waits[token_hash] = left

    def _command_writer_tokens(self) -> set[str]:
        return {op.token_hash for op in self._command_writers}

    def finish_command_write(self, op, written: bool) -> None:
        with self._mutex:
            self._command_writers.discard(op)
            op.write_failed = not written
            self._prune_commands(self._elapsed())
            self._changed.notify_all()

    def mark_command_delivered(self, conn_id, op_id) -> None:
        with self._mutex:
            self._prune_commands(self._elapsed())
            op = self._commands.get(op_id)
            if op is not None and op.registration.conn_id == conn_id and op.state is CommandOpState.SENT:
                op.state = CommandOpState.DELIVERED
                self._bump()

    def held_command(self, op_id) -> CommandOp | None:
        with self._mutex:
            self._prune_commands(self._elapsed())
            op = self._commands.get(op_id)
            return op if op is not None and op.sent is not None else None

    def _finish_command(self, op, state, **result) -> None:
        op.state = state
        op.final_at = self._elapsed()
        op.result = result
        op.finished.set()
        self._bump()

    @contextlib.contextmanager
    def command_settling(self, op):
        if op is None:
            yield
            return
        with self._mutex:
            op.settling += 1
        try:
            yield
        finally:
            with self._mutex:
                op.settling -= 1
                self._prune_commands(self._elapsed())

    def publish_command_result(self, op, state, **result) -> None:
        with self._mutex:
            # Once a page observes `unknown`, late evidence settles only the fence.
            if not op.state.final:
                self._finish_command(op, state, **result)

    def command_answer(self, bearer, op_id, *, lookup=False) -> dict:
        with self._mutex:
            token_hash = self._resolve(bearer)
            if not is_command_id(op_id):
                raise DeskError(400, "bad op_id")
            now = self._elapsed()
            self._prune_commands(now)
            op = self._commands.get(op_id)
            if op is None or token_hash != op.token_hash:
                if op_id in self._seen_command_ids:
                    # A foreign token (or an expired result) gets no details,
                    # but absence of a visible result cannot prove non-admission.
                    return {"op_id": op_id, "run_id": self.run_id, "state": CommandOpState.UNKNOWN}
                if lookup and op_id not in self._command_tombstones:
                    self._command_room()
                    self._command_tombstones[op_id] = now + TICKET_TTL_SECONDS
                return {"state": "no record", "run_id": self.run_id}
            return {"op_id": op_id, "run_id": self.run_id, "state": op.state, **(op.result or {})}

    @contextlib.contextmanager
    def _command_request_lock(self, end):
        if not self._mutex.acquire(timeout=max(0, end - time.monotonic())):
            raise CommandRequestDeadline()
        try:
            yield
        finally:
            self._mutex.release()

    def check_command_bearer(self, bearer, end) -> None:
        with self._command_request_lock(end):
            self._resolve(bearer)

    def wait_command_answer(self, bearer, op_id, end, *, admitted) -> dict:
        while True:
            with self._command_request_lock(end):
                if not is_command_id(op_id):
                    self._resolve(bearer)
                    raise CommandRequestDeadline()
                answer = self.command_answer(bearer, op_id)
                if answer["state"] == "no record":
                    raise CommandRequestDeadline()
                if not admitted or answer["state"].final or self._closed:
                    return answer
                remaining = end - time.monotonic()
                if remaining <= 0:
                    return answer
                op = self._commands[op_id]
                if op.state is CommandOpState.PENDING and not op.cancelled:
                    remaining = min(remaining, max(0, op.deadline - self._elapsed()))
            # A condition would reacquire the state mutex before returning from
            # its wait, even after expiry. Each reacquisition here is bounded.
            op.finished.wait(min(remaining, _REPLY_POLL_SECONDS))

    def _command_status(self) -> dict:
        self._prune_commands(self._elapsed())
        fence = self._command_fence
        return {"commands_enabled": self._commands_enabled,
                "command_ops": [{"op_id": op.op_id, "session_id": op.registration.session_id,
                                 "name": op.command.name, "state": op.state, "writing": op in self._command_writers}
                                for op in self._commands.values()
                                if not op.state.final or op in self._command_writers],
                "command_unsettled": {"state": FenceStatus.UNREADABLE if fence is None else
                                      FenceStatus.VALID if fence.exists else FenceStatus.MISSING,
                                      "count": None if fence is None else len(fence.entries),
                                      "entries": [] if fence is None else [
                                          {"session_id": e.expected_session, "launch_id": e.launch_id, "name": e.name}
                                          for e in fence.entries]}}
