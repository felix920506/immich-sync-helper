from __future__ import annotations

import threading
from pathlib import Path

from immich_sync_helper.backends import create_backend
from immich_sync_helper.config import (
    AppConfig,
    load_config,
    normalize_server_url,
    normalize_watch_path,
    normalize_watch_paths,
    resolve_setup_server_url,
    save_config,
    update_config,
)
from immich_sync_helper.credentials import (
    delete_account_password,
    delete_api_key,
    get_account_password,
    get_api_key,
    ResolvedCredentials,
    resolve_credentials,
    set_account_password,
    set_api_key,
)
from immich_sync_helper.lock import SyncLock, is_pause_requested, lock_path_for
from immich_sync_helper.logging_setup import configure_logging
from immich_sync_helper.models import FileStatus, QueueRecord, UploadCandidate, UploadResult
from immich_sync_helper.scanner import scan_roots
from immich_sync_helper.service import ServiceManager, service_manager, tray_autostart_manager
from immich_sync_helper.state import StateStore
from immich_sync_helper.sync import SyncEngine
from immich_sync_helper.version import current_version
from immich_sync_helper.watcher import FolderWatcher


def _optional_service_manager() -> ServiceManager | None:
    try:
        return service_manager()
    except RuntimeError:
        return None


STATUS_TAB_ORDER = [
    FileStatus.PENDING,
    FileStatus.UPLOADING,
    FileStatus.FAILED,
    FileStatus.REMOTE_TRASHED,
    FileStatus.UPLOADED,
    FileStatus.DUPLICATE,
    FileStatus.UNSUPPORTED,
    FileStatus.SKIPPED,
]

STATUS_TAB_LABELS = {
    FileStatus.PENDING: "Pending",
    FileStatus.UPLOADING: "Uploading",
    FileStatus.FAILED: "Failed",
    FileStatus.REMOTE_TRASHED: "Remote Trashed",
    FileStatus.UPLOADED: "Uploaded",
    FileStatus.DUPLICATE: "Duplicate",
    FileStatus.UNSUPPORTED: "Unsupported",
    FileStatus.SKIPPED: "Skipped",
}


def run_gui(config_path: Path) -> int:
    try:
        from PySide6.QtCore import QObject, QThread, QTimer, Signal, Slot
        from PySide6.QtWidgets import (
            QApplication,
            QCheckBox,
            QComboBox,
            QDialog,
            QDialogButtonBox,
            QFileDialog,
            QFormLayout,
            QHBoxLayout,
            QLabel,
            QLineEdit,
            QMainWindow,
            QMessageBox,
            QPushButton,
            QSpinBox,
            QTabWidget,
            QTableWidget,
            QTableWidgetItem,
            QTextEdit,
            QVBoxLayout,
            QWidget,
        )
    except ImportError as exc:
        raise RuntimeError("Install the GUI extra first: pip install 'immich-sync-helper[gui]'") from exc

    from immich_sync_helper.gui.updates import UpdateController

    class WatchFolderEdit(QTextEdit):
        def __init__(self):
            super().__init__()
            self.setAcceptDrops(True)

        def dragEnterEvent(self, event) -> None:  # noqa: ANN001, N802
            if _mime_has_local_directory(event.mimeData()):
                event.acceptProposedAction()
                return
            super().dragEnterEvent(event)

        def dragMoveEvent(self, event) -> None:  # noqa: ANN001, N802
            if _mime_has_local_directory(event.mimeData()):
                event.acceptProposedAction()
                return
            super().dragMoveEvent(event)

        def dropEvent(self, event) -> None:  # noqa: ANN001, N802
            folders = _folders_from_mime(event.mimeData())
            if folders:
                self.add_watch_paths(folders)
                event.acceptProposedAction()
                return
            super().dropEvent(event)

        def set_watch_paths(self, paths: list[str]) -> None:
            self.setPlainText("\n".join(normalize_watch_paths(paths)))

        def watch_paths(self) -> list[str]:
            return normalize_watch_paths(self.toPlainText().splitlines())

        def add_watch_paths(self, paths: list[str]) -> None:
            self.set_watch_paths([*self.watch_paths(), *paths])

    class SyncWorker(QObject):
        status = Signal(str)
        progress = Signal(str, str)
        finished = Signal()
        failed = Signal(str)

        def __init__(self, path: Path):
            super().__init__()
            self.config_path = path
            self.stop_event = threading.Event()
            self.paused = False

        @Slot()
        def run(self) -> None:
            state = None
            watcher = None
            engine = None
            lock = None
            try:
                config = load_config(self.config_path)
                configure_logging(config.log_level)
                lock = SyncLock(lock_path_for(config.resolved_state_db))
                lock.__enter__()
                backend = create_backend(
                    config.backend,
                    server_url=config.normalized_server_url,
                    credentials=resolve_credentials(config.auth_email),
                    retries=config.upload_retries,
                )
                state = StateStore(config.resolved_state_db)
                engine = SyncEngine(config, state, backend, progress=self.progress.emit)
                engine.set_paused(self.paused)
                state.reset_in_progress()
                self.status.emit(backend.check_connection())
                engine.initial_scan()
                watcher = FolderWatcher(config, engine.enqueue_path)
                watcher.start()
                while not self.stop_event.is_set():
                    engine.set_paused(self.paused or is_pause_requested(config.resolved_state_db))
                    processed = engine.tick()
                    if processed == 0:
                        self.stop_event.wait(0.5)
            except Exception as exc:
                self.failed.emit(str(exc))
            finally:
                if watcher is not None:
                    watcher.stop()
                if engine is not None:
                    engine.close()
                if state is not None:
                    state.close()
                if lock is not None:
                    lock.release()
                self.finished.emit()

        @Slot()
        def stop(self) -> None:
            self.stop_event.set()

        @Slot(bool)
        def set_paused(self, paused: bool) -> None:
            self.paused = paused

    class AuthDialog(QDialog):
        def __init__(self, path: Path, *, message: str = "", parent=None):
            super().__init__(parent)
            self.config_path = path
            self.connection_status = ""
            self.setWindowTitle("Immich Authentication")
            self.setMinimumWidth(520)
            self._build_ui(message)
            self._load()

        def _build_ui(self, message: str) -> None:
            layout = QVBoxLayout(self)
            if message:
                self.message = QLabel(message)
                self.message.setWordWrap(True)
                layout.addWidget(self.message)

            form = QFormLayout()
            self.server_url = QLineEdit()
            self.auth_method = QComboBox()
            self.auth_method.addItems(["API key", "Account password"])
            self.api_key = QLineEdit()
            self.api_key.setEchoMode(QLineEdit.Password)
            self.api_key.setPlaceholderText("Leave blank to keep the stored API key")
            self.auth_email = QLineEdit()
            self.auth_password = QLineEdit()
            self.auth_password.setEchoMode(QLineEdit.Password)
            self.auth_password.setPlaceholderText("Leave blank to keep the stored password")
            form.addRow("Immich URL", self.server_url)
            form.addRow("Method", self.auth_method)
            form.addRow("API key", self.api_key)
            form.addRow("Account email", self.auth_email)
            form.addRow("Account password", self.auth_password)
            layout.addLayout(form)

            self.status = QLabel("")
            self.status.setWordWrap(True)
            layout.addWidget(self.status)

            self.buttons = QDialogButtonBox(
                QDialogButtonBox.StandardButton.Save
                | QDialogButtonBox.StandardButton.Cancel
            )
            self.buttons.accepted.connect(self._save_and_validate)
            self.buttons.rejected.connect(self.reject)
            layout.addWidget(self.buttons)
            self.auth_method.currentIndexChanged.connect(self._update_method_fields)

        def _load(self) -> None:
            config = load_config(self.config_path)
            self.server_url.setText(config.server_url)
            if config.auth_email:
                self.auth_method.setCurrentText("Account password")
                self.auth_email.setText(config.auth_email)
            else:
                self.auth_method.setCurrentText("API key")
            self._update_method_fields()

        def _update_method_fields(self) -> None:
            use_api_key = self.auth_method.currentText() == "API key"
            self.api_key.setEnabled(use_api_key)
            self.auth_email.setEnabled(not use_api_key)
            self.auth_password.setEnabled(not use_api_key)

        def _save_and_validate(self) -> None:
            try:
                previous = load_config(self.config_path)
                config, credentials = self._candidate_config()
                backend = create_backend(
                    config.backend,
                    server_url=config.normalized_server_url,
                    credentials=credentials,
                )
                self.connection_status = backend.check_connection()
                save_config(config, self.config_path)
                self._store_credentials(previous, config, credentials)
            except Exception as exc:
                self.status.setText(str(exc))
                return

            self.accept()

        def _candidate_config(self) -> tuple[AppConfig, ResolvedCredentials]:
            config = load_config(self.config_path)
            config.server_url = resolve_setup_server_url(self.server_url.text())
            if not config.server_url:
                raise ValueError("Immich URL is required")

            if self.auth_method.currentText() == "API key":
                api_key = self.api_key.text().strip() or get_api_key()
                if not api_key:
                    raise ValueError("API key is required")
                config.auth_email = ""
                return config, ResolvedCredentials(api_key=api_key)

            email = self.auth_email.text().strip()
            if not email:
                raise ValueError("Account email is required")
            password = self.auth_password.text() or get_account_password(email)
            if not password:
                raise ValueError("Account password is required")
            config.auth_email = email
            return config, ResolvedCredentials(email=email, password=password)

        def _store_credentials(
            self,
            previous: AppConfig,
            config: AppConfig,
            credentials: ResolvedCredentials,
        ) -> None:
            if credentials.api_key:
                if self.api_key.text().strip():
                    set_api_key(self.api_key.text().strip())
                delete_account_password(previous.auth_email)
                return

            delete_api_key()
            if previous.auth_email != config.auth_email:
                delete_account_password(previous.auth_email)
            if self.auth_password.text():
                set_account_password(config.auth_email, self.auth_password.text())

    class MainWindow(QMainWindow):
        def __init__(self, path: Path):
            super().__init__()
            self.config_path = path
            self.worker_thread: QThread | None = None
            self.worker: SyncWorker | None = None
            self._upload_progress: dict[str, tuple[int, int]] = {}
            self.setWindowTitle("Immich Sync Helper")
            self.resize(920, 640)
            self._build_ui()
            self._load()
            self.refresh_timer = QTimer(self)
            self.refresh_timer.timeout.connect(self._refresh_status_tabs)
            self.refresh_timer.start(2000)
            self._refresh_status_tabs()
            QTimer.singleShot(0, self._ensure_auth_ready)
            if load_config(path).check_for_updates:
                QTimer.singleShot(3000, lambda: self.updates.check(interactive=False))

        def _build_ui(self) -> None:
            root = QWidget()
            layout = QVBoxLayout(root)

            form = QFormLayout()
            self.paths = WatchFolderEdit()
            self.paths.setFixedHeight(84)
            self.backend = QComboBox()
            self.backend.addItems(["api", "cli"])
            self.concurrency = QSpinBox()
            self.concurrency.setRange(1, 32)
            self.concurrency.setValue(4)
            form.addRow("Watch folders", self.paths)
            form.addRow("Backend", self.backend)
            form.addRow("Concurrency", self.concurrency)
            self.service_manager = _optional_service_manager()
            self.start_at_login = QCheckBox("Sync in the background whenever I log in")
            if self.service_manager is None:
                self.start_at_login.setEnabled(False)
                self.start_at_login.setToolTip("Not supported on this platform")
            else:
                self.start_at_login.setChecked(self.service_manager.is_installed())
                self.start_at_login.setToolTip(f"Installs a {self.service_manager.kind}")
            form.addRow("Start at login", self.start_at_login)
            updates_row = QHBoxLayout()
            updates_row.addWidget(QLabel(f"Version {current_version()}"))
            self.auto_update = QCheckBox("Check automatically")
            self.check_updates = QPushButton("Check for Updates")
            updates_row.addWidget(self.auto_update)
            updates_row.addWidget(self.check_updates)
            updates_row.addStretch(1)
            form.addRow("Updates", updates_row)
            layout.addLayout(form)

            buttons = QHBoxLayout()
            self.add_folder = QPushButton("Add Folder")
            self.connection = QPushButton("Connection")
            self.save = QPushButton("Save")
            self.trash_remote = QPushButton("Trash Remote")
            self.retry_failed = QPushButton("Retry Failed")
            self.retry_failed.setEnabled(False)
            self.reset = QPushButton("Reset")
            self.start = QPushButton("Start")
            self.pause = QPushButton("Pause")
            self.stop = QPushButton("Stop")
            self.pause.setEnabled(False)
            self.stop.setEnabled(False)
            for button in [
                self.add_folder,
                self.connection,
                self.save,
                self.trash_remote,
                self.retry_failed,
                self.reset,
                self.start,
                self.pause,
                self.stop,
            ]:
                buttons.addWidget(button)
            layout.addLayout(buttons)

            self.status = QLabel("Idle")
            layout.addWidget(self.status)

            self.status_tabs = QTabWidget()
            self.status_tabs.setTabPosition(QTabWidget.TabPosition.South)
            self.status_tables: dict[FileStatus, QTableWidget] = {}
            for status in STATUS_TAB_ORDER:
                table = QTableWidget(0, 4)
                table.setHorizontalHeaderLabels(["File", "Attempts", "Remote ID", "Status"])
                table.horizontalHeader().setStretchLastSection(True)
                self.status_tables[status] = table
                self.status_tabs.addTab(table, _status_tab_label(status, 0))
            layout.addWidget(self.status_tabs, stretch=1)
            self.setCentralWidget(root)

            self.add_folder.clicked.connect(self._add_folder)
            self.connection.clicked.connect(lambda: self._open_auth_dialog())
            self.save.clicked.connect(self._save)
            self.trash_remote.clicked.connect(self._trash_remote_watch_assets)
            self.retry_failed.clicked.connect(self._retry_failed)
            self.reset.clicked.connect(self._reset)
            self.start.clicked.connect(self._start)
            self.pause.clicked.connect(self._pause)
            self.stop.clicked.connect(self._stop)
            self.start_at_login.toggled.connect(self._set_start_at_login)
            self.updates = UpdateController(
                self.config_path, relaunch="gui", quit_app=self.close, parent_widget=self
            )
            self.updates.found.connect(self._update_found)
            self.check_updates.clicked.connect(self._check_updates)
            self.auto_update.toggled.connect(self._set_auto_update)

        def _check_updates(self) -> None:
            if self.updates.latest is not None:
                self.updates.offer()
            else:
                self.updates.check(interactive=True)

        def _update_found(self, info) -> None:  # noqa: ANN001
            version = info.release.version
            self.check_updates.setText(f"Update to {version}…")
            self.status.setText(f"Immich Sync Helper {version} is available; click “Update to {version}…”.")

        def _set_auto_update(self, enabled: bool) -> None:
            update_config(self.config_path, check_for_updates=enabled)

        def _set_start_at_login(self, enabled: bool) -> None:
            manager = self.service_manager
            if manager is None:
                return
            try:
                if enabled:
                    self._save()
                    self._require_auth_configured()
                    if not load_config(self.config_path).watch_paths:
                        raise ValueError("Add at least one watch folder first.")
                    if self.worker is not None:
                        self._stop()
                    manager.install(config_path=self.config_path, load=True)
                    # The tray icon is the service's visible face: status,
                    # pause and retry without opening this window.
                    tray_autostart_manager().install(config_path=self.config_path, load=True)
                    self.status.setText(
                        "Background sync started; it will also run at every login. "
                        "Its icon is in the menu bar / system tray, and this window "
                        "shows its progress."
                    )
                else:
                    manager.uninstall(unload=True)
                    tray_autostart_manager().uninstall(unload=False)
                    self.status.setText("Background sync removed from login items.")
            except Exception as exc:
                self.start_at_login.blockSignals(True)
                self.start_at_login.setChecked(manager.is_installed())
                self.start_at_login.blockSignals(False)
                QMessageBox.critical(self, "Start at Login", str(exc))

        def _background_service_running(self) -> bool:
            manager = self.service_manager
            if manager is None or not manager.is_installed():
                return False
            return bool(manager.is_running(config_path=self.config_path))

        def _load(self) -> None:
            config = load_config(self.config_path)
            self.auto_update.blockSignals(True)
            self.auto_update.setChecked(config.check_for_updates)
            self.auto_update.blockSignals(False)
            self.paths.set_watch_paths(config.watch_paths)
            self.backend.setCurrentText(config.backend)
            self.concurrency.setValue(config.concurrency)

        def _config_from_ui(self) -> AppConfig:
            config = load_config(self.config_path)
            config.server_url = normalize_server_url(config.server_url)
            config.watch_paths = self.paths.watch_paths()
            config.backend = self.backend.currentText()
            config.concurrency = self.concurrency.value()
            return config

        def _save(self) -> None:
            config = self._config_from_ui()
            save_config(config, self.config_path)
            self.status.setText(f"Saved {self.config_path}")

        def _add_folder(self) -> None:
            folder = QFileDialog.getExistingDirectory(self, "Add Watch Folder")
            if not folder:
                return
            self.paths.add_watch_paths([folder])

        def _trash_remote_watch_assets(self) -> None:
            try:
                self._save()
                config = load_config(self.config_path)
                if not config.watch_paths:
                    QMessageBox.information(self, "No Watch Folders", "No watch folders are configured.")
                    return
                credentials = resolve_credentials(config.auth_email)
                backend = create_backend(
                    "api",
                    server_url=config.normalized_server_url,
                    credentials=credentials,
                )
                state = StateStore(config.resolved_state_db)
                try:
                    candidates = self._scan_trash_candidates(config, state)
                    candidates_by_id: dict[str, list[UploadCandidate]] = {}
                    for candidate in candidates:
                        candidates_by_id.setdefault(candidate.local_id, []).append(candidate)
                    asset_ids = set(state.remote_asset_ids_for_watch_paths(config.watch_paths))
                    for batch in _chunks(candidates, 100):
                        for decision in backend.preflight(batch).values():
                            if decision.asset_id and not decision.is_trashed:
                                asset_ids.add(decision.asset_id)
                                for candidate in candidates_by_id.get(decision.local_id, []):
                                    state.complete(
                                        candidate,
                                        UploadResult(
                                            FileStatus.DUPLICATE,
                                            asset_id=decision.asset_id,
                                            message="duplicate",
                                        ),
                                    )

                    if not asset_ids:
                        QMessageBox.information(
                            self,
                            "No Remote Assets",
                            "No matching remote Immich assets were found for the files in the watch folders.",
                        )
                        return

                    count = len(asset_ids)
                    answer = QMessageBox.question(
                        self,
                        "Move Remote Assets to Trash",
                        (
                            f"Move {count} matching Immich asset(s) to trash?\n\n"
                            "Local files in the watch folders will not be changed."
                        ),
                    )
                    if answer != QMessageBox.StandardButton.Yes:
                        return

                    moved = backend.trash_assets(sorted(asset_ids))
                    state.mark_remote_trashed(asset_ids)
                finally:
                    state.close()
            except Exception as exc:
                QMessageBox.critical(self, "Remote Trash Failed", str(exc))
                return

            self.status.setText(f"Moved {moved} remote asset(s) to Immich trash")
            self._refresh_status_tabs()

        def _retry_failed(self) -> None:
            try:
                config = load_config(self.config_path)
                state = StateStore(config.resolved_state_db)
            except Exception as exc:
                QMessageBox.critical(self, "Retry Failed Uploads", str(exc))
                return

            try:
                failed = state.records_by_status().get(FileStatus.FAILED, [])
                if not failed:
                    self.status.setText("No failed items to retry.")
                    return

                total = sum(record.size for record in failed)
                confirm = QMessageBox(self)
                confirm.setIcon(QMessageBox.Icon.Question)
                confirm.setWindowTitle("Retry Failed Uploads")
                confirm.setText(f"Queue {len(failed)} failed item(s) for another attempt?")
                confirm.setInformativeText(
                    f"{_format_size(total)} will be re-sent from the start — Immich has no "
                    "resumable upload — and attempt counts will be cleared."
                )
                confirm.setDetailedText("\n".join(_retry_summary_lines(failed)))
                confirm.setStandardButtons(
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel
                )
                confirm.setDefaultButton(QMessageBox.StandardButton.Yes)
                if confirm.exec() != QMessageBox.StandardButton.Yes:
                    return

                requeued = state.retry_failed()
            except Exception as exc:
                QMessageBox.critical(self, "Retry Failed Uploads", str(exc))
                return
            finally:
                state.close()

            self._refresh_status_tabs()
            running = " Sync is running and will pick them up." if self.worker is not None else ""
            self.status.setText(f"Requeued {requeued} failed item(s).{running}")

        def _reset(self) -> None:
            if self.worker is not None:
                QMessageBox.information(
                    self,
                    "Sync Running",
                    "Stop the current sync before resetting.",
                )
                return

            confirm = QMessageBox(self)
            confirm.setIcon(QMessageBox.Icon.Warning)
            confirm.setWindowTitle("Reset Immich Sync Helper")
            confirm.setText("Clear saved settings and local sync history?")
            confirm.setInformativeText("Local files and Immich assets will not be changed.")
            keep_credentials = QCheckBox("Keep Immich URL and stored credentials")
            confirm.setCheckBox(keep_credentials)
            confirm.setStandardButtons(
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel
            )
            confirm.setDefaultButton(QMessageBox.StandardButton.Cancel)
            if confirm.exec() != QMessageBox.StandardButton.Yes:
                return

            try:
                cleared = reset_app_state(
                    self.config_path,
                    clear_credentials=not keep_credentials.isChecked(),
                )
            except Exception as exc:
                QMessageBox.critical(self, "Reset Failed", str(exc))
                return

            self._load()
            self._refresh_status_tabs()
            credentials_status = " Credentials kept." if keep_credentials.isChecked() else ""
            self.status.setText(
                f"Reset complete. Cleared {cleared} local sync record(s).{credentials_status}"
            )

        def _scan_trash_candidates(
            self,
            config: AppConfig,
            state: StateStore,
        ) -> list[UploadCandidate]:
            candidates: list[UploadCandidate] = []
            for snapshot in scan_roots(config):
                state.upsert_snapshot(snapshot)
                candidates.append(
                    UploadCandidate(
                        local_id=snapshot.sha1,
                        path=snapshot.path,
                        filename=snapshot.path.name,
                        size=snapshot.size,
                        mtime_ns=snapshot.mtime_ns,
                        ctime_ns=snapshot.ctime_ns,
                        sha1=snapshot.sha1,
                    )
                )
            return candidates

        def _ensure_auth_ready(self) -> None:
            try:
                config = load_config(self.config_path)
                if not config.normalized_server_url:
                    self._open_auth_dialog("Configure Immich authentication before syncing.")
                    return
                credentials = resolve_credentials(config.auth_email)
                if not credentials.has_api_key and not credentials.has_password_login:
                    self._open_auth_dialog("Configure Immich authentication before syncing.")
                    return
                backend = create_backend(
                    config.backend,
                    server_url=config.normalized_server_url,
                    credentials=credentials,
                )
                self.status.setText(backend.check_connection())
            except Exception as exc:
                self._open_auth_dialog(f"Immich authentication failed: {exc}")

        def _open_auth_dialog(self, message: str = "") -> None:
            dialog = AuthDialog(self.config_path, message=message, parent=self)
            if dialog.exec() == QDialog.DialogCode.Accepted:
                self.status.setText(dialog.connection_status or "Connection saved")
                return

            config = load_config(self.config_path)
            credentials = resolve_credentials(config.auth_email)
            if not config.normalized_server_url or (
                not credentials.has_api_key and not credentials.has_password_login
            ):
                self.status.setText("Authentication required")

        def _start(self) -> None:
            if self._background_service_running():
                QMessageBox.information(
                    self,
                    "Background Sync Running",
                    "The start-at-login service is already syncing these folders, and "
                    "this window shows its progress. Turn off \"Start at login\" to "
                    "sync from this window instead.",
                )
                return
            try:
                self._save()
                self._require_auth_configured()
            except Exception as exc:
                QMessageBox.critical(self, "Save Failed", str(exc))
                return
            self.worker_thread = QThread(self)
            self.worker = SyncWorker(self.config_path)
            self.worker.moveToThread(self.worker_thread)
            self.worker_thread.started.connect(self.worker.run)
            self.worker.progress.connect(self._on_progress)
            self.worker.status.connect(self.status.setText)
            self.worker.failed.connect(self._on_worker_failed)
            self.worker.finished.connect(self.worker_thread.quit)
            self.worker.finished.connect(self.worker.deleteLater)
            self.worker_thread.finished.connect(self.worker_thread.deleteLater)
            self.worker_thread.finished.connect(self._worker_done)
            self.worker_thread.start()
            self.start.setEnabled(False)
            self.reset.setEnabled(False)
            self.pause.setEnabled(True)
            self.stop.setEnabled(True)
            self.status.setText("Starting")

        def _require_auth_configured(self) -> None:
            config = load_config(self.config_path)
            credentials = resolve_credentials(config.auth_email)
            if not config.normalized_server_url:
                raise ValueError("Immich authentication is not configured")
            if not credentials.has_api_key and not credentials.has_password_login:
                raise ValueError("Immich authentication is not configured")

        def _pause(self) -> None:
            if self.worker is None:
                return
            paused = self.pause.text() == "Pause"
            self.worker.set_paused(paused)
            self.pause.setText("Resume" if paused else "Pause")

        def _stop(self) -> None:
            if self.worker is not None:
                self.worker.stop()
            self.status.setText("Stopping")

        def _worker_done(self) -> None:
            self.worker = None
            self.worker_thread = None
            self._upload_progress.clear()
            self.start.setEnabled(True)
            self.reset.setEnabled(True)
            self.pause.setEnabled(False)
            self.pause.setText("Pause")
            self.stop.setEnabled(False)
            self.status.setText("Stopped")

        def _on_worker_failed(self, message: str) -> None:
            if _looks_like_auth_failure(message):
                self._open_auth_dialog(f"Immich authentication failed: {message}")
                return
            QMessageBox.critical(self, "Sync Failed", message)

        def _on_progress(self, event: str, message: str) -> None:
            if event == "progress":
                self._on_upload_progress(message)
                return
            self.status.setText(f"{event}: {message}" if message else event)
            self._refresh_status_tabs()

        def _on_upload_progress(self, message: str) -> None:
            path, _, rest = message.partition("\t")
            sent_text, _, total_text = rest.partition("\t")
            try:
                sent, total = int(sent_text), int(total_text)
            except ValueError:
                return
            self._upload_progress[path] = (sent, total)
            self._update_progress_row(path, sent, total)

        def _update_progress_row(self, path: str, sent: int, total: int) -> None:
            table = self.status_tables.get(FileStatus.UPLOADING)
            if table is None:
                return
            percent = int(sent * 100 / total) if total else 0
            for row_number in range(table.rowCount()):
                item = table.item(row_number, 0)
                if item is not None and item.text() == path:
                    table.setItem(row_number, 3, QTableWidgetItem(f"Uploading ({percent}%)"))
                    return

        def _refresh_status_tabs(self) -> None:
            try:
                config = load_config(self.config_path)
                state = StateStore(config.resolved_state_db)
                try:
                    rows_by_status = state.records_by_status()
                finally:
                    state.close()
            except Exception:
                return
            uploading_paths = {str(record.path) for record in rows_by_status.get(FileStatus.UPLOADING, [])}
            self._upload_progress = {
                path: progress
                for path, progress in self._upload_progress.items()
                if path in uploading_paths
            }
            self.retry_failed.setEnabled(bool(rows_by_status.get(FileStatus.FAILED)))
            for index, status in enumerate(STATUS_TAB_ORDER):
                rows = rows_by_status.get(status, [])
                self.status_tabs.setTabText(index, _status_tab_label(status, len(rows)))
                self._refresh_status_table(self.status_tables[status], rows)

        def _refresh_status_table(self, table: QTableWidget, rows: list[QueueRecord]) -> None:
            table.setUpdatesEnabled(False)
            try:
                table.setRowCount(len(rows))
                for row_number, record in enumerate(rows):
                    status_text = _record_status_text(record)
                    if record.status == FileStatus.UPLOADING:
                        progress = self._upload_progress.get(str(record.path))
                        if progress:
                            sent, total = progress
                            percent = int(sent * 100 / total) if total else 0
                            status_text = f"Uploading ({percent}%)"
                    values = [
                        str(record.path),
                        str(record.attempts),
                        record.remote_asset_id or "",
                        status_text,
                    ]
                    for column, value in enumerate(values):
                        table.setItem(row_number, column, QTableWidgetItem(value))
            finally:
                table.setUpdatesEnabled(True)

        def closeEvent(self, event) -> None:  # noqa: ANN001, N802
            self._stop()
            super().closeEvent(event)

    from immich_sync_helper.gui.single_instance import (
        ActivationServer,
        bring_to_front,
        request_activation,
    )

    app = QApplication([])
    if request_activation(config_path):
        # Already open for this config: that window comes forward instead.
        print("Immich Sync Helper is already open; bringing its window to the front.")
        return 0
    window = MainWindow(config_path)
    activation = ActivationServer(config_path, lambda: bring_to_front(window))
    window.show()
    try:
        return app.exec()
    finally:
        activation.close()


def reset_app_state(config_path: Path, *, clear_credentials: bool = True) -> int:
    try:
        previous = load_config(config_path)
    except Exception:
        previous = AppConfig()

    state = StateStore(previous.resolved_state_db)
    try:
        cleared = state.clear()
    finally:
        state.close()

    if clear_credentials:
        delete_api_key()
        delete_account_password(previous.auth_email)
        next_config = AppConfig(state_db=previous.state_db)
    else:
        next_config = AppConfig(
            server_url=previous.server_url,
            auth_email=previous.auth_email,
            state_db=previous.state_db,
        )
    save_config(next_config, config_path)
    return cleared


def _looks_like_auth_failure(message: str) -> bool:
    lowered = message.lower()
    markers = [
        "auth",
        "credential",
        "api key",
        "access token",
        "401",
        "403",
        "unauthorized",
        "forbidden",
    ]
    return any(marker in lowered for marker in markers)


def _status_tab_label(status: FileStatus, count: int) -> str:
    label = STATUS_TAB_LABELS.get(status, status.value.replace("_", " ").title())
    return f"{label} ({count})"


def _record_status_text(record: QueueRecord) -> str:
    label = STATUS_TAB_LABELS.get(record.status, record.status.value.replace("_", " ").title())
    detail = (record.last_error or "").strip()
    if not detail or detail.lower() == label.lower() or detail.lower() == record.status.value.lower():
        return label
    return f"{label}: {detail}"


def _format_size(count: int) -> str:
    value = float(max(0, count))
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} GB"


def _retry_summary_lines(records: list[QueueRecord], limit: int = 20) -> list[str]:
    lines = [
        f"{_format_size(record.size)}\t{record.path.name}\t{(record.last_error or '').strip()}"
        for record in sorted(records, key=lambda record: record.size, reverse=True)[:limit]
    ]
    if len(records) > limit:
        lines.append(f"... and {len(records) - limit} more")
    return lines


def _mime_has_local_directory(mime_data) -> bool:  # noqa: ANN001
    return bool(_folders_from_mime(mime_data))


def _folders_from_mime(mime_data) -> list[str]:  # noqa: ANN001
    if not mime_data.hasUrls():
        return []

    folders: list[str] = []
    for url in mime_data.urls():
        if not url.isLocalFile():
            continue
        path = normalize_watch_path(url.toLocalFile())
        if path and Path(path).is_dir():
            folders.append(path)
    return folders


def _chunks(values: list, size: int):
    for index in range(0, len(values), size):
        yield values[index : index + size]
