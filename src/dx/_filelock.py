"""Cross-platform advisory exclusive file locks (POSIX ``fcntl`` / Windows ``msvcrt``)."""

from __future__ import annotations

import sys
from typing import IO


def lock_exclusive(fh: IO[str], *, blocking: bool = True) -> None:
    """Take an exclusive lock, raising ``OSError`` if busy and non-blocking.

    ``msvcrt.LK_LOCK`` gives up after ~10 s with ``EDEADLOCK`` (unlike POSIX
    ``flock``), so blocking mode polls ``LK_NBLCK`` until the lock is free.
    """
    if sys.platform == "win32":
        import errno
        import msvcrt
        import time

        while True:
            try:
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                return
            except OSError as exc:
                if not blocking or exc.errno not in (errno.EACCES, errno.EDEADLOCK):
                    raise
                time.sleep(0.05)
    else:
        import fcntl

        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))


def unlock(fh: IO[str]) -> None:
    if sys.platform == "win32":
        import msvcrt

        fh.seek(0)
        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        return
    import fcntl

    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
