"""The desk's one crash-durable file write: the whole file is replaced, so a
reader sees the old bytes or the new ones, never a mix, and a write reported
as done survives a crash.

Steps: the directory made 0700, a 0600 temp file opened with `O_EXCL`, every
byte written, fsync, rename over the target, fsync of the directory. Any
failure raises `OSError` after removing the temp file; callers wrap it in
their own store error.
"""

import contextlib
import os
from pathlib import Path

__all__ = ["write_durably"]


def write_durably(path: Path, payload: bytes) -> None:
    path = Path(path)
    directory = path.parent
    tmp = directory / f".{path.name}.tmp"
    try:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(directory, 0o700)
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            _write_all(fd, payload)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, path)
        _fsync_dir(directory)
    except OSError:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def _write_all(fd: int, data: bytes) -> None:
    """os.write may write less than asked (a full disk, a signal)."""
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError("short write")
        view = view[written:]


def _fsync_dir(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
