from __future__ import annotations

import sys
import threading
from pathlib import Path
from urllib.parse import urlsplit

from immich_sync_helper.backends import create_backend
from immich_sync_helper.config import (
    AppConfig,
    load_config,
    normalize_server_url,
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
from immich_sync_helper.lock import (
    SyncLock,
    is_locked,
    is_pause_requested,
    lock_path_for,
    request_pause,
)
from immich_sync_helper.logging_setup import configure_logging
from immich_sync_helper.models import FileStatus, QueueRecord, UploadCandidate, UploadResult
from immich_sync_helper.paths import default_log_path
from immich_sync_helper.scanner import scan_roots
from immich_sync_helper import control
from immich_sync_helper.service import ServiceManager, service_manager, tray_autostart_manager, tray_available
from immich_sync_helper.state import StateStore
from immich_sync_helper.sync import SyncEngine
from immich_sync_helper.version import current_version
from immich_sync_helper.watcher import FolderWatcher


def _optional_service_manager() -> ServiceManager | None:
    try:
        return service_manager()
    except RuntimeError:
        return None


def _optional_tray_manager() -> ServiceManager | None:
    try:
        return tray_autostart_manager()
    except RuntimeError:
        return None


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

# Filters on the Files page: (label, statuses shown; None means everything).
FILE_FILTERS: list[tuple[str, frozenset[FileStatus] | None]] = [
    ("All", None),
    ("Queued", frozenset({FileStatus.PENDING})),
    ("Uploading", frozenset({FileStatus.UPLOADING})),
    ("Failed", frozenset({FileStatus.FAILED})),
    ("Uploaded", frozenset({FileStatus.UPLOADED})),
    ("Already in Immich", frozenset({FileStatus.DUPLICATE})),
    ("Skipped", frozenset({FileStatus.UNSUPPORTED, FileStatus.SKIPPED, FileStatus.REMOTE_TRASHED})),
]

# Row order of the "All" filter: what needs attention first.
ALL_FILES_ORDER = [
    FileStatus.UPLOADING,
    FileStatus.FAILED,
    FileStatus.PENDING,
    FileStatus.UPLOADED,
    FileStatus.DUPLICATE,
    FileStatus.REMOTE_TRASHED,
    FileStatus.UNSUPPORTED,
    FileStatus.SKIPPED,
]

PAGE_OVERVIEW, PAGE_FILES, PAGE_FOLDERS, PAGE_SETTINGS = range(4)
FEED_LIMIT = 200


def run_gui(config_path: Path) -> int:
    try:
        from PySide6.QtCore import QObject, QSettings, QSize, Qt, QThread, QTimer, QUrl, Signal, Slot
        from PySide6.QtGui import QAction, QDesktopServices, QGuiApplication, QKeySequence, QShortcut
        from PySide6.QtWidgets import (
            QAbstractItemView,
            QApplication,
            QButtonGroup,
            QCheckBox,
            QComboBox,
            QDialog,
            QFileDialog,
            QFrame,
            QGridLayout,
            QHBoxLayout,
            QHeaderView,
            QLabel,
            QLineEdit,
            QListWidget,
            QListWidgetItem,
            QMainWindow,
            QMenu,
            QMessageBox,
            QProgressBar,
            QPushButton,
            QScrollArea,
            QSpinBox,
            QStackedWidget,
            QSystemTrayIcon,
            QTableView,
            QVBoxLayout,
            QWidget,
        )
    except ImportError as exc:
        raise RuntimeError("Install the GUI extra first: pip install 'immich-sync-helper[gui]'") from exc

    from immich_sync_helper.gui import theme
    from immich_sync_helper.gui.tray import web_url
    from immich_sync_helper.gui.updates import UpdateController
    from immich_sync_helper.gui.widgets import (
        COL_ATTEMPTS,
        COL_FOLDER,
        COL_NAME,
        COL_REMOTE,
        COL_SIZE,
        COL_STATUS,
        RECORD_ROLE,
        ElidedLabel,
        EmptyState,
        FileFilterProxy,
        FileTableModel,
        FolderList,
        StatCard,
        StatusDelegate,
        StatusDot,
        ToggleSwitch,
        UploadRow,
        card,
        divider,
        label,
        setting_row,
    )

    def primary(text: str) -> QPushButton:
        button = QPushButton(text)
        button.setObjectName("Primary")
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        return button

    def button(text: str, name: str = "") -> QPushButton:
        widget = QPushButton(text)
        if name:
            widget.setObjectName(name)
        widget.setCursor(Qt.CursorShape.PointingHandCursor)
        return widget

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

    # ------------------------------------------------------------------ auth

    class AuthDialog(QDialog):
        _validated = Signal(object, object, str)
        _validation_failed = Signal(str)

        def __init__(self, path: Path, *, message: str = "", parent=None):
            super().__init__(parent)
            self.config_path = path
            self.connection_status = ""
            self.setWindowTitle("Connect to Immich")
            self.setMinimumWidth(480)
            self._validated.connect(self._on_validated)
            self._validation_failed.connect(self._on_validation_failed)
            self._build_ui(message)
            self._load()

        def _build_ui(self, message: str) -> None:
            layout = QVBoxLayout(self)
            layout.setContentsMargins(28, 24, 28, 22)
            layout.setSpacing(14)

            header = QHBoxLayout()
            header.setSpacing(14)
            logo = QLabel()
            logo.setPixmap(theme.app_icon().pixmap(44, 44))
            header.addWidget(logo, alignment=Qt.AlignmentFlag.AlignTop)
            heading = QVBoxLayout()
            heading.setSpacing(2)
            heading.addWidget(label("Connect to Immich", "PageTitle"))
            heading.addWidget(
                label("Photos and videos from your folders are uploaded to this server.", "Muted", wrap=True)
            )
            header.addLayout(heading, stretch=1)
            layout.addLayout(header)

            self.message = label(message, "Banner", wrap=True)
            self.message.setVisible(bool(message))
            layout.addWidget(self.message)

            self.server_url = QLineEdit()
            self.server_url.setPlaceholderText("https://photos.example.com")
            layout.addLayout(self._field("Server address", self.server_url))

            method = QHBoxLayout()
            method.setSpacing(0)
            self.use_api_key = button("API key", "Segment")
            self.use_password = button("Email and password", "Segment")
            for segment in (self.use_api_key, self.use_password):
                segment.setCheckable(True)
                method.addWidget(segment)
            self.use_api_key.setStyleSheet("border-top-left-radius: 8px; border-bottom-left-radius: 8px;")
            self.use_password.setStyleSheet(
                "border-top-right-radius: 8px; border-bottom-right-radius: 8px; border-left: none;"
            )
            self.method_group = QButtonGroup(self)
            self.method_group.setExclusive(True)
            self.method_group.addButton(self.use_api_key)
            self.method_group.addButton(self.use_password)
            method.addStretch(1)
            layout.addLayout(self._field("Sign in with", method))

            self.api_key_box = QWidget()
            api_layout = QVBoxLayout(self.api_key_box)
            api_layout.setContentsMargins(0, 0, 0, 0)
            self.api_key = QLineEdit()
            self.api_key.setEchoMode(QLineEdit.EchoMode.Password)
            self.api_key.setPlaceholderText("Paste your API key")
            self.api_key_hint = label("", "Hint", wrap=True)
            self.api_key_hint.setOpenExternalLinks(True)
            self.api_key_hint.setTextFormat(Qt.TextFormat.RichText)
            api_layout.addLayout(self._field("API key", self.api_key))
            api_layout.addWidget(self.api_key_hint)
            layout.addWidget(self.api_key_box)

            self.password_box = QWidget()
            password_layout = QVBoxLayout(self.password_box)
            password_layout.setContentsMargins(0, 0, 0, 0)
            password_layout.setSpacing(14)
            self.auth_email = QLineEdit()
            self.auth_email.setPlaceholderText("you@example.com")
            self.auth_password = QLineEdit()
            self.auth_password.setEchoMode(QLineEdit.EchoMode.Password)
            password_layout.addLayout(self._field("Email", self.auth_email))
            password_layout.addLayout(self._field("Password", self.auth_password))
            layout.addWidget(self.password_box)

            layout.addWidget(label("Credentials are kept in your system keychain.", "Hint"))

            self.status = label("", "Error", wrap=True)
            self.status.setVisible(False)
            layout.addWidget(self.status)

            layout.addStretch(1)
            buttons = QHBoxLayout()
            buttons.addStretch(1)
            self.cancel = button("Cancel")
            self.connect_button = primary("Connect")
            self.connect_button.setDefault(True)
            self.connect_button.setAutoDefault(True)
            buttons.addWidget(self.cancel)
            buttons.addWidget(self.connect_button)
            layout.addLayout(buttons)

            self.cancel.clicked.connect(self.reject)
            self.connect_button.clicked.connect(self._save_and_validate)
            self.method_group.buttonToggled.connect(lambda *_: self._update_method_fields())
            self.server_url.textChanged.connect(self._update_api_key_hint)

        @staticmethod
        def _field(title: str, control) -> QVBoxLayout:  # noqa: ANN001
            box = QVBoxLayout()
            box.setSpacing(6)
            caption = label(title)
            caption.setStyleSheet("font-weight: 600;")
            box.addWidget(caption)
            if isinstance(control, QWidget):
                box.addWidget(control)
            else:
                box.addLayout(control)
            return box

        def _load(self) -> None:
            config = load_config(self.config_path)
            self.server_url.setText(web_url(config) if config.server_url else "")
            if config.auth_email:
                self.use_password.setChecked(True)
                self.auth_email.setText(config.auth_email)
                if get_account_password(config.auth_email):
                    self.auth_password.setPlaceholderText("Saved — leave blank to keep it")
            else:
                self.use_api_key.setChecked(True)
                if config.server_url and get_api_key():
                    self.api_key.setPlaceholderText("Saved — leave blank to keep it")
            self._update_method_fields()
            self._update_api_key_hint()

        def _uses_api_key(self) -> bool:
            return self.use_api_key.isChecked()

        def _update_method_fields(self) -> None:
            use_api_key = self._uses_api_key()
            self.api_key_box.setVisible(use_api_key)
            self.password_box.setVisible(not use_api_key)
            self.adjustSize()

        def _update_api_key_hint(self) -> None:
            text = self.server_url.text().strip()
            where = "Account Settings → API Keys"
            try:
                base = web_url(AppConfig(server_url=normalize_server_url(text))) if text else ""
            except ValueError:
                base = ""
            if base:
                link = f"{base}/user-settings?isOpen=api-keys"
                where = f'<a href="{link}">{where}</a>'
            self.api_key_hint.setText(
                f"Create a key in Immich under {where}. It needs permission to upload "
                "and to view and trash assets."
            )

        def _save_and_validate(self) -> None:
            inputs = {
                "url": self.server_url.text(),
                "api_key": self.api_key.text().strip(),
                "email": self.auth_email.text().strip(),
                "password": self.auth_password.text(),
                "use_api_key": self._uses_api_key(),
            }
            self.status.setVisible(False)
            self._set_busy(True)

            def work() -> None:
                try:
                    config, credentials = self._candidate_config(inputs)
                    backend = create_backend(
                        config.backend,
                        server_url=config.normalized_server_url,
                        credentials=credentials,
                    )
                    status = backend.check_connection()
                except Exception as exc:  # noqa: BLE001
                    self._validation_failed.emit(str(exc))
                else:
                    self._validated.emit(config, credentials, status)

            threading.Thread(target=work, name="auth-check", daemon=True).start()

        def _set_busy(self, busy: bool) -> None:
            self.connect_button.setEnabled(not busy)
            self.connect_button.setText("Connecting…" if busy else "Connect")
            for widget in (self.server_url, self.api_key, self.auth_email, self.auth_password):
                widget.setEnabled(not busy)

        def _on_validation_failed(self, message: str) -> None:
            self._set_busy(False)
            self.status.setText(message)
            self.status.setVisible(True)

        def _on_validated(self, config: AppConfig, credentials: ResolvedCredentials, status: str) -> None:
            try:
                previous = load_config(self.config_path)
                save_config(config, self.config_path)
                self._store_credentials(previous, config, credentials)
            except Exception as exc:  # noqa: BLE001
                self._on_validation_failed(str(exc))
                return
            self.connection_status = status
            self.accept()

        def _candidate_config(self, inputs: dict) -> tuple[AppConfig, ResolvedCredentials]:
            config = load_config(self.config_path)
            if not inputs["url"].strip():
                raise ValueError("Enter the address of your Immich server.")
            config.server_url = resolve_setup_server_url(inputs["url"])

            if inputs["use_api_key"]:
                api_key = inputs["api_key"] or get_api_key()
                if not api_key:
                    raise ValueError("Enter an API key.")
                config.auth_email = ""
                return config, ResolvedCredentials(api_key=api_key)

            email = inputs["email"]
            if not email:
                raise ValueError("Enter the email address of your Immich account.")
            password = inputs["password"] or get_account_password(email)
            if not password:
                raise ValueError("Enter your Immich password.")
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

    # ------------------------------------------------------------------ main window

    class NavButton(QPushButton):
        def __init__(self, text: str, icon_name: str):
            super().__init__(text)
            self.setObjectName("NavButton")
            self.setCheckable(True)
            self.setCursor(Qt.CursorShape.PointingHandCursor)
            self.icon_name = icon_name
            row = QHBoxLayout(self)
            row.setContentsMargins(0, 0, 10, 0)
            row.addStretch(1)
            self.badge = label("", "NavBadge")
            self.badge.setFixedHeight(18)
            self.badge.setVisible(False)
            row.addWidget(self.badge)

        def set_badge(self, count: int) -> None:
            self.badge.setText(str(count))
            self.badge.setVisible(count > 0)

        def restyle(self) -> None:
            p = theme.current()
            self.setIcon(theme.icon(self.icon_name, p.text if self.isChecked() else p.muted, 18))

    class MainWindow(QMainWindow):
        _task_finished = Signal(object, object, str)

        def __init__(self, path: Path, palette_theme):  # noqa: ANN001
            super().__init__()
            self.config_path = path
            self.theme = palette_theme
            self.worker_thread: QThread | None = None
            self.worker: SyncWorker | None = None
            self._upload_progress: dict[str, tuple[int, int]] = {}
            self._upload_rows: dict[str, UploadRow] = {}
            self._counts: dict[FileStatus, int] = {}
            self._batch: tuple[int | None, int] = (None, 0)  # (queued last poll, done since queue filled)
            self._auth_configured = False
            self._stopping = False
            self._force_close = False
            self._task_running = False
            self._after_worker = None
            self._last_sync_status: control.ComponentStatus | None = None
            self._settings = QSettings("Immich Sync Helper", "Immich Sync Helper")
            self.setWindowTitle("Immich Sync Helper")
            self.setWindowIcon(theme.app_icon())
            self.setMinimumSize(860, 580)
            self.resize(1040, 700)
            self._build_ui()
            self._restore_geometry()
            self._load()
            self.theme.changed.connect(self._restyle)
            self._task_finished.connect(self._on_task_finished)
            self._restyle()
            self.refresh_timer = QTimer(self)
            self.refresh_timer.timeout.connect(self._refresh_status_tabs)
            self.refresh_timer.start(2000)
            self._refresh_status_tabs()
            QTimer.singleShot(0, self._ensure_auth_ready)
            if load_config(path).check_for_updates:
                QTimer.singleShot(3000, lambda: self.updates.check(interactive=False))

        # -------------------------------------------------------------- layout

        def _build_ui(self) -> None:
            root = QWidget()
            outer = QHBoxLayout(root)
            outer.setContentsMargins(0, 0, 0, 0)
            outer.setSpacing(0)
            outer.addWidget(self._build_sidebar())

            self.pages = QStackedWidget()
            self.pages.setObjectName("Content")
            self.pages.addWidget(self._build_overview())
            self.pages.addWidget(self._build_files())
            self.pages.addWidget(self._build_folders())
            self.pages.addWidget(self._build_settings())
            outer.addWidget(self.pages, stretch=1)
            self.setCentralWidget(root)
            self.statusBar().setSizeGripEnabled(False)

            self.updates = UpdateController(
                self.config_path, relaunch="gui", quit_app=self._quit_for_update, parent_widget=self
            )
            self.updates.found.connect(self._update_found)

            for index, key in enumerate(("1", "2", "3", "4")):
                QShortcut(QKeySequence(f"Ctrl+{key}"), self, activated=lambda index=index: self._go(index))
            QShortcut(QKeySequence.StandardKey.Find, self, activated=self._focus_search)
            QShortcut(QKeySequence.StandardKey.Open, self, activated=self._add_folder)
            self._go(PAGE_OVERVIEW)

        def _build_sidebar(self) -> QWidget:
            sidebar = QFrame()
            sidebar.setObjectName("Sidebar")
            sidebar.setFixedWidth(216)
            layout = QVBoxLayout(sidebar)
            layout.setContentsMargins(14, 18, 14, 14)
            layout.setSpacing(4)

            brand = QHBoxLayout()
            brand.setSpacing(10)
            logo = QLabel()
            logo.setPixmap(theme.app_icon().pixmap(28, 28))
            brand.addWidget(logo)
            name = QVBoxLayout()
            name.setSpacing(0)
            name.addWidget(label("Immich Sync", "AppName"))
            name.addWidget(label("Helper", "Hint"))
            brand.addLayout(name, stretch=1)
            layout.addLayout(brand)
            layout.addSpacing(18)

            self.nav_group = QButtonGroup(self)
            self.nav_group.setExclusive(True)
            self.nav_buttons: list[NavButton] = []
            for index, (text, icon_name) in enumerate(
                (("Overview", "overview"), ("Files", "activity"), ("Folders", "folder"), ("Settings", "settings"))
            ):
                nav = NavButton(text, icon_name)
                nav.setToolTip(f"{text} (Ctrl+{index + 1})")
                self.nav_group.addButton(nav, index)
                self.nav_buttons.append(nav)
                layout.addWidget(nav)
            self.nav_group.idClicked.connect(self._go)
            layout.addStretch(1)

            self.update_button = button("Update available", "Flat")
            self.update_button.setVisible(False)
            self.update_button.clicked.connect(self._check_updates)
            layout.addWidget(self.update_button)

            connection = QHBoxLayout()
            connection.setSpacing(8)
            self.connection_dot = StatusDot(8)
            connection.addWidget(self.connection_dot, alignment=Qt.AlignmentFlag.AlignVCenter)
            self.connection_label = ElidedLabel("Not connected", "Hint", mode=Qt.TextElideMode.ElideRight)
            connection.addWidget(self.connection_label, stretch=1)
            layout.addLayout(connection)
            self.server_label = ElidedLabel("", "Hint", mode=Qt.TextElideMode.ElideMiddle)
            layout.addWidget(self.server_label)
            layout.addWidget(label(f"Version {current_version()}", "Hint"))
            return sidebar

        def _page(self, title: str, subtitle: str, *, scroll: bool = False):  # noqa: ANN202
            page = QWidget()
            page.setObjectName("Page")
            body = QVBoxLayout()
            body.setContentsMargins(32, 26, 32, 24)
            body.setSpacing(16)
            header = QHBoxLayout()
            heading = QVBoxLayout()
            heading.setSpacing(2)
            heading.addWidget(label(title, "PageTitle"))
            subtitle_label = label(subtitle, "PageSubtitle", wrap=True)
            heading.addWidget(subtitle_label)
            header.addLayout(heading, stretch=1)
            body.addLayout(header)
            outer = QVBoxLayout(page)
            outer.setContentsMargins(0, 0, 0, 0)
            if scroll:
                inner = QWidget()
                inner.setObjectName("Page")
                inner.setLayout(body)
                area = QScrollArea()
                area.setWidgetResizable(True)
                area.setFrameShape(QFrame.Shape.NoFrame)
                area.setWidget(inner)
                outer.addWidget(area)
            else:
                outer.addLayout(body)
            return page, body, header, subtitle_label

        def _build_overview(self) -> QWidget:
            page, body, _, self.overview_subtitle = self._page("Overview", "Checking the connection…")

            hero, hero_layout = card()
            top = QHBoxLayout()
            top.setSpacing(10)
            self.hero_dot = StatusDot(12)
            top.addWidget(self.hero_dot, alignment=Qt.AlignmentFlag.AlignVCenter)
            self.hero_title = label("Not syncing", "HeroTitle")
            top.addWidget(self.hero_title, stretch=1)
            self.start = primary("Start Sync")
            self.start.setToolTip("Sync from this window while it is open")
            self.start_background = button("Run in Background")
            self.start_background.setToolTip("Keep syncing after this window is closed")
            self.pause = button("Pause")
            self.stop = button("Stop")
            for hero_button in (self.pause, self.stop, self.start_background, self.start):
                top.addWidget(hero_button)
            hero_layout.addLayout(top)
            self.hero_detail = label("", "Muted", wrap=True)
            hero_layout.addWidget(self.hero_detail)
            self.batch_bar = QProgressBar()
            self.batch_bar.setTextVisible(False)
            hero_layout.addWidget(self.batch_bar)
            self.batch_label = label("", "Hint")
            hero_layout.addWidget(self.batch_label)
            body.addWidget(hero)

            self.setup_card, setup = card()
            setup.addWidget(label("Get started", "SectionTitle"))
            self.setup_steps: dict[str, tuple[StatusDot, QPushButton]] = {}
            for key, text, action_text, action in (
                ("connect", "Connect to your Immich server", "Connect…", lambda: self._open_auth_dialog()),
                ("folders", "Choose the folders to upload from", "Add Folder…", self._add_folder),
                ("start", "Start syncing", "Start Sync", self._start),
            ):
                row = QHBoxLayout()
                row.setSpacing(10)
                dot = StatusDot(10)
                row.addWidget(dot, alignment=Qt.AlignmentFlag.AlignVCenter)
                row.addWidget(label(text), stretch=1)
                step_button = button(action_text)
                step_button.clicked.connect(action)
                row.addWidget(step_button)
                setup.addLayout(row)
                self.setup_steps[key] = (dot, step_button)
            body.addWidget(self.setup_card)

            stats = QHBoxLayout()
            stats.setSpacing(12)
            self.stat_cards = {
                "queued": StatCard("Queued", "accent"),
                "uploaded": StatCard("Uploaded", "success"),
                "duplicate": StatCard("Already in Immich", ""),
                "failed": StatCard("Failed", "danger"),
            }
            targets = {"queued": "Queued", "uploaded": "Uploaded", "duplicate": "Already in Immich", "failed": "Failed"}
            for key, stat in self.stat_cards.items():
                stat.clicked.connect(lambda name=targets[key]: self._show_files(name))
                stats.addWidget(stat)
            body.addLayout(stats)

            columns = QHBoxLayout()
            columns.setSpacing(12)
            uploads_card, uploads = card()
            uploads.addWidget(label("Uploading now", "SectionTitle"))
            self.uploads_box = QVBoxLayout()
            self.uploads_box.setSpacing(6)
            uploads.addLayout(self.uploads_box)
            self.uploads_empty = label("Nothing is uploading right now.", "Muted", wrap=True)
            uploads.addWidget(self.uploads_empty)
            uploads.addStretch(1)
            columns.addWidget(uploads_card, stretch=1)

            feed_card, feed_layout = card()
            feed_header = QHBoxLayout()
            feed_header.addWidget(label("Recent activity", "SectionTitle"), stretch=1)
            open_log = button("Open Log", "Flat")
            open_log.clicked.connect(
                lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(default_log_path())))
            )
            feed_header.addWidget(open_log)
            feed_layout.addLayout(feed_header)
            self.feed = QListWidget()
            self.feed.setObjectName("Feed")
            self.feed.setFrameShape(QFrame.Shape.NoFrame)
            self.feed.setStyleSheet("QListWidget#Feed { border: none; }")
            self.feed.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
            self.feed.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            self.feed.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            self.feed.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
            self.feed_empty = label(
                "Uploads, duplicates and errors appear here while this window is syncing.", "Muted", wrap=True
            )
            feed_layout.addWidget(self.feed_empty)
            feed_layout.addWidget(self.feed, stretch=1)
            columns.addWidget(feed_card, stretch=1)
            body.addLayout(columns, stretch=1)

            self.start.clicked.connect(self._start)
            self.pause.clicked.connect(self._pause)
            self.stop.clicked.connect(self._stop_clicked)
            self.start_background.clicked.connect(self._start_background)
            return page

        def _build_files(self) -> QWidget:
            page, body, _, self.files_subtitle = self._page(
                "Files", "Every photo and video found in your folders, and what happened to it."
            )
            toolbar = QHBoxLayout()
            toolbar.setSpacing(6)
            self.filter_group = QButtonGroup(self)
            self.filter_group.setExclusive(True)
            self.filter_chips: list[QPushButton] = []
            for index, (name, _) in enumerate(FILE_FILTERS):
                chip = button(name, "Chip")
                chip.setCheckable(True)
                self.filter_group.addButton(chip, index)
                self.filter_chips.append(chip)
                toolbar.addWidget(chip)
            self.filter_chips[0].setChecked(True)
            toolbar.addStretch(1)
            body.addLayout(toolbar)

            search_row = QHBoxLayout()
            self.search = QLineEdit()
            self.search.setPlaceholderText("Search by file name, folder or error")
            self.search.setClearButtonEnabled(True)
            self.search_action = self.search.addAction(theme.icon("search", theme.current().muted, 16), QLineEdit.ActionPosition.LeadingPosition)
            search_row.addWidget(self.search, stretch=1)
            self.retry_failed = button("Retry Failed")
            self.retry_failed.setEnabled(False)
            self.retry_failed.setToolTip("Queue every failed file for another attempt")
            search_row.addWidget(self.retry_failed)
            body.addLayout(search_row)

            self.file_model = FileTableModel(status_text=_record_status_text, format_size=_format_size)
            self.file_proxy = FileFilterProxy()
            self.file_proxy.setSourceModel(self.file_model)
            self.table = QTableView()
            self.table.setModel(self.file_proxy)
            self.table.setItemDelegateForColumn(COL_STATUS, StatusDelegate(self.table))
            self.table.setSortingEnabled(True)
            self.table.sortByColumn(-1, Qt.SortOrder.AscendingOrder)
            self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
            self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
            self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
            self.table.setShowGrid(False)
            self.table.setAlternatingRowColors(False)
            self.table.setWordWrap(False)
            self.table.verticalHeader().setVisible(False)
            self.table.verticalHeader().setDefaultSectionSize(34)
            self.table.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
            self.table.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
            self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
            header = self.table.horizontalHeader()
            header.setHighlightSections(False)
            header.setDefaultAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
            header.setSectionResizeMode(COL_NAME, QHeaderView.ResizeMode.Interactive)
            header.setSectionResizeMode(COL_FOLDER, QHeaderView.ResizeMode.Stretch)
            for column, width in ((COL_NAME, 220), (COL_SIZE, 80), (COL_STATUS, 220), (COL_ATTEMPTS, 76), (COL_REMOTE, 120)):
                self.table.setColumnWidth(column, width)
            self.table.setColumnHidden(COL_REMOTE, True)
            header.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
            header.customContextMenuRequested.connect(self._header_menu)

            self.files_stack = QStackedWidget()
            self.files_stack.addWidget(self.table)
            self.files_empty = EmptyState("No files here", "")
            self.files_stack.addWidget(self.files_empty)
            body.addWidget(self.files_stack, stretch=1)
            self.files_footer = label("", "Hint")
            body.addWidget(self.files_footer)

            self.filter_group.idClicked.connect(self._apply_file_filter)
            self.search.textChanged.connect(self._apply_search)
            self.retry_failed.clicked.connect(self._retry_failed)
            self.table.customContextMenuRequested.connect(self._file_menu)
            self.table.doubleClicked.connect(lambda index: self._reveal(self._record_at(index)))
            return page

        def _build_folders(self) -> QWidget:
            page, body, header, _ = self._page(
                "Folders", "New photos and videos saved in these folders, and their subfolders, are uploaded to Immich."
            )
            self.add_folder = primary("Add Folder…")
            self.add_folder.setIcon(theme.icon("plus", theme.current().accent_text, 16))
            self.add_folder.setToolTip("Add a folder to watch (Ctrl+O)")
            header.addWidget(self.add_folder, alignment=Qt.AlignmentFlag.AlignTop)

            self.folders_banner = label(
                "Sync is running. Folder changes take effect the next time it starts.", "Banner", wrap=True
            )
            self.folders_banner.setVisible(False)
            body.addWidget(self.folders_banner)

            self.paths = FolderList()
            self.folders_stack = QStackedWidget()
            empty = EmptyState(
                "No folders yet",
                "Click “Add Folder…” or drag folders here from your file manager.",
                drop_folders=self.paths.add_watch_paths,
            )
            self.folders_stack.addWidget(self.paths)
            self.folders_stack.addWidget(empty)
            body.addWidget(self.folders_stack, stretch=1)
            body.addWidget(label("Tip: drag folders from your file manager onto this list to add them.", "Hint"))

            self.add_folder.clicked.connect(self._add_folder)
            self.paths.changed.connect(self._on_folders_changed)
            return page

        def _build_settings(self) -> QWidget:
            page, body, _, _ = self._page("Settings", "Connection, upload behaviour and maintenance.", scroll=True)

            server_card, server = card()
            server.addWidget(label("Immich server", "SectionTitle"))
            info = QGridLayout()
            info.setHorizontalSpacing(16)
            info.setVerticalSpacing(8)
            self.settings_server = ElidedLabel("Not set", mode=Qt.TextElideMode.ElideMiddle)
            self.settings_account = label("—")
            status_row = QHBoxLayout()
            status_row.setSpacing(8)
            self.settings_dot = StatusDot(8)
            status_row.addWidget(self.settings_dot, alignment=Qt.AlignmentFlag.AlignVCenter)
            self.settings_status = label("Not connected", wrap=True)
            status_row.addWidget(self.settings_status, stretch=1)
            for row, (caption, widget) in enumerate(
                (("Server", self.settings_server), ("Signed in with", self.settings_account), ("Status", status_row))
            ):
                info.addWidget(label(caption, "Muted"), row, 0)
                if isinstance(widget, QWidget):
                    info.addWidget(widget, row, 1)
                else:
                    info.addLayout(widget, row, 1)
            info.setColumnStretch(1, 1)
            server.addLayout(info)
            server_buttons = QHBoxLayout()
            self.connection = button("Change Connection…")
            self.open_immich = button("Open Immich")
            server_buttons.addWidget(self.connection)
            server_buttons.addWidget(self.open_immich)
            server_buttons.addStretch(1)
            server.addLayout(server_buttons)
            body.addWidget(server_card)

            sync_card, sync = card()
            sync.addWidget(label("Uploading", "SectionTitle"))
            self.backend = QComboBox()
            self.backend.addItem("Built in (Immich API)", "api")
            self.backend.addItem("Immich CLI", "cli")
            self.backend.setMinimumWidth(200)
            sync.addLayout(
                setting_row(
                    "Upload method",
                    "The built-in uploader needs nothing else installed. The Immich CLI must be on your PATH.",
                    self.backend,
                )
            )
            sync.addWidget(divider())
            self.concurrency = QSpinBox()
            self.concurrency.setRange(1, 32)
            self.concurrency.setValue(4)
            self.concurrency.setMinimumWidth(80)
            sync.addLayout(
                setting_row(
                    "Parallel uploads",
                    "How many files are uploaded at the same time. Lower it on slow connections.",
                    self.concurrency,
                )
            )
            body.addWidget(sync_card)

            self.service_manager = _optional_service_manager()
            self.tray_manager = _optional_tray_manager()
            body.addWidget(self._build_background_card())
            body.addWidget(self._build_tray_card())

            updates_card, updates = card()
            updates.addWidget(label("Updates", "SectionTitle"))
            self.auto_update = ToggleSwitch()
            updates.addLayout(
                setting_row(
                    "Check for updates automatically",
                    f"You have version {current_version()}.",
                    self.auto_update,
                )
            )
            updates.addWidget(divider())
            self.check_updates = button("Check for Updates")
            updates.addLayout(setting_row("Check now", "Looks for a newer release on GitHub.", self.check_updates))
            body.addWidget(updates_card)

            danger_card, danger = card("DangerCard")
            danger.addWidget(label("Maintenance", "SectionTitle"))
            self.trash_remote = button("Move to Immich Trash…", "Danger")
            danger.addLayout(
                setting_row(
                    "Remove uploaded copies from Immich",
                    "Moves the Immich copies of files in your folders to Immich’s trash. "
                    "Your local files are not touched.",
                    self.trash_remote,
                )
            )
            danger.addWidget(divider())
            self.reset = button("Reset…", "Danger")
            danger.addLayout(
                setting_row(
                    "Reset Immich Sync Helper",
                    "Forgets settings and sync history. Local files and Immich are not changed.",
                    self.reset,
                )
            )
            body.addWidget(danger_card)
            body.addStretch(1)

            self.connection.clicked.connect(lambda: self._open_auth_dialog())
            self.open_immich.clicked.connect(self._open_immich)
            self.backend.currentIndexChanged.connect(self._on_settings_changed)
            self.concurrency.valueChanged.connect(self._on_settings_changed)
            self.start_at_login.toggled.connect(self._set_start_at_login)
            self.tray_at_login.toggled.connect(self._set_tray_at_login)
            self.bg_start.clicked.connect(self._start_background)
            self.bg_stop.clicked.connect(self._stop_background)
            self.bg_restart.clicked.connect(self._restart_background)
            self.tray_show.clicked.connect(self._show_tray)
            self.tray_quit.clicked.connect(self._quit_tray)
            self.auto_update.toggled.connect(self._set_auto_update)
            self.check_updates.clicked.connect(self._check_updates)
            self.trash_remote.clicked.connect(self._trash_remote_watch_assets)
            self.reset.clicked.connect(self._reset)
            return page

        @staticmethod
        def _card_header(title: str) -> tuple[QHBoxLayout, StatusDot, QLabel]:
            header = QHBoxLayout()
            header.setSpacing(8)
            header.addWidget(label(title, "SectionTitle"), stretch=1)
            dot = StatusDot(8)
            header.addWidget(dot, alignment=Qt.AlignmentFlag.AlignVCenter)
            state = label("", "Muted")
            header.addWidget(state)
            return header, dot, state

        def _build_background_card(self) -> QWidget:
            frame, layout = card()
            header, self.bg_dot, self.bg_state = self._card_header("Background sync")
            layout.addLayout(header)
            self.bg_detail = label(
                "Uploads new photos and videos without this window. It keeps going after you "
                "close the window, and the tray icon shows what it is doing.",
                "Hint",
                wrap=True,
            )
            layout.addWidget(self.bg_detail)
            self.start_at_login = ToggleSwitch()
            if self.service_manager is None:
                self.start_at_login.setEnabled(False)
                hint = "Not supported on this system."
            else:
                self.start_at_login.setChecked(self.service_manager.is_installed())
                hint = f"Installs a {self.service_manager.kind}, and shows the {_tray_name(sys.platform)} at login too."
                self.start_at_login.setToolTip(self.service_manager.location)
            layout.addLayout(setting_row("Start at login", hint, self.start_at_login))
            layout.addWidget(divider())
            buttons = QHBoxLayout()
            self.bg_start = button("Start")
            self.bg_stop = button("Stop")
            self.bg_restart = button("Restart")
            self.bg_restart.setToolTip("Stop and start again, e.g. so changed settings take effect")
            for control_button in (self.bg_start, self.bg_stop, self.bg_restart):
                buttons.addWidget(control_button)
            buttons.addStretch(1)
            open_log = button("Open Log", "Flat")
            open_log.clicked.connect(
                lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(default_log_path())))
            )
            buttons.addWidget(open_log)
            layout.addLayout(buttons)
            return frame

        def _build_tray_card(self) -> QWidget:
            name = _tray_name(sys.platform)
            frame, layout = card()
            header, self.tray_dot, self.tray_state = self._card_header(name.capitalize())
            layout.addLayout(header)
            self.tray_supported = tray_available() and QSystemTrayIcon.isSystemTrayAvailable()
            layout.addWidget(
                label(
                    f"Shows whether sync is running in the {_tray_area(sys.platform)}, with pause, "
                    "retry and a shortcut to this window."
                    if self.tray_supported
                    else f"No {_tray_area(sys.platform)} is available in this desktop session."
                    + (" On GNOME, install the AppIndicator extension." if sys.platform.startswith("linux") else ""),
                    "Hint",
                    wrap=True,
                )
            )
            self.tray_at_login = ToggleSwitch()
            if self.tray_manager is None or not self.tray_supported:
                self.tray_at_login.setEnabled(False)
            else:
                self.tray_at_login.setChecked(self.tray_manager.is_installed())
                self.tray_at_login.setToolTip(self.tray_manager.location)
            layout.addLayout(setting_row("Show at login", "", self.tray_at_login))
            layout.addWidget(divider())
            buttons = QHBoxLayout()
            self.tray_show = button("Show Icon")
            self.tray_quit = button("Quit Icon")
            buttons.addWidget(self.tray_show)
            buttons.addWidget(self.tray_quit)
            buttons.addStretch(1)
            layout.addLayout(buttons)
            return frame

        # -------------------------------------------------------------- navigation

        def _go(self, index: int) -> None:
            self.pages.setCurrentIndex(index)
            self.nav_buttons[index].setChecked(True)
            for nav in self.nav_buttons:
                nav.restyle()

        def _show_files(self, filter_name: str) -> None:
            for index, (name, _) in enumerate(FILE_FILTERS):
                if name == filter_name:
                    self.filter_chips[index].setChecked(True)
                    self._apply_file_filter(index)
            self._go(PAGE_FILES)

        def _focus_search(self) -> None:
            self._go(PAGE_FILES)
            self.search.setFocus()
            self.search.selectAll()

        def _notify(self, message: str, timeout_ms: int = 8000) -> None:
            self.statusBar().showMessage(message, timeout_ms)

        def _restyle(self) -> None:
            p = theme.current()
            for nav in self.nav_buttons:
                nav.restyle()
            for stat in self.stat_cards.values():
                stat.restyle()
            for dot in (self.hero_dot, self.connection_dot, self.settings_dot):
                dot.set_tone(dot.tone)
            for dot, _ in self.setup_steps.values():
                dot.set_tone(dot.tone)
            self.paths.restyle()
            self.add_folder.setIcon(theme.icon("plus", p.accent_text, 16))
            self.search_action.setIcon(theme.icon("search", p.muted, 16))
            self.start.setIcon(theme.icon("play", p.accent_text, 14))
            self.stop.setIcon(theme.icon("stop", p.text, 14))
            self.retry_failed.setIcon(theme.icon("retry", p.text, 14))
            self.open_immich.setIcon(theme.icon("external", p.text, 14))
            self._update_pause_button(self.pause.text() == "Resume")
            for index in range(self.feed.count()):
                for dot in self.feed.itemWidget(self.feed.item(index)).findChildren(StatusDot):
                    dot.set_tone(dot.tone)
            self.table.viewport().update()

        def _update_pause_button(self, paused: bool) -> None:
            p = theme.current()
            self.pause.setText("Resume" if paused else "Pause")
            self.pause.setIcon(theme.icon("play" if paused else "pause", p.text, 14))

        # -------------------------------------------------------------- settings

        def _check_updates(self) -> None:
            if self.updates.latest is not None:
                self.updates.offer()
            else:
                self.updates.check(interactive=True)

        def _update_found(self, info) -> None:  # noqa: ANN001
            version = info.release.version
            self.check_updates.setText(f"Update to {version}…")
            self.update_button.setText(f"Update to {version} available")
            self.update_button.setVisible(True)
            self._notify(f"Immich Sync Helper {version} is available.", 15000)

        def _quit_for_update(self) -> None:
            self._force_close = True
            self.close()

        def _set_auto_update(self, enabled: bool) -> None:
            update_config(self.config_path, check_for_updates=enabled)

        # -------------------------------------------------------------- background sync & tray

        def _run_task(self, busy: str, work, done: str, on_done=None, title: str = "Background Sync") -> None:  # noqa: ANN001
            """Run `work` off the UI thread; launchctl, systemctl and waiting for exit can take seconds."""
            if self._task_running:
                return
            self._task_running = True
            self._notify(busy, 0)
            self._update_management()

            def run() -> None:
                try:
                    work()
                except Exception as exc:  # noqa: BLE001
                    self._task_finished.emit(on_done, str(exc), title)
                else:
                    self._task_finished.emit(on_done, None, done)

            threading.Thread(target=run, name="service-task", daemon=True).start()

        def _on_task_finished(self, on_done, error: str | None, text: str) -> None:  # noqa: ANN001
            self._task_running = False
            if error is not None:
                self.statusBar().clearMessage()
                QMessageBox.critical(self, text, error)
            else:
                self._notify(text, 10000)
                if on_done is not None:
                    on_done()
            self._refresh_status_tabs()

        def _after_window_sync(self, then) -> None:  # noqa: ANN001
            """Stop syncing in this window, then run `then` once its lock is released."""
            if self.worker is None:
                then()
                return
            self._after_worker = then
            self._stop()

        def _confirm_handoff(self, action: str) -> bool:
            if self.worker is None:
                return True
            answer = QMessageBox.question(
                self,
                "Sync Is Running in This Window",
                f"This window is syncing. Stop it here and {action}?\n\n"
                "Uploads in progress finish first; the rest continue in the background.",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Yes,
            )
            return answer == QMessageBox.StandardButton.Yes

        def _ready_for_background(self) -> bool:
            try:
                self._save()
                problem = control.sync_not_ready_reason(self.config_path)
            except Exception as exc:  # noqa: BLE001
                problem = str(exc)
            if problem:
                QMessageBox.information(self, "Background Sync", problem)
                return False
            return True

        def _set_start_at_login(self, enabled: bool) -> None:
            manager = self.service_manager
            if manager is None:
                return
            if not enabled:
                def uninstall() -> None:
                    manager.uninstall(unload=True)
                    if self.tray_manager is not None:
                        self.tray_manager.uninstall(unload=False)

                self._run_task(
                    "Turning off background sync…",
                    uninstall,
                    "Background sync stopped and won't start at login.",
                )
                return
            if not self._ready_for_background() or not self._confirm_handoff("run it in the background"):
                self._update_management()
                return

            def install() -> None:
                manager.install(config_path=self.config_path, load=True)
                # The tray icon is the service's visible face: status, pause
                # and retry without opening this window.
                if self.tray_manager is not None and self.tray_supported:
                    self.tray_manager.install(config_path=self.config_path, load=False)
                    control.start_tray(self.config_path, self.tray_manager)

            self._after_window_sync(
                lambda: self._run_task(
                    "Starting background sync…",
                    install,
                    "Background sync is running and will start at every login. This window shows its progress.",
                )
            )

        def _start_background(self) -> None:
            if not self._ready_for_background() or not self._confirm_handoff("continue in the background"):
                return
            self._after_window_sync(
                lambda: self._run_task(
                    "Starting background sync…",
                    lambda: control.start_sync(self.config_path, self.service_manager),
                    "Background sync is running. You can close this window.",
                )
            )

        def _stop_background(self) -> None:
            installed = self.service_manager is not None and self.service_manager.is_installed()
            self._run_task(
                "Stopping background sync…",
                lambda: control.stop_sync(self.config_path, self.service_manager),
                "Background sync stopped." + (" It starts again at your next login." if installed else ""),
            )

        def _restart_background(self) -> None:
            self._run_task(
                "Restarting background sync…",
                lambda: control.restart_sync(self.config_path, self.service_manager),
                "Background sync restarted.",
            )

        def _set_tray_at_login(self, enabled: bool) -> None:
            manager = self.tray_manager
            if manager is None:
                return
            try:
                if enabled:
                    manager.install(config_path=self.config_path, load=False)
                else:
                    manager.uninstall(unload=False)
            except Exception as exc:  # noqa: BLE001
                QMessageBox.critical(self, _tray_name(sys.platform).capitalize(), str(exc))
            self._refresh_status_tabs()

        def _show_tray(self) -> None:
            self._run_task(
                f"Starting the {_tray_name(sys.platform)}…",
                lambda: control.start_tray(self.config_path, self.tray_manager),
                f"The {_tray_name(sys.platform)} is in the {_tray_area(sys.platform)}.",
                title=_tray_name(sys.platform).capitalize(),
            )

        def _quit_tray(self) -> None:
            self._run_task(
                f"Quitting the {_tray_name(sys.platform)}…",
                lambda: control.stop_tray(self.config_path),
                f"The {_tray_name(sys.platform)} was closed."
                + (" It comes back at your next login." if self.tray_at_login.isChecked() else ""),
                title=_tray_name(sys.platform).capitalize(),
            )

        def _update_management(
            self,
            sync: control.ComponentStatus | None = None,
            tray: control.ComponentStatus | None = None,
        ) -> None:
            if sync is None or tray is None:
                try:
                    sync = control.sync_status(self.config_path, self.service_manager)
                    tray = control.tray_status(self.config_path, self.tray_manager)
                except Exception:  # noqa: BLE001
                    return
            self._last_sync_status = sync
            busy = self._task_running or self._after_worker is not None
            here = self.worker is not None
            elsewhere = sync.running and not here
            tone, state, detail = _background_sync_state(sync, here=here)
            self.bg_dot.set_tone(tone)
            self.bg_state.setText(state)
            self.bg_detail.setText(detail)
            self.bg_start.setText("Continue in Background" if here else "Start")
            self.bg_start.setEnabled(not busy and not elsewhere)
            self.bg_stop.setEnabled(not busy and elsewhere)
            self.bg_restart.setEnabled(not busy and elsewhere)

            self.tray_dot.set_tone("success" if tray.running else "")
            self.tray_state.setText("Running" if tray.running else "Not running")
            self.tray_show.setEnabled(not busy and self.tray_supported and not tray.running)
            self.tray_quit.setEnabled(not busy and tray.running)

            for toggle, status, enabled in (
                (self.start_at_login, sync, self.service_manager is not None),
                (self.tray_at_login, tray, self.tray_manager is not None and self.tray_supported),
            ):
                toggle.blockSignals(True)
                toggle.setChecked(status.installed)
                toggle.blockSignals(False)
                toggle.setEnabled(enabled and not busy)

        def _load(self) -> None:
            config = load_config(self.config_path)
            for widget in (self.auto_update, self.backend, self.concurrency):
                widget.blockSignals(True)
            self.auto_update.setChecked(config.check_for_updates)
            index = self.backend.findData(config.backend)
            self.backend.setCurrentIndex(max(0, index))
            self.concurrency.setValue(config.concurrency)
            for widget in (self.auto_update, self.backend, self.concurrency):
                widget.blockSignals(False)
            self.paths.set_watch_paths(config.watch_paths)
            self._update_folder_views()
            self._update_server_info(config)

        def _update_server_info(self, config: AppConfig | None = None) -> None:
            config = config or load_config(self.config_path)
            url = web_url(config) if config.server_url else ""
            self.settings_server.setText(url or "Not set")
            self.server_label.setText(_server_host(url))
            if not url:
                self.settings_account.setText("—")
            elif config.auth_email:
                self.settings_account.setText(f"Email and password ({config.auth_email})")
            else:
                self.settings_account.setText("API key")
            self.open_immich.setEnabled(bool(url))

        def _set_connection(self, tone: str, text: str) -> None:
            self.connection_dot.set_tone(tone)
            self.settings_dot.set_tone(tone)
            short = {"success": "Connected", "danger": "Not connected", "warning": "Not set up"}.get(tone, text)
            self.connection_label.setText(short)
            self.connection_label.setToolTip(text)
            self.settings_status.setText(text)
            self.overview_subtitle.setText(text)

        def _config_from_ui(self) -> AppConfig:
            config = load_config(self.config_path)
            config.server_url = normalize_server_url(config.server_url)
            config.watch_paths = self.paths.watch_paths()
            config.backend = self.backend.currentData() or "api"
            config.concurrency = self.concurrency.value()
            return config

        def _save(self) -> None:
            config = self._config_from_ui()
            save_config(config, self.config_path)

        def _on_settings_changed(self) -> None:
            try:
                self._save()
            except Exception as exc:  # noqa: BLE001
                QMessageBox.critical(self, "Couldn't Save Settings", str(exc))
                return
            if self.worker is not None or self._syncing_elsewhere():
                self._notify("Saved. The change applies the next time sync starts.")
            else:
                self._notify("Settings saved.", 3000)

        def _on_folders_changed(self) -> None:
            self._on_settings_changed()
            self._update_folder_views()
            self._update_setup()

        def _update_folder_views(self) -> None:
            has_folders = bool(self.paths.watch_paths())
            self.folders_stack.setCurrentIndex(0 if has_folders else 1)

        def _add_folder(self) -> None:
            folder = QFileDialog.getExistingDirectory(self, "Add Watch Folder")
            if not folder:
                return
            self.paths.add_watch_paths([folder])
            if self.pages.currentIndex() != PAGE_FOLDERS:
                self._notify(f"Now watching {folder}")

        def _open_immich(self) -> None:
            url = web_url(load_config(self.config_path))
            if url:
                QDesktopServices.openUrl(QUrl(url))

        # -------------------------------------------------------------- maintenance

        def _trash_remote_watch_assets(self) -> None:
            QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
            restored = False
            try:
                self._save()
                config = load_config(self.config_path)
                if not config.watch_paths:
                    QApplication.restoreOverrideCursor()
                    restored = True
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
                    self._notify("Looking for matching files in Immich…", 0)
                    QApplication.processEvents()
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
                    QApplication.restoreOverrideCursor()
                    restored = True
                    self.statusBar().clearMessage()

                    if not asset_ids:
                        QMessageBox.information(
                            self,
                            "No Remote Assets",
                            "No matching remote Immich assets were found for the files in the watch folders.",
                        )
                        return

                    count = len(asset_ids)
                    confirm = QMessageBox(self)
                    confirm.setIcon(QMessageBox.Icon.Warning)
                    confirm.setWindowTitle("Move to Immich Trash")
                    confirm.setText(f"Move {count} Immich asset(s) to the trash?")
                    confirm.setInformativeText(
                        "They can be restored from Immich’s trash until it is emptied. "
                        "Local files in the watch folders will not be changed."
                    )
                    move = confirm.addButton("Move to Trash", QMessageBox.ButtonRole.DestructiveRole)
                    confirm.addButton(QMessageBox.StandardButton.Cancel)
                    confirm.setDefaultButton(QMessageBox.StandardButton.Cancel)
                    confirm.exec()
                    if confirm.clickedButton() is not move:
                        return

                    moved = backend.trash_assets(sorted(asset_ids))
                    state.mark_remote_trashed(asset_ids)
                finally:
                    state.close()
            except Exception as exc:
                if not restored:
                    QApplication.restoreOverrideCursor()
                    restored = True
                self.statusBar().clearMessage()
                QMessageBox.critical(self, "Remote Trash Failed", str(exc))
                return
            finally:
                if not restored:
                    QApplication.restoreOverrideCursor()

            self._notify(f"Moved {moved} asset(s) to the Immich trash.")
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
                    self._notify("No failed items to retry.")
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
            if self.worker is not None or self._syncing_elsewhere():
                running = " Sync is running and will pick them up."
            else:
                running = " Start sync to upload them."
            self._notify(f"Requeued {requeued} failed item(s).{running}")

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
            reset = confirm.addButton("Reset", QMessageBox.ButtonRole.DestructiveRole)
            confirm.addButton(QMessageBox.StandardButton.Cancel)
            confirm.setDefaultButton(QMessageBox.StandardButton.Cancel)
            confirm.exec()
            if confirm.clickedButton() is not reset:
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
            self.feed.clear()
            self._refresh_status_tabs()
            if not keep_credentials.isChecked():
                self._auth_configured = False
                self._set_connection("warning", "Not connected to an Immich server yet.")
            self._update_setup()
            credentials_status = " Credentials kept." if keep_credentials.isChecked() else ""
            self._notify(f"Reset complete. Cleared {cleared} local sync record(s).{credentials_status}")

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

        # -------------------------------------------------------------- auth

        def _ensure_auth_ready(self) -> None:
            try:
                config = load_config(self.config_path)
                if not config.normalized_server_url:
                    self._auth_configured = False
                    self._set_connection("warning", "Not connected to an Immich server yet.")
                    self._update_setup()
                    self._open_auth_dialog()
                    return
                credentials = resolve_credentials(config.auth_email)
                if not credentials.has_api_key and not credentials.has_password_login:
                    self._auth_configured = False
                    self._set_connection("warning", "Sign in to your Immich server to start syncing.")
                    self._update_setup()
                    self._open_auth_dialog("Sign in to your Immich server to start syncing.")
                    return
                self._auth_configured = True
                self._set_connection("", f"Connecting to {_server_host(web_url(config))}…")
                QApplication.processEvents()
                backend = create_backend(
                    config.backend,
                    server_url=config.normalized_server_url,
                    credentials=credentials,
                )
                self._set_connection("success", _connected_text(backend.check_connection(), web_url(config)))
                self._update_setup()
            except Exception as exc:
                self._set_connection("danger", f"Couldn't connect: {exc}")
                self._update_setup()
                self._open_auth_dialog(f"Couldn't connect to Immich: {exc}")

        def _open_auth_dialog(self, message: str = "") -> None:
            dialog = AuthDialog(self.config_path, message=message, parent=self)
            if dialog.exec() == QDialog.DialogCode.Accepted:
                config = load_config(self.config_path)
                self._auth_configured = True
                self._set_connection(
                    "success", _connected_text(dialog.connection_status or "Connection saved", web_url(config))
                )
                self._update_server_info(config)
                self._update_setup()
                self._notify("Connected to Immich.")
                return

            config = load_config(self.config_path)
            credentials = resolve_credentials(config.auth_email)
            if not config.normalized_server_url or (
                not credentials.has_api_key and not credentials.has_password_login
            ):
                self._auth_configured = False
                self._set_connection("warning", "Not connected to an Immich server yet.")
                self._update_setup()

        def _update_setup(self) -> None:
            has_folders = bool(self.paths.watch_paths())
            done = {
                "connect": self._auth_configured,
                "folders": has_folders,
                "start": False,
            }
            for key, (dot, step_button) in self.setup_steps.items():
                dot.set_tone("success" if done[key] else "")
                step_button.setVisible(not done[key])
            self.setup_steps["start"][1].setEnabled(self._auth_configured and has_folders)
            self.setup_card.setVisible(not (self._auth_configured and has_folders))

        # -------------------------------------------------------------- sync control

        def _start(self) -> None:
            if self._syncing_elsewhere():
                QMessageBox.information(
                    self,
                    "Background Sync Running",
                    "Background sync is already uploading these folders, and this window "
                    "shows its progress. Stop it (Stop button, or Settings → Background sync) "
                    "to sync from this window instead.",
                )
                return
            try:
                self._save()
                self._require_auth_configured()
            except Exception as exc:
                QMessageBox.critical(self, "Can't Start Sync", str(exc))
                return
            if not self.paths.watch_paths():
                QMessageBox.information(self, "No Folders", "Add a folder to upload from first.")
                self._go(PAGE_FOLDERS)
                return
            self.worker_thread = QThread(self)
            self.worker = SyncWorker(self.config_path)
            self.worker.moveToThread(self.worker_thread)
            self.worker_thread.started.connect(self.worker.run)
            self.worker.progress.connect(self._on_progress)
            self.worker.status.connect(self._on_worker_connected)
            self.worker.failed.connect(self._on_worker_failed)
            self.worker.finished.connect(self.worker_thread.quit)
            self.worker.finished.connect(self.worker.deleteLater)
            self.worker_thread.finished.connect(self.worker_thread.deleteLater)
            self.worker_thread.finished.connect(self._worker_done)
            self.worker_thread.start()
            self._stopping = False
            self._add_feed("accent", "Sync started")
            self._refresh_status_tabs()

        def _require_auth_configured(self) -> None:
            config = load_config(self.config_path)
            credentials = resolve_credentials(config.auth_email)
            if not config.normalized_server_url:
                raise ValueError("Connect to your Immich server first.")
            if not credentials.has_api_key and not credentials.has_password_login:
                raise ValueError("Sign in to your Immich server first.")

        def _syncing_elsewhere(self) -> bool:
            if self.worker is not None:
                return False
            try:
                return is_locked(lock_path_for(load_config(self.config_path).resolved_state_db))
            except Exception:  # noqa: BLE001
                return False

        def _pause(self) -> None:
            db = load_config(self.config_path).resolved_state_db
            paused = (self.worker is not None and self.worker.paused) or is_pause_requested(db)
            target = not paused
            if self.worker is not None:
                self.worker.set_paused(target)
                if not target:
                    request_pause(db, False)
            else:
                # Background sync: it checks this flag on every tick.
                request_pause(db, target)
            self._refresh_status_tabs()

        def _stop(self) -> None:
            if self.worker is not None:
                self.worker.stop()
                self._stopping = True
                self.stop.setEnabled(False)
                self.stop.setText("Stopping…")

        def _stop_clicked(self) -> None:
            if self.worker is not None:
                self._stop()
            elif self._syncing_elsewhere():
                self._stop_background()

        def _worker_done(self) -> None:
            self.worker = None
            self.worker_thread = None
            self._stopping = False
            self._upload_progress.clear()
            self.stop.setEnabled(True)
            self.stop.setText("Stop")
            self._add_feed("", "Sync stopped")
            then, self._after_worker = self._after_worker, None
            self._refresh_status_tabs()
            if then is not None:
                then()

        def _on_worker_connected(self, status: str) -> None:
            self._auth_configured = True
            self._set_connection("success", _connected_text(status, web_url(load_config(self.config_path))))

        def _on_worker_failed(self, message: str) -> None:
            self._add_feed("danger", f"Sync stopped: {message}")
            if _looks_like_auth_failure(message):
                self._set_connection("danger", f"Couldn't connect: {message}")
                self._open_auth_dialog(f"Immich rejected the sign-in: {message}")
                return
            QMessageBox.critical(self, "Sync Failed", message)

        def _on_progress(self, event: str, message: str) -> None:
            if event == "progress":
                self._on_upload_progress(message)
                return
            entry = _activity_entry(event, message)
            if entry is not None:
                self._add_feed(*entry)
            if event in {"uploaded", "duplicate", "failed", "unsupported", "skipped", "paused", "resumed", "scan-complete"}:
                self._refresh_status_tabs()

        def _add_feed(self, tone: str, text: str) -> None:
            from datetime import datetime

            row = QWidget()
            layout = QHBoxLayout(row)
            layout.setContentsMargins(4, 0, 4, 0)
            layout.setSpacing(10)
            dot = StatusDot(8)
            dot.set_tone(tone)
            layout.addWidget(dot, alignment=Qt.AlignmentFlag.AlignVCenter)
            layout.addWidget(ElidedLabel(text, mode=Qt.TextElideMode.ElideRight), stretch=1)
            layout.addWidget(label(datetime.now().strftime("%H:%M"), "Hint"))
            item = QListWidgetItem()
            item.setSizeHint(QSize(0, 34))
            self.feed.insertItem(0, item)
            self.feed.setItemWidget(item, row)
            while self.feed.count() > FEED_LIMIT:
                self.feed.takeItem(self.feed.count() - 1)
            self.feed_empty.setVisible(False)
            self.feed.setVisible(True)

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
            self.file_model.set_progress(path, sent, total)
            row = self._upload_rows.get(path)
            if row is not None:
                row.set_progress(sent, total)

        # -------------------------------------------------------------- refresh

        def _refresh_status_tabs(self) -> None:
            try:
                config = load_config(self.config_path)
                state = StateStore(config.resolved_state_db)
                try:
                    rows_by_status = state.records_by_status()
                finally:
                    state.close()
                db = config.resolved_state_db
                syncing = self.worker is not None or is_locked(lock_path_for(db))
                paused = (self.worker is not None and self.worker.paused) or is_pause_requested(db)
            except Exception:
                return
            uploading = rows_by_status.get(FileStatus.UPLOADING, [])
            uploading_paths = {str(record.path) for record in uploading}
            self._upload_progress = {
                path: progress
                for path, progress in self._upload_progress.items()
                if path in uploading_paths
            }
            self.file_model.prune_progress(uploading_paths)
            self._counts = {status: len(rows) for status, rows in rows_by_status.items()}
            failed = self._counts.get(FileStatus.FAILED, 0)
            self.retry_failed.setEnabled(bool(failed))
            self.nav_buttons[PAGE_FILES].set_badge(failed)

            records = [record for status in ALL_FILES_ORDER for record in rows_by_status.get(status, [])]
            self._set_file_records(records)
            for index, (name, statuses) in enumerate(FILE_FILTERS):
                count = len(records) if statuses is None else sum(self._counts.get(s, 0) for s in statuses)
                self.filter_chips[index].setText(f"{name}  {count:,}")
                # Keep the selected chip visible even when it is empty.
                self.filter_chips[index].setVisible(
                    count > 0 or statuses is None or self.filter_chips[index].isChecked()
                    or name in {"Queued", "Failed", "Uploaded"}
                )
            self._update_files_footer()

            pending = rows_by_status.get(FileStatus.PENDING, [])
            queued = len(pending) + len(uploading)
            background = syncing and self.worker is None
            self._update_overview(
                syncing=syncing,
                paused=paused,
                background=background,
                queued=queued,
                uploading=uploading,
                remaining_bytes=sum(record.size for record in pending) + sum(record.size for record in uploading),
                config=config,
            )
            self.folders_banner.setVisible(syncing)
            self._update_management()

        def _update_overview(
            self,
            *,
            syncing: bool,
            paused: bool,
            background: bool,
            queued: int,
            uploading: list[QueueRecord],
            remaining_bytes: int,
            config: AppConfig,
        ) -> None:
            counts = self._counts
            failed = counts.get(FileStatus.FAILED, 0)
            service_installed = self.service_manager is not None and self.service_manager.is_installed()
            tone, headline, detail = _overview_status(
                syncing=syncing,
                paused=paused,
                background=background,
                service_installed=service_installed,
                queued=queued,
                uploading=len(uploading),
                failed=failed,
                folders=len(config.watch_paths),
            )
            if self._stopping:
                tone, headline, detail = "", "Stopping…", "Finishing the uploads in progress."
            self.hero_dot.set_tone(tone)
            self.hero_title.setText(headline)
            self.hero_detail.setText(detail)
            self.hero_detail.setVisible(bool(detail))

            self.start.setVisible(not syncing)
            self.start.setEnabled(not syncing)
            self.pause.setVisible(syncing)
            self._update_pause_button(paused)
            self.stop.setVisible(syncing)
            self.stop.setEnabled(not self._stopping and not self._task_running)
            self.start_background.setVisible(not syncing)
            self.start_background.setEnabled(not self._task_running)
            self.reset.setEnabled(self.worker is None)

            previous, done = self._batch
            done, total = _batch_progress(previous, queued, done)
            self._batch = (queued, done)
            show_batch = syncing and total > 0
            self.batch_bar.setVisible(show_batch)
            self.batch_label.setVisible(show_batch)
            if show_batch:
                self.batch_bar.setRange(0, total)
                self.batch_bar.setValue(done)
                self.batch_label.setText(
                    f"{done:,} of {total:,} files done · {_format_size(remaining_bytes)} left"
                )

            self.stat_cards["queued"].set_value(queued, f"{len(uploading)} uploading" if uploading else "")
            self.stat_cards["uploaded"].set_value(counts.get(FileStatus.UPLOADED, 0))
            self.stat_cards["duplicate"].set_value(counts.get(FileStatus.DUPLICATE, 0), "Skipped, already there")
            self.stat_cards["failed"].set_value(failed, "Click to review" if failed else "")

            self._update_upload_rows(uploading)
            self.feed_empty.setText(
                "Background sync is running. See the Files page for what it has uploaded."
                if background and self.feed.count() == 0
                else "Uploads, duplicates and errors appear here while this window is syncing."
            )
            self.feed_empty.setVisible(self.feed.count() == 0)
            self.feed.setVisible(self.feed.count() > 0)

        def _update_upload_rows(self, uploading: list[QueueRecord]) -> None:
            wanted = {str(record.path): record for record in uploading[:8]}
            for path in list(self._upload_rows):
                if path not in wanted:
                    row = self._upload_rows.pop(path)
                    self.uploads_box.removeWidget(row)
                    row.deleteLater()
            for path, record in wanted.items():
                if path in self._upload_rows:
                    continue
                row = UploadRow(path, _format_size(record.size))
                progress = self._upload_progress.get(path)
                if progress:
                    row.set_progress(*progress)
                self._upload_rows[path] = row
                self.uploads_box.addWidget(row)
            self.uploads_empty.setVisible(not self._upload_rows)

        # -------------------------------------------------------------- files page

        def _set_file_records(self, records: list[QueueRecord]) -> None:
            """Replace the table's rows, keeping the selection and scroll position."""
            selected = {str(record.path) for record in self._selected_records()}
            current = self._record_at(self.table.currentIndex())
            scroll = self.table.verticalScrollBar().value()
            self.file_model.set_records(records)
            if selected or current is not None:
                selection = self.table.selectionModel()
                selection.blockSignals(True)
                for row in range(self.file_proxy.rowCount()):
                    index = self.file_proxy.index(row, 0)
                    record = self._record_at(index)
                    if record is None:
                        continue
                    if str(record.path) in selected:
                        selection.select(
                            index,
                            selection.SelectionFlag.Select | selection.SelectionFlag.Rows,
                        )
                    if current is not None and record.path == current.path:
                        selection.setCurrentIndex(index, selection.SelectionFlag.NoUpdate)
                selection.blockSignals(False)
                self.table.viewport().update()
            self.table.verticalScrollBar().setValue(scroll)

        def _apply_file_filter(self, index: int) -> None:
            statuses = FILE_FILTERS[index][1]
            self.file_proxy.set_statuses(set(statuses) if statuses is not None else None)
            self.table.setColumnHidden(COL_REMOTE, statuses is None or not (statuses & {FileStatus.UPLOADED, FileStatus.DUPLICATE, FileStatus.REMOTE_TRASHED}))
            self._update_files_footer()

        def _apply_search(self, text: str) -> None:
            self.file_proxy.set_text(text)
            self._update_files_footer()

        def _update_files_footer(self) -> None:
            shown = self.file_proxy.rowCount()
            total = self.file_model.rowCount()
            if shown:
                self.files_stack.setCurrentIndex(0)
            else:
                self.files_stack.setCurrentIndex(1)
                if self.search.text().strip():
                    self.files_empty.title.setText("No matches")
                    self.files_empty.body.setText("No files match your search.")
                elif total == 0:
                    self.files_empty.title.setText("No files yet")
                    self.files_empty.body.setText(
                        "Files appear here once sync has looked through your folders."
                    )
                else:
                    self.files_empty.title.setText("Nothing here")
                    self.files_empty.body.setText("No files have this status.")
            self.files_footer.setText(
                f"{shown:,} of {total:,} files" if shown != total else f"{total:,} files"
            )

        def _record_at(self, index) -> QueueRecord | None:  # noqa: ANN001
            if not index.isValid():
                return None
            return self.file_proxy.data(index, RECORD_ROLE)

        def _selected_records(self) -> list[QueueRecord]:
            rows = self.table.selectionModel().selectedRows()
            return [record for record in (self._record_at(index) for index in rows) if record is not None]

        def _file_menu(self, position) -> None:  # noqa: ANN001
            record = self._record_at(self.table.indexAt(position))
            if record is None:
                return
            selected = self._selected_records() or [record]
            menu = QMenu(self)
            reveal = menu.addAction(f"Show in {_file_manager_name(sys.platform)}")
            reveal.triggered.connect(lambda: self._reveal(record))
            open_file = menu.addAction("Open")
            open_file.triggered.connect(lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(record.path))))
            copy = menu.addAction("Copy Path" if len(selected) == 1 else f"Copy {len(selected)} Paths")
            copy.triggered.connect(
                lambda: QGuiApplication.clipboard().setText("\n".join(str(item.path) for item in selected))
            )
            if record.remote_asset_id:
                menu.addSeparator()
                view = menu.addAction("View in Immich")
                base = web_url(load_config(self.config_path))
                view.setEnabled(bool(base))
                view.triggered.connect(
                    lambda: QDesktopServices.openUrl(QUrl(f"{base}/photos/{record.remote_asset_id}"))
                )
            if record.last_error:
                copy_error = menu.addAction("Copy Error Message")
                copy_error.triggered.connect(lambda: QGuiApplication.clipboard().setText(record.last_error or ""))
            if any(item.status == FileStatus.FAILED for item in selected):
                menu.addSeparator()
                retry = menu.addAction("Retry Failed Uploads…")
                retry.triggered.connect(self._retry_failed)
            menu.exec(self.table.viewport().mapToGlobal(position))

        def _header_menu(self, position) -> None:  # noqa: ANN001
            menu = QMenu(self)
            header = self.table.horizontalHeader()
            for column in (COL_FOLDER, COL_SIZE, COL_ATTEMPTS, COL_REMOTE):
                name = self.file_model.headerData(column, Qt.Orientation.Horizontal)
                action = QAction(name, menu, checkable=True)
                action.setChecked(not self.table.isColumnHidden(column))
                action.toggled.connect(lambda shown, column=column: self.table.setColumnHidden(column, not shown))
                menu.addAction(action)
            menu.exec(header.mapToGlobal(position))

        def _reveal(self, record: QueueRecord | None) -> None:
            if record is None:
                return
            import subprocess

            command = _reveal_command(str(record.path), sys.platform)
            if command is not None and record.path.exists():
                try:
                    subprocess.Popen(command, close_fds=True)
                    return
                except OSError:
                    pass
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(record.path.parent)))

        # -------------------------------------------------------------- window

        def _close_now(self) -> None:
            self._force_close = True
            self.close()

        def _restore_geometry(self) -> None:
            geometry = self._settings.value("main/geometry")
            if geometry is not None:
                self.restoreGeometry(geometry)

        def closeEvent(self, event) -> None:  # noqa: ANN001, N802
            queued = self._counts.get(FileStatus.PENDING, 0) + self._counts.get(FileStatus.UPLOADING, 0)
            if not self._force_close and self.worker is not None and queued:
                box = QMessageBox(self)
                box.setIcon(QMessageBox.Icon.Question)
                box.setWindowTitle("Uploads in Progress")
                box.setText(f"{queued:,} file(s) haven't been uploaded yet.")
                box.setInformativeText(
                    "Keep uploading in the background after this window closes, or stop now "
                    "and upload them the next time sync runs."
                )
                keep = box.addButton("Continue in Background", QMessageBox.ButtonRole.AcceptRole)
                stop = box.addButton("Stop and Quit", QMessageBox.ButtonRole.DestructiveRole)
                box.addButton(QMessageBox.StandardButton.Cancel)
                box.setDefaultButton(keep)
                box.exec()
                clicked = box.clickedButton()
                if clicked is keep:
                    event.ignore()
                    if self._ready_for_background():
                        self._after_window_sync(
                            lambda: self._run_task(
                                "Moving sync to the background…",
                                lambda: control.start_sync(self.config_path, self.service_manager),
                                "Background sync is running.",
                                on_done=self._close_now,
                            )
                        )
                    return
                if clicked is not stop:
                    event.ignore()
                    return
            self._settings.setValue("main/geometry", self.saveGeometry())
            self._stop()
            super().closeEvent(event)

    from immich_sync_helper.gui.single_instance import (
        ActivationServer,
        bring_to_front,
        request_activation,
    )

    app = QApplication([])
    app.setApplicationName("Immich Sync Helper")
    if request_activation(config_path):
        # Already open for this config: that window comes forward instead.
        print("Immich Sync Helper is already open; bringing its window to the front.")
        return 0
    palette_theme = theme.install_theme(app)
    app.setWindowIcon(theme.app_icon())
    window = MainWindow(config_path, palette_theme)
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


def _plural(count: int, word: str) -> str:
    return f"{count:,} {word}{'' if count == 1 else 's'}"


def _overview_status(
    *,
    syncing: bool,
    paused: bool,
    background: bool,
    service_installed: bool,
    queued: int,
    uploading: int,
    failed: int,
    folders: int,
) -> tuple[str, str, str]:
    """(tone, headline, detail) for the Overview page's status card."""
    failed_text = f"{_plural(failed, 'upload')} failed. Review them on the Files page." if failed else ""
    where = "Background sync" if background else "Sync"
    if not syncing:
        if service_installed:
            detail = "Background sync is set to start at login but isn't running. Click “Run in Background” to start it."
        elif not folders:
            detail = "Add a folder to upload from, then start syncing."
        else:
            detail = f"Start syncing to upload new photos and videos from {_plural(folders, 'folder')}."
        return ("danger" if failed else "", "Not syncing", " ".join(filter(None, [detail, failed_text])))
    if paused:
        waiting = f"{_plural(queued, 'file')} waiting." if queued else "Nothing is waiting."
        return ("warning", "Paused", f"{where} is paused. {waiting}")
    if queued:
        headline = f"Uploading {_plural(queued, 'file')}" if uploading else f"{_plural(queued, 'file')} queued"
        return ("accent", headline, failed_text or f"{where} is running.")
    if failed:
        return ("danger", "Up to date, with errors", failed_text)
    watching = f"Watching {_plural(folders, 'folder')} for new photos and videos."
    return ("success", "Up to date", watching if not background else f"{where} is running. {watching}")


def _tray_name(platform: str) -> str:
    return "menu bar icon" if platform == "darwin" else "tray icon"


def _tray_area(platform: str) -> str:
    return "menu bar" if platform == "darwin" else "system tray"


def _background_sync_state(status, *, here: bool) -> tuple[str, str, str]:  # noqa: ANN001
    """(tone, short state, explanation) for the Background sync card in Settings."""
    at_login = "It starts whenever you log in." if status.installed else "It doesn't start at login."
    if here:
        return (
            "accent",
            "Syncing in this window",
            "This window is syncing and stops when you close it. "
            "Continue in the background to keep uploading after it closes.",
        )
    if status.running:
        process = f" (process {status.pid})" if status.pid else ""
        return ("success", "Running", f"Uploading in the background{process}. {at_login}")
    if status.installed:
        return ("warning", "Stopped", "Background sync is set to start at login but isn't running now.")
    return ("", "Off", "Uploads new photos and videos without this window open. " + at_login)


def _batch_progress(previous_queued: int | None, queued: int, done: int) -> tuple[int, int]:
    """Track progress through the current backlog: (files done, files in the backlog).

    The queue only reports what is still waiting, so count how much it shrank
    between polls; the backlog resets once the queue is empty.
    """
    if queued <= 0:
        return 0, 0
    if previous_queued is not None and queued < previous_queued:
        done += previous_queued - queued
    return done, done + queued


def _activity_entry(event: str, message: str) -> tuple[str, str] | None:
    """(tone, text) for the activity feed, or None for events too noisy to show."""
    name = Path(message).name if message else ""
    if event == "uploaded":
        return "success", f"Uploaded {name}"
    if event == "duplicate":
        return "", f"{name} is already in Immich"
    if event == "unsupported":
        return "warning", f"{name} isn't a format Immich accepts"
    if event == "skipped":
        return "", f"Skipped {name}"
    if event == "queued":
        return "", f"Found {name}"
    if event == "failed":
        path, separator, error = message.partition(": ")
        if separator and ("/" in path or "\\" in path):
            return "danger", f"Couldn't upload {Path(path).name}: {error}"
        return "danger", message
    if event == "scan-complete":
        return "accent", f"Finished looking through folders ({message})" if message else "Finished looking through folders"
    if event == "connected":
        return "success", f"Connected to {message}" if message else "Connected"
    if event == "paused":
        return "warning", "Paused"
    if event == "resumed":
        return "accent", "Resumed"
    if event in {"connecting", "progress"}:
        return None
    return "", f"{event.replace('_', ' ').replace('-', ' ').capitalize()}: {name or message}"


def _server_host(url: str) -> str:
    if not url:
        return ""
    parts = urlsplit(url)
    return parts.netloc or url


def _connected_text(status: str, url: str) -> str:
    host = _server_host(url)
    if status.startswith("Immich ") and host:
        return f"Connected to {host} ({status})"
    return f"{status} — {host}" if host else status


def _reveal_command(path: str, platform: str) -> list[str] | None:
    """Command that opens the file manager with `path` selected, if the platform has one."""
    if platform == "darwin":
        return ["open", "-R", path]
    if platform == "win32":
        return ["explorer", f"/select,{path}"]
    return None


def _file_manager_name(platform: str) -> str:
    if platform == "darwin":
        return "Finder"
    if platform == "win32":
        return "Explorer"
    return "File Manager"


def _chunks(values: list, size: int):
    for index in range(0, len(values), size):
        yield values[index : index + size]
