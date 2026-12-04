"""Read host snapshots without taking their writers' locks."""

from dataclasses import dataclass
from hashlib import blake2b
from math import isfinite

from ..host_protocol import OFFLINE_AFTER, SessionState
from ..hosts import Hosts
from .activity import ACTIVITY_GAP_SECONDS, ACTIVITY_STALE_SECONDS, Activity
from .bounded_read import read_bounded
from .shallow_json import loads_shallow

MAX_HOST_FILE_BYTES = 8 * 1024 * 1024
# Root, row/trash/action list, object and the nested action body/result.
MAX_HOST_FILE_DEPTH = 8
_STATES = {SessionState.BUSY: Activity.WORKING, SessionState.IDLE: Activity.IDLE,
           SessionState.CLOSED: Activity.CLOSED}


@dataclass
class _Observation:
    digest: bytes
    held: int | float
    rows: dict[str, Activity]
    observed_at: float
    changed_at: float | None


def _parse(data):
    body = loads_shallow(data, MAX_HOST_FILE_DEPTH)
    if not isinstance(body, dict):
        raise ValueError("invalid host snapshot")
    seen, rows = body.get("last_seen"), body.get("rows")
    if (type(seen) not in (int, float) or (type(seen) is float and not isfinite(seen))
            or not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows)):
        raise ValueError("invalid host snapshot")
    states = {}
    for row in rows:
        sid, state = row.get("id"), row.get("state")
        if row.get("tool") == "claude" and isinstance(sid, str):
            value = _STATES.get(state, Activity.UNKNOWN) if isinstance(state, str) else Activity.UNKNOWN
            if sid in states and states[sid] != value:
                value = Activity.UNKNOWN
            states[sid] = value
    return seen, states


class HostReader:
    def __init__(self, root, elapsed):
        self._hosts = Hosts(root)
        self._elapsed = elapsed
        self._observed: dict[str, _Observation] = {}

    def forget(self, host):
        self._observed.pop(host, None)

    def retain(self, hosts):
        for host in self._observed.keys() - hosts:
            self.forget(host)

    def _read(self, host, old, now):
        data = read_bounded(self._hosts.file(host).path, MAX_HOST_FILE_BYTES)
        if data is None:
            raise FileNotFoundError
        digest = blake2b(data).digest()
        # Fingerprint the very bytes we parse, not metadata for another open.
        seen, rows = (old.held, old.rows) if old and old.digest == digest else _parse(data)
        changed = None
        if old and now - old.observed_at <= ACTIVITY_GAP_SECONDS:
            changed = old.changed_at if old.held == seen else now
        return _Observation(digest, seen, rows, now, changed)

    def read(self, host, wanted, *, now=None, failed=lambda kind: None):
        now = self._elapsed() if now is None else now
        try:
            observation = self._read(host, self._observed.get(host), now)
        except (OSError, ValueError) as exc:
            self.forget(host)
            failed(type(exc).__name__)
            return {}
        self._observed[host] = observation
        changed = observation.changed_at
        if changed is None or now - changed >= OFFLINE_AFTER:
            return {}
        deadline = min(now + ACTIVITY_STALE_SECONDS, changed + OFFLINE_AFTER)
        return {sid: (observation.rows.get(sid, Activity.UNKNOWN), deadline) for sid in wanted}
