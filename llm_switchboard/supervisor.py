"""Keeps every enabled session running in its tmux window.

One loop owns tmux: it reads the store, starts a window for each enabled
session that has none, relaunches sessions that exited (with backoff), and
closes windows for sessions that were disabled. The web server and CLI only
edit the store and ask for a pass with wake().
"""

from dataclasses import dataclass, field, replace
import logging
import os
import threading
import time

from .connectivity import Connectivity
from .desk.config import DeskConfig
from .desk.enrollment import Enrollment
from .launcher import new_session_command, pane_command
from .live_registry import LiveProcess, live_processes
from .notify import Notifier
from .paths import MANAGED_ENV_VAR
from .session_id import short_id
from .store import Entry, Store
# Permanent public compatibility imports; state records and rules belong to supervisor_state.
from .supervisor_state import (
    BACKOFF_BASE_S, BACKOFF_MAX_S, RC_GRACE_S, SCREEN_TAIL_LINES, STABLE_RUN_S,
    Exit, ScreenInput, State, Status, backoff_s, no_rc_restart_delay_s, observe_screen,
)
from .tmux import Tmux, TmuxError
from .transcripts import TranscriptIndex, display_path

log = logging.getLogger(__name__)


@dataclass
class _Requests:
    restart: set[str] = field(default_factory=set)


class Supervisor:
    def __init__(
        self,
        store: Store,
        index: TranscriptIndex,
        tmux: Tmux,
        connectivity: Connectivity,
        registry=live_processes,
        clock=time.time,
        interval_s: float = 5.0,
        notifier: Notifier | None = None,
    ):
        self.store = store
        self.index = index
        self.tmux = tmux
        self._desk = DeskConfig.for_launch()
        self.connectivity = connectivity
        self.registry = registry
        self.clock = clock
        self.interval_s = interval_s
        self.notifier = notifier or Notifier(None)
        self._statuses: dict[str, Status] = {}
        # Sessions created from the picker, waiting to report "ready" (or a problem) once.
        self._announce: set[str] = set()
        self._requests = _Requests()
        self._lock = threading.Lock()
        self._wake = threading.Event()

    # --- called from other threads ------------------------------------

    def wake(self) -> None:
        self._wake.set()

    def request_restart(self, session_id: str) -> None:
        with self._lock:
            self._requests.restart.add(session_id)
        self.wake()

    def announce_when_ready(self, session_id: str) -> None:
        with self._lock:
            self._announce.add(session_id)
        self.wake()

    def snapshot(self) -> dict[str, Status]:
        with self._lock:
            return {sid: replace(s) for sid, s in self._statuses.items()}

    def run_forever(self, stop: threading.Event) -> None:
        while not stop.is_set():
            try:
                self.reconcile()
            except Exception:
                log.exception("reconcile pass failed")
            self._wake.wait(self.interval_s)
            self._wake.clear()

    # --- the loop -------------------------------------------------------

    def reconcile(self) -> None:
        now = self.clock()
        enabled = {sid: e for sid, e in self.store.load().items() if e.enabled}
        with self._lock:
            restarts, self._requests.restart = self._requests.restart, set()
        windows = {w.session_id: w for w in self.tmux.windows()}
        live = self.registry()

        for sid, window in list(windows.items()):
            if sid not in enabled or sid in restarts:
                log.info("closing window for %s (%s)", short_id(sid), "restart" if sid in enabled else "disabled")
                self.tmux.kill(window.window_id)
                del windows[sid]

        statuses = {}
        for sid, entry in enabled.items():
            status = self._statuses.get(sid) or Status(session_id=sid)
            if sid in restarts:
                status.failures, status.next_attempt = 0, 0.0
            try:
                self._reconcile_one(status, entry, windows.get(sid), live, now)
            except TmuxError as e:
                log.error("tmux failed for %s: %s", short_id(sid), e)
                status.state, status.detail = State.ERROR, str(e)
                status.failures += 1
                status.next_attempt = now + backoff_s(status.failures)
            statuses[sid] = status
        with self._lock:
            self._statuses = statuses
        self._send_announcements(statuses)

    def _send_announcements(self, statuses: dict[str, Status]) -> None:
        with self._lock:
            waiting = set(self._announce)
        for sid in waiting:
            status = statuses.get(sid)
            if status is None:  # disabled or deleted before it came up
                done = True
            elif status.state == State.RUNNING:
                transcript = self.index.get(sid)
                link = transcript.remote_url if transcript and transcript.remote_url else ""
                self.notifier.send(f"Claude session ready: {status.rc_name}",
                                   f"Remote Control is on.{' ' + link if link else ''}", "default", "white_check_mark")
                done = True
            elif status.state in (State.STARTUP_BLOCKED, State.ATTENTION, State.BACKOFF, State.ERROR, State.MISSING):
                self.notifier.send(f"Claude session needs attention: {status.rc_name}", status.detail, "high", "warning")
                done = True
            else:
                done = False
            if done:
                with self._lock:
                    self._announce.discard(sid)

    def _reconcile_one(self, status: Status, entry: Entry, window, live: list[LiveProcess], now: float) -> None:
        sid = status.session_id
        others = [p for p in live if p.session_id == sid and p.managed_for != sid]
        ours = next((p for p in live if p.managed_for == sid), None)

        if window and window.dead:
            self._record_exit(status, window, now)
            window = None

        if window:
            if not self._observe(status, window, ours, others, now) or not self._still_idle(sid, window.window_id):
                return
            log.info("restarting %s: no Remote Control for %ds", short_id(sid), now - status.no_rc_since)
            self.tmux.kill(window.window_id)
            status.auto_restarts += 1
            status.no_rc_since = None
            window = None

        status.window_id = status.pid = status.rss_kb = None
        status.rc_active = status.busy = status.duplicate = False
        if others:
            status.state = State.ELSEWHERE
            status.detail = f"Open in another claude process (pid {others[0].pid}); starts when that one exits."
            return
        transcript = self.index.get(sid)
        if transcript is None and not entry.cwd:
            status.state, status.detail = State.MISSING, "No transcript with this session id."
            return
        if now < status.next_attempt:
            status.state = State.BACKOFF
            status.detail = f"Relaunching in {int(status.next_attempt - now)}s."
            return
        if not self.connectivity.ok():
            status.state, status.detail = State.OFFLINE, "Waiting for api.anthropic.com to be reachable."
            return

        # Read policy only when actually starting a pane, not when adopting or
        # observing one. Re-open it even if a previous launch could read it.
        flags = ()
        if Enrollment(self._desk.enrolled_file).is_enrolled(sid):
            flags = self._desk.launch_flags + self._desk.mod_flags
        if transcript:
            status.rc_name = entry.name or transcript.title or os.path.basename(transcript.cwd) or short_id(sid)
            cwd, command = transcript.cwd, pane_command(sid, transcript.cwd, status.rc_name, flags)
        else:
            # Created here and not yet written to disk by Claude Code: start it fresh.
            status.rc_name = entry.name or entry.title or short_id(sid)
            cwd = entry.cwd
            command = new_session_command(sid, cwd, entry.title or status.rc_name, status.rc_name, flags)
        label = _window_label(display_path(cwd), sid)
        log.info("launching %s in %s as %r%s", short_id(sid), cwd, status.rc_name, "" if transcript else " (new)")
        status.window_id = self.tmux.start(sid, label, command, {MANAGED_ENV_VAR: sid})
        status.started_at = now
        status.launches += 1
        status.state, status.detail = State.STARTING, "Launched; waiting for Remote Control."

    def _observe(self, status: Status, window, ours: LiveProcess | None, others: list[LiveProcess], now: float) -> bool:
        """Read the pane into status; True when it is due an automatic restart."""
        status.window_id = window.window_id
        if status.started_at is None:
            # Already running when this supervisor started (service restart).
            status.started_at = now - RC_GRACE_S
        status.pid = ours.pid if ours else None
        status.rss_kb = ours.rss_kb if ours else None
        status.busy = bool(ours and ours.status == "busy")
        status.duplicate = bool(others)
        screen = self.tmux.capture(window.window_id)
        observation = observe_screen(ScreenInput(
            screen, now - status.started_at, others[0].pid if others else None,
            rc_registered=bool(ours and ours.remote_control),
        ))
        status.rc_active = observation.rc_active
        status.state, status.detail = observation.state, observation.detail
        if observation.rc_active:
            status.auto_restarts = 0
        if not observation.rc_lost:
            status.no_rc_since = None
            return False
        if status.no_rc_since is None:
            status.no_rc_since = now
        due = status.no_rc_since + no_rc_restart_delay_s(status.auto_restarts)
        # Never cut off a turn in progress, someone looking at the window, or
        # another process that has the session open; a process whose state
        # can't be read counts as working.
        if not (ours and ours.status == "idle") or window.viewers or others:
            return False
        if now >= due:
            return True
        status.detail += f" Restarting it automatically in {_minutes(due - now)} if it stays idle."
        return False

    def _still_idle(self, sid: str, window_id: str) -> bool:
        """Re-read the process and the window just before an automatic restart.

        Skip it if Remote Control came back in the meantime.

        The pass's snapshots were taken before the other sessions' captures
        and launches, long enough for someone to attach or start a turn.
        """
        live = self.registry()
        ours = next((p for p in live if p.managed_for == sid), None)
        others = [p for p in live if p.session_id == sid and p.managed_for != sid]
        window = next((w for w in self.tmux.windows() if w.window_id == window_id), None)
        return bool(ours and ours.status == "idle" and not ours.remote_control
                    and not others and window and not window.viewers)

    def _record_exit(self, status: Status, window, now: float) -> None:
        screen = self.tmux.capture(window.window_id, history=SCREEN_TAIL_LINES)
        tail = "\n".join(screen.rstrip().splitlines()[-SCREEN_TAIL_LINES:])
        ran_s = now - status.started_at if status.started_at is not None else 0.0
        status.last_exit = Exit(status=window.exit_status, at=now, ran_s=ran_s, screen=tail)
        status.failures = 0 if ran_s >= STABLE_RUN_S else status.failures + 1
        # Even a healthy run gets a short pause so a session that exits on
        # purpose isn't relaunched in the same second.
        status.next_attempt = now + max(backoff_s(status.failures), 3.0)
        status.started_at = None
        log.warning(
            "%s exited with status %s after %ds; relaunch in %ds",
            short_id(status.session_id), window.exit_status, ran_s, status.next_attempt - now,
        )
        self.tmux.kill(window.window_id)


def _minutes(seconds: float) -> str:
    minutes = max(1, round(seconds / 60))
    return f"{minutes} min"


def _window_label(project: str, session_id: str) -> str:
    name = project.rstrip("/").rsplit("/", 1)[-1] or "home"
    return f"{name}-{short_id(session_id)[:4]}"
