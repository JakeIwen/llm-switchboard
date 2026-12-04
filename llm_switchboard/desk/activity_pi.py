"""Read positive evidence from the Pi's Claude Code session registry."""

from itertools import islice
import os
from pathlib import Path
import re

from ..session_id import is_session_id
from .activity import Activity
from .bounded_read import read_bounded
from .model import ChannelProcess
from .peer import read_process_entry
from .session_identity import MAX_SESSION_FILE_BYTES, MAX_SESSION_FILE_DEPTH
from .shallow_json import loads_shallow

MAX_ENTRIES = 512
_PID_FILENAME = re.compile(r"([0-9]+)\.json")
_DECIMAL = re.compile(r"[0-9]+")
_STATUS = {"busy": Activity.WORKING, "idle": Activity.IDLE, "waiting": Activity.IDLE}


def _decimal(value):
    if type(value) is int:
        value = str(value)
    if isinstance(value, str) and _DECIMAL.fullmatch(value):
        return value.lstrip("0") or "0"
    return None


def _evidence(entry, pid, proc_dir):
    process = read_process_entry(proc_dir, pid)
    if process is ChannelProcess.GONE:
        return None
    if process is ChannelProcess.UNVERIFIABLE:
        raise ValueError("unverifiable process")
    # Use the actual filename and the registry's shared byte and depth bounds.
    data = read_bounded(entry, MAX_SESSION_FILE_BYTES)
    body = loads_shallow(data, MAX_SESSION_FILE_DEPTH) if data is not None else None
    if not isinstance(body, dict) or type(body.get("pid")) is not int or body["pid"] != pid:
        raise ValueError("invalid registry entry")
    sid = body.get("sessionId")
    if not isinstance(sid, str) or not is_session_id(sid):
        raise ValueError("invalid session id")
    saved, actual = _decimal(body.get("procStart")), _decimal(process.start)
    if saved is None or actual is None:
        return sid, None  # Unlike an unknown status, this vetoes even a second busy process.
    if saved != actual:
        return None
    status = body.get("status")
    return sid, _STATUS.get(status, Activity.UNKNOWN) if isinstance(status, str) else Activity.UNKNOWN


def _reading(values, complete):
    if None in values:
        return Activity.UNKNOWN
    if Activity.WORKING in values:
        return Activity.WORKING
    if Activity.UNKNOWN in values or not complete:
        return Activity.UNKNOWN
    return Activity.IDLE if values else Activity.CLOSED


def scan(sessions_dir, proc_dir, wanted, *, failed=lambda kind: None):
    observed = {sid: set() for sid in wanted}
    failure = None
    try:
        with os.scandir(sessions_dir) as entries:
            for entry in islice(entries, MAX_ENTRIES):
                match = _PID_FILENAME.fullmatch(entry.name)
                if match is None:
                    continue
                try:
                    found = _evidence(Path(entry.path), int(match[1]), proc_dir)
                except (OSError, ValueError) as exc:
                    failure = type(exc).__name__
                    continue
                if found is not None and found[0] in observed:
                    observed[found[0]].add(found[1])
            # Look ahead once for completeness without examining that entry.
            if next(entries, None) is not None:
                failure = "registry entry limit"
    except Exception as exc:
        failed(type(exc).__name__)
        return dict.fromkeys(observed, Activity.UNKNOWN)
    if failure is not None:
        failed(failure)
    return {sid: _reading(values, failure is None) for sid, values in observed.items()}
