"""Classify the actual parent process's managed-launch marker for Pi admission."""

from pathlib import Path

from ..paths import MANAGED_ENV_VAR
from ..session_id import is_session_id
from .bounded_read import read_bounded

# More than 25 times the largest measured managed environment; never interpret a prefix as absence.
MAX_ENVIRONMENT_BYTES = 64 * 1024


def read_managed_marker(proc_dir: Path, pid: int) -> str | None:
    """None means positively absent. Never include the environment in a failure."""
    data = read_bounded(proc_dir / str(pid) / 'environ', MAX_ENVIRONMENT_BYTES)
    if data is None or (data and not data.endswith(b'\0')):
        raise ValueError('unverifiable process environment')
    marker = None
    for field in data.split(b'\0')[:-1]:
        name, equals, value = field.partition(b'=')
        if not name or not equals:
            raise ValueError('malformed process environment')
        if name == MANAGED_ENV_VAR.encode():
            if marker is not None or not value.isascii() or not is_session_id(value.decode('ascii')):
                raise ValueError('invalid managed marker')
            marker = value.decode('ascii')
    return marker
