"""Collect dated display evidence without doing source I/O under the hub mutex."""

from dataclasses import dataclass
from enum import Enum
import logging
from pathlib import Path

from .. import paths
from .model import HOST

ACTIVITY_SECONDS = 5
ACTIVITY_STALE_SECONDS = 20
ACTIVITY_GAP_SECONDS = 12
_FAILURE_LOG_SECONDS = 600
log = logging.getLogger(__name__)


class Activity(str, Enum):
    WORKING = "working"
    IDLE = "idle"
    CLOSED = "closed"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class ActivitySources:
    sessions_dir: Path
    proc_dir: Path
    hosts_root: Path

    @classmethod
    def production(cls):
        return cls(paths.LIVE_REGISTRY_DIR, Path("/proc"), paths.HOSTS_DIR)


@dataclass
class _Incident:
    last_report: float = float("-inf")
    failing: bool = False
    reported: bool = False


class ActivityPoller:
    def __init__(self, state, sources, elapsed, interval=ACTIVITY_SECONDS):
        from .activity_hosts import HostReader
        from .activity_pi import scan

        self.state, self.sources, self.elapsed, self.interval = state, sources, elapsed, interval
        self.hosts = HostReader(sources.hosts_root, elapsed)
        self.scan_pi = scan
        self._incidents: dict[str, _Incident] = {}

    def _report(self, host, now, failure):
        incident = self._incidents.setdefault(host, _Incident())
        if failure is not None and not incident.failing:
            incident.reported = now - incident.last_report >= _FAILURE_LOG_SECONDS
            if incident.reported:
                log.warning("desk activity %s failed: %s", host, failure)
                incident.last_report = now
        elif failure is None and incident.failing and incident.reported:
            log.info("desk activity %s recovered", host)
            # Start the limit at recovery too, even for a long incident.
            incident.last_report = now
        incident.failing = failure is not None

    def _read(self, host, wanted):
        now = self.elapsed()
        failure = None

        def failed(kind):
            nonlocal failure
            failure = kind

        try:
            if host == HOST:
                values = self.scan_pi(self.sources.sessions_dir, self.sources.proc_dir, wanted, failed=failed)
                dated = {sid: (value, now + ACTIVITY_STALE_SECONDS) for sid, value in values.items()}
            else:
                dated = self.hosts.read(host, wanted, now=now, failed=failed)
        except Exception as exc:
            failure, dated = type(exc).__name__, {}
            if host != HOST:
                self.hosts.forget(host)
        self._report(host, now, failure)
        return [(host, sid, value, deadline) for sid, (value, deadline) in dated.items()
                if value is not Activity.UNKNOWN]

    def poll_once(self):
        try:
            version, targets = self.state.activity_targets()
            by_host: dict[str, set[str]] = {}
            for host, sid in targets:
                by_host.setdefault(host, set()).add(sid)
            self.hosts.retain(by_host.keys() - {HOST})
            for host in self._incidents.keys() - by_host.keys():
                del self._incidents[host]
            readings = [reading for host, ids in by_host.items() for reading in self._read(host, ids)]
            self.state.set_activity(version, readings)
        except Exception as exc:
            log.error("desk activity poll failed: %s", type(exc).__name__)

    def run(self, stopping):
        while not stopping.is_set():
            self.poll_once()
            if stopping.wait(self.interval):
                return
