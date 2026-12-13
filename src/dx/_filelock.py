"""Cross-platform advisory exclusive file locks (POSIX ``fcntl`` / Windows ``msvcrt``)."""

from __future__ import annotations

import os
from typing import IO


def lock_exclusive(fh: IO[str], *, blocking: bool = True) -> None:
    """Take an exclusive lock on the open file, raising ``OSError`` if busy and non-blocking."""
    if os.name == "nt":
        import msvcrt

        fh.seek(0)
        mode = msvcrt.LK_LOCK if blocking else msvcrt.LK_NBLCK  # type: ignore[attr-defined]
        msvcrt.locking(fh.fileno(), mode, 1)  # type: ignore[attr-defined]
        return
    import fcntl

    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))


def unlock(fh: IO[str]) -> None:
    if os.name == "nt":
        import msvcrt

        fh.seek(0)
        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)  # type: ignore[attr-defined]
        return
    import fcntl

    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
