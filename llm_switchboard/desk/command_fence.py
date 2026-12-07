"""The hub's durable unresolved-command ledger; neither arguments nor output enter it."""

from dataclasses import asdict, dataclass, replace
from enum import StrEnum
import json
from pathlib import Path

from ..session_id import is_session_id
from .bounded_read import read_bounded
from .command_protocol import is_command_id
from .command_rule import CommandName
from .durable_write import write_durably
from .enrollment import FileLock
from .model import valid_channel_identity
from .shallow_json import loads_shallow

FILE_NAME = "command-unsettled.json"
MAX_ENTRIES = 64
_MAX_BYTES = 32 * 1024


class FenceStatus(StrEnum):
    CHECKING = "check in progress"
    MISSING = "missing"
    UNREADABLE = "unreadable"
    VALID = "valid"


class CommandFenceError(OSError):
    """The requested ledger state was not confirmed."""


class CommandFenceWriteError(CommandFenceError):
    """The write may have renamed the file before durability failed."""


@dataclass(frozen=True)
class FenceEntry:
    parent_pid: int
    parent_start: str
    launch_id: str
    op_id: str
    name: CommandName
    expected_session: str
    since: int

    @property
    def parent(self) -> tuple[int, str]:
        return self.parent_pid, self.parent_start

    @classmethod
    def parse(cls, raw):
        entry = cls(**raw)
        if (not valid_channel_identity(*entry.parent) or not is_command_id(entry.op_id)
                or not all(isinstance(s, str) and is_session_id(s)
                           for s in (entry.launch_id, entry.expected_session))
                or type(entry.since) is not int or entry.since < 0):
            raise ValueError("invalid entry")
        name = CommandName(entry.name)
        if name is CommandName.STATUS:
            raise ValueError("invalid command")
        return replace(entry, name=name)


@dataclass(frozen=True)
class FenceView:
    exists: bool
    entries: tuple[FenceEntry, ...]


class CommandFence:
    def __init__(self, path: Path):
        self.path = path
        self.lock = FileLock.for_file(path)
        # A rename may have happened even when the directory fsync failed.
        # Keep those entries in the logical view until a retry confirms durability.
        self._unconfirmed: dict[str, FenceEntry] = {}

    def initialize(self) -> None:
        """Create the empty ledger before this hub accepts any handoffs.

        Only absence is safe to initialize; never replace an existing file,
        even if unreadable. The caller holds the hub's exclusive run lock
        (or owns an isolated disposable hub).
        """
        with self.lock.held():
            try:
                self.path.lstat()
            except FileNotFoundError:
                write_durably(self.path, b"[]")

    def read(self) -> FenceView:
        """Missing is empty, but is not proof of an existing empty fence."""
        with self.lock.held():
            return self._read()

    def _read(self) -> FenceView:
        try:
            data = read_bounded(self.path, _MAX_BYTES)
            raw = [] if data is None else loads_shallow(data, 2)
            if not isinstance(raw, list) or len(raw) > MAX_ENTRIES:
                raise ValueError("invalid ledger")
            parsed = [FenceEntry.parse(item) for item in raw]
            entries = {entry.op_id: entry for entry in parsed}
            parents = {entry.parent for entry in parsed}
            if len(entries) != len(parsed) or len(parents) != len(parsed):
                raise ValueError("duplicate ledger identity")
            if any(op in entries and entries[op] != entry for op, entry in self._unconfirmed.items()):
                raise ValueError("conflicting ledger operation")
            entries.update(self._unconfirmed)
            if len(entries) > MAX_ENTRIES or len({e.parent for e in entries.values()}) != len(entries):
                raise ValueError("conflicting ledger identity")
            return FenceView(data is not None, tuple(entries.values()))
        except (OSError, ValueError, TypeError, RecursionError):
            raise CommandFenceError("command fence unreadable") from None

    def reserve(self, entry: FenceEntry) -> FenceView:
        with self.lock.held():
            view = self._read()
            if len(view.entries) >= MAX_ENTRIES:
                raise CommandFenceError("command fence full")
            if any(other.parent == entry.parent or other.op_id == entry.op_id for other in view.entries):
                raise CommandFenceError("command already fenced")
            self._write((*view.entries, entry), entry)
            return FenceView(True, (*view.entries, entry))

    def settle(self, entry: FenceEntry) -> FenceView:
        """Remove just the exact, verified entry; never erase another reservation."""
        with self.lock.held():
            view = self._read()
            current = next((e for e in view.entries if e.op_id == entry.op_id), None)
            if current != entry:
                if current is not None:
                    raise CommandFenceError("command fence changed")
                return view
            remaining = tuple(e for e in view.entries if e != entry)
            self._write(remaining, entry)
            return FenceView(True, remaining)

    def _write(self, entries: tuple[FenceEntry, ...], affected: FenceEntry) -> None:
        try:
            write_durably(self.path, json.dumps([asdict(e) for e in entries], separators=(",", ":")).encode())
        except OSError:
            self._unconfirmed[affected.op_id] = affected
            raise CommandFenceWriteError("command fence write not confirmed") from None
        self._unconfirmed.pop(affected.op_id, None)
