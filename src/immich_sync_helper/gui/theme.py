"""Colors, stylesheet and painted icons for the desktop window.

The window uses Qt's Fusion style with a stylesheet built from a small set of
color tokens, so it looks the same on macOS, Windows and Linux and follows the
system's light or dark appearance (also when it changes while running).
Icons are drawn with QPainter, so the app ships no image files.
"""

from __future__ import annotations

from dataclasses import dataclass

from PySide6.QtCore import QObject, QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QGuiApplication, QIcon, QPainter, QPainterPath, QPalette, QPen, QPixmap
from PySide6.QtWidgets import QApplication, QStyleFactory

from immich_sync_helper.models import FileStatus


@dataclass(frozen=True)
class Palette:
    dark: bool
    window: str
    surface: str
    surface_alt: str
    sidebar: str
    border: str
    text: str
    muted: str
    accent: str
    accent_text: str
    accent_soft: str
    accent_hover: str
    success: str
    warning: str
    danger: str
    danger_soft: str
    selection: str


LIGHT = Palette(
    dark=False,
    window="#f5f6fa",
    surface="#ffffff",
    surface_alt="#f0f2f7",
    sidebar="#eceef5",
    border="#dfe2eb",
    text="#1b1d29",
    muted="#6b7083",
    accent="#4250af",
    accent_text="#ffffff",
    accent_soft="#e3e7f8",
    accent_hover="#36449a",
    success="#1a8f4c",
    warning="#b86e00",
    danger="#d23434",
    danger_soft="#fbe7e7",
    selection="#d6ddf7",
)

DARK = Palette(
    dark=True,
    window="#14151b",
    surface="#1d1f27",
    surface_alt="#252833",
    sidebar="#191a21",
    border="#2d303c",
    text="#e8e9f0",
    muted="#959bb0",
    accent="#9fb3fa",
    accent_text="#10131f",
    accent_soft="#283152",
    accent_hover="#b9c8fc",
    success="#4cc38a",
    warning="#f2b64a",
    danger="#ff6b6b",
    danger_soft="#3a2025",
    selection="#2f3963",
)


def status_color(status: FileStatus, palette: Palette) -> str:
    return {
        FileStatus.PENDING: palette.muted,
        FileStatus.UPLOADING: palette.accent,
        FileStatus.UPLOADED: palette.success,
        FileStatus.DUPLICATE: palette.muted,
        FileStatus.FAILED: palette.danger,
        FileStatus.REMOTE_TRASHED: palette.warning,
        FileStatus.UNSUPPORTED: palette.warning,
        FileStatus.SKIPPED: palette.muted,
    }.get(status, palette.muted)


def tone_color(tone: str, palette: Palette) -> str:
    return {
        "success": palette.success,
        "warning": palette.warning,
        "danger": palette.danger,
        "accent": palette.accent,
        "info": palette.accent,
    }.get(tone, palette.muted)


def stylesheet(p: Palette) -> str:
    return f"""
    QWidget {{
        color: {p.text};
        font-size: 13px;
    }}
    QMainWindow, QDialog, QWidget#Page, QWidget#Content {{
        background: {p.window};
    }}
    QScrollArea, QScrollArea > QWidget > QWidget {{
        background: transparent;
        border: none;
    }}
    QToolTip {{
        background: {p.surface};
        color: {p.text};
        border: 1px solid {p.border};
        padding: 4px 6px;
    }}

    /* ---- sidebar ---- */
    QFrame#Sidebar {{
        background: {p.sidebar};
        border-right: 1px solid {p.border};
    }}
    QLabel#AppName {{
        font-size: 15px;
        font-weight: 600;
    }}
    QPushButton#NavButton {{
        text-align: left;
        padding: 8px 12px;
        border: none;
        border-radius: 8px;
        background: transparent;
        color: {p.muted};
        font-weight: 500;
    }}
    QPushButton#NavButton:hover {{
        background: {p.surface_alt};
        color: {p.text};
    }}
    QPushButton#NavButton:checked {{
        background: {p.accent_soft};
        color: {p.text};
        font-weight: 600;
    }}
    QLabel#NavBadge {{
        background: {p.danger};
        color: #ffffff;
        border-radius: 9px;
        padding: 0 6px;
        font-size: 11px;
        font-weight: 600;
    }}

    /* ---- text ---- */
    QLabel#PageTitle {{
        font-size: 22px;
        font-weight: 600;
    }}
    QLabel#PageSubtitle, QLabel#Muted, QLabel#Hint {{
        color: {p.muted};
    }}
    QLabel#Hint {{
        font-size: 12px;
    }}
    QLabel#SectionTitle {{
        font-size: 14px;
        font-weight: 600;
    }}
    QLabel#HeroTitle {{
        font-size: 20px;
        font-weight: 600;
    }}
    QLabel#StatValue {{
        font-size: 26px;
        font-weight: 600;
    }}
    QLabel#StatLabel {{
        color: {p.muted};
        font-size: 12px;
        font-weight: 500;
    }}
    QLabel#Error {{
        background: {p.danger_soft};
        color: {p.danger};
        border-radius: 8px;
        padding: 8px 10px;
    }}
    QLabel#Banner {{
        background: {p.accent_soft};
        border-radius: 8px;
        padding: 8px 10px;
    }}

    /* ---- cards ---- */
    QFrame#Card, QFrame#StatCard {{
        background: {p.surface};
        border: 1px solid {p.border};
        border-radius: 12px;
    }}
    QFrame#StatCard:hover {{
        border-color: {p.accent};
    }}
    QFrame#DangerCard {{
        background: {p.surface};
        border: 1px solid {p.danger};
        border-radius: 12px;
    }}
    QFrame#Divider {{
        background: {p.border};
        max-height: 1px;
        min-height: 1px;
        border: none;
    }}

    /* ---- buttons ---- */
    QPushButton {{
        background: {p.surface};
        border: 1px solid {p.border};
        border-radius: 8px;
        padding: 6px 14px;
        min-height: 20px;
        font-weight: 500;
    }}
    QPushButton:hover {{
        background: {p.surface_alt};
    }}
    QPushButton:pressed {{
        background: {p.border};
    }}
    QPushButton:disabled {{
        color: {p.muted};
        background: {p.surface_alt};
        border-color: {p.surface_alt};
    }}
    QPushButton#Primary {{
        background: {p.accent};
        color: {p.accent_text};
        border: 1px solid {p.accent};
        font-weight: 600;
    }}
    QPushButton#Primary:hover {{
        background: {p.accent_hover};
        border-color: {p.accent_hover};
    }}
    QPushButton#Primary:disabled {{
        background: {p.surface_alt};
        border-color: {p.surface_alt};
        color: {p.muted};
    }}
    QPushButton#Danger {{
        color: {p.danger};
    }}
    QPushButton#Danger:hover {{
        background: {p.danger_soft};
        border-color: {p.danger};
    }}
    QPushButton#Flat, QToolButton#Flat {{
        background: transparent;
        border: none;
        color: {p.accent};
        padding: 4px 6px;
    }}
    QPushButton#Flat:hover, QToolButton#Flat:hover {{
        background: {p.accent_soft};
    }}
    QToolButton#RowAction {{
        background: transparent;
        border: none;
        border-radius: 6px;
        padding: 4px;
    }}
    QToolButton#RowAction:hover {{
        background: {p.danger_soft};
    }}

    /* ---- segmented / filter chips ---- */
    QPushButton#Chip {{
        background: transparent;
        border: 1px solid {p.border};
        border-radius: 14px;
        padding: 4px 12px;
        min-height: 18px;
        color: {p.muted};
    }}
    QPushButton#Chip:hover {{
        color: {p.text};
        border-color: {p.muted};
    }}
    QPushButton#Chip:checked {{
        background: {p.accent_soft};
        border-color: {p.accent};
        color: {p.text};
        font-weight: 600;
    }}
    QPushButton#Segment {{
        background: {p.surface_alt};
        border: 1px solid {p.border};
        border-radius: 0;
        padding: 6px 14px;
        color: {p.muted};
    }}
    QPushButton#Segment:checked {{
        background: {p.surface};
        color: {p.text};
        font-weight: 600;
    }}

    /* ---- inputs ---- */
    QLineEdit, QSpinBox, QComboBox {{
        background: {p.surface};
        border: 1px solid {p.border};
        border-radius: 8px;
        padding: 6px 10px;
        min-height: 20px;
        selection-background-color: {p.selection};
        selection-color: {p.text};
    }}
    QLineEdit:focus, QSpinBox:focus, QComboBox:focus {{
        border: 1px solid {p.accent};
    }}
    QLineEdit:disabled, QSpinBox:disabled, QComboBox:disabled {{
        color: {p.muted};
        background: {p.surface_alt};
    }}
    QComboBox::drop-down {{
        border: none;
        width: 22px;
    }}
    QComboBox QAbstractItemView {{
        background: {p.surface};
        border: 1px solid {p.border};
        selection-background-color: {p.accent_soft};
        selection-color: {p.text};
        outline: none;
        padding: 4px;
    }}
    QSpinBox::up-button, QSpinBox::down-button {{
        width: 18px;
        border: none;
        background: transparent;
    }}
    QCheckBox {{
        spacing: 8px;
    }}

    /* ---- lists and tables ---- */
    QTableView, QListWidget#Feed, QListWidget#FolderList {{
        background: {p.surface};
        border: 1px solid {p.border};
        border-radius: 12px;
        gridline-color: transparent;
        selection-background-color: {p.selection};
        selection-color: {p.text};
        alternate-background-color: {p.surface_alt};
        outline: none;
    }}
    QTableView::item {{
        padding: 0 8px;
        border: none;
    }}
    QListWidget#Feed::item {{
        padding: 6px 10px;
        border-bottom: 1px solid {p.surface_alt};
    }}
    QListWidget#FolderList::item {{
        border-bottom: 1px solid {p.surface_alt};
    }}
    QListWidget#FolderList::item:selected {{
        background: {p.selection};
    }}
    QHeaderView::section {{
        background: {p.surface};
        color: {p.muted};
        border: none;
        border-bottom: 1px solid {p.border};
        padding: 8px;
        font-size: 12px;
        font-weight: 600;
    }}
    QTableCornerButton::section {{
        background: {p.surface};
        border: none;
    }}

    /* ---- progress ---- */
    QProgressBar {{
        background: {p.surface_alt};
        border: none;
        border-radius: 4px;
        min-height: 8px;
        max-height: 8px;
        text-align: center;
        color: transparent;
    }}
    QProgressBar::chunk {{
        background: {p.accent};
        border-radius: 4px;
    }}

    /* ---- scrollbars ---- */
    QScrollBar:vertical {{
        background: transparent;
        width: 10px;
        margin: 2px;
    }}
    QScrollBar:horizontal {{
        background: transparent;
        height: 10px;
        margin: 2px;
    }}
    QScrollBar::handle {{
        background: {p.border};
        border-radius: 3px;
        min-height: 24px;
        min-width: 24px;
    }}
    QScrollBar::handle:hover {{
        background: {p.muted};
    }}
    QScrollBar::add-line, QScrollBar::sub-line, QScrollBar::add-page, QScrollBar::sub-page {{
        background: none;
        border: none;
        width: 0;
        height: 0;
    }}

    QStatusBar {{
        background: {p.window};
        color: {p.muted};
        border-top: 1px solid {p.border};
    }}
    QStatusBar::item {{
        border: none;
    }}
    QMenu {{
        background: {p.surface};
        border: 1px solid {p.border};
        border-radius: 8px;
        padding: 4px;
    }}
    QMenu::item {{
        padding: 6px 18px;
        border-radius: 6px;
    }}
    QMenu::item:selected {{
        background: {p.accent_soft};
    }}
    QMenu::separator {{
        height: 1px;
        background: {p.border};
        margin: 4px 6px;
    }}
    """


def _qpalette(p: Palette) -> QPalette:
    palette = QPalette()
    roles = {
        QPalette.ColorRole.Window: p.window,
        QPalette.ColorRole.WindowText: p.text,
        QPalette.ColorRole.Base: p.surface,
        QPalette.ColorRole.AlternateBase: p.surface_alt,
        QPalette.ColorRole.Text: p.text,
        QPalette.ColorRole.Button: p.surface,
        QPalette.ColorRole.ButtonText: p.text,
        QPalette.ColorRole.Highlight: p.accent,
        QPalette.ColorRole.HighlightedText: p.accent_text,
        QPalette.ColorRole.ToolTipBase: p.surface,
        QPalette.ColorRole.ToolTipText: p.text,
        QPalette.ColorRole.PlaceholderText: p.muted,
        QPalette.ColorRole.Link: p.accent,
        QPalette.ColorRole.Mid: p.border,
        QPalette.ColorRole.Midlight: p.surface_alt,
    }
    for role, color in roles.items():
        palette.setColor(role, QColor(color))
    for role in (QPalette.ColorRole.WindowText, QPalette.ColorRole.Text, QPalette.ColorRole.ButtonText):
        palette.setColor(QPalette.ColorGroup.Disabled, role, QColor(p.muted))
    return palette


def system_prefers_dark() -> bool:
    hints = QGuiApplication.styleHints()
    try:
        return hints.colorScheme() == Qt.ColorScheme.Dark
    except AttributeError:  # Qt < 6.5
        return QGuiApplication.palette().color(QPalette.ColorRole.Window).lightness() < 128


class Theme(QObject):
    """Applies the palette to the app and re-applies it when the system appearance flips."""

    changed = Signal()

    def __init__(self, app: QApplication):
        super().__init__(app)
        self.app = app
        self.palette = DARK if system_prefers_dark() else LIGHT
        fusion = QStyleFactory.create("Fusion")
        if fusion is not None:
            app.setStyle(fusion)
        self._apply()
        try:
            app.styleHints().colorSchemeChanged.connect(self._on_scheme_changed)
        except AttributeError:  # Qt < 6.5
            pass

    def _on_scheme_changed(self, *_args) -> None:  # noqa: ANN002
        palette = DARK if system_prefers_dark() else LIGHT
        if palette is not self.palette:
            self.palette = palette
            self._apply()
            self.changed.emit()

    def _apply(self) -> None:
        self.app.setPalette(_qpalette(self.palette))
        self.app.setStyleSheet(stylesheet(self.palette))


_theme: Theme | None = None


def install_theme(app: QApplication) -> Theme:
    global _theme
    if _theme is None:
        _theme = Theme(app)
    return _theme


def current() -> Palette:
    return _theme.palette if _theme is not None else LIGHT


# ------------------------------------------------------------------ icons


def icon(name: str, color: str, size: int = 18) -> QIcon:
    """A line icon drawn on a 24-unit grid, scaled to `size` device-independent px."""
    ratio = 2
    pixmap = QPixmap(size * ratio, size * ratio)
    pixmap.fill(Qt.GlobalColor.transparent)
    pixmap.setDevicePixelRatio(ratio)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.scale(size / 24, size / 24)
    pen = QPen(QColor(color), 2)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    painter.setPen(pen)
    painter.setBrush(Qt.BrushStyle.NoBrush)
    _draw_icon(painter, name, QColor(color))
    painter.end()
    return QIcon(pixmap)


def _draw_icon(painter: QPainter, name: str, color: QColor) -> None:  # noqa: C901
    if name == "overview":
        for x, y, h in ((3, 3, 9), (14, 3, 5), (14, 12, 9), (3, 16, 5)):
            painter.drawRoundedRect(QRectF(x, y, 7, h), 1.5, 1.5)
    elif name == "activity":
        painter.drawPolyline([QPointF(3, 12), QPointF(7, 12), QPointF(10, 4), QPointF(14, 20), QPointF(17, 12), QPointF(21, 12)])
    elif name == "folder":
        path = QPainterPath()
        path.moveTo(3, 7)
        path.quadTo(3, 5, 5, 5)
        path.lineTo(9, 5)
        path.lineTo(11, 7.5)
        path.lineTo(19, 7.5)
        path.quadTo(21, 7.5, 21, 9.5)
        path.lineTo(21, 17)
        path.quadTo(21, 19, 19, 19)
        path.lineTo(5, 19)
        path.quadTo(3, 19, 3, 17)
        path.closeSubpath()
        painter.drawPath(path)
    elif name == "settings":
        for y, knob in ((6, 15), (12, 8), (18, 13)):
            painter.drawLine(QPointF(3, y), QPointF(21, y))
            painter.save()
            painter.setBrush(QColor(color))
            painter.drawEllipse(QPointF(knob, y), 2.2, 2.2)
            painter.restore()
    elif name == "plus":
        painter.drawLine(QPointF(12, 5), QPointF(12, 19))
        painter.drawLine(QPointF(5, 12), QPointF(19, 12))
    elif name == "close":
        painter.drawLine(QPointF(6, 6), QPointF(18, 18))
        painter.drawLine(QPointF(18, 6), QPointF(6, 18))
    elif name == "play":
        path = QPainterPath()
        path.moveTo(8, 5)
        path.lineTo(19, 12)
        path.lineTo(8, 19)
        path.closeSubpath()
        painter.setBrush(color)
        painter.drawPath(path)
    elif name == "pause":
        painter.setBrush(color)
        painter.drawRoundedRect(QRectF(6.5, 5, 3.5, 14), 1, 1)
        painter.drawRoundedRect(QRectF(14, 5, 3.5, 14), 1, 1)
    elif name == "stop":
        painter.setBrush(color)
        painter.drawRoundedRect(QRectF(6, 6, 12, 12), 2, 2)
    elif name == "retry":
        painter.drawArc(QRectF(4, 4, 16, 16), 40 * 16, 290 * 16)
        painter.drawPolyline([QPointF(19, 3.5), QPointF(19, 8.5), QPointF(14, 8.5)])
    elif name == "search":
        painter.drawEllipse(QRectF(4, 4, 12, 12))
        painter.drawLine(QPointF(14.5, 14.5), QPointF(20, 20))
    elif name == "upload":
        painter.drawLine(QPointF(12, 19), QPointF(12, 6))
        painter.drawPolyline([QPointF(6.5, 11), QPointF(12, 5.5), QPointF(17.5, 11)])
    elif name == "dot":
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(color)
        painter.drawEllipse(QPointF(12, 12), 5, 5)
    elif name == "external":
        painter.drawPolyline([QPointF(14, 4), QPointF(20, 4), QPointF(20, 10)])
        painter.drawLine(QPointF(20, 4), QPointF(11, 13))
        painter.drawPolyline([QPointF(17, 14), QPointF(17, 20), QPointF(4, 20), QPointF(4, 7), QPointF(10, 7)])


def app_icon() -> QIcon:
    """Rounded accent tile with an upload arrow, used for the window and dialogs."""
    size = 128
    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor(LIGHT.accent))
    painter.drawRoundedRect(QRectF(8, 8, 112, 112), 28, 28)
    pen = QPen(QColor("#ffffff"), 12)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    painter.setPen(pen)
    painter.drawLine(QPointF(64, 92), QPointF(64, 40))
    painter.drawPolyline([QPointF(42, 60), QPointF(64, 38), QPointF(86, 60)])
    painter.end()
    return QIcon(pixmap)
