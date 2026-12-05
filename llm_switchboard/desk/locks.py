"""The target lock file (`DeskConfig.lock_file`): crash-durable locks that keep
a target busy across hub restarts until its answer or Jacob's explicit clear.
Each lock names the channel process (pid, start time) its event was handed
to, so a later hub run can tell whether that writer may still emit it.

Every change rewrites the whole file through `durable_write` (temp file
0600 -> every byte written -> fsync -> rename -> fsync the directory 0700),
so a lock reported as added survives a crash. Anything unexpected (unreadable, over
`MAX_LOCK_FILE_BYTES`, corrupt, an entry with a malformed field, over the
cap, unwritable) raises `LockStoreError`; the hub then refuses every send
rather than guess.

An ordinary `pi` lock has exactly phase 1's fields. A temporary Pi conversation
adds its verified `launch_id`; a lock for any other host instead adds `link_key`
and `machine`. A hub that doesn't know the shape refuses every send.
`inspect_lock_file` reads the file without any store, for the fence and the
offline checks.
"""

import json
import math
from pathlib import Path

from ..session_id import is_session_id
from .bounded_read import read_bounded
from .durable_write import write_durably
from .model import (
    CHANNEL_START_PATTERN, HOST, LINK_KEY_PATTERN, LOCK_ID_PATTERN, MACHINE_PATTERN, MAX_LOCK_FILE_BYTES, MAX_LOCKS,
    MAX_PID, SHA256_HEX_PATTERN, Lock, LockStoreError, is_desk_host, is_request_id, valid_launch_id,
)
from .shallow_json import loads_shallow

__all__ = ["LockStore", "LockStoreError", "inspect_lock_file"]

FILE_VERSION = 1
# {version, locks: [{...}]} nests three deep.
MAX_LOCK_FILE_DEPTH = 4
_STRING_FIELDS = ("lock_id", "host", "session_id", "request_id", "ticket_hash", "channel_start")
_PI_FIELDS = frozenset({*_STRING_FIELDS, "since", "channel_pid"})
# What a lock handed over the Mac link adds.
_LINK_FIELDS = ("link_key", "machine")
_REMOTE_FIELDS = _PI_FIELDS | set(_LINK_FIELDS)


class LockStore:
    def __init__(self, path: Path, max_locks: int = MAX_LOCKS):
        self.path = Path(path)
        self.max_locks = max_locks
        self._locks: list[Lock] = []
        # Set when load failed: nothing may be written over a file we could not read.
        self._broken: str | None = None

    def load(self) -> list[Lock]:
        try:
            with open(self.path, "rb") as f:
                raw = f.read(MAX_LOCK_FILE_BYTES + 1)
        except FileNotFoundError:
            self._locks, self._broken = [], None
            return []
        except OSError as exc:
            self._broken = "lock file unreadable"
            raise LockStoreError(self._broken) from exc
        if len(raw) > MAX_LOCK_FILE_BYTES:
            self._broken = "lock file too large"
            raise LockStoreError(self._broken)
        try:
            locks = _parse(raw, self.max_locks)
        except ValueError as exc:
            self._broken = f"lock file corrupt: {exc}"
            raise LockStoreError(self._broken) from exc
        self._locks, self._broken = locks, None
        return list(locks)

    def add(self, lock: Lock) -> None:
        """Returns only after the file holding `lock` is fsynced."""
        self._check_usable()
        try:
            _check_lock(lock)
        except ValueError as exc:
            raise LockStoreError(f"refusing a malformed lock: {exc}") from exc
        if len(self._locks) >= self.max_locks:
            raise LockStoreError("lock file full")
        if any(existing.lock_id == lock.lock_id for existing in self._locks):
            raise LockStoreError("duplicate lock id")
        updated = [*self._locks, lock]
        self._write(updated)
        self._locks = updated

    def remove(self, lock_id: str) -> None:
        self._check_usable()
        updated = [lock for lock in self._locks if lock.lock_id != lock_id]
        if len(updated) == len(self._locks):
            return
        self._write(updated)
        self._locks = updated

    def _check_usable(self) -> None:
        if self._broken:
            raise LockStoreError(self._broken)

    def _write(self, locks: list[Lock]) -> None:
        payload = json.dumps({"version": FILE_VERSION, "locks": [lock.to_json() for lock in locks]},
                             indent=1).encode() + b"\n"
        try:
            write_durably(self.path, payload)
        except OSError as exc:
            raise LockStoreError("lock file unwritable") from exc


def _parse(raw: bytes, max_locks: int) -> list[Lock]:
    try:
        data = loads_shallow(raw, MAX_LOCK_FILE_DEPTH)
    except ValueError as exc:
        raise ValueError("not JSON") from exc
    if not isinstance(data, dict) or data.get("version") != FILE_VERSION or not isinstance(data.get("locks"), list):
        raise ValueError("wrong shape")
    entries = data["locks"]
    if len(entries) > max_locks:
        raise ValueError("over the cap")
    locks = [_parse_lock(entry) for entry in entries]
    if len({lock.lock_id for lock in locks}) != len(locks):
        raise ValueError("duplicate lock id")
    return locks


def inspect_lock_file(path: Path, max_locks: int = MAX_LOCKS) -> list[Lock]:
    """The locks in the file at `path`, read without any LockStore (so it can
    run beside the hub's live store, changing no list and no broken flag): a
    missing file is empty; a FIFO, a symlink, any other non-regular file, an
    unreadable, oversize or undecodable file raises LockStoreError at once
    (one non-blocking open, no link followed, at most MAX_LOCK_FILE_BYTES)."""
    try:
        raw = read_bounded(Path(path), MAX_LOCK_FILE_BYTES)
    except OSError as exc:
        raise LockStoreError("lock file unreadable") from exc
    if raw is None:
        return []
    try:
        return _parse(raw, max_locks)
    except ValueError as exc:
        raise LockStoreError(f"lock file corrupt: {exc}") from exc


def _parse_lock(entry) -> Lock:
    if not isinstance(entry, dict):
        raise ValueError("entry not a lock")
    expected = _PI_FIELDS if entry.get("host") == HOST else _REMOTE_FIELDS
    if entry.get("host") == HOST and "launch_id" in entry:
        if not valid_launch_id(HOST, entry.get("session_id"), entry["launch_id"]):
            raise ValueError("bad launch_id")
        expected = expected | {"launch_id"}
    if set(entry) != expected:
        raise ValueError("entry not a lock")
    since = entry["since"]
    if isinstance(since, bool) or not isinstance(since, (int, float)):
        raise ValueError("bad since")
    try:
        since = float(since)
    except OverflowError:
        raise ValueError("bad since") from None
    lock = Lock(since=since, channel_pid=entry["channel_pid"], launch_id=entry.get("launch_id"),
                **{name: entry[name] for name in (*_STRING_FIELDS, *_LINK_FIELDS) if name in entry})
    _check_lock(lock)
    return lock


def _check_lock(lock: Lock) -> None:
    """Every field has the shape the hub writes; raises ValueError naming the first bad one."""
    checks = {
        "lock_id": lambda v: isinstance(v, str) and LOCK_ID_PATTERN.fullmatch(v),
        "host": is_desk_host,
        "session_id": lambda v: isinstance(v, str) and is_session_id(v),
        "request_id": is_request_id,
        "ticket_hash": lambda v: isinstance(v, str) and SHA256_HEX_PATTERN.fullmatch(v),
        "since": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and v > 0,
        "channel_pid": lambda v: isinstance(v, int) and not isinstance(v, bool) and 0 < v <= MAX_PID,
        "channel_start": lambda v: isinstance(v, str) and CHANNEL_START_PATTERN.fullmatch(v),
    }
    checks["launch_id"] = lambda v: v is None or valid_launch_id(lock.host, lock.session_id, v)
    remote = lock.host != HOST
    checks["link_key"] = lambda v: (isinstance(v, str) and LINK_KEY_PATTERN.fullmatch(v)) if remote else v is None
    checks["machine"] = lambda v: (isinstance(v, str) and MACHINE_PATTERN.fullmatch(v)) if remote else v is None
    for name, valid in checks.items():
        if not valid(getattr(lock, name)):
            raise ValueError(f"bad {name}")
