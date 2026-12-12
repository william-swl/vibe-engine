from __future__ import annotations

import fcntl
import hashlib
import os
import stat
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path

from .messages import tr
from .files import write_atomic

MAX_AGE = 7 * 24 * 60 * 60


def _directory() -> Path:
    folder = Path(tempfile.gettempdir()) / f"vibe-engine-hook-{os.getuid()}"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = folder.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise PermissionError(tr("Cannot use non-private hook state directory: {0}").format(folder))
    return folder


def path(root: Path, session: str, kind: str) -> Path | None:
    if not session:
        return None
    try:
        folder = _directory()
        cutoff = time.time() - MAX_AGE
        for entry in folder.glob("*.json"):
            with suppress(OSError):
                if entry.lstat().st_mtime < cutoff:
                    entry.unlink()
        key = hashlib.sha256(os.fsencode(root.resolve()) + b"\0" + session.encode("utf-8", "surrogatepass")).hexdigest()
        return folder / f"{key}.{kind}.json"
    except OSError:
        return None


@contextmanager
def locked(target: Path | None) -> Iterator[Path | None]:
    if target is None:
        yield None
        return
    try:
        fd = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY)
    except OSError:
        yield None
        return
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
        except OSError:
            yield None
        else:
            yield target
    finally:
        os.close(fd)


def remove(target: Path | None) -> None:
    if target is not None:
        with suppress(OSError):
            target.unlink(missing_ok=True)


def save(target: Path | None, content: str) -> None:
    if target is not None:
        with suppress(OSError):
            write_atomic(target, content, mode=0o600)
