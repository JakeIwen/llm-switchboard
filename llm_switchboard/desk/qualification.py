"""Which Claude Code versions passed desk-command qualification
(`DeskConfig.qualified_claude_file`, Pi only; docs/voice-desk.md, "Terminal
commands"). The hub admits a terminal command only for a parent whose
version has a passing record here; `model` separately gates `/model`, `/m`
and the auto-allowed "Switch model?" (the frame's `model_switch`).

Shape, exact keys only: `{"version": 1, "claude": [{"version": "<x.y.z>",
"commands": <bool>, "model": <bool>, "date": "<ISO 8601 UTC>"}]}`, at most
`MAX_VERSIONS` entries, newest last, no version twice. A missing file is no
qualification; a file that can't be read or fails a check raises
`QualificationError`, and the hub then refuses every command (prompts are
unaffected). Only `desk qualify-claude` writes it, under `run/qualify.lock`,
through `durable_write`. Standard library only.
"""

from dataclasses import dataclass
from datetime import datetime
import json
from pathlib import Path
import re

from .bounded_read import read_bounded
from .durable_write import write_durably
from .shallow_json import loads_shallow

__all__ = [
    "MAX_VERSIONS",
    "Qualifications",
    "QualificationError",
    "VERSION_PATTERN",
    "VersionQualification",
    "read_qualifications",
    "record_qualification",
]

FILE_VERSION = 1
MAX_VERSIONS = 10
MAX_FILE_BYTES = 8 * 1024
# {version, claude: [{...}]} nests three deep.
MAX_FILE_DEPTH = 4
# The native installer's `versions/<v>` names; nothing looser qualifies.
VERSION_PATTERN = re.compile(r"[0-9]{1,4}\.[0-9]{1,4}\.[0-9]{1,6}")
_DATE_PATTERN = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")
_FILE_KEYS = frozenset({"version", "claude"})
_ENTRY_KEYS = frozenset({"version", "commands", "model", "date"})


class QualificationError(Exception):
    """The record can't be read or is invalid: fail closed for commands."""


@dataclass(frozen=True)
class VersionQualification:
    version: str
    commands: bool
    # A model qualification requires the commands one: the overlap check runs
    # only after the other checks pass.
    model: bool
    date: str


@dataclass(frozen=True)
class Qualifications:
    entries: tuple[VersionQualification, ...] = ()

    def for_version(self, version: str) -> VersionQualification | None:
        """An exact match only: an auto-update never inherits another version's record."""
        return next((entry for entry in self.entries if entry.version == version), None)


def read_qualifications(path: Path) -> Qualifications:
    try:
        raw = read_bounded(Path(path), MAX_FILE_BYTES)
    except OSError as exc:
        raise QualificationError("qualification file unreadable") from exc
    if raw is None:
        return Qualifications()
    try:
        return Qualifications(_parse(raw))
    except ValueError as exc:
        raise QualificationError(f"qualification file invalid: {exc}") from exc


def record_qualification(path: Path, entry: VersionQualification) -> Qualifications:
    """Replace `entry.version`'s record and keep the newest `MAX_VERSIONS`.
    The caller holds `qualify.lock`. An unreadable or invalid existing file is
    replaced, since only this writer produces it. Returns once fsynced;
    raises `QualificationError` otherwise."""
    _check_entry(entry)
    try:
        kept = read_qualifications(path).entries
    except QualificationError:
        kept = ()
    entries = (*(old for old in kept if old.version != entry.version), entry)[-MAX_VERSIONS:]
    payload = json.dumps({"version": FILE_VERSION, "claude": [
        {"version": e.version, "commands": e.commands, "model": e.model, "date": e.date} for e in entries
    ]}, indent=1).encode() + b"\n"
    try:
        write_durably(Path(path), payload)
    except OSError as exc:
        raise QualificationError("qualification file unwritable") from exc
    return Qualifications(entries)


def _parse(raw: bytes) -> tuple[VersionQualification, ...]:
    data = loads_shallow(raw, MAX_FILE_DEPTH)
    if not isinstance(data, dict) or set(data) != _FILE_KEYS or type(data["version"]) is not int or data["version"] != FILE_VERSION:
        raise ValueError("bad top level")
    items = data["claude"]
    if not isinstance(items, list) or len(items) > MAX_VERSIONS:
        raise ValueError("bad entry list")
    entries = tuple(_parse_entry(item) for item in items)
    if len({entry.version for entry in entries}) != len(entries):
        raise ValueError("version listed twice")
    return entries


def _parse_entry(item) -> VersionQualification:
    if not isinstance(item, dict) or set(item) != _ENTRY_KEYS:
        raise ValueError("bad entry")
    entry = VersionQualification(item["version"], item["commands"], item["model"], item["date"])
    _check_entry(entry)
    return entry


def _check_entry(entry: VersionQualification) -> None:
    if not isinstance(entry.version, str) or not VERSION_PATTERN.fullmatch(entry.version):
        raise ValueError("bad version")
    if type(entry.commands) is not bool or type(entry.model) is not bool:
        raise ValueError("bad result")
    if entry.model and not entry.commands:
        raise ValueError("model qualified without commands")
    if not isinstance(entry.date, str) or not _DATE_PATTERN.fullmatch(entry.date):
        raise ValueError("bad date")
    try:
        # The pattern allows month 13 and Feb 31; only a real calendar time is a date.
        datetime.strptime(entry.date, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        raise ValueError("bad date") from None
