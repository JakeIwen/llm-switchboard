"""Desk terminal command payloads on the existing channel socket (protocol.py).

Only a `welcome` with `commands: 1` enables command frames on the registered
link. A `command_report` can also be the first frame on a fresh connection
with its own peer check; it nests the *payload* of `command_result` (no v/type).
`outstanding` is a ticket or '' when the channel holds no ticket; version is
'' when unknown. The frame codec stays in protocol.py and uses the validators
here; there is no second reader. This module does not grant authority or
settle fences. In particular, a hub must validate a result again against the
held op (or name and session in the durable record) from the verified parent.
"""

from enum import StrEnum
from typing import NotRequired, TypedDict
import re

from ..session_id import is_session_id
from .command_rule import BUILTINS, EFFORT_LETTERS, CommandName, ParsedCommand, step_fits, validate_argument
from .model import valid_channel_identity
from .refusals import Refusal

COMMANDS_VERSION = 1
MAX_COMMAND_FRAME_DEPTH = 4  # report -> result -> steps array -> step record
MAX_RESULT_TEXT_BYTES = 1024
MAX_DIAGNOSTIC_CHARS = 200
COMMAND_ID_HEX_LENGTH = 32
_COMMAND_ID = re.compile(rf"[a-f0-9]{{{COMMAND_ID_HEX_LENGTH}}}")
_RESOLVE_PREFIX = "can't resolve "
_ERROR_CLASS = re.compile(r"[A-Za-z_$][A-Za-z0-9_$]{0,63}")
_CLAUDE_VERSION = re.compile(r"[0-9]+(?:\.[0-9]+)+")


class CommandMessageType(StrEnum):
    COMMAND = "command"
    COMMAND_DELIVERED = "command_delivered"
    COMMAND_UNDELIVERABLE = "command_undeliverable"
    COMMAND_STATE = "command_state"
    COMMAND_RESULT = "command_result"
    COMMAND_ACK = "command_ack"
    COMMAND_REPORT = "command_report"


class CommandChannelState(StrEnum):
    READY = "ready"
    UNAVAILABLE = "unavailable"
    BUSY = "busy"
    UNSAFE = "unsafe"


class CommandOpState(StrEnum):
    PENDING = "pending"
    SENT = "sent"
    DELIVERED = "delivered"
    REFUSED = "refused"
    RAN = "ran"
    PARTIAL = "partial"
    DECLINED = "declined"
    FAILED = "failed"
    UNKNOWN = "unknown"

    @property
    def final(self) -> bool:
        return self in FINAL_COMMAND_STATES


FINAL_COMMAND_STATES = frozenset({CommandOpState.REFUSED, CommandOpState.RAN, CommandOpState.PARTIAL,
                                  CommandOpState.DECLINED, CommandOpState.FAILED, CommandOpState.UNKNOWN})


class CommandStepStatus(StrEnum):
    FINISHED = "finished"
    DECLINED = "declined"
    FAILED = "failed"
    DID_NOT_RUN = "did not run"


class CommandProof(StrEnum):
    NOT_DECLARED = "not_declared"
    GUARD_DECLINED = "guard_declined"
    PRE_QUEUE_CANCELLED = "pre_queue_cancelled"


class CommandTransition(StrEnum):
    OBSERVED = "observed"


class ModelSwitch(StrEnum):
    ALLOWED = "allowed"
    TERMINAL = "terminal"


class CommandReason(StrEnum):
    CLAUDE_WORKING = "Claude was working"
    SESSION_CHANGED = "session changed"
    COMMAND_UNAVAILABLE = "command not available"
    EXECUTION_TIMING = "command execution outside timing window"
    TAKE_REFUSED = "command take refused"
    PROVIDER_UNAVAILABLE = "built-in command unavailable"
    DECLARATION_REFUSED = "command declaration refused"
    SESSION_UNAVAILABLE = "command session unavailable"
    PRE_RUN_REFUSED = "command pre-run check refused"
    CALLER_FAILED = "command caller failed"
    NOT_ON_LIST = Refusal.COMMAND_NOT_LISTED
    ANOTHER_COMMAND = "another command"
    NOT_PICKED_UP = "not picked up"
    TIMED_OUT = "timed out"
    COMMAND_IN_PROGRESS = "command in progress"
    INSTANCE_BUSY = "instance busy"
    CANCELLED = "cancelled"
    ALREADY_TAKEN = "already taken"
    NO_DECLARED_STEP = "no declared step"
    UNSAFE = CommandChannelState.UNSAFE
    CONFLICT = "conflict"
    ALREADY_LOOKED_UP = "already looked up"
    BUSY_RETRY = "busy, retry"
    TRY_AGAIN = "try again"
    STILL_RUNNING = "a terminal command is still running"
    UNMANAGED = "terminal commands are only available for sessions the switchboard started"
    NAME_CHECK_UNAVAILABLE = "can't check the name right now"


class CommandStep(TypedDict):
    command: str
    args: str
    status: str
    reason: NotRequired[str]
    text: NotRequired[str]


class CommandResult(TypedDict):
    op_id: str
    outcome: str
    required: int
    steps: list[CommandStep]
    reason: NotRequired[str]
    diagnostic: NotRequired[str]
    session_after: NotRequired[str]
    transition: NotRequired[str]
    not_taken: NotRequired[bool]
    proof: NotRequired[str]


# Only fixed diagnostic codes may appear in the hub log, never command data.
LOGGED_COMMAND_REASONS = frozenset({CommandReason.CLAUDE_WORKING, CommandReason.EXECUTION_TIMING,
                                    CommandReason.TAKE_REFUSED, CommandReason.PROVIDER_UNAVAILABLE,
                                    CommandReason.DECLARATION_REFUSED, CommandReason.SESSION_UNAVAILABLE,
                                    CommandReason.PRE_RUN_REFUSED})

# The fixed reasons a channel may actually send as result evidence, not the
# wider set of operator, plugin-tool and HTTP refusals.
_RESULT_REASONS = frozenset({CommandReason.CLAUDE_WORKING, CommandReason.SESSION_CHANGED,
                             CommandReason.COMMAND_UNAVAILABLE, CommandReason.NOT_ON_LIST,
                             CommandReason.ANOTHER_COMMAND, CommandReason.NOT_PICKED_UP,
                             CommandReason.TIMED_OUT, CommandReason.COMMAND_IN_PROGRESS,
                             CommandReason.NO_DECLARED_STEP, CommandReason.UNSAFE}) | LOGGED_COMMAND_REASONS
_UNDELIVERABLE_REASONS = frozenset({CommandReason.SESSION_CHANGED, CommandReason.COMMAND_UNAVAILABLE,
                                   CommandReason.COMMAND_IN_PROGRESS})
_RESULT_FIELDS = frozenset({"op_id", "outcome", "required", "steps"})
_RESULT_OPTIONAL = frozenset({"reason", "diagnostic", "session_after", "transition", "not_taken", "proof"})
_STEP_FIELDS = frozenset({"command", "args", "status"})
_STEP_OPTIONAL = frozenset({"reason", "text"})
_EFFORT_EXPANSIONS = frozenset(EFFORT_LETTERS.values())
_NO_EXECUTION = frozenset({CommandOpState.REFUSED, CommandOpState.DECLINED})


def is_command_id(value: object) -> bool:
    """The shared shape of a command ticket and op id (distinct identities)."""
    return isinstance(value, str) and _COMMAND_ID.fullmatch(value) is not None


def _valid_session(value: object) -> bool:
    return isinstance(value, str) and is_session_id(value)


def resolver_refusal(spec: str) -> str:
    """The result reason for a resolver failure; never includes its stderr."""
    if not isinstance(validate_argument(CommandName.M, spec), ParsedCommand):
        raise ValueError("invalid model spec")
    return _RESOLVE_PREFIX + spec


def _resolve_spec(reason: object) -> str | None:
    if isinstance(reason, str) and reason.startswith(_RESOLVE_PREFIX):
        spec = reason[len(_RESOLVE_PREFIX):]
        if isinstance(validate_argument(CommandName.M, spec), ParsedCommand):
            return spec
    return None


def _valid_reason(reason: object, *, failed: bool) -> bool:
    return isinstance(reason, str) and (reason in _RESULT_REASONS or (failed and _ERROR_CLASS.fullmatch(reason) is not None))


def _shape(value: object, required: frozenset[str], optional: frozenset[str] = frozenset()) -> bool:
    return isinstance(value, dict) and required <= value.keys() <= required | optional


def _utf8_size(text: object) -> int:
    if not isinstance(text, str):
        return -1
    try:
        return len(text.encode())
    except UnicodeEncodeError:
        return -1


def _valid_step(step: object) -> bool:
    if not _shape(step, _STEP_FIELDS, _STEP_OPTIONAL):
        return False
    parsed = validate_argument(step["command"], step["args"])
    if not isinstance(parsed, ParsedCommand) or parsed.name not in BUILTINS or parsed.arg != step["args"]:
        return False
    status = step["status"]
    if not isinstance(status, str) or status not in CommandStepStatus._value2member_map_:
        return False
    if step.get("reason") == CommandReason.CALLER_FAILED:
        if status != CommandStepStatus.FINISHED:
            return False
    elif "reason" in step and not _valid_reason(step["reason"], failed=status == CommandStepStatus.FAILED):
        return False
    return "text" not in step or (status != CommandStepStatus.DID_NOT_RUN and _utf8_size(step["text"]) > 0)


def _result_steps_fit(steps: list[CommandStep], required: int, command: ParsedCommand | None,
                      name: str | None) -> bool:
    # An unresolved model takes no slot in the result list, but its optional
    # effort is known and can be listed as 'did not run'. It cannot run first.
    names = tuple(step["command"] for step in steps)
    if name == CommandName.M or required == 2:
        if name not in (None, CommandName.M):
            return False
        if required == 2 and names not in ((CommandName.MODEL, CommandName.EFFORT), (CommandName.EFFORT,)):
            return False
        if required == 1 and names not in ((), (CommandName.MODEL,)):
            return False
        if required == 2 and steps[-1]["args"] not in _EFFORT_EXPANSIONS:
            return False
        if names == (CommandName.EFFORT,) and steps[0]["status"] != CommandStepStatus.DID_NOT_RUN:
            return False
        offset = int(names == (CommandName.EFFORT,))
    else:
        if name is not None:
            builtin = CommandName.EFFORT if name == CommandName.E else name
            if names != (builtin,) or (name == CommandName.E and steps[0]["args"] not in _EFFORT_EXPANSIONS):
                return False
        offset = 0
    return command is None or all(step_fits(command, i, step["command"], step["args"])
                                  for i, step in enumerate(steps, offset))


def _valid_completion(result: CommandResult, steps: list[CommandStep], *, clear: bool,
                      expected_session: str | None) -> bool:
    outcome, required = result["outcome"], result["required"]
    statuses = [step["status"] for step in steps]
    finished = statuses.count(CommandStepStatus.FINISHED)
    if any(status != CommandStepStatus.DID_NOT_RUN for status in statuses[finished + 1:]):
        return False  # No next step can run after the first non-finished step.
    if statuses[:finished] != [CommandStepStatus.FINISHED] * finished:
        return False
    caller_failed = [i for i, step in enumerate(steps) if step.get("reason") == CommandReason.CALLER_FAILED]
    if caller_failed:
        allowed = (CommandOpState.FAILED, CommandOpState.UNKNOWN) if clear else (CommandOpState.FAILED, CommandOpState.PARTIAL)
        if (caller_failed != [finished - 1] or outcome not in allowed
                or any(status != CommandStepStatus.DID_NOT_RUN for status in statuses[finished:])):
            return False
    elif (outcome == CommandOpState.RAN) != (finished == required):
        if not (clear and outcome == CommandOpState.UNKNOWN and finished == required):
            return False
    if (outcome == CommandOpState.PARTIAL) != (0 < finished < required):
        return False
    if outcome in _NO_EXECUTION and CommandStepStatus.FAILED in statuses:
        return False
    if "session_after" in result and (not clear or not _valid_session(result["session_after"])):
        return False
    if clear and (outcome == CommandOpState.RAN or caller_failed and outcome == CommandOpState.FAILED):
        return (result.get("transition") == CommandTransition.OBSERVED
                and "session_after" in result and result["session_after"] != expected_session)
    return "transition" not in result


def _valid_no_execution_proof(result: CommandResult) -> bool:
    proof = result.get("proof")
    not_taken = result.get("not_taken")
    if "not_taken" in result and not_taken is not True:
        return False
    if "proof" in result and proof not in tuple(CommandProof):
        return False
    if not (not_taken or proof):
        return True
    if (not_taken and proof) or result["outcome"] not in _NO_EXECUTION or "session_after" in result:
        return False
    if proof and result["outcome"] != CommandOpState.DECLINED:
        return False
    statuses = {step["status"] for step in result["steps"]} - {CommandStepStatus.DID_NOT_RUN}
    if proof == CommandProof.PRE_QUEUE_CANCELLED and len(result["steps"]) != result["required"]:
        return False  # A declared first step always has an expanded record.
    return statuses == ({CommandStepStatus.DECLINED} if proof == CommandProof.GUARD_DECLINED else set())


def _diagnostic_valid(diagnostic: object) -> bool:
    return (isinstance(diagnostic, str) and 0 < len(diagnostic) <= MAX_DIAGNOSTIC_CHARS
            and _utf8_size(diagnostic) > 0 and diagnostic.splitlines() == [diagnostic])


def validate_command_result(result: object, *, command: ParsedCommand | None = None,
                            name: str | None = None, expected_session: str | None = None) -> bool:
    """Check a result payload (no v/type). Supply the held command, or its
    durable name, and the expected session to check op-specific evidence.
    Do not treat a valid shape or a reason alone as proof of settlement.
    """
    if not _shape(result, _RESULT_FIELDS, _RESULT_OPTIONAL) or not is_command_id(result["op_id"]):
        return False
    outcome, required, steps = result["outcome"], result["required"], result["steps"]
    if not isinstance(outcome, str) or outcome not in FINAL_COMMAND_STATES or type(required) is not int or required not in (1, 2):
        return False
    if not isinstance(steps, list) or len(steps) > required or not all(_valid_step(step) for step in steps):
        return False
    if sum(_utf8_size(step.get("text", "")) for step in steps) > MAX_RESULT_TEXT_BYTES:
        return False
    if command is not None:
        if required != command.required or name not in (None, command.name):
            return False
        name = command.name
    if name == CommandName.STATUS or not _result_steps_fit(steps, required, command, name):
        return False
    clear = name == CommandName.CLEAR or any(step["command"] == CommandName.CLEAR for step in steps)
    spec = _resolve_spec(result.get("reason"))
    if spec is not None:
        # A resolver failure cannot have produced a model or reached a step.
        if (name not in (None, CommandName.M) or required != len(spec) or outcome != CommandOpState.DECLINED
                or (command is not None and spec != command.arg)
                or any(step["command"] != CommandName.EFFORT or step["status"] != CommandStepStatus.DID_NOT_RUN
                       or len(spec) != 2 or step["args"] != EFFORT_LETTERS[spec[1]] for step in steps)):
            return False
    elif result.get("reason") == CommandReason.CALLER_FAILED:
        if not any(step.get("reason") == CommandReason.CALLER_FAILED for step in steps):
            return False
    elif "reason" in result:
        failed = outcome == CommandOpState.FAILED or (
            outcome == CommandOpState.PARTIAL and any(step["status"] == CommandStepStatus.FAILED for step in steps))
        if not _valid_reason(result["reason"], failed=failed):
            return False
    if "diagnostic" in result and (spec is None or not _diagnostic_valid(result["diagnostic"])):
        return False
    return (_valid_completion(result, steps, clear=clear, expected_session=expected_session)
            and _valid_no_execution_proof(result))


def _valid_command(fields: dict) -> bool:
    if not _shape(fields, frozenset({"op_id", "name", "arg", "expected_session", "model_switch"})):
        return False
    parsed = validate_argument(fields["name"], fields["arg"])
    return (is_command_id(fields["op_id"]) and isinstance(parsed, ParsedCommand)
            and parsed.name != CommandName.STATUS and parsed.arg == fields["arg"]
            and _valid_session(fields["expected_session"])
            and fields["model_switch"] in (ModelSwitch.ALLOWED, ModelSwitch.TERMINAL))


def _valid_state(fields: dict) -> bool:
    if not _shape(fields, frozenset({"state", "outstanding", "claude_version"})):
        return False
    state, ticket, version = fields["state"], fields["outstanding"], fields["claude_version"]
    if not isinstance(version, str) or len(version) > 64 or (version and not _CLAUDE_VERSION.fullmatch(version)):
        return False
    if state in (CommandChannelState.READY, CommandChannelState.UNAVAILABLE):
        return ticket == ""
    if state == CommandChannelState.BUSY:
        return is_command_id(ticket)
    return state == CommandChannelState.UNSAFE and (ticket == "" or is_command_id(ticket))


def _valid_undeliverable(fields: object) -> bool:
    return (_shape(fields, frozenset({"op_id", "reason"})) and is_command_id(fields["op_id"])
            and isinstance(fields["reason"], str) and fields["reason"] in _UNDELIVERABLE_REASONS)


def _valid_report(fields: dict) -> bool:
    identity = frozenset({"parent_pid", "parent_start"})
    evidence = {"result": validate_command_result, "undeliverable": _valid_undeliverable}
    return any(_shape(fields, identity | {key}) and validate(fields[key])
               for key, validate in evidence.items()) and valid_channel_identity(fields["parent_pid"], fields["parent_start"])


_VALIDATORS = {
    CommandMessageType.COMMAND: _valid_command,
    CommandMessageType.COMMAND_DELIVERED: lambda f: _shape(f, frozenset({"op_id"})) and is_command_id(f["op_id"]),
    CommandMessageType.COMMAND_UNDELIVERABLE: _valid_undeliverable,
    CommandMessageType.COMMAND_STATE: _valid_state,
    CommandMessageType.COMMAND_RESULT: validate_command_result,
    CommandMessageType.COMMAND_ACK: lambda f: (
        _shape(f, frozenset({"op_id", "known"})) and is_command_id(f["op_id"]) and isinstance(f["known"], bool)),
    CommandMessageType.COMMAND_REPORT: _valid_report,
}


def valid_command_payload(kind: CommandMessageType, fields: dict) -> bool:
    """Validate the exact payload for a command frame, without v/type."""
    return _VALIDATORS[kind](fields)


def valid_command_welcome(fields: dict) -> bool:
    """A legacy welcome has no commands field; a present one must be exact."""
    if "commands" not in fields:
        return True
    return (_shape(fields, frozenset({"epoch", "generation", "commands"}))
            and type(fields["commands"]) is int and fields["commands"] == COMMANDS_VERSION
            and isinstance(fields["epoch"], str) and bool(fields["epoch"])
            and type(fields["generation"]) is int and fields["generation"] > 0)
