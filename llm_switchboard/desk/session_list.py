"""The kept sessions a tablet can enroll: `GET /desk/api/sessions`.

The switchboard's store (`paths.STORE_FILE`, replaced atomically by another
process) is read by one bounded open and parsed through `shallow_json`,
never `Store.load()`, whose reads are unbounded and whose errors are not
this route's. Order of work: validate each id and record, keep the enabled
ones, drop every id the desk's published enrollment view lists, sort newest
first, take `MAX_SESSION_LIST`, and only then read transcripts for labels
(the expensive part, so it is bounded by the cap).

A row shows what the targets list would show for the same session: the
current transcript's title and folder, so a renamed or moved session shows
its current ones; the store's `title` and `cwd` only while no transcript
exists yet. The store's `name` is the Remote Control alias, never a title.
Strings are cut to the candidate limits and made strict-UTF-8 encodable.
Label text is never logged. Standard library only.
"""

import logging
import math
from pathlib import Path

from .. import paths
from ..session_id import is_session_id
from ..transcripts import one_line
from .bounded_read import read_bounded
from .labels import SessionLabels, encodable
from .model import MAX_CANDIDATE_FOLDER, MAX_CANDIDATE_LABEL
from .shallow_json import loads_shallow

log = logging.getLogger("llm_switchboard.desk")

MAX_SESSION_LIST = 64
# The store holds a few hundred bytes per kept session.
MAX_STORE_BYTES = 1024 * 1024
# {"sessions": {id: {field: scalar}}}
MAX_STORE_DEPTH = 4

STORE_UNREADABLE = "kept sessions could not be read"
STORE_INVALID = "kept sessions file is not valid"


class _InvalidStore(Exception):
    pass


def enrollable_sessions(listed_ids: set[str], labels: SessionLabels) -> dict:
    """`{"sessions": [{session_id, label, cwd}], "error": None | text}`.
    `listed_ids` are the ids the enrollment view lists; `labels` is the
    request's own, so no cache outlives it."""
    try:
        kept = _kept(listed_ids)
    except OSError as exc:
        log.warning("desk: kept sessions unreadable: %s", type(exc).__name__)
        return {"sessions": [], "error": STORE_UNREADABLE}
    except (ValueError, _InvalidStore) as exc:
        log.warning("desk: kept sessions invalid: %s", type(exc).__name__)
        return {"sessions": [], "error": STORE_INVALID}
    return {"sessions": [_row(session_id, record, labels) for session_id, record in kept], "error": None}


def _kept(listed_ids: set[str]) -> list[tuple[str, dict]]:
    """Enabled, unlisted records, newest first, at most MAX_SESSION_LIST."""
    raw = read_bounded(Path(paths.STORE_FILE), MAX_STORE_BYTES)
    if raw is None:
        return []
    document = loads_shallow(raw, MAX_STORE_DEPTH)
    if not isinstance(document, dict) or not isinstance(document.get("sessions", {}), dict):
        raise _InvalidStore
    candidates = []
    for session_id, record in document.get("sessions", {}).items():
        if is_session_id(session_id) and session_id not in listed_ids and _enabled(record):
            candidates.append((session_id, record))
    candidates.sort(key=lambda item: _updated_at(item[1]), reverse=True)
    return candidates[:MAX_SESSION_LIST]


def _enabled(record) -> bool:
    return isinstance(record, dict) and record.get("enabled") is True and _updated_at(record) is not None \
        and all(isinstance(record.get(field, ""), str) for field in ("title", "cwd"))


def _updated_at(record: dict) -> float | None:
    value = record.get("updated_at", 0.0)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)  # an integer past float range raises here, not in isfinite
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def _row(session_id: str, record: dict, labels: SessionLabels) -> dict:
    try:
        label, cwd = labels.describe(session_id)
        if not labels.has_transcript(session_id):
            label, cwd = _stored_label(session_id, record)
    except Exception as exc:
        log.warning("desk: label for session %s failed: %s", session_id[:8], type(exc).__name__)
        label, cwd = _stored_label(session_id, record)
    return {"session_id": session_id, "label": encodable(label[:MAX_CANDIDATE_LABEL]),
            "cwd": encodable(cwd[:MAX_CANDIDATE_FOLDER])}


def _stored_label(session_id: str, record: dict) -> tuple[str, str]:
    """The store's title and folder, for a session with no transcript yet."""
    cwd = record.get("cwd", "")
    title = one_line(record.get("title", "")) or (Path(cwd).name if cwd else "") or session_id[:8]
    return title, cwd
