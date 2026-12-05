"""The channel child's original parent and the immutable destination of one socket attempt."""

from dataclasses import dataclass
import os
import sys

from ..paths import MANAGED_ENV_VAR
from ..session_id import is_session_id
from .config import DeskConfig
from .linux_process import process_start, read_process
from .launch_options import ordinary_destination
from .protocol import MessageType
from .session_identity import read_session_file


@dataclass(frozen=True)
class ChannelHello:
    session_id: str
    launch_id: str | None = None

    def frame(self):
        if self.launch_id is None:
            return MessageType.HELLO, {'session_id': self.session_id}
        return MessageType.MANAGED_HELLO, {'session_id': self.session_id, 'launch_id': self.launch_id}


class ChannelParent:
    def __init__(self, config: DeskConfig, launch_id: str):
        self.config = config
        self.launch_id = launch_id
        self.pid = os.getppid()
        self.linux = sys.platform.startswith('linux')
        self.start = process_start(config.proc_dir, self.pid) if self.linux else None
        self.respawned = False
        marker = os.environ.get(MANAGED_ENV_VAR)
        if self.linux and marker and marker != launch_id:
            # Never send an ordinary B to an older hub from a newly spawned child of
            # managed A. A nested manual session can inherit A's marker, not its argv.
            parent = read_process(config.proc_dir, self.pid)
            self.respawned = parent is None or not ordinary_destination(parent.argv, marker, launch_id)

    def entry(self):
        if self.pid <= 1 or os.getppid() != self.pid:
            return None
        entry = read_session_file(self.config.claude_sessions_dir, self.pid)
        return entry if entry and entry.get('pid') == self.pid else None

    def matches_start(self, entry: dict) -> bool:
        return (type(self.start) is str and str(entry.get('procStart')) == self.start and
                process_start(self.config.proc_dir, self.pid) == self.start)

    def propose(self) -> ChannelHello | None:
        if self.respawned or os.getppid() != self.pid:
            return None
        if self.linux:
            entry = self.entry()
            current = entry.get('sessionId') if entry else None
            if entry is not None and current and current != self.launch_id:
                if (not isinstance(current, str) or not is_session_id(current) or
                        not is_session_id(self.launch_id) or not self.matches_start(entry)):
                    return None
                return ChannelHello(current, self.launch_id)
        # Ordinary hello also works before the registry is ready: the hub verifies it.
        return ChannelHello(self.launch_id)
