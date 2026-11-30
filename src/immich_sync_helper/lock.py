"""Single-instance lock so only one process syncs a given state database.

The start-at-login service, `watch`, `scan` and the GUI all drive the same
queue; two of them at once would upload the same files twice. The lock is an
OS-level file lock, so it is released automatically if the process dies.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path


class SyncAlreadyRunning(RuntimeError):
    pass


def lock_path_for(state_db: Path) -> Path:
    return state_db.with_name(state_db.name + ".lock")


class SyncLock:
    def __init__(self, path: Path):
        self.path = path
        self._fd: int | None = None

    def acquire(self) -> bool:
        """Take the lock without waiting. Returns False if another holder has it."""
        if self._fd is not None:
            return True
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o644)
        try:
            if sys.platform == "win32":
                import msvcrt

                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return False
        # Record the holder's PID for anyone inspecting the file.
        os.ftruncate(fd, 0)
        os.write(fd, str(os.getpid()).encode())
        self._fd = fd
        return True

    def release(self) -> None:
        if self._fd is None:
            return
        fd, self._fd = self._fd, None
        try:
            if sys.platform == "win32":
                import msvcrt

                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    def __enter__(self) -> "SyncLock":
        if not self.acquire():
            raise SyncAlreadyRunning(
                "another Immich Sync Helper process is already syncing "
                "(the start-at-login service, the GUI, or another `watch`)"
            )
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.release()


def is_locked(path: Path) -> bool:
    """True if some process currently holds the lock at `path`."""
    if not path.exists():
        return False
    probe = SyncLock(path)
    if probe.acquire():
        probe.release()
        return False
    return True
