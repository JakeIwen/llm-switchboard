"""Kernel evidence from the Linux process tree, shared by the Pi channel child and its verifier.

Importing does not probe the host. The channel on macOS never calls this adapter.
"""

from dataclasses import dataclass
import os
from pathlib import Path

from .bounded_read import read_bounded
from .model import CHANNEL_START_PATTERN, ChannelProcess


@dataclass(frozen=True)
class ProcessRecord:
    pid: int
    ppid: int
    # /proc/<pid>/stat field 22, kept as the string the session registry stores.
    start: str
    argv: tuple[str, ...]
    # /proc/<pid>/exe resolved, or None when unreadable.
    exe: str | None
    # stat fields 5 and 8: the process group, and the foreground process group
    # of its controlling terminal (-1 without one). The startup ack reads them.
    pgrp: int = -1
    tpgid: int = -1


def read_process(proc_dir: Path, pid: int) -> ProcessRecord | None:
    """None when the process is gone or its files can't be read."""
    entry = read_process_entry(proc_dir, pid)
    return entry if isinstance(entry, ProcessRecord) else None


def read_process_entry(proc_dir: Path, pid: int) -> ProcessRecord | ChannelProcess:
    """The record; GONE only when a mounted process tree (`<proc>/self`
    present) has no entry for the pid (ENOENT or ESRCH, as when it exits
    mid-read); UNVERIFIABLE when the entry can't be read or parsed."""
    proc = Path(proc_dir) / str(pid)
    try:
        stat = (proc / "stat").read_text()
        raw_argv = (proc / "cmdline").read_bytes()
    except (FileNotFoundError, ProcessLookupError):
        return ChannelProcess.GONE if (Path(proc_dir) / "self").is_dir() else ChannelProcess.UNVERIFIABLE
    except (OSError, ValueError):
        return ChannelProcess.UNVERIFIABLE
    try:
        # The command name in stat may hold spaces and ")", so split after the last one.
        fields = stat.rsplit(")", 1)[1].split()
        ppid, pgrp, tpgid, start = int(fields[1]), int(fields[2]), int(fields[5]), fields[19]
    except (ValueError, IndexError):
        return ChannelProcess.UNVERIFIABLE
    try:
        exe = os.path.realpath(os.readlink(proc / "exe"))
    except OSError:
        exe = None
    body = raw_argv[:-1] if raw_argv.endswith(b"\0") else raw_argv
    argv = tuple(part.decode(errors="surrogateescape") for part in body.split(b"\0")) if body else ()
    return ProcessRecord(pid=pid, ppid=ppid, start=start, argv=argv, exe=exe, pgrp=pgrp, tpgid=tpgid)


def read_parent_pid(proc_dir: Path, pid: int) -> int | ChannelProcess:
    """The parent pid alone, from the numeric fields of the raw `stat` bytes,
    so a scan over every process isn't stopped by one whose name isn't
    UTF-8 or whose command line can't be read. The name between parentheses
    may hold spaces, ")" and any bytes, so the fields start after the last
    ")". GONE and UNVERIFIABLE mean what they do for `read_process_entry`."""
    root = Path(proc_dir)
    try:
        raw = (root / str(pid) / "stat").read_bytes()
    except (FileNotFoundError, ProcessLookupError):
        return ChannelProcess.GONE if (root / "self").is_dir() else ChannelProcess.UNVERIFIABLE
    except OSError:
        return ChannelProcess.UNVERIFIABLE
    _, paren, rest = raw.rpartition(b")")
    fields = rest.split()
    if not paren or len(fields) < 2 or not fields[1].isdigit():
        return ChannelProcess.UNVERIFIABLE
    return int(fields[1])


def process_start(proc_dir: Path, pid: int) -> str | ChannelProcess:
    """The kernel's field 22; no argv or environment is read. Child and hub use the same evidence."""
    root = Path(proc_dir)
    try:
        raw = read_bounded(root / str(pid) / 'stat', 4096)
    except ProcessLookupError:
        raw = None
    except OSError:
        return ChannelProcess.UNVERIFIABLE
    if raw is None:
        return ChannelProcess.GONE if (root / 'self').is_dir() else ChannelProcess.UNVERIFIABLE
    _, paren, rest = raw.rpartition(b')')
    fields = rest.split()
    if not paren or len(fields) < 20 or not fields[19].isascii():
        return ChannelProcess.UNVERIFIABLE
    start = fields[19].decode('ascii')
    return start if CHANNEL_START_PATTERN.fullmatch(start) else ChannelProcess.UNVERIFIABLE


def process_presence(proc_dir: Path, pid: int, start: str) -> ChannelProcess:
    """Whether a process recorded by pid and start time (a lock's channel, a
    startup acknowledgement's claude) may still run, from its start time
    alone (/proc/<pid>/stat field 22, parsed as `read_process` does). Only a missing entry in a mounted process
    tree (`<proc>/self` present) or another start time (a reused pid) is
    evidence it is gone; anything unreadable is not."""
    observed = process_start(proc_dir, pid)
    if isinstance(observed, ChannelProcess):
        return observed
    return ChannelProcess.RUNNING if observed == start else ChannelProcess.GONE
