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


def tray_lock_path_for(state_db: Path) -> Path:
    """Held by the running tray icon, so a second one exits instead of duplicating it."""
    return state_db.with_name(state_db.name + ".tray.lock")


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
        # Record the holder's PID for anyone inspecting the file. Windows
        # won't let other processes read a locked byte range, so the PID also
        # goes in a sidecar file that `lock_holder_pid` can read everywhere.
        os.ftruncate(fd, 0)
        os.write(fd, str(os.getpid()).encode())
        try:
            pid_path_for(self.path).write_text(str(os.getpid()), encoding="ascii")
        except OSError:
            pass
        self._fd = fd
        return True

    def release(self) -> None:
        if self._fd is None:
            return
        fd, self._fd = self._fd, None
        pid_file = pid_path_for(self.path)
        try:
            if pid_file.read_text(encoding="ascii").strip() == str(os.getpid()):
                pid_file.unlink()
        except OSError:
            pass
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


def pid_path_for(lock_path: Path) -> Path:
    return lock_path.with_name(lock_path.name + ".pid")


def _read_pid(path: Path) -> int | None:
    try:
        text = path.read_text(encoding="ascii").strip()
    except (OSError, UnicodeDecodeError):
        return None
    return int(text) if text.isdigit() and int(text) > 0 else None


def lock_holder_pid(path: Path) -> int | None:
    """PID of the process holding the lock at `path`, or None if it is free or unknown."""
    if not is_locked(path):
        return None
    return _read_pid(pid_path_for(path)) or _read_pid(path)


def is_locked(path: Path) -> bool:
    """True if some process currently holds the lock at `path`."""
    if not path.exists():
        return False
    probe = SyncLock(path)
    if probe.acquire():
        probe.release()
        return False
    return True


# ------------------------------------------------------------------- pausing
#
# Pausing is requested through a flag file next to the state database, so
# any process (the tray, the GUI, a terminal) can pause whichever process is
# currently syncing. The syncing process checks it on every tick.


def pause_flag_path(state_db: Path) -> Path:
    return state_db.with_name(state_db.name + ".paused")


def is_pause_requested(state_db: Path) -> bool:
    return pause_flag_path(state_db).exists()


def request_pause(state_db: Path, paused: bool) -> None:
    flag = pause_flag_path(state_db)
    if paused:
        flag.parent.mkdir(parents=True, exist_ok=True)
        flag.touch()
    else:
        flag.unlink(missing_ok=True)
