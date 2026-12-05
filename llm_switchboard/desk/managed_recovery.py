"""Pi-only successor proof and the hub's bounded, non-authoritative discovery cache."""

from collections import deque
from contextlib import contextmanager
import threading

from .linux_process import read_process
from .managed_marker import read_managed_marker
from .managed_pane import ManagedPane, TMUX_ERRORS
from .peer import ManagedIdentity, PeerRefused
from .startup_identity import StartupRefusal

MAX_CANDIDATES = 16
CANDIDATE_TTL = 90  # longer than the channel's maximum reconnect delay
PROOF_WINDOW = 10
PROOFS_PER_WINDOW = 8
PER_LAUNCH_INTERVAL = 2
MAX_ACTIVE_PROOFS = 2


class ManagedRecovery:
    def __init__(self, launch: ManagedPane, elapsed):
        self.launch = launch
        self.elapsed = elapsed
        self._lock = threading.Lock()
        self._started = deque()  # (time, launch id), one bounded global AND per-root allowance
        self._active = set()
        self._seen: dict[str, tuple[float, ManagedIdentity]] = {}

    def _expire(self, now):
        for root, (at, _) in list(self._seen.items()):
            if now - at >= CANDIDATE_TTL:
                del self._seen[root]
        while self._started and now - self._started[0][0] >= PROOF_WINDOW:
            self._started.popleft()

    @contextmanager
    def proof_slot(self, identity: ManagedIdentity, candidate: bool):
        """Even a failed scan spends its slot; ordinary admissions spend none."""
        root = identity.launch_id
        with self._lock:
            now = self.elapsed()
            self._expire(now)
            seen = self._seen.get(root)
            if candidate and seen and seen[1] == identity and now - seen[0] < CANDIDATE_TTL / 2:
                raise PeerRefused('current session needs Pi enrollment')
            if candidate and root not in self._seen and len(self._seen) >= MAX_CANDIDATES:
                raise PeerRefused('managed recovery list is full')
            if (root in self._active or len(self._active) >= MAX_ACTIVE_PROOFS or
                    len(self._started) >= PROOFS_PER_WINDOW or
                    any(key == root and now - at < PER_LAUNCH_INTERVAL for at, key in self._started)):
                raise PeerRefused('managed proof busy; retry shortly')
            self._started.append((now, root))
            self._active.add(root)
        try:
            yield
        except PeerRefused:
            # Never retain an earlier observation in the face of a fresh failed proof.
            # The hub reports successful observation as a refusal *outside* this context.
            self.forget(identity)
            raise
        finally:
            with self._lock:
                self._active.remove(root)

    def prove(self, identity: ManagedIdentity):
        root = identity.launch_id
        try:
            pane = self.launch.pane_for(root)
            if isinstance(pane, StartupRefusal):
                raise PeerRefused(pane.value)
            launch = self.launch.identify(root, pane, lambda pid: read_managed_marker(self.launch.config.proc_dir, pid))
            if isinstance(launch, StartupRefusal):
                raise PeerRefused(launch.value)
            if (launch.claude_pid, launch.claude_start) != (identity.claude_pid, identity.claude_start):
                raise PeerRefused("managed pane does not contain the channel's parent")
            proc = self.launch.config.proc_dir
            foreground = read_process(proc, launch.pane_pid)
            parent = read_process(proc, identity.claude_pid)
            if (foreground is None or foreground.start != launch.pane_start or foreground.tpgid != identity.claude_pid or
                    parent is None or parent.ppid != launch.pane_pid or parent.start != identity.claude_start or
                    parent.pgrp != identity.claude_pid or self.launch.pane_for(root) != pane):
                raise PeerRefused('managed pane changed')
        except (*TMUX_ERRORS, ValueError):
            raise PeerRefused('managed pane cannot be checked') from None

    def observe(self, identity: ManagedIdentity):
        with self._lock:
            now = self.elapsed()
            self._expire(now)
            if identity.launch_id not in self._seen and len(self._seen) >= MAX_CANDIDATES:
                raise PeerRefused('managed recovery list is full')
            self._seen[identity.launch_id] = now, identity

    def identities(self):
        with self._lock:
            self._expire(self.elapsed())
            return [identity for _, identity in self._seen.values()]

    def forget(self, identity: ManagedIdentity):
        with self._lock:
            seen = self._seen.get(identity.launch_id)
            if seen and seen[1] == identity:
                del self._seen[identity.launch_id]
