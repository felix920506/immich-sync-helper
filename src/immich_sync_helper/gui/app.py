from __future__ import annotations

import threading
from pathlib import Path

from immich_sync_helper.backends import create_backend
from immich_sync_helper.config import (
    AppConfig,
    load_config,
    normalize_server_url,
    resolve_setup_server_url,
    save_config,
)
from immich_sync_helper.credentials import (
    delete_account_password,
    delete_api_key,
    resolve_credentials,
    set_account_password,
    set_api_key,
)
from immich_sync_helper.logging_setup import configure_logging
from immich_sync_helper.state import StateStore
from immich_sync_helper.sync import SyncEngine
from immich_sync_helper.watcher import FolderWatcher


def run_gui(config_path: Path) -> int:
    try:
        from PySide6.QtCore import QObject, QThread, QTimer, Signal, Slot
        from PySide6.QtWidgets import (
            QApplication,
            QComboBox,
            QFileDialog,
            QFormLayout,
            QHBoxLayout,
            QLabel,
            QLineEdit,
            QMainWindow,
            QMessageBox,
            QPushButton,
            QSpinBox,
            QTableWidget,
            QTableWidgetItem,
            QTextEdit,
            QVBoxLayout,
            QWidget,
        )
    except ImportError as exc:
        raise RuntimeError("Install the GUI extra first: pip install 'immich-sync-helper[gui]'") from exc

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
            try:
                config = load_config(self.config_path)
                configure_logging(config.log_level)
                backend = create_backend(
                    config.backend,
                    server_url=config.normalized_server_url,
                    credentials=resolve_credentials(config.auth_email),
                )
                state = StateStore(config.resolved_state_db)
                engine = SyncEngine(config, state, backend, progress=self.progress.emit)
                engine.set_paused(self.paused)
                self.status.emit(backend.check_connection())
                engine.initial_scan()
                watcher = FolderWatcher(config, engine.enqueue_path)
                watcher.start()
                while not self.stop_event.is_set():
                    engine.set_paused(self.paused)
                    processed = engine.tick()
                    if processed == 0:
                        self.stop_event.wait(0.5)
            except Exception as exc:
                self.failed.emit(str(exc))
            finally:
                if watcher is not None:
                    watcher.stop()
                if state is not None:
                    state.close()
                self.finished.emit()

        @Slot()
        def stop(self) -> None:
            self.stop_event.set()

        @Slot(bool)
        def set_paused(self, paused: bool) -> None:
            self.paused = paused

    class MainWindow(QMainWindow):
        def __init__(self, path: Path):
            super().__init__()
            self.config_path = path
            self.worker_thread: QThread | None = None
            self.worker: SyncWorker | None = None
            self.setWindowTitle("Immich Sync Helper")
            self.resize(920, 640)
            self._build_ui()
            self._load()
            self.refresh_timer = QTimer(self)
            self.refresh_timer.timeout.connect(self._refresh_recent)
            self.refresh_timer.start(2000)

        def _build_ui(self) -> None:
            root = QWidget()
            layout = QVBoxLayout(root)

            form = QFormLayout()
            self.server_url = QLineEdit()
            self.api_key = QLineEdit()
            self.api_key.setEchoMode(QLineEdit.Password)
            self.auth_email = QLineEdit()
            self.auth_password = QLineEdit()
            self.auth_password.setEchoMode(QLineEdit.Password)
            self.paths = QTextEdit()
            self.paths.setFixedHeight(84)
            self.backend = QComboBox()
            self.backend.addItems(["api", "cli"])
            self.concurrency = QSpinBox()
            self.concurrency.setRange(1, 32)
            self.concurrency.setValue(4)
            form.addRow("Immich URL", self.server_url)
            form.addRow("API key", self.api_key)
            form.addRow("Account email", self.auth_email)
            form.addRow("Account password", self.auth_password)
            form.addRow("Watch folders", self.paths)
            form.addRow("Backend", self.backend)
            form.addRow("Concurrency", self.concurrency)
            layout.addLayout(form)

            buttons = QHBoxLayout()
            self.add_folder = QPushButton("Add Folder")
            self.save = QPushButton("Save")
            self.test = QPushButton("Test")
            self.start = QPushButton("Start")
            self.pause = QPushButton("Pause")
            self.stop = QPushButton("Stop")
            self.pause.setEnabled(False)
            self.stop.setEnabled(False)
            for button in [self.add_folder, self.save, self.test, self.start, self.pause, self.stop]:
                buttons.addWidget(button)
            layout.addLayout(buttons)

            self.status = QLabel("Idle")
            layout.addWidget(self.status)

            self.table = QTableWidget(0, 5)
            self.table.setHorizontalHeaderLabels(["Status", "File", "Attempts", "Remote ID", "Error"])
            self.table.horizontalHeader().setStretchLastSection(True)
            layout.addWidget(self.table, stretch=1)
            self.setCentralWidget(root)

            self.add_folder.clicked.connect(self._add_folder)
            self.save.clicked.connect(self._save)
            self.test.clicked.connect(self._test)
            self.start.clicked.connect(self._start)
            self.pause.clicked.connect(self._pause)
            self.stop.clicked.connect(self._stop)

        def _load(self) -> None:
            config = load_config(self.config_path)
            self.server_url.setText(config.server_url)
            self.auth_email.setText(config.auth_email)
            self.paths.setPlainText("\n".join(config.watch_paths))
            self.backend.setCurrentText(config.backend)
            self.concurrency.setValue(config.concurrency)

        def _config_from_ui(self, *, resolve_url: bool) -> AppConfig:
            config = load_config(self.config_path)
            raw_url = self.server_url.text()
            config.server_url = (
                resolve_setup_server_url(raw_url) if resolve_url else normalize_server_url(raw_url)
            )
            config.auth_email = self.auth_email.text().strip()
            config.watch_paths = [
                line.strip()
                for line in self.paths.toPlainText().splitlines()
                if line.strip()
            ]
            config.backend = self.backend.currentText()
            config.concurrency = self.concurrency.value()
            return config

        def _save(self, *, resolve_url: bool = True) -> None:
            config = self._config_from_ui(resolve_url=resolve_url)
            save_config(config, self.config_path)
            self.server_url.setText(config.server_url)
            if self.api_key.text().strip():
                set_api_key(self.api_key.text().strip())
                delete_account_password(config.auth_email)
            elif config.auth_email and self.auth_password.text().strip():
                delete_api_key()
                set_account_password(config.auth_email, self.auth_password.text().strip())
            self.status.setText(f"Saved {self.config_path}")

        def _add_folder(self) -> None:
            folder = QFileDialog.getExistingDirectory(self, "Add Watch Folder")
            if not folder:
                return
            existing = self.paths.toPlainText().splitlines()
            existing.append(folder)
            self.paths.setPlainText("\n".join(line for line in existing if line.strip()))

        def _test(self) -> None:
            try:
                self._save(resolve_url=True)
                config = load_config(self.config_path)
                backend = create_backend(
                    config.backend,
                    server_url=config.normalized_server_url,
                    credentials=resolve_credentials(config.auth_email),
                )
                self.status.setText(backend.check_connection())
            except Exception as exc:
                QMessageBox.critical(self, "Connection Failed", str(exc))

        def _start(self) -> None:
            try:
                self._save(resolve_url=False)
            except Exception as exc:
                QMessageBox.critical(self, "Save Failed", str(exc))
                return
            self.worker_thread = QThread(self)
            self.worker = SyncWorker(self.config_path)
            self.worker.moveToThread(self.worker_thread)
            self.worker_thread.started.connect(self.worker.run)
            self.worker.progress.connect(self._on_progress)
            self.worker.status.connect(self.status.setText)
            self.worker.failed.connect(lambda message: QMessageBox.critical(self, "Sync Failed", message))
            self.worker.finished.connect(self.worker_thread.quit)
            self.worker.finished.connect(self.worker.deleteLater)
            self.worker_thread.finished.connect(self.worker_thread.deleteLater)
            self.worker_thread.finished.connect(self._worker_done)
            self.worker_thread.start()
            self.start.setEnabled(False)
            self.pause.setEnabled(True)
            self.stop.setEnabled(True)
            self.status.setText("Starting")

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
            self.start.setEnabled(True)
            self.pause.setEnabled(False)
            self.pause.setText("Pause")
            self.stop.setEnabled(False)
            self.status.setText("Stopped")

        def _on_progress(self, event: str, message: str) -> None:
            self.status.setText(f"{event}: {message}" if message else event)
            self._refresh_recent()

        def _refresh_recent(self) -> None:
            try:
                config = load_config(self.config_path)
                state = StateStore(config.resolved_state_db)
                rows = state.recent(50)
                state.close()
            except Exception:
                return
            self.table.setRowCount(len(rows))
            for row_number, record in enumerate(rows):
                values = [
                    record.status.value,
                    str(record.path),
                    str(record.attempts),
                    record.remote_asset_id or "",
                    record.last_error or "",
                ]
                for column, value in enumerate(values):
                    self.table.setItem(row_number, column, QTableWidgetItem(value))

        def closeEvent(self, event) -> None:  # noqa: ANN001, N802
            self._stop()
            super().closeEvent(event)

    app = QApplication([])
    window = MainWindow(config_path)
    window.show()
    return app.exec()
