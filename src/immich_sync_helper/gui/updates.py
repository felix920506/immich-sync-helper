"""Update checks and installs for the main window and the tray icon.

Network work runs on a plain thread; results come back to the Qt thread
through signals. See `immich_sync_helper.updater` for what installing does.
"""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Callable

from PySide6.QtCore import QObject, Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QMessageBox, QProgressDialog, QWidget

from immich_sync_helper.updater import (
    UpdateInfo,
    check_for_updates,
    self_update_blocker,
    start_update,
)

DAY_MS = 24 * 60 * 60 * 1000


class UpdateController(QObject):
    """Checks GitHub for a new release and offers to install it.

    `found` fires with an UpdateInfo whenever a check finds a newer release,
    so the owner can advertise it (a button label, a tray notification).
    """

    found = Signal(object)
    _checked = Signal(object, bool)
    _check_failed = Signal(str, bool)
    _progress = Signal(int, int)
    _staged = Signal()
    _install_failed = Signal(str)

    def __init__(
        self,
        config_path: Path,
        *,
        relaunch: str,
        quit_app: Callable[[], None],
        parent_widget: QWidget | None = None,
        before_dialog: Callable[[], None] | None = None,
    ):
        super().__init__()
        self.config_path = config_path
        self.relaunch = relaunch
        self.quit_app = quit_app
        self.parent_widget = parent_widget
        # The tray has no window of its own; it brings the app forward first.
        self.before_dialog = before_dialog or (lambda: None)
        self.latest: UpdateInfo | None = None
        self._checking = False
        self._installing = False
        self._dialog: QProgressDialog | None = None
        self._checked.connect(self._on_checked)
        self._check_failed.connect(self._on_check_failed)
        self._progress.connect(self._on_progress)
        self._staged.connect(self._on_staged)
        self._install_failed.connect(self._on_install_failed)

    # ------------------------------------------------------------- checking

    def check(self, *, interactive: bool) -> None:
        """Look for an update. Interactive checks always report back; others only on success."""
        if self._checking or self._installing:
            return
        self._checking = True

        def work() -> None:
            try:
                info = check_for_updates()
            except Exception as exc:  # noqa: BLE001
                self._check_failed.emit(str(exc), interactive)
            else:
                self._checked.emit(info, interactive)

        threading.Thread(target=work, name="update-check", daemon=True).start()

    def _on_checked(self, info: UpdateInfo, interactive: bool) -> None:
        self._checking = False
        if info.available:
            self.latest = info
            self.found.emit(info)
            if interactive:
                self.offer(info)
        elif interactive:
            self.before_dialog()
            QMessageBox.information(
                self.parent_widget,
                "No Updates",
                f"Immich Sync Helper {info.current} is the latest version.",
            )

    def _on_check_failed(self, message: str, interactive: bool) -> None:
        self._checking = False
        if interactive:
            self.before_dialog()
            QMessageBox.warning(self.parent_widget, "Check for Updates", message)

    # ------------------------------------------------------------- installing

    def offer(self, info: UpdateInfo | None = None) -> None:
        """Ask whether to install `info` (default: the last update found)."""
        info = info or self.latest
        if info is None or self._installing:
            return
        release = info.release
        blocker = self_update_blocker()
        if blocker is None and info.asset is None:
            blocker = f"Release {release.tag} has no download for this computer."

        self.before_dialog()
        box = QMessageBox(self.parent_widget)
        box.setWindowTitle("Update Available")
        box.setIcon(QMessageBox.Icon.Information)
        box.setText(f"Immich Sync Helper {release.version} is available. You have {info.current}.")
        if release.notes.strip():
            box.setDetailedText(release.notes.strip())
        install = None
        if blocker:
            box.setInformativeText(f"It can't be installed automatically: {blocker}")
        else:
            box.setInformativeText(
                "Installing downloads it from GitHub, replaces this copy and restarts the app "
                "and any background sync."
            )
            install = box.addButton("Install and Restart", QMessageBox.ButtonRole.AcceptRole)
        page = box.addButton("Open Release Page", QMessageBox.ButtonRole.HelpRole)
        later = box.addButton("Later", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(install or later)
        box.exec()
        clicked = box.clickedButton()
        if clicked is page:
            QDesktopServices.openUrl(QUrl(release.page_url))
        elif install is not None and clicked is install:
            self.install(info)

    def install(self, info: UpdateInfo) -> None:
        self._installing = True
        dialog = QProgressDialog(
            f"Downloading Immich Sync Helper {info.release.version}…", "", 0, 100, self.parent_widget
        )
        dialog.setCancelButton(None)
        dialog.setWindowTitle("Updating Immich Sync Helper")
        dialog.setWindowModality(Qt.WindowModality.ApplicationModal)
        dialog.setMinimumDuration(0)
        dialog.setAutoClose(False)
        dialog.setValue(0)
        dialog.show()
        self._dialog = dialog

        def work() -> None:
            try:
                start_update(
                    info,
                    config_path=self.config_path,
                    relaunch=self.relaunch,
                    progress=lambda done, total: self._progress.emit(done, total),
                )
            except Exception as exc:  # noqa: BLE001
                self._install_failed.emit(str(exc))
            else:
                self._staged.emit()

        threading.Thread(target=work, name="update-install", daemon=True).start()

    def _on_progress(self, done: int, total: int) -> None:
        if self._dialog is None:
            return
        if total:
            self._dialog.setValue(min(99, done * 100 // total))
        if total and done >= total:
            self._dialog.setLabelText("Checking the new version…")

    def _close_dialog(self) -> None:
        if self._dialog is not None:
            self._dialog.close()
            self._dialog = None

    def _on_staged(self) -> None:
        self._close_dialog()
        # The new version is waiting for this process to exit.
        self.quit_app()

    def _on_install_failed(self, message: str) -> None:
        self._close_dialog()
        self._installing = False
        self.before_dialog()
        QMessageBox.critical(self.parent_widget, "Update Failed", message)
