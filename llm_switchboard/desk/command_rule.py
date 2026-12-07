"""The desk's terminal command allow-list. Pure, standard library only.

`parse_command` normalizes a Review draft; `validate_argument` checks a name
and argument at a boundary that already split them. A `ParsedCommand` has a
lowercase name, canonical argument (`''` when omitted), and `required` step
count. `expected_steps` gives built-in names and args for checking declarations
and composing results. The unresolved model in an `m` expansion has args=None;
a result must not invent args for that step. The hub alone answers `status`.

The runner and page mirror the rule using the cases under desk-mod/runner/hooks.
This module does not resolve models, validate uniqueness, or change check_text.
"""

from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import Callable, NamedTuple
import re

from ..session_names import MAX_TITLE_LEN, clean_title
from .refusals import Refusal
from .text_rule import normalize_text

MAX_COMPACT_LENGTH = 400
EFFORT_LETTERS = MappingProxyType(dict(l="low", m="medium", h="high", x="xhigh", M="max"))
EFFORT_LEVELS = frozenset((*EFFORT_LETTERS.values(), "auto"))
_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:\[\]-]{0,63}")
_MODEL_SPEC = re.compile(r"[a-z](?:[" + "".join(EFFORT_LETTERS) + r"])?")
_PRINTABLE_ASCII = re.compile(r"[ -~]*")


class CommandName(StrEnum):
    CLEAR = "clear"
    COMPACT = "compact"
    MODEL = "model"
    EFFORT = "effort"
    M = "m"
    E = "e"
    RENAME = "rename"
    STATUS = "status"


class ArgumentMode(StrEnum):
    NONE = "none"
    OPTIONAL = "optional"
    REQUIRED = "required"


@dataclass(frozen=True)
class CommandRule:
    argument: ArgumentMode
    valid: Callable[[str], bool] = bool
    builtin: bool = True


COMMANDS = MappingProxyType({
    CommandName.CLEAR: CommandRule(ArgumentMode.NONE),
    CommandName.COMPACT: CommandRule(ArgumentMode.OPTIONAL, lambda arg: len(arg) <= MAX_COMPACT_LENGTH),
    CommandName.MODEL: CommandRule(ArgumentMode.REQUIRED, lambda arg: _MODEL.fullmatch(arg) is not None),
    CommandName.EFFORT: CommandRule(ArgumentMode.REQUIRED, EFFORT_LEVELS.__contains__),
    CommandName.M: CommandRule(ArgumentMode.REQUIRED, lambda arg: _MODEL_SPEC.fullmatch(arg) is not None, False),
    CommandName.E: CommandRule(ArgumentMode.REQUIRED, EFFORT_LETTERS.__contains__, False),
    CommandName.RENAME: CommandRule(ArgumentMode.REQUIRED, lambda arg: len(arg) <= MAX_TITLE_LEN),
    CommandName.STATUS: CommandRule(ArgumentMode.NONE, builtin=False),
})
BUILTINS = frozenset(name for name, rule in COMMANDS.items() if rule.builtin)


@dataclass(frozen=True)
class ParsedCommand:
    name: CommandName
    arg: str

    @property
    def required(self) -> int:
        return 2 if self.name == CommandName.M and len(self.arg) == 2 else 1


class ExpectedStep(NamedTuple):
    command: CommandName
    args: str | None


class ResolverSelection(NamedTuple):
    model: str
    effort: str | None


def validate_argument(name: str, arg: str) -> ParsedCommand | Refusal:
    """Check an already split, lowercase name and exact argument (no trim)."""
    if not isinstance(name, str) or name not in COMMANDS:
        return Refusal.COMMAND_NOT_LISTED
    if not isinstance(arg, str) or not _PRINTABLE_ASCII.fullmatch(arg):
        return Refusal.COMMAND_SINGLE_ASCII_LINE
    rule = COMMANDS[name]
    if arg != arg.strip():
        return Refusal.COMMAND_ARGUMENT_INVALID
    if not arg and rule.argument == ArgumentMode.REQUIRED:
        return Refusal.COMMAND_ARGUMENT_REQUIRED
    if arg and rule.argument == ArgumentMode.NONE:
        return Refusal.COMMAND_ARGUMENT_UNEXPECTED
    if name == CommandName.M and re.fullmatch(r"[a-z]U", arg):
        return Refusal.MODEL_ULTRA
    if name == CommandName.E and arg == "U":
        return Refusal.EFFORT_ULTRA
    if arg and not rule.valid(arg):
        return Refusal.COMMAND_ARGUMENT_INVALID
    if name == CommandName.RENAME:
        arg = clean_title(arg)
    return ParsedCommand(CommandName(name), arg)


def parse_command(text: str) -> ParsedCommand | Refusal:
    """Parse a draft after the same outer normalization as a desk prompt."""
    if not isinstance(text, str) or not (text := normalize_text(text)):
        return Refusal.EMPTY
    if not _PRINTABLE_ASCII.fullmatch(text):
        return Refusal.COMMAND_SINGLE_ASCII_LINE
    if not text.startswith("/"):
        return Refusal.COMMAND_NOT_LISTED
    name, _, arg = text[1:].partition(" ")
    return validate_argument(name.lower(), arg)


def validate_resolver_output(spec: str, stdout: str) -> ResolverSelection | None:
    """`readSelection` line shape, plus the built-ins' argument rules.

    The output level must be a valid level; the step contract separately
    requires the level selected by the letter in the original spec.
    """
    if not isinstance(spec, str) or not _MODEL_SPEC.fullmatch(spec) or not isinstance(stdout, str):
        return None
    lines = stdout.strip().split("\n")
    if len(lines) != len(spec) or not COMMANDS[CommandName.MODEL].valid(lines[0]):
        return None
    effort = lines[1] if len(lines) == 2 else None
    if effort is not None and effort not in EFFORT_LEVELS:
        return None
    return ResolverSelection(lines[0], effort)


def expected_steps(parsed: ParsedCommand, resolved_model: str | None = None) -> tuple[ExpectedStep, ...]:
    """Zero-based declaration order; `m` may not yet have a resolved model."""
    name, arg = parsed.name, parsed.arg
    if name == CommandName.STATUS:
        return ()
    if name == CommandName.E:
        return (ExpectedStep(CommandName.EFFORT, EFFORT_LETTERS[arg]),)
    if name == CommandName.M:
        if resolved_model is not None and not COMMANDS[CommandName.MODEL].valid(resolved_model):
            raise ValueError("invalid resolved model")
        model = ExpectedStep(CommandName.MODEL, resolved_model)
        return (model, ExpectedStep(CommandName.EFFORT, EFFORT_LETTERS[arg[1]])) if parsed.required == 2 else (model,)
    return (ExpectedStep(name, arg),)


def step_fits(parsed: ParsedCommand, index: int, command: str, args: str) -> bool:
    """Check a proposed declaration against the op, not its mutable state."""
    steps = expected_steps(parsed)
    if type(index) is not int or not 0 <= index < len(steps):
        return False
    expected = steps[index]
    if command != expected.command:
        return False
    if expected.args is None:
        return isinstance(args, str) and COMMANDS[CommandName.MODEL].valid(args)
    return args == expected.args
