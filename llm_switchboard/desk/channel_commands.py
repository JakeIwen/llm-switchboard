"""The channel's one op, plugin keys, receipts and execution fence.

Tool payloads are JSON objects. A refusal is {ok: false, reason}; a success
has ok: true and the following tool-specific fields:

- mod_hello {role, version, instance, running} -> {key}
- command_take {key, ticket} -> {name, arg, expected_session}
- command_step {key, ticket, index, command, args} -> {previous_status}
  (null on the first step)
- command_status {key, ticket} -> {steps: [{index, command, args, status,
  declared_at_ms}], fence, guard_heartbeat_age_ms, safe}. Step status is
  declared, checked, finished, declined or failed; fence is ready, busy,
  unsafe or unavailable. Heartbeat age is an integer or null.
- command_check {key, command, args} -> {ticket, index, expected_session,
  declared_at_ms, model_switch}
- command_step_done {key, ticket, index, outcome, reason?, session_after?}
  and command_result {key, ticket, outcome, reason?, texts?, diagnostic?, pre_queue_index?}
  -> {receipt: 'ok', status}, or {receipt: 'ok-unknown'} for an unknown
  ticket. A conflicting duplicate is refused with {ok: false, reason: 'conflict'}.

Only the reservation holds the state lock across one stdout write. The
socket loop owns frame ordering and never holds this lock when sending.
A wakeup, heartbeat, tool call, or reconnect may advance the same deadlines;
none creates another reservation or clears a latched fence.
"""

from dataclasses import dataclass, field, replace
from enum import StrEnum
import hashlib
import json
import secrets
import threading
import time

from ..session_id import is_session_id
from .command_protocol import (
    COMMANDS_VERSION, COMMAND_ID_HEX_LENGTH, MAX_DIAGNOSTIC_CHARS, MAX_RESULT_TEXT_BYTES,
    CommandChannelState as Fence, CommandOpState as Outcome, CommandProof, CommandReason as Reason,
    CommandResult, CommandStep, CommandStepStatus as Status, CommandTransition, is_command_id,
    resolver_refusal, validate_command_result,
)
from .command_rule import CommandName, ParsedCommand, expected_steps, step_fits

TAKE_SECONDS = 5
HEARTBEAT_FRESH_SECONDS = 6
_MAX_RECENT_OPS = 2
NOTICE_CONTENT = "Desk notice for the desk command plugin; ignore it."


class _Role(StrEnum):
    RUNNER = "runner"
    GUARD = "guard"


class _StepPhase(StrEnum):
    DECLARED = "declared"
    CHECKED = "checked"


class _Tool(StrEnum):
    HELLO = "mod_hello"
    TAKE = "command_take"
    STEP = "command_step"
    STATUS = "command_status"
    CHECK = "command_check"
    STEP_DONE = "command_step_done"
    RESULT = "command_result"


@dataclass(frozen=True)
class _ToolSpec:
    role: _Role | None
    required: dict[str, str]
    optional: dict[str, str] = field(default_factory=dict)


_KEY_TICKET = {"key": "string", "ticket": "string"}
_COMMAND_ARGS = {"command": "string", "args": "string"}
_SPECS = {
    _Tool.HELLO: _ToolSpec(None, {"role": "string", "version": "integer", "instance": "string", "running": "string"}),
    _Tool.TAKE: _ToolSpec(_Role.RUNNER, _KEY_TICKET),
    _Tool.STEP: _ToolSpec(_Role.RUNNER, {**_KEY_TICKET, "index": "integer", **_COMMAND_ARGS}),
    _Tool.STATUS: _ToolSpec(_Role.RUNNER, _KEY_TICKET),
    _Tool.CHECK: _ToolSpec(_Role.GUARD, {"key": "string", **_COMMAND_ARGS}),
    _Tool.STEP_DONE: _ToolSpec(_Role.GUARD, {**_KEY_TICKET, "index": "integer", "outcome": "string"},
                              {"reason": "string", "session_after": "string"}),
    _Tool.RESULT: _ToolSpec(_Role.RUNNER, {**_KEY_TICKET, "outcome": "string"},
                           {"reason": "string", "texts": "object", "diagnostic": "string",
                            "pre_queue_index": "integer"}),
}
_TYPES = {"string": str, "integer": int, "object": dict}


def tool_schemas() -> list[dict]:
    return [{"name": name, "description": "internal to the desk command plugins; never call it",
             "inputSchema": {"type": "object", "additionalProperties": False, "required": list(spec.required),
                             "properties": {k: {"type": v} for k, v in (spec.required | spec.optional).items()}}}
            for name, spec in _SPECS.items()]


def is_command_tool(name: object) -> bool:
    return isinstance(name, str) and name in _SPECS


def new_ticket() -> str:
    return secrets.token_hex(COMMAND_ID_HEX_LENGTH // 2)


def _ok(**fields) -> dict:
    return {"ok": True, **fields}


def _refused(reason: Reason) -> dict:
    return {"ok": False, "reason": reason}


def _receipt(status: str) -> dict:
    return _ok(receipt="ok", status=status)


@dataclass
class _Plugin:
    instance: str
    key: str
    last_heard: float
    running: str


@dataclass
class _Step:
    command: str
    args: str = field(repr=False)
    declared_at_ms: int
    status: _StepPhase | Status = _StepPhase.DECLARED
    reason: str | None = field(default=None, repr=False)
    session_after: str = ""

    def view(self, index: int) -> dict:
        return {"index": index, "command": self.command, "args": self.args,
                "status": self.status, "declared_at_ms": self.declared_at_ms}


@dataclass
class _Op:
    op_id: str
    ticket: str
    parsed: ParsedCommand = field(repr=False)
    expected_session: str
    model_switch: str
    guard_instance: str
    deadline: float
    taken: bool = False
    steps: list[_Step] = field(default_factory=list, repr=False)
    clear_result: CommandResult | None = field(default=None, repr=False)
    clear_after: str = ""


@dataclass(frozen=True)
class _Receipt:
    digest: bytes
    answer: dict


@dataclass(frozen=True)
class PendingResult:
    """Unacknowledged settlement evidence for an original destination."""
    session: str
    payload: CommandResult | dict[str, str] = field(repr=False)
    notice_written: bool = True


class ChannelCommands:
    def __init__(self, *, mods: bool, claude_version: str = "", monotonic=time.monotonic, wall=time.time):
        self._mods = mods
        self._version = claude_version
        self._now = monotonic
        self._wall = wall
        self._lock = threading.Lock()
        self._plugins: dict[_Role, _Plugin] = {}
        # A replacement has no affirmative evidence until both plugins say idle.
        self._recovering = mods
        self._latched = False
        self._op: _Op | None = None
        self._receipts: dict[str, dict[tuple[_Tool, int], _Receipt]] = {}
        self._unacked: dict[str, tuple[str | None, PendingResult]] = {}
        self._calls = {
            _Tool.HELLO: self._hello, _Tool.TAKE: self._take, _Tool.STEP: self._step,
            _Tool.STATUS: self._status, _Tool.CHECK: self._check,
            _Tool.STEP_DONE: self._step_done, _Tool.RESULT: self._result,
        }

    def _fresh(self, role: _Role, now: float) -> bool:
        plugin = self._plugins.get(role)
        return plugin is not None and now - plugin.last_heard < HEARTBEAT_FRESH_SECONDS

    def _fence(self, now: float) -> Fence:
        if self._latched or self._recovering:
            return Fence.UNSAFE
        if self._op is not None:
            if self._op.clear_result is not None and not self._op.clear_after:
                return Fence.UNSAFE
            return Fence.BUSY
        if (self._mods and len(self._unacked) < _MAX_RECENT_OPS
                and all(self._fresh(role, now) for role in _Role)):
            return Fence.READY
        return Fence.UNAVAILABLE

    def _tick(self, now: float, session: str | None = None) -> None:
        op = self._op
        if op is None:
            return
        if not self._fresh(_Role.GUARD, now):
            self._latched = True
        if self._latched:
            return
        if not op.taken and now >= op.deadline:
            self._finish(op, _compose(op, Outcome.REFUSED, Reason.NOT_PICKED_UP, not_taken=True))
            return
        if op.clear_result is None or not session or not is_session_id(session) or session == op.expected_session:
            return
        if op.clear_after and session != op.clear_after:
            return  # another id is not evidence of the transition the guard reported
        result = op.clear_result
        if op.clear_after:
            result = {**result, "session_after": session, "transition": CommandTransition.OBSERVED}
        if validate_command_result(result, command=op.parsed, expected_session=op.expected_session):
            self._finish(op, result)

    def snapshot(self, session: str | None = None) -> tuple[dict, tuple[PendingResult, ...]]:
        with self._lock:
            now = self._now()
            self._tick(now, session)
            state = {"state": self._fence(now), "outstanding": self._op.ticket if self._op else "",
                     "claude_version": self._version}
            return state, tuple(result for _, result in self._unacked.values())

    def waiting_for_clear(self) -> bool:
        with self._lock:
            return self._op is not None and self._op.clear_result is not None and not self._latched

    def event_refused(self) -> bool:
        with self._lock:
            now = self._now()
            self._tick(now)
            return self._fence(now) in (Fence.BUSY, Fence.UNSAFE)

    def notice(self, message: dict, ticket: str, write) -> tuple[bool, Reason | None]:
        """Under stdout's lock, reserve, write and start the take deadline.

        A false write has uncertain delivery, not a refusal. A plugin that
        sees the line before flush returns waits for the same lock as cancel.
        """
        with self._lock:
            now = self._now()
            self._tick(now)
            state = self._fence(now)
            if state is not Fence.READY:
                reason = Reason.COMMAND_UNAVAILABLE if state is Fence.UNAVAILABLE else Reason.COMMAND_IN_PROGRESS
                return False, reason
            if message["op_id"] in self._unacked:
                return False, Reason.COMMAND_UNAVAILABLE
            op = _Op(message["op_id"], ticket, ParsedCommand(CommandName(message["name"]), message["arg"]),
                     message["expected_session"], message["model_switch"], self._plugins[_Role.GUARD].instance,
                     float("inf"))
            self._op = op
            if not write():
                self._latched = True
                return False, None
            op.deadline = self._now() + TAKE_SECONDS
            return True, None

    def retain_non_delivery(self, message: dict, reason: Reason) -> bool:
        op_id = message["op_id"]
        with self._lock:
            if op_id in self._unacked or (self._op is not None and self._op.op_id == op_id):
                return False  # A duplicate notice cannot contradict the original.
            # Leave a separate refusal slot for an incoming frame racing a
            # readiness change. Only one unresolved hand-off per parent is legal.
            if len(self._unacked) >= _MAX_RECENT_OPS + 1:
                return False
            result = PendingResult(message["expected_session"], {"op_id": op_id, "reason": reason},
                                   notice_written=False)
            self._unacked[op_id] = (None, result)
            return True

    def acknowledge(self, op_id: str) -> None:
        with self._lock:
            result = self._unacked.pop(op_id, None)
            if result is not None and result[0] is not None:
                self._receipts.pop(result[0], None)

    def call(self, name: str, arguments: object) -> dict:
        if not is_command_tool(name):
            return _refused(Reason.COMMAND_UNAVAILABLE)
        tool = _Tool(name)
        spec = _SPECS[tool]
        if not _tool_arguments_fit(spec, arguments):
            return _refused(Reason.COMMAND_UNAVAILABLE)
        with self._lock:
            now = self._now()
            self._tick(now)
            if spec.role is not None:
                plugin = self._plugins.get(spec.role)
                key = arguments["key"]
                if plugin is None or not is_command_id(key) or not secrets.compare_digest(key, plugin.key):
                    return _refused(Reason.COMMAND_UNAVAILABLE)
            return self._calls[tool](arguments, now)

    def _hello(self, args: dict, now: float) -> dict:
        instance, running = args["instance"], args["running"]
        if (args["role"] not in _Role._value2member_map_ or args["version"] != COMMANDS_VERSION
                or not is_command_id(instance) or (running != "" and not is_command_id(running))):
            return _refused(Reason.COMMAND_UNAVAILABLE)
        role = _Role(args["role"])
        previous = self._plugins.get(role)
        if previous is not None and previous.instance != instance:
            if self._op is not None:
                # Even a rejected takeover is evidence that another instance exists.
                self._latched = True
            if self._fresh(role, now):
                return _refused(Reason.INSTANCE_BUSY)
        key = previous.key if previous and previous.instance == instance else new_ticket()
        self._plugins[role] = _Plugin(instance, key, now, running)
        if self._recovering and all(self._fresh(role, now) and not self._plugins[role].running for role in _Role):
            self._recovering = False
        return _ok(key=key)

    def _take(self, args: dict, now: float) -> dict:
        op = self._find(args["ticket"])
        if op is None:
            return _refused(Reason.CANCELLED)
        if self._latched:
            return _refused(Reason.UNSAFE)
        if op.taken:
            return _refused(Reason.ALREADY_TAKEN)
        op.taken = True
        return _ok(name=op.parsed.name, arg=op.parsed.arg, expected_session=op.expected_session)

    def _step(self, args: dict, now: float) -> dict:
        ticket, index, command, arg = args["ticket"], args["index"], args["command"], args["args"]
        slot = (_Tool.STEP, index)
        if self._latched:
            return _refused(Reason.UNSAFE)
        if (answer := self._replay(ticket, slot, args)) is not None:
            return answer
        op = self._find(ticket)
        if op is None or not op.taken or op.clear_result is not None:
            return _refused(Reason.CANCELLED)
        if index != len(op.steps) or not step_fits(op.parsed, index, command, arg):
            return _refused(Reason.COMMAND_UNAVAILABLE)
        previous = op.steps[-1].status if op.steps else None
        if previous not in (None, Status.FINISHED):
            return _refused(Reason.COMMAND_IN_PROGRESS)
        op.steps.append(_Step(command, arg, int(self._wall() * 1000)))
        return self._remember(ticket, slot, args, _ok(previous_status=previous))

    def _status(self, args: dict, now: float) -> dict:
        op = self._find(args["ticket"])
        if op is None:
            return _refused(Reason.CANCELLED)
        guard = self._plugins.get(_Role.GUARD)
        return _ok(steps=[step.view(i) for i, step in enumerate(op.steps)], fence=self._fence(now),
                   guard_heartbeat_age_ms=max(0, int((now - guard.last_heard) * 1000)) if guard else None,
                   safe=self._safe_declaration(op))

    def _check(self, args: dict, now: float) -> dict:
        if self._fence(now) is Fence.UNSAFE:
            return _refused(Reason.UNSAFE)
        op = self._op
        if op is None or not self._safe_declaration(op):
            return _refused(Reason.NO_DECLARED_STEP)
        step = op.steps[-1]
        if (args["command"], args["args"]) != (step.command, step.args):
            return _refused(Reason.NO_DECLARED_STEP)
        step.status = _StepPhase.CHECKED
        return _ok(ticket=op.ticket, index=len(op.steps) - 1, expected_session=op.expected_session,
                   declared_at_ms=step.declared_at_ms, model_switch=op.model_switch)

    def _safe_declaration(self, op: _Op) -> bool:
        return (not self._latched and op.clear_result is None and bool(op.steps)
                and self._plugins[_Role.GUARD].instance == op.guard_instance
                and op.steps[-1].status is _StepPhase.DECLARED)

    def _step_done(self, args: dict, now: float) -> dict:
        ticket, index = args["ticket"], args["index"]
        slot = (_Tool.STEP_DONE, index)
        if (answer := self._replay(ticket, slot, args)) is not None:
            return answer
        op = self._find(ticket)
        if op is None:
            return _ok(receipt="ok-unknown")
        if self._latched:
            return _refused(Reason.UNSAFE)
        if not 0 <= index < len(op.steps) or op.steps[index].status is not _StepPhase.CHECKED:
            return _refused(Reason.NO_DECLARED_STEP)
        outcome = args["outcome"]
        if outcome not in (Status.FINISHED, Status.DECLINED, Status.FAILED):
            return _refused(Reason.COMMAND_UNAVAILABLE)
        step = op.steps[index]
        status = Status(outcome)
        reason = args.get("reason")
        after = args.get("session_after", "")
        if reason is not None and not _step_reason_fits(step, status, reason):
            return _refused(Reason.COMMAND_UNAVAILABLE)
        if after and not is_session_id(after):
            return _refused(Reason.COMMAND_UNAVAILABLE)
        step.status, step.reason, step.session_after = status, reason, after
        return self._remember(ticket, slot, args, _receipt(status))

    def _result(self, args: dict, now: float) -> dict:
        ticket = args["ticket"]
        slot = (_Tool.RESULT, 0)
        if (answer := self._replay(ticket, slot, args)) is not None:
            return answer
        op = self._find(ticket)
        if op is None:
            return _ok(receipt="ok-unknown")
        if self._latched:
            return _refused(Reason.UNSAFE)
        outcome = args["outcome"]
        if outcome not in ("done", Outcome.DECLINED, Outcome.FAILED) or (not op.taken and outcome != Outcome.DECLINED):
            return _refused(Reason.COMMAND_UNAVAILABLE)
        composed = op
        if "pre_queue_index" in args:
            composed = _cancel_before_queue(op, outcome, args["pre_queue_index"])
            if composed is None:
                return _refused(Reason.COMMAND_IN_PROGRESS)
        if any(isinstance(step.status, _StepPhase) for step in composed.steps):
            # A declaration without a completion cannot prove the run did not happen.
            return _refused(Reason.COMMAND_IN_PROGRESS)
        if not _texts_fit(composed, args.get("texts", {})):
            return _refused(Reason.COMMAND_UNAVAILABLE)
        result = _runner_result(composed, args)
        if result is None:
            return _refused(Reason.COMMAND_UNAVAILABLE)
        reportable = result
        waits = op.parsed.name is CommandName.CLEAR and result["steps"][0]["status"] in (Status.FINISHED, Status.FAILED)
        after = ""
        if waits:
            if op.steps[0].status is Status.FINISHED:
                after = op.steps[0].session_after
            if after and after != op.expected_session:
                reportable = {**result, "session_after": after, "transition": CommandTransition.OBSERVED}
            else:
                # A failed run may still have begun; a missing or unchanged id
                # cannot authorize the next operation in the old conversation.
                after = ""
                result["outcome"] = Outcome.UNKNOWN
                result.pop("reason", None)
        if not validate_command_result(reportable, command=op.parsed, expected_session=op.expected_session):
            return _refused(Reason.COMMAND_UNAVAILABLE)
        answer = self._remember(ticket, slot, args, _receipt(result["outcome"]))
        if waits:
            op.clear_result, op.clear_after = result, after
        else:
            self._finish(op, result)
        return answer

    def _find(self, ticket: str) -> _Op | None:
        return self._op if self._op is not None and self._op.ticket == ticket else None

    def _finish(self, op: _Op, result: CommandResult) -> None:
        self._op = None
        self._unacked[op.op_id] = (op.ticket, PendingResult(op.expected_session, result))

    def _replay(self, ticket: str, slot: tuple[_Tool, int], args: dict) -> dict | None:
        receipt = self._receipts.get(ticket, {}).get(slot)
        if receipt is None:
            return None
        return receipt.answer.copy() if receipt.digest == _content_hash(args) else _refused(Reason.CONFLICT)

    def _remember(self, ticket: str, slot: tuple[_Tool, int], args: dict, answer: dict) -> dict:
        # Admission caps unacknowledged receipts. A refused notice uses no
        # tool receipt; never evict a receipt tied to an unacked result.
        receipts = self._receipts.setdefault(ticket, {})
        receipts[slot] = _Receipt(_content_hash(args), answer.copy())
        return answer


def _tool_arguments_fit(spec: _ToolSpec, args: object) -> bool:
    fields = spec.required | spec.optional
    return (isinstance(args, dict) and spec.required.keys() <= args.keys() <= fields.keys()
            and all(type(value) is _TYPES[fields[key]] for key, value in args.items()))


def _content_hash(args: dict) -> bytes:
    canonical = {key: value for key, value in args.items() if key != "key"}
    return hashlib.sha256(json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode()).digest()


def _step_reason_fits(step: _Step, status: Status, reason: str) -> bool:
    # Use the phase-1 wire validator for both the fixed reasons and the
    # exception class syntax; only the evidence we can report is accepted.
    if status is Status.FINISHED or len(reason) > 64:
        return False
    sample = {"op_id": "0" * COMMAND_ID_HEX_LENGTH, "outcome": status, "required": 1,
              "steps": [{"command": step.command, "args": step.args, "status": status, "reason": reason}]}
    return validate_command_result(sample)


def _texts_fit(op: _Op, texts: dict) -> bool:
    eligible = {str(n) for n, step in enumerate(op.steps) if step.status is not Status.DID_NOT_RUN}
    return all(i in eligible and isinstance(text, str) for i, text in texts.items())


def _cancel_before_queue(op: _Op, outcome: str, index: int) -> _Op | None:
    # Only the keyed runner may attest that it has never called run for this
    # index. A guard check contradicts that attestation. Compose on a copy so
    # a rejected result never voids a declaration or changes any receipt.
    if (not op.taken or outcome != Outcome.DECLINED or not 0 <= index < op.parsed.required
            or any(step.status is not Status.FINISHED for step in op.steps[:index])):
        return None
    if index == len(op.steps):
        return op  # The declaration request may never have arrived.
    if index != len(op.steps) - 1 or op.steps[index].status is not _StepPhase.DECLARED:
        return None
    return replace(op, steps=[*op.steps[:index], replace(op.steps[index], status=Status.DID_NOT_RUN)])


def _runner_result(op: _Op, args: dict) -> CommandResult | None:
    finished = sum(step.status is Status.FINISHED for step in op.steps)
    if args["outcome"] == Outcome.FAILED and args.get("reason") == Reason.CALLER_FAILED:
        if not finished or finished != len(op.steps):
            return None
        outcome = Outcome.FAILED if finished == op.parsed.required else Outcome.PARTIAL
        result = _compose(op, outcome, Reason.CALLER_FAILED, texts=args.get("texts"))
        result["steps"][finished - 1]["reason"] = Reason.CALLER_FAILED
        return result
    if finished == op.parsed.required:
        if args["outcome"] != "done":
            return None
        return _compose(op, Outcome.RAN, texts=args.get("texts"))
    if args["outcome"] == "done":
        return None
    reason = next((step.reason for step in op.steps if step.reason), args.get("reason"))
    texts = args.get("texts")
    if finished:
        return _compose(op, Outcome.PARTIAL, reason, texts=texts)
    if op.steps and op.steps[0].status is Status.DID_NOT_RUN:
        return _compose(op, Outcome.DECLINED, reason, proof=CommandProof.PRE_QUEUE_CANCELLED)
    if all(step.status is Status.DECLINED for step in op.steps) and (op.steps or args["outcome"] == Outcome.DECLINED):
        proof = (CommandProof.GUARD_DECLINED if op.steps else CommandProof.NOT_DECLARED) if op.taken else None
        result = _compose(op, Outcome.DECLINED, reason, proof=proof, not_taken=not op.taken, texts=texts)
        if op.parsed.name is CommandName.M and not op.steps and reason == resolver_refusal(op.parsed.arg):
            diagnostic = _diagnostic(args.get("diagnostic", ""))
            if diagnostic:
                result["diagnostic"] = diagnostic
        return result
    return _compose(op, Outcome.FAILED, reason, texts=texts)


def _compose(op: _Op, outcome: Outcome, reason: str | None = None, *, proof: CommandProof | None = None,
             not_taken: bool = False, texts: dict | None = None) -> CommandResult:
    resolved = op.steps[0].args if op.steps and op.parsed.name is CommandName.M else None
    steps: list[CommandStep] = []
    remaining = MAX_RESULT_TEXT_BYTES
    for i, (command, arg) in enumerate(expected_steps(op.parsed, resolved)):
        if arg is None:
            continue  # an unresolved model may not be invented
        record: CommandStep = {"command": command, "args": arg, "status": Status.DID_NOT_RUN}
        if i < len(op.steps):
            step = op.steps[i]
            record["status"] = step.status
            if step.reason:
                record["reason"] = step.reason
            text = (texts or {}).get(str(i), "")
            if text and remaining:
                bounded = text[:remaining].encode("utf-8", errors="ignore")[:remaining].decode("utf-8", errors="ignore")
                if bounded:
                    record["text"] = bounded
                    remaining -= len(bounded.encode())
        steps.append(record)
    result: CommandResult = {"op_id": op.op_id, "outcome": outcome, "required": op.parsed.required, "steps": steps}
    if reason:
        result["reason"] = reason
    if proof is not None:
        result["proof"] = proof
    if not_taken:
        result["not_taken"] = True
    return result


def _diagnostic(text: str) -> str:
    line = text[:MAX_DIAGNOSTIC_CHARS].splitlines()
    return line[0].encode("utf-8", errors="ignore").decode("utf-8") if line else ""
