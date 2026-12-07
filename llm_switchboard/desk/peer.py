"""Who is on the other end of the channel socket?

The hub trusts a channel connection only when the connecting process is the
pinned channel server, started by a claude whose command line carries the
pinned MCP config, whose session registry entry names the session the hello
claimed, and which Jacob enrolled. Rules (`check_*`) work on parsed records;
the adapter (`read_process`, `read_session_file`) reads /proc and the session
registry through `DeskConfig`, so tests can point both at a fake tree.

Linux only in phase 1: the peer pid comes from SO_PEERCRED.
Standard library only.
"""

from dataclasses import dataclass, field
import os
from pathlib import Path
import socket
import struct
import sys
from typing import Callable

from .linux_process import (ProcessRecord, process_start, read_parent_pid, read_process,
                            read_process_entry, process_presence)
from .launch_options import desk_mods, ordinary_destination
from .config import DeskConfig
from .managed_marker import read_managed_marker
from .model import CHANNEL_START_PATTERN
from .startup_identity import StartupRefusal, launch_argv_mods
from .session_identity import MAX_SESSION_FILE_BYTES, MAX_SESSION_FILE_DEPTH, read_session_file


@dataclass(frozen=True)
class PeerIdentity:
    channel_pid: int
    channel_start: str
    claude_pid: int
    claude_start: str
    session_id: str
    launch_id: str | None = None
    mods: bool = field(default=False, kw_only=True)


@dataclass(frozen=True)
class ManagedIdentity(PeerIdentity):
    launch_id: str


class PeerRefused(Exception):
    """args[0] is a short reason, with no secrets (it may go to the hub log)."""


# --- adapter: /proc and the session registry ---------------------------------


def socket_peer_pid(sock) -> int:
    if not sys.platform.startswith("linux"):
        raise PeerRefused("peer checks need Linux in phase 1")
    try:
        pid, uid, _gid = struct.unpack("3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")))
    except OSError as exc:
        raise PeerRefused("peer credentials unavailable") from exc
    if uid != os.getuid():
        raise PeerRefused("peer is another user")
    if pid <= 0:
        raise PeerRefused("peer pid unavailable")
    return pid


# --- rules over parsed records -----------------------------------------------


def check_channel_process(peer: ProcessRecord, config: DeskConfig) -> None:
    if peer.argv != tuple(config.channel_argv):
        raise PeerRefused("peer is not the desk channel server")
    expected_exe = os.path.realpath(config.channel_argv[0])
    if peer.exe is None or peer.exe != expected_exe:
        raise PeerRefused("peer executable is not the channel interpreter")


def has_adjacent_flag(argv: tuple[str, ...], flag: str, value: str) -> bool:
    """The flag and its value as two adjacent arguments, as the launch flags give them."""
    return any(left == flag and right == value for left, right in zip(argv, argv[1:]))


def has_mcp_config_flag(argv: tuple[str, ...], path: Path) -> bool:
    return has_adjacent_flag(argv, "--mcp-config", str(path))


def has_channel_enablement(argv: tuple[str, ...], config: DeskConfig) -> bool:
    """`--dangerously-load-development-channels server:desk` from the launch flags; without it
    the session would not receive channel events, so registering it would be misleading."""
    flags = config.launch_flags
    return has_adjacent_flag(argv, flags[2], flags[3])


def check_claude_parent(parent: ProcessRecord, entry: dict | None, hello_session_id: str, config: DeskConfig) -> None:
    if entry is None:
        raise PeerRefused("no session file for the channel's parent")
    if entry.get("pid") != parent.pid:
        raise PeerRefused("session file names another process")
    if str(entry.get("procStart")) != parent.start:
        raise PeerRefused("session file is from an earlier process")
    if not hello_session_id or entry.get("sessionId") != hello_session_id:
        raise PeerRefused("session id does not match the parent's session")
    if not has_mcp_config_flag(parent.argv, config.mcp_config):
        raise PeerRefused("parent was not launched with the pinned MCP config")
    if not has_channel_enablement(parent.argv, config):
        raise PeerRefused("parent was not launched with the desk channel enabled")


# --- public entry points ------------------------------------------------------


def corroborate_peer(pid: int, hello_session_id: str, config: DeskConfig, *, launch_id: str | None = None) -> PeerIdentity:
    """The cheap kernel/registry facts, before an enrollment decision or a managed-pane scan."""
    peer = read_process(config.proc_dir, pid)
    if peer is None:
        raise PeerRefused("peer process is gone")
    check_channel_process(peer, config)
    if peer.ppid <= 1:
        raise PeerRefused("peer has no claude parent")
    parent = read_process(config.proc_dir, peer.ppid)
    if parent is None:
        raise PeerRefused("peer's parent is gone")
    if not all(CHANNEL_START_PATTERN.fullmatch(process.start) for process in (peer, parent)):
        raise PeerRefused("process start cannot be verified")
    check_claude_parent(parent, read_session_file(config.claude_sessions_dir, parent.pid), hello_session_id, config)
    try:
        marker = read_managed_marker(config.proc_dir, parent.pid)
    except (OSError, ValueError):
        raise PeerRefused("parent's managed marker cannot be checked") from None
    if launch_id is not None:
        mods = launch_argv_mods(parent.argv, launch_id, config)
        if marker != launch_id or isinstance(mods, StartupRefusal):
            raise PeerRefused("parent was not launched for the proposed managed session")
        return ManagedIdentity(peer.pid, peer.start, parent.pid, parent.start, hello_session_id, launch_id, mods=mods)
    elif not ordinary_destination(parent.argv, marker, hello_session_id):
        # A nested hand-started claude inherits the marker, not its parent's argv.
        # An ambiguous chooser or a respawned MCP child of the cleared parent must not
        # obtain an ordinary, unbound registration (even after an installer update).
        raise PeerRefused("changed managed session requires managed hello")
    mods = desk_mods(parent.argv, config.launch_flags, config.mod_flags)
    if mods is None:
        raise PeerRefused("parent was not launched with the pinned desk plugins")
    return PeerIdentity(peer.pid, peer.start, parent.pid, parent.start, hello_session_id, mods=mods)


def verify_peer(pid: int, hello_session_id: str, config: DeskConfig,
                is_enrolled: Callable[[str], bool]) -> PeerIdentity:
    identity = corroborate_peer(pid, hello_session_id, config)
    if not is_enrolled(hello_session_id):
        raise PeerRefused("session is not enrolled")
    return identity


def recheck_process(identity: PeerIdentity, config: DeskConfig) -> str | None:
    """Only the two pinned processes and the one registry entry, never a global scan."""
    if process_start(config.proc_dir, identity.channel_pid) != identity.channel_start:
        return "channel process is gone"
    if read_parent_pid(config.proc_dir, identity.channel_pid) != identity.claude_pid:
        return "channel process was reparented"
    if process_start(config.proc_dir, identity.claude_pid) != identity.claude_start:
        return "claude process is gone"
    entry = read_session_file(config.claude_sessions_dir, identity.claude_pid)
    if entry is None or entry.get("pid") != identity.claude_pid or str(entry.get("procStart")) != identity.claude_start:
        return "session file is gone or replaced"
    if entry.get("sessionId") != identity.session_id:
        return "session id changed"
    return None


def recheck(identity: PeerIdentity, config: DeskConfig, is_enrolled: Callable[[str], bool]) -> str | None:
    if reason := recheck_process(identity, config):
        return reason
    if identity.launch_id is not None and not is_enrolled(identity.launch_id):
        return "managed launch is not enrolled"
    if not is_enrolled(identity.session_id):
        return "session is not enrolled"
    return None
