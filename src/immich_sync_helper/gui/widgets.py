"""Building blocks for the desktop window. Imported only once PySide6 is known to exist."""

from __future__ import annotations

from pathlib import Path
from typing import Callable

from PySide6.QtCore import (
    QAbstractTableModel,
    QModelIndex,
    QPersistentModelIndex,
    QPointF,
    QRectF,
    QSize,
    QSortFilterProxyModel,
    Qt,
    Signal,
)
from PySide6.QtGui import QColor, QFontMetrics, QMouseEvent, QPainter, QPaintEvent, QPen
from PySide6.QtWidgets import (
    QAbstractButton,
    QFrame,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QProgressBar,
    QSizePolicy,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from immich_sync_helper.config import normalize_watch_path, normalize_watch_paths
from immich_sync_helper.gui import theme
from immich_sync_helper.models import FileStatus, QueueRecord


def label(text: str = "", name: str = "", *, wrap: bool = False) -> QLabel:
    widget = QLabel(text)
    if name:
        widget.setObjectName(name)
    widget.setWordWrap(wrap)
    return widget


def card(name: str = "Card") -> tuple[QFrame, QVBoxLayout]:
    frame = QFrame()
    frame.setObjectName(name)
    layout = QVBoxLayout(frame)
    layout.setContentsMargins(18, 16, 18, 16)
    layout.setSpacing(10)
    return frame, layout


def divider() -> QFrame:
    line = QFrame()
    line.setObjectName("Divider")
    return line


def setting_row(title: str, hint: str, control: QWidget | QHBoxLayout) -> QHBoxLayout:
    """Title and explanation on the left, the control on the right."""
    row = QHBoxLayout()
    row.setSpacing(16)
    text = QVBoxLayout()
    text.setSpacing(2)
    text.addWidget(label(title))
    if hint:
        text.addWidget(label(hint, "Hint", wrap=True))
    row.addLayout(text, stretch=1)
    if isinstance(control, QWidget):
        row.addWidget(control, alignment=Qt.AlignmentFlag.AlignVCenter)
    else:
        row.addLayout(control)
    return row


class ElidedLabel(QLabel):
    """A single-line label that shortens long text with an ellipsis instead of growing."""

    def __init__(self, text: str = "", name: str = "", mode=Qt.TextElideMode.ElideMiddle):  # noqa: ANN001
        super().__init__()
        if name:
            self.setObjectName(name)
        self._full = text
        self._mode = mode
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.setMinimumWidth(40)
        self.setText(text)

    def setText(self, text: str) -> None:  # noqa: N802
        self._full = text
        self.setToolTip(text if text else "")
        self._elide()

    def full_text(self) -> str:
        return self._full

    def resizeEvent(self, event) -> None:  # noqa: ANN001, N802
        super().resizeEvent(event)
        self._elide()

    def _elide(self) -> None:
        metrics = QFontMetrics(self.font())
        super().setText(metrics.elidedText(self._full, self._mode, max(0, self.width())))


class ToggleSwitch(QAbstractButton):
    """An on/off switch with the same API as a checkable button."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setCheckable(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

    def sizeHint(self) -> QSize:  # noqa: N802
        return QSize(40, 24)

    def paintEvent(self, event: QPaintEvent) -> None:  # noqa: N802
        p = theme.current()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = QRectF(1, 2, 38, 20)
        on = self.isChecked()
        track = QColor(p.accent if on else p.border)
        if not self.isEnabled():
            track = QColor(p.surface_alt)
            painter.setPen(QPen(QColor(p.border), 1))
        else:
            painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(track)
        painter.drawRoundedRect(rect, 10, 10)
        if self.hasFocus():
            painter.setPen(QColor(p.accent))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRoundedRect(rect.adjusted(-1, -1, 1, 1), 11, 11)
            painter.setPen(Qt.PenStyle.NoPen)
        painter.setPen(Qt.PenStyle.NoPen if self.isEnabled() else QPen(QColor(p.border), 1))
        painter.setBrush(QColor("#ffffff" if self.isEnabled() else p.surface))
        knob_x = rect.right() - 10 if on else rect.left() + 10
        painter.drawEllipse(QPointF(knob_x, rect.center().y()), 8, 8)
        painter.end()


class StatCard(QFrame):
    """A big number with a caption; clicking it jumps to the matching file list."""

    clicked = Signal()

    def __init__(self, caption: str, tone: str = ""):
        super().__init__()
        self.setObjectName("StatCard")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.tone = tone
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(2)
        top = QHBoxLayout()
        self.dot = QLabel()
        self.dot.setFixedSize(10, 10)
        top.addWidget(self.dot)
        top.addWidget(label(caption, "StatLabel"))
        top.addStretch(1)
        layout.addLayout(top)
        self.value = label("0", "StatValue")
        layout.addWidget(self.value)
        self.detail = label("", "Hint")
        layout.addWidget(self.detail)
        self.restyle()

    def restyle(self) -> None:
        color = theme.tone_color(self.tone, theme.current())
        self.dot.setStyleSheet(f"background: {color}; border-radius: 5px;")

    def set_value(self, value: int, detail: str = "") -> None:
        self.value.setText(f"{value:,}")
        self.detail.setText(detail)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton and self.rect().contains(event.position().toPoint()):
            self.clicked.emit()
        super().mouseReleaseEvent(event)


class StatusDot(QLabel):
    def __init__(self, size: int = 8):
        super().__init__()
        self._size = size
        self.setFixedSize(size, size)
        self.set_tone("")

    def set_tone(self, tone: str) -> None:
        self.tone = tone
        color = theme.tone_color(tone, theme.current())
        self.setStyleSheet(f"background: {color}; border-radius: {self._size // 2}px;")


# ------------------------------------------------------------------ folders


class _FolderRow(QWidget):
    remove = Signal(str)

    def __init__(self, path: str):
        super().__init__()
        self.path = path
        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 8, 8, 8)
        layout.setSpacing(12)
        self.icon = QLabel()
        self.icon.setFixedSize(22, 22)
        layout.addWidget(self.icon)
        text = QVBoxLayout()
        text.setSpacing(0)
        name = Path(path).name or path
        title = ElidedLabel(name, mode=Qt.TextElideMode.ElideRight)
        title.setStyleSheet("font-weight: 600;")
        text.addWidget(title)
        self.location = ElidedLabel(path, "Hint")
        text.addWidget(self.location)
        layout.addLayout(text, stretch=1)
        self.missing = label("Not found", "Hint")
        self.missing.setVisible(not Path(path).is_dir())
        layout.addWidget(self.missing)
        self.remove_button = QToolButton()
        self.remove_button.setObjectName("RowAction")
        self.remove_button.setToolTip("Stop watching this folder")
        self.remove_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.remove_button.clicked.connect(lambda: self.remove.emit(self.path))
        layout.addWidget(self.remove_button)
        self.restyle()

    def restyle(self) -> None:
        p = theme.current()
        self.icon.setPixmap(theme.icon("folder", p.accent, 22).pixmap(22, 22))
        self.remove_button.setIcon(theme.icon("close", p.muted, 16))
        self.missing.setStyleSheet(f"color: {p.warning};")


class FolderList(QListWidget):
    """The watched folders. Folders can be dropped onto it from the file manager."""

    changed = Signal()

    def __init__(self):
        super().__init__()
        self.setObjectName("FolderList")
        self.setAcceptDrops(True)
        self.setSelectionMode(QListWidget.SelectionMode.NoSelection)
        self.setVerticalScrollMode(QListWidget.ScrollMode.ScrollPerPixel)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._paths: list[str] = []

    def dragEnterEvent(self, event) -> None:  # noqa: ANN001, N802
        if folders_from_mime(event.mimeData()):
            event.acceptProposedAction()
            return
        event.ignore()

    def dragMoveEvent(self, event) -> None:  # noqa: ANN001, N802
        if folders_from_mime(event.mimeData()):
            event.acceptProposedAction()
            return
        event.ignore()

    def dropEvent(self, event) -> None:  # noqa: ANN001, N802
        folders = folders_from_mime(event.mimeData())
        if folders:
            self.add_watch_paths(folders)
            event.acceptProposedAction()
            return
        event.ignore()

    def set_watch_paths(self, paths: list[str]) -> None:
        self._paths = normalize_watch_paths(paths)
        self.clear()
        for path in self._paths:
            row = _FolderRow(path)
            row.remove.connect(self.remove_watch_path)
            item = QListWidgetItem(self)
            item.setSizeHint(QSize(0, 56))
            self.setItemWidget(item, row)

    def watch_paths(self) -> list[str]:
        return list(self._paths)

    def add_watch_paths(self, paths: list[str]) -> None:
        before = self._paths
        self.set_watch_paths([*self._paths, *paths])
        if self._paths != before:
            self.changed.emit()

    def remove_watch_path(self, path: str) -> None:
        self.set_watch_paths([existing for existing in self._paths if existing != path])
        self.changed.emit()

    def restyle(self) -> None:
        for index in range(self.count()):
            row = self.itemWidget(self.item(index))
            if isinstance(row, _FolderRow):
                row.restyle()


def folders_from_mime(mime_data) -> list[str]:  # noqa: ANN001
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


# ------------------------------------------------------------------ uploads


class UploadRow(QWidget):
    """One file being uploaded right now, with its progress."""

    def __init__(self, path: str, size_text: str):
        super().__init__()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 4, 0, 4)
        layout.setSpacing(4)
        top = QHBoxLayout()
        top.setSpacing(8)
        self.name = ElidedLabel(Path(path).name, mode=Qt.TextElideMode.ElideMiddle)
        self.name.setToolTip(path)
        top.addWidget(self.name, stretch=1)
        self.percent = label(size_text, "Hint")
        top.addWidget(self.percent)
        layout.addLayout(top)
        self.bar = QProgressBar()
        self.bar.setRange(0, 0)  # indeterminate until the first progress event
        self.bar.setTextVisible(False)
        layout.addWidget(self.bar)
        self.size_text = size_text

    def set_progress(self, sent: int, total: int) -> None:
        if total <= 0:
            return
        percent = int(sent * 100 / total)
        self.bar.setRange(0, 100)
        self.bar.setValue(percent)
        self.percent.setText(f"{percent}% of {self.size_text}")


# ------------------------------------------------------------------ file table

COLUMNS = ["Name", "Folder", "Size", "Status", "Attempts", "Remote ID"]
COL_NAME, COL_FOLDER, COL_SIZE, COL_STATUS, COL_ATTEMPTS, COL_REMOTE = range(len(COLUMNS))
RECORD_ROLE = Qt.ItemDataRole.UserRole + 1
SORT_ROLE = Qt.ItemDataRole.UserRole + 2
PROGRESS_ROLE = Qt.ItemDataRole.UserRole + 3


class FileTableModel(QAbstractTableModel):
    def __init__(self, *, status_text, format_size):  # noqa: ANN001
        super().__init__()
        self._records: list[QueueRecord] = []
        self._rows_by_path: dict[str, int] = {}
        self._progress: dict[str, tuple[int, int]] = {}
        self._status_text = status_text
        self._format_size = format_size

    def rowCount(self, parent: QModelIndex | QPersistentModelIndex = QModelIndex()) -> int:  # noqa: N802, B008
        return 0 if parent.isValid() else len(self._records)

    def columnCount(self, parent: QModelIndex | QPersistentModelIndex = QModelIndex()) -> int:  # noqa: N802, B008
        return 0 if parent.isValid() else len(COLUMNS)

    def headerData(self, section: int, orientation, role: int = Qt.ItemDataRole.DisplayRole):  # noqa: ANN001, N802
        if orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.DisplayRole:
            return COLUMNS[section]
        if orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.TextAlignmentRole:
            if section in (COL_SIZE, COL_ATTEMPTS):
                return int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            return int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        return None

    def data(self, index: QModelIndex | QPersistentModelIndex, role: int = Qt.ItemDataRole.DisplayRole):  # noqa: ANN201
        if not index.isValid():
            return None
        record = self._records[index.row()]
        column = index.column()
        if role == RECORD_ROLE:
            return record
        if role == PROGRESS_ROLE:
            return self._progress.get(str(record.path))
        if role == Qt.ItemDataRole.DisplayRole:
            if column == COL_NAME:
                return record.path.name
            if column == COL_FOLDER:
                return str(record.path.parent)
            if column == COL_SIZE:
                return self._format_size(record.size)
            if column == COL_STATUS:
                return self._display_status(record)
            if column == COL_ATTEMPTS:
                return str(record.attempts) if record.attempts else ""
            if column == COL_REMOTE:
                return record.remote_asset_id or ""
        if role == SORT_ROLE:
            if column == COL_SIZE:
                return record.size
            if column == COL_ATTEMPTS:
                return record.attempts
            if column == COL_STATUS:
                return record.status.value
            return str(self.data(index, Qt.ItemDataRole.DisplayRole) or "").lower()
        if role == Qt.ItemDataRole.ToolTipRole:
            if column in (COL_NAME, COL_FOLDER):
                return str(record.path)
            if column == COL_STATUS:
                return self._display_status(record)
            if column == COL_REMOTE and record.remote_asset_id:
                return record.remote_asset_id
        if role == Qt.ItemDataRole.TextAlignmentRole and column in (COL_SIZE, COL_ATTEMPTS):
            return int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        if role == Qt.ItemDataRole.ForegroundRole and column in (COL_FOLDER, COL_REMOTE, COL_SIZE, COL_ATTEMPTS):
            return QColor(theme.current().muted)
        return None

    def _display_status(self, record: QueueRecord) -> str:
        if record.status == FileStatus.UPLOADING:
            progress = self._progress.get(str(record.path))
            if progress and progress[1]:
                return f"Uploading {int(progress[0] * 100 / progress[1])}%"
        return self._status_text(record)

    def set_records(self, records: list[QueueRecord]) -> None:
        keys = [str(record.path) for record in records]
        if keys == [str(record.path) for record in self._records]:
            self._records = records
            if records:
                self.dataChanged.emit(self.index(0, 0), self.index(len(records) - 1, len(COLUMNS) - 1))
            return
        self.beginResetModel()
        self._records = records
        self._rows_by_path = {key: row for row, key in enumerate(keys)}
        self.endResetModel()

    def set_progress(self, path: str, sent: int, total: int) -> None:
        self._progress[path] = (sent, total)
        row = self._rows_by_path.get(path)
        if row is not None:
            cell = self.index(row, COL_STATUS)
            self.dataChanged.emit(cell, cell)

    def prune_progress(self, active_paths: set[str]) -> None:
        self._progress = {path: value for path, value in self._progress.items() if path in active_paths}


class FileFilterProxy(QSortFilterProxyModel):
    def __init__(self):
        super().__init__()
        self.statuses: set[FileStatus] | None = None
        self.text = ""
        self.setSortRole(SORT_ROLE)

    def set_statuses(self, statuses: set[FileStatus] | None) -> None:
        self.statuses = statuses
        self.invalidateFilter()

    def set_text(self, text: str) -> None:
        self.text = text.strip().lower()
        self.invalidateFilter()

    def filterAcceptsRow(self, source_row: int, source_parent) -> bool:  # noqa: ANN001, N802
        model = self.sourceModel()
        record: QueueRecord = model.data(model.index(source_row, 0, source_parent), RECORD_ROLE)
        if record is None:
            return False
        if self.statuses is not None and record.status not in self.statuses:
            return False
        if self.text:
            haystack = f"{record.path} {record.last_error or ''} {record.remote_asset_id or ''}".lower()
            return self.text in haystack
        return True


class StatusDelegate(QStyledItemDelegate):
    """Draws the status column as a colored dot plus text, with a bar while uploading."""

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex) -> None:
        record: QueueRecord | None = index.data(RECORD_ROLE)
        if record is None:
            super().paint(painter, option, index)
            return
        p = theme.current()
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        text = opt.text
        opt.text = ""
        style = opt.widget.style() if opt.widget else None
        if style is not None:
            style.drawControl(QStyle.ControlElement.CE_ItemViewItem, opt, painter, opt.widget)

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = option.rect.adjusted(10, 0, -8, 0)
        color = QColor(theme.status_color(record.status, p))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(color)
        painter.drawEllipse(QPointF(rect.left() + 4, rect.center().y() + 1), 4, 4)
        text_rect = rect.adjusted(16, 0, 0, 0)
        progress = index.data(PROGRESS_ROLE)
        if record.status == FileStatus.UPLOADING and progress and progress[1]:
            bar_width = min(80, max(0, text_rect.width() // 3))
            bar = QRectF(text_rect.right() - bar_width, text_rect.center().y() - 2, bar_width, 5)
            painter.setBrush(QColor(p.surface_alt))
            painter.drawRoundedRect(bar, 2.5, 2.5)
            painter.setBrush(color)
            painter.drawRoundedRect(QRectF(bar.left(), bar.top(), bar.width() * progress[0] / progress[1], bar.height()), 2.5, 2.5)
            text_rect.setRight(int(bar.left()) - 8)
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        painter.setPen(QColor(p.text if selected or record.status != FileStatus.FAILED else p.danger))
        metrics = QFontMetrics(option.font)
        painter.drawText(
            text_rect,
            int(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft),
            metrics.elidedText(text, Qt.TextElideMode.ElideRight, text_rect.width()),
        )
        painter.restore()


class EmptyState(QWidget):
    """A centered title and explanation; with `drop_folders`, folders can be dropped on it."""

    def __init__(self, title: str, body: str, *, drop_folders: Callable[[list[str]], None] | None = None):
        super().__init__()
        self._drop_folders = drop_folders
        self.setAcceptDrops(drop_folders is not None)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 40, 24, 40)
        layout.addStretch(1)
        self.title = label(title, "SectionTitle")
        self.title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self.title)
        self.body = label(body, "Muted", wrap=True)
        self.body.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self.body)
        layout.addStretch(1)

    def dragEnterEvent(self, event) -> None:  # noqa: ANN001, N802
        if self._drop_folders is not None and folders_from_mime(event.mimeData()):
            event.acceptProposedAction()
            return
        event.ignore()

    def dropEvent(self, event) -> None:  # noqa: ANN001, N802
        folders = folders_from_mime(event.mimeData()) if self._drop_folders is not None else []
        if folders:
            self._drop_folders(folders)
            event.acceptProposedAction()
            return
        event.ignore()
