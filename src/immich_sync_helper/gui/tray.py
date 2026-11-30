"""System tray / menu bar companion for the background sync service.

The tray does not sync anything itself. It watches the shared state database
and lock to show what the background service (or the GUI) is doing, and
offers controls: pause/resume, retry failed uploads, start the service, open
the main window, and the two start-at-login switches.

Everything above `run_tray` is plain Python so it can be unit tested without
Qt or a display.
"""

from __future__ import annotations

import sqlite3
import subprocess
import sys
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from immich_sync_helper.config import AppConfig, load_config
from immich_sync_helper.lock import (
    SyncLock,
    is_locked,
    is_pause_requested,
    lock_path_for,
    request_pause,
    tray_lock_path_for,
)
from immich_sync_helper.models import FileStatus
from immich_sync_helper.paths import default_log_path

POLL_INTERVAL_MS = 3000


class TrayState(str, Enum):
    OFF = "off"  # nothing syncing, background service not installed
    STOPPED = "stopped"  # background service installed but not running
    PAUSED = "paused"
    SYNCING = "syncing"
    ERROR = "error"  # running, idle, but some uploads failed
    IDLE = "idle"  # running and up to date


@dataclass(frozen=True)
class Snapshot:
    syncing: bool
    paused: bool
    service_installed: bool
    pending: int = 0
    uploading: int = 0
    failed: int = 0
    uploaded: int = 0


@dataclass(frozen=True)
class TrayStatus:
    state: TrayState
    headline: str
    detail: str

    @property
    def tooltip(self) -> str:
        return f"Immich Sync Helper\n{self.headline}" + (f"\n{self.detail}" if self.detail else "")


def read_counts(state_db: Path) -> dict[str, int]:
    """Count queue entries by status without taking a write lock.

    The syncing process writes this database continuously, so open it
    read-only rather than through `StateStore` (which creates the schema).
    """
    if not state_db.exists():
        return {}
    try:
        db = sqlite3.connect(f"{state_db.resolve().as_uri()}?mode=ro", uri=True, timeout=1.0)
        try:
            rows = db.execute("SELECT status, COUNT(*) FROM files GROUP BY status").fetchall()
        finally:
            db.close()
    except sqlite3.Error:
        return {}
    return {str(status): int(count) for status, count in rows}


def take_snapshot(state_db: Path, *, service_installed: bool) -> Snapshot:
    counts = read_counts(state_db)
    return Snapshot(
        syncing=is_locked(lock_path_for(state_db)),
        paused=is_pause_requested(state_db),
        service_installed=service_installed,
        pending=counts.get(FileStatus.PENDING.value, 0),
        uploading=counts.get(FileStatus.UPLOADING.value, 0),
        failed=counts.get(FileStatus.FAILED.value, 0),
        uploaded=counts.get(FileStatus.UPLOADED.value, 0),
    )


def _plural(count: int, word: str) -> str:
    return f"{count} {word}{'' if count == 1 else 's'}"


def summarize(snapshot: Snapshot) -> TrayStatus:
    failed = f"{_plural(snapshot.failed, 'upload')} failed" if snapshot.failed else ""
    if not snapshot.syncing:
        if snapshot.service_installed:
            return TrayStatus(TrayState.STOPPED, "Background sync is not running", failed)
        return TrayStatus(TrayState.OFF, "Background sync is off", failed)

    queued = snapshot.pending + snapshot.uploading
    if snapshot.paused:
        detail = f"{_plural(queued, 'file')} waiting" if queued else failed
        return TrayStatus(TrayState.PAUSED, "Paused", detail)
    if queued:
        headline = (
            f"Uploading {snapshot.uploading} of {queued}"
            if snapshot.uploading
            else f"{_plural(queued, 'file')} queued"
        )
        return TrayStatus(TrayState.SYNCING, headline, failed)
    if snapshot.failed:
        return TrayStatus(TrayState.ERROR, "Up to date, with errors", failed)
    return TrayStatus(TrayState.IDLE, "Up to date", f"{_plural(snapshot.uploaded, 'file')} uploaded")


def notifications(previous: Snapshot | None, current: Snapshot) -> list[tuple[str, str]]:
    """Desktop notifications worth showing for a change between two polls."""
    if previous is None:
        return []
    messages: list[tuple[str, str]] = []
    if current.failed > previous.failed:
        new = current.failed - previous.failed
        messages.append(
            (
                "Upload failed",
                f"{_plural(new, 'file')} could not be uploaded. "
                "Choose Retry Failed Uploads from the tray menu to try again.",
            )
        )
    if previous.syncing and not current.syncing and current.service_installed:
        messages.append(
            ("Background sync stopped", "Check the log for details, or choose Start Background Sync.")
        )
    return messages


def web_url(config: AppConfig) -> str:
    """The Immich web UI for the configured server (the API URL minus /api)."""
    url = config.normalized_server_url
    return url[: -len("/api")] if url.endswith("/api") else url


# ----------------------------------------------------------------------- Qt


def run_tray(config_path: Path) -> int:
    try:
        from PySide6.QtCore import QTimer, QUrl
        from PySide6.QtGui import QAction, QBrush, QColor, QDesktopServices, QIcon, QPainter, QPen, QPixmap
        from PySide6.QtWidgets import QApplication, QMenu, QMessageBox, QSystemTrayIcon
    except ImportError as exc:
        raise RuntimeError("The tray icon requires PySide6; install the `gui` extra") from exc

    from immich_sync_helper.gui.macos import activate_app, hide_dock_icon
    from immich_sync_helper.gui.updates import DAY_MS, UpdateController
    from immich_sync_helper.gui.single_instance import request_activation
    from immich_sync_helper.service import gui_command, service_manager, tray_autostart_manager
    from immich_sync_helper.state import StateStore

    config = load_config(config_path)
    state_db = config.resolved_state_db
    instance = SyncLock(tray_lock_path_for(state_db))
    if not instance.acquire():
        print("The Immich Sync Helper tray icon is already running.")
        return 0

    app = QApplication(sys.argv[:1])
    app.setQuitOnLastWindowClosed(False)
    app.setApplicationName("Immich Sync Helper")
    hide_dock_icon()

    if not QSystemTrayIcon.isSystemTrayAvailable():
        instance.release()
        print(
            "error: no system tray is available in this desktop session "
            "(on GNOME, install the AppIndicator extension).",
            file=sys.stderr,
        )
        return 1

    colors = {
        TrayState.OFF: "#8e8e93",
        TrayState.STOPPED: "#8e8e93",
        TrayState.PAUSED: "#ff9f0a",
        TrayState.SYNCING: "#0a84ff",
        TrayState.ERROR: "#ff453a",
        TrayState.IDLE: "#30d158",
    }

    def make_icon(state: TrayState) -> QIcon:
        size = 64
        pixmap = QPixmap(size, size)
        pixmap.fill(QColor(0, 0, 0, 0))
        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        color = QColor(colors[state])
        if state in (TrayState.OFF, TrayState.STOPPED):
            painter.setPen(QPen(color, 6))
            painter.setBrush(QBrush(QColor(0, 0, 0, 0)))
        else:
            painter.setPen(QPen(color, 1))
            painter.setBrush(QBrush(color))
        painter.drawEllipse(5, 5, size - 10, size - 10)
        glyph = QColor("#ffffff") if state not in (TrayState.OFF, TrayState.STOPPED) else color
        painter.setPen(QPen(glyph, 7))
        painter.setBrush(QBrush(glyph))
        mid = size // 2
        if state is TrayState.PAUSED:
            painter.drawLine(mid - 8, 21, mid - 8, 43)
            painter.drawLine(mid + 8, 21, mid + 8, 43)
        elif state is TrayState.ERROR:
            painter.drawLine(mid, 18, mid, 36)
            painter.drawPoint(mid, 46)
        else:  # upload arrow
            painter.drawLine(mid, 44, mid, 22)
            painter.drawLine(mid, 20, mid - 10, 30)
            painter.drawLine(mid, 20, mid + 10, 30)
        painter.end()
        return QIcon(pixmap)

    icons = {state: make_icon(state) for state in TrayState}
    service = service_manager()
    tray_login = tray_autostart_manager()

    tray = QSystemTrayIcon(icons[TrayState.OFF])
    menu = QMenu()
    headline = menu.addAction("")
    headline.setEnabled(False)
    detail = menu.addAction("")
    detail.setEnabled(False)
    menu.addSeparator()
    pause = menu.addAction("Pause Syncing")
    start = menu.addAction("Start Background Sync")
    retry = menu.addAction("Retry Failed Uploads")
    menu.addSeparator()
    open_main = menu.addAction("Open Immich Sync Helper…")
    open_web = menu.addAction("Open Immich in Browser")
    open_log = menu.addAction("Show Log")
    menu.addSeparator()
    service_at_login = QAction("Sync in Background at Login", menu, checkable=True)
    icon_at_login = QAction("Show This Icon at Login", menu, checkable=True)
    menu.addAction(service_at_login)
    menu.addAction(icon_at_login)
    menu.addSeparator()
    check_update = menu.addAction("Check for Updates…")
    quit_action = menu.addAction("Quit Tray Icon")
    tray.setContextMenu(menu)

    previous: list[Snapshot | None] = [None]

    def error(title: str, exc: Exception) -> None:
        QMessageBox.critical(None, title, str(exc))

    def refresh() -> None:
        current_config = load_config(config_path)
        snapshot = take_snapshot(current_config.resolved_state_db, service_installed=service.is_installed())
        status = summarize(snapshot)
        tray.setIcon(icons[status.state])
        tray.setToolTip(status.tooltip)
        headline.setText(status.headline)
        detail.setText(status.detail)
        detail.setVisible(bool(status.detail))
        pause.setText("Resume Syncing" if snapshot.paused else "Pause Syncing")
        pause.setVisible(snapshot.syncing or snapshot.paused)
        start.setVisible(not snapshot.syncing)
        retry.setText(f"Retry Failed Uploads ({snapshot.failed})" if snapshot.failed else "Retry Failed Uploads")
        retry.setEnabled(snapshot.failed > 0)
        open_web.setEnabled(bool(current_config.normalized_server_url))
        for action, manager in ((service_at_login, service), (icon_at_login, tray_login)):
            action.blockSignals(True)
            action.setChecked(manager.is_installed())
            action.blockSignals(False)
        quit_action.setText(
            "Quit Tray Icon (sync keeps running)" if snapshot.syncing else "Quit Tray Icon"
        )
        for title, message in notifications(previous[0], snapshot):
            tray.showMessage(title, message, QSystemTrayIcon.MessageIcon.Warning, 8000)
        previous[0] = snapshot

    def validate_ready() -> None:
        current = load_config(config_path)
        if not current.normalized_server_url or not current.watch_paths:
            raise ValueError(
                "Set up the Immich server and at least one watch folder first "
                "(Open Immich Sync Helper…)."
            )

    def toggle_pause() -> None:
        db = load_config(config_path).resolved_state_db
        request_pause(db, not is_pause_requested(db))
        refresh()

    def start_service() -> None:
        try:
            validate_ready()
            # (Re)installing loads the job, which starts it now.
            service.install(config_path=config_path, load=True)
        except Exception as exc:  # noqa: BLE001
            error("Start Background Sync", exc)
        QTimer.singleShot(1500, refresh)

    def retry_failed() -> None:
        try:
            store = StateStore(load_config(config_path).resolved_state_db)
            try:
                count = store.retry_failed()
            finally:
                store.close()
            tray.showMessage("Retrying uploads", f"Queued {_plural(count, 'file')} again.")
        except Exception as exc:  # noqa: BLE001
            error("Retry Failed Uploads", exc)
        refresh()

    def open_main_window() -> None:
        # Bring an already-open window forward rather than opening another.
        if request_activation(config_path):
            return
        try:
            subprocess.Popen(gui_command(config_path), close_fds=True)
        except OSError as exc:
            error("Open Immich Sync Helper", exc)

    def set_service_at_login(enabled: bool) -> None:
        try:
            if enabled:
                validate_ready()
                service.install(config_path=config_path, load=True)
            else:
                service.uninstall(unload=True)
        except Exception as exc:  # noqa: BLE001
            error("Sync in Background at Login", exc)
        QTimer.singleShot(1500, refresh)

    def set_icon_at_login(enabled: bool) -> None:
        try:
            if enabled:
                # This icon is already running; just register it for next login.
                tray_login.install(config_path=config_path, load=False)
            else:
                tray_login.uninstall(unload=False)
        except Exception as exc:  # noqa: BLE001
            error("Show This Icon at Login", exc)
        refresh()

    def on_activated(reason: QSystemTrayIcon.ActivationReason) -> None:
        # macOS opens the menu on click; elsewhere a click opens the window.
        if reason == QSystemTrayIcon.ActivationReason.DoubleClick or (
            reason == QSystemTrayIcon.ActivationReason.Trigger and sys.platform != "darwin"
        ):
            open_main_window()

    updates = UpdateController(config_path, relaunch="tray", quit_app=app.quit, before_dialog=activate_app)
    announced: set[str] = set()

    def update_found(info) -> None:  # noqa: ANN001
        version = info.release.version
        check_update.setText(f"Install Update ({version})…")
        if version not in announced:
            announced.add(version)
            tray.showMessage(
                "Update available",
                f"Immich Sync Helper {version} is available. Choose “Install Update” from this menu.",
            )

    def on_check_update() -> None:
        if updates.latest is not None:
            updates.offer()
        else:
            updates.check(interactive=True)

    def auto_check_update() -> None:
        if load_config(config_path).check_for_updates:
            updates.check(interactive=False)

    updates.found.connect(update_found)
    check_update.triggered.connect(on_check_update)
    QTimer.singleShot(60_000, auto_check_update)
    update_timer = QTimer()
    update_timer.timeout.connect(auto_check_update)
    update_timer.start(DAY_MS)

    pause.triggered.connect(toggle_pause)
    start.triggered.connect(start_service)
    retry.triggered.connect(retry_failed)
    open_main.triggered.connect(open_main_window)
    open_web.triggered.connect(
        lambda: QDesktopServices.openUrl(QUrl(web_url(load_config(config_path))))
    )
    open_log.triggered.connect(lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(default_log_path()))))
    service_at_login.toggled.connect(set_service_at_login)
    icon_at_login.toggled.connect(set_icon_at_login)
    quit_action.triggered.connect(app.quit)
    tray.activated.connect(on_activated)

    timer = QTimer()
    timer.timeout.connect(refresh)
    timer.start(POLL_INTERVAL_MS)
    refresh()
    tray.show()
    try:
        return app.exec()
    finally:
        instance.release()
