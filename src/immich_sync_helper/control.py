"""Start, stop and inspect the background sync and the tray icon.

Shared by the GUI and the `service` CLI commands. "Running" is judged by the
locks the processes hold, so it is cheap to poll and also notices a sync
started by hand (`watch`) or a tray icon started outside the login items.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path

from .config import load_config
from .lock import is_locked, lock_holder_pid, lock_path_for, tray_lock_path_for
from .service import (
    ServiceManager,
    _launch_detached,
    _stop_lock_holder,
    service_manager,
    tray_autostart_manager,
    tray_command,
    watch_command,
)

START_TIMEOUT = 20.0


@dataclass(frozen=True)
class ComponentStatus:
    supported: bool  # this platform can start it at login
    installed: bool  # starts at login
    running: bool
    pid: int | None = None


def _optional(factory) -> ServiceManager | None:  # noqa: ANN001
    try:
        return factory()
    except RuntimeError:
        return None


def default_sync_manager() -> ServiceManager | None:
    return _optional(service_manager)


def default_tray_manager() -> ServiceManager | None:
    return _optional(tray_autostart_manager)


def sync_lock(config_path: Path) -> Path:
    return lock_path_for(load_config(config_path).resolved_state_db)


def tray_lock(config_path: Path) -> Path:
    return tray_lock_path_for(load_config(config_path).resolved_state_db)


def _status(lock: Path, manager: ServiceManager | None) -> ComponentStatus:
    running = is_locked(lock)
    return ComponentStatus(
        supported=manager is not None,
        installed=manager is not None and manager.is_installed(),
        running=running,
        pid=lock_holder_pid(lock) if running else None,
    )


def sync_status(config_path: Path, manager: ServiceManager | None = None) -> ComponentStatus:
    return _status(sync_lock(config_path), manager)


def tray_status(config_path: Path, manager: ServiceManager | None = None) -> ComponentStatus:
    return _status(tray_lock(config_path), manager)


def sync_not_ready_reason(config_path: Path) -> str | None:
    """Why a background sync would exit right away, or None if it can start."""
    from .credentials import resolve_credentials

    config = load_config(config_path)
    if not config.normalized_server_url:
        return "Connect to your Immich server first."
    credentials = resolve_credentials(config.auth_email)
    if not credentials.has_api_key and not credentials.has_password_login:
        return "Sign in to your Immich server first."
    if not config.watch_paths:
        return "Add at least one folder to upload from first."
    return None


def wait_for_lock(lock: Path, *, held: bool, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if is_locked(lock) == held:
            return True
        time.sleep(0.25)
    return is_locked(lock) == held


def start_sync(config_path: Path, manager: ServiceManager | None = None, *, timeout: float = START_TIMEOUT) -> None:
    """Start syncing in the background: through the login item if installed, else as a one-off process."""
    lock = sync_lock(config_path)
    if is_locked(lock):
        return
    problem = sync_not_ready_reason(config_path)
    if problem:
        raise ValueError(problem)
    if manager is not None and manager.is_installed():
        manager.start(config_path=config_path)
    else:
        _launch_detached(watch_command(config_path, background=True))
    if not wait_for_lock(lock, held=True, timeout=timeout):
        raise RuntimeError("Background sync didn't start. The log may say why.")


def stop_sync(config_path: Path, manager: ServiceManager | None = None) -> None:
    """Stop background sync until it is started again (or, if installed, the next login)."""
    lock = sync_lock(config_path)
    if manager is not None and manager.is_installed():
        manager.stop(config_path=config_path)
    # Whatever still holds the lock: a Windows startup entry, or a `watch`
    # started by hand.
    _stop_lock_holder(lock)
    if not wait_for_lock(lock, held=False, timeout=15.0):
        raise RuntimeError("Background sync didn't stop.")


def restart_sync(config_path: Path, manager: ServiceManager | None = None) -> None:
    stop_sync(config_path, manager)
    start_sync(config_path, manager)


def start_tray(config_path: Path, manager: ServiceManager | None = None, *, timeout: float = START_TIMEOUT) -> None:
    lock = tray_lock(config_path)
    if is_locked(lock):
        return
    if manager is not None and manager.is_installed():
        manager.start(config_path=config_path)
    else:
        _launch_detached(tray_command(config_path))
    if not wait_for_lock(lock, held=True, timeout=timeout):
        raise RuntimeError("The tray icon didn't start. The log may say why.")


def stop_tray(config_path: Path) -> None:
    # The tray's login item never restarts it, so stopping the process is enough.
    _stop_lock_holder(tray_lock(config_path))
