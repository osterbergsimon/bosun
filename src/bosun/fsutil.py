"""One locked, atomic file write: a hidden temp file in the same folder, fsync and rename. Standard
library only."""

from __future__ import annotations

import errno
import os
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

try:
    import fcntl
except ImportError:  # not POSIX: no lock, the old last-writer-wins
    fcntl = None  # type: ignore[assignment]

_NO_FLOCK = {errno.ENOLCK, errno.EOPNOTSUPP, errno.ENOSYS}


def atomic_write(path: Path, text: str) -> None:
    """Write text to a hidden temp file beside `path`, fsync it and replace `path`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


@contextmanager
def locked(path: Path, waiting: str | None = None) -> Iterator[None]:
    """An exclusive flock on a hidden lock file beside `path` (not *.json, so listings never see it).
    `waiting`: a line for stderr when another process holds it. A mount without flock goes unlocked
    (last writer wins), as without fcntl."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path.with_name("." + path.name + ".lock"), os.O_WRONLY | os.O_CREAT, 0o644)
    try:
        if fcntl is not None:
            try:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    if waiting:
                        print(waiting, file=sys.stderr)
                    fcntl.flock(fd, fcntl.LOCK_EX)
            except OSError as e:
                if e.errno not in _NO_FLOCK:
                    raise
        yield
    finally:
        os.close(fd)  # drops the lock
