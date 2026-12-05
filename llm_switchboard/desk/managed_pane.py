"""Read-only proof of the supervisor launch. No screen, terminal input or session registry."""

import os
from pathlib import Path
import subprocess
from typing import Callable

from ..tmux import Pane, Tmux, TmuxError
from .config import DeskConfig
from .model import ChannelProcess
from .linux_process import ProcessRecord, read_parent_pid, read_process_entry
from .startup_identity import LaunchIdentity, StartupRefusal, check_launch_argv, foreground_claude

TMUX_ERRORS = (TmuxError, subprocess.SubprocessError, OSError)


class ManagedPane:
    def __init__(self, config: DeskConfig, tmux: Tmux):
        self.config = config
        self.tmux = tmux

    def pane_for(self, session_id: str) -> Pane | StartupRefusal:
        panes = [pane for pane in self.tmux.panes() if pane.session_id == session_id]
        windows = {pane.window_id for pane in panes}
        if not windows:
            return StartupRefusal.NO_WINDOW
        if len(windows) > 1:
            return StartupRefusal.AMBIGUOUS_WINDOW
        if len(panes) != 1 or panes[0].dead or panes[0].pane_pid is None:
            return StartupRefusal.PANE_LAYOUT
        if panes[0].in_mode:
            return StartupRefusal.PANE_IN_MODE
        return panes[0]

    def identify(self, session_id: str, pane: Pane, marker: Callable[[int], str | None]) -> LaunchIdentity | StartupRefusal:
        proc = self.config.proc_dir
        if not (proc / "self").is_dir():
            return StartupRefusal.UNVERIFIABLE
        if pane.pane_pid is None:
            return StartupRefusal.PANE_LAYOUT
        pane_process = read_process_entry(proc, pane.pane_pid)
        if not isinstance(pane_process, ProcessRecord):
            return (StartupRefusal.NO_FOREGROUND if pane_process is ChannelProcess.GONE else StartupRefusal.UNVERIFIABLE)
        children = self._children(pane_process.pid)
        if isinstance(children, StartupRefusal):
            return children
        claude = foreground_claude(pane_process, children, Path(os.path.realpath(self.config.claude_versions_dir)))
        if isinstance(claude, StartupRefusal):
            return claude
        if marker(claude.pid) != session_id:
            return StartupRefusal.NOT_SUPERVISED
        if refusal := check_launch_argv(claude.argv, session_id, self.config):
            return refusal
        return LaunchIdentity(session_id, pane.window_id, pane.pane_id, pane_process.pid, pane_process.start,
                              claude.pid, claude.start)

    def _children(self, pid: int) -> list[ProcessRecord] | StartupRefusal:
        """An unreadable parent might hide a second child; a process that exited cannot."""
        proc = self.config.proc_dir
        found = []
        with os.scandir(proc) as entries:
            for entry in entries:
                if not entry.name.isdigit():
                    continue
                ppid = read_parent_pid(proc, int(entry.name))
                if ppid is ChannelProcess.UNVERIFIABLE:
                    return StartupRefusal.UNVERIFIABLE
                if ppid != pid:
                    continue
                record = read_process_entry(proc, int(entry.name))
                if record is ChannelProcess.UNVERIFIABLE:
                    return StartupRefusal.UNVERIFIABLE
                if isinstance(record, ProcessRecord) and record.ppid == pid:
                    found.append(record)
        return found
