"""Longhaul's fixed desktop palette, widget styling, and plot colors."""

from pathlib import Path
from weakref import WeakSet

from PyQt6.QtCore import QPointF, QRectF, Qt
from PyQt6.QtGui import (
    QColor,
    QFont,
    QFontDatabase,
    QGuiApplication,
    QPainter,
    QPainterPath,
    QPalette,
    QPen,
)
from PyQt6.QtWidgets import QApplication, QProxyStyle

from longhaul.sweep_plot import PlotStyle

WINDOW = "#101826"
BASE = "#0c1421"
PANEL = "#162235"
CONTROL = "#202e44"
HOVER = "#2a3c56"
BORDER = "#405472"
INDICATOR_BORDER = "#6d84a2"
GRID = "#293a50"
INK = "#e6edf7"
MUTED = "#a8bbd2"
DISABLED = "#8595ac"
ACCENT = "#73ead3"
ACCENT_HOVER = "#a3f4e4"
ACCENT_PRESSED = "#4fcbb6"
ON_ACCENT = "#0a2825"
SELECTION = "#28536e"
WARNING = "#f4c474"
ERROR = "#ff8c9e"

# Font fallback chains: Qt takes the first family installed, and for a glyph the
# chosen font lacks it tries the rest in order. Noto Sans and Noto Sans Mono
# are bundled in gui/fonts/ and registered with Qt via install_fonts(), so the
# GUI matches the screenshots even on hosts without system Noto (e.g. RHEL 8).
# DejaVu Sans supplies the few symbols Noto Sans lacks (e.g. →, ≥, ★); on
# minimal hosts without system DejaVu, install_fonts() registers matplotlib's
# bundled copy as fallback.
UI_FONTS = ("Noto Sans", "DejaVu Sans", "Liberation Sans", "Sans Serif")
MONO_FONTS = ("Noto Sans Mono", "DejaVu Sans Mono", "Liberation Mono", "monospace")
UI_POINT_SIZE = 9.0

FONTS_DIR = Path(__file__).parent / "fonts"
_BUNDLED_FONT_FILES = (
    "NotoSans-Regular.ttf",
    "NotoSans-Medium.ttf",
    "NotoSans-Bold.ttf",
    "NotoSans-Italic.ttf",
    "NotoSans-BoldItalic.ttf",
    "NotoSansMono-Regular.ttf",
    "NotoSansMono-Bold.ttf",
)
_LOADED_APPS: WeakSet[QGuiApplication] = WeakSet()


def _register_dejavu_fallback() -> None:
    try:
        import matplotlib
    except ImportError:
        return
    ttf_dir = Path(matplotlib.get_data_path()) / "fonts" / "ttf"
    for name in ("DejaVuSans.ttf", "DejaVuSans-Bold.ttf"):
        path = ttf_dir / name
        if path.is_file():
            QFontDatabase.addApplicationFont(str(path))


def install_fonts() -> bool:
    """Register the bundled Noto fonts (and DejaVu glyph fallback if absent) in Qt.

    Idempotent per QGuiApplication instance. Returns True if newly loaded,
    False if no application exists yet or fonts were already registered for it.
    """
    app = QGuiApplication.instance()
    if app is None or app in _LOADED_APPS:
        return False
    for name in _BUNDLED_FONT_FILES:
        path = FONTS_DIR / name
        if path.is_file():
            QFontDatabase.addApplicationFont(str(path))
    if "DejaVu Sans" not in QFontDatabase.families():
        _register_dejavu_fallback()
    _LOADED_APPS.add(app)
    return True


def mono_font(point_size: float = UI_POINT_SIZE) -> QFont:
    """Return a monospace QFont using MONO_FONTS (registering bundled fonts)."""
    install_fonts()
    font = QFont()
    font.setFamilies(list(MONO_FONTS))
    font.setStyleHint(QFont.StyleHint.Monospace)
    font.setHintingPreference(QFont.HintingPreference.PreferVerticalHinting)
    font.setPointSizeF(point_size if point_size > 0 else UI_POINT_SIZE)
    return font

PLOT_STYLE = PlotStyle(
    figure=WINDOW, surface=BASE, ink=INK, muted=MUTED, grid=GRID,
    accent=ACCENT, series=("#62d9f4", WARNING, "#b7a2ff", ACCENT, "#fa99be",
                          "#ff9b79", "#b6d980", "#93b8ff"), failed=ERROR,
)


def install_theme(app: QApplication) -> None:
    """Apply the same theme before constructing any windows or dialogs."""
    install_fonts()
    app.setStyle(_LonghaulStyle("Fusion"))
    app.styleHints().setColorScheme(Qt.ColorScheme.Dark)
    app.setAttribute(Qt.ApplicationAttribute.AA_DontUseNativeDialogs)
    font = QFont()
    font.setFamilies(list(UI_FONTS))
    font.setStyleHint(QFont.StyleHint.SansSerif)
    font.setHintingPreference(QFont.HintingPreference.PreferVerticalHinting)
    font.setPointSizeF(UI_POINT_SIZE)
    app.setFont(font)

    role = QPalette.ColorRole
    palette = QPalette()
    for key, color in {
        role.Window: WINDOW, role.WindowText: INK,
        role.Base: BASE, role.AlternateBase: PANEL, role.Text: INK,
        role.Button: CONTROL, role.ButtonText: INK,
        role.PlaceholderText: MUTED, role.BrightText: ERROR,
        role.Light: BORDER, role.Midlight: HOVER, role.Mid: BORDER,
        role.Dark: GRID, role.Shadow: BASE,
        role.Highlight: SELECTION, role.HighlightedText: INK, role.Accent: ACCENT,
        role.Link: ACCENT, role.LinkVisited: PLOT_STYLE.series[2],
        role.ToolTipBase: CONTROL, role.ToolTipText: INK,
    }.items():
        palette.setColor(key, QColor(color))
    for key in (role.WindowText, role.Text, role.ButtonText, role.PlaceholderText,
                role.HighlightedText, role.Accent):
        palette.setColor(QPalette.ColorGroup.Disabled, key, QColor(DISABLED))
    palette.setColor(QPalette.ColorGroup.Disabled, role.Highlight, QColor(CONTROL))
    app.setPalette(palette)
    app.setStyleSheet(_STYLESHEET)


class _LonghaulStyle(QProxyStyle):
    def drawPrimitive(self, element, option, painter, widget=None) -> None:
        primitive = self.PrimitiveElement
        if element in (primitive.PE_IndicatorSpinUp, primitive.PE_IndicatorSpinDown,
                       primitive.PE_IndicatorArrowUp, primitive.PE_IndicatorArrowDown):
            up = element in (primitive.PE_IndicatorSpinUp, primitive.PE_IndicatorArrowUp)
            self._draw_arrow(painter, option, up)
            return
        if element not in (primitive.PE_IndicatorCheckBox, primitive.PE_IndicatorRadioButton,
                           primitive.PE_IndicatorItemViewItemCheck):
            super().drawPrimitive(element, option, painter, widget)
            return

        flag = self.StateFlag
        radio = element == primitive.PE_IndicatorRadioButton
        checked = bool(option.state & flag.State_On)
        mixed = bool(option.state & flag.State_NoChange)
        enabled = bool(option.state & flag.State_Enabled)
        active_color = QColor(ACCENT if enabled else DISABLED)
        edge = active_color if checked or mixed else QColor(INDICATOR_BORDER if enabled else BORDER)
        rect = QRectF(option.rect).adjusted(1, 1, -1, -1)
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QPen(edge, 1))
        painter.setBrush(QColor(HOVER if option.state & flag.State_MouseOver else BASE))
        if radio:
            painter.drawEllipse(rect)
            if checked:
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(active_color)
                inset = rect.width() * 0.26
                painter.drawEllipse(rect.adjusted(inset, inset, -inset, -inset))
        else:
            painter.drawRoundedRect(rect, 2, 2)
            painter.setPen(QPen(active_color, 1.6, cap=Qt.PenCapStyle.RoundCap,
                                join=Qt.PenJoinStyle.RoundJoin))
            center = rect.center()
            if checked:
                mark = QPainterPath(center + QPointF(-3, 0))
                mark.lineTo(center + QPointF(-0.8, 2.6))
                mark.lineTo(center + QPointF(3.6, -2.7))
                painter.drawPath(mark)
            elif mixed:
                painter.drawLine(center + QPointF(-3, 0), center + QPointF(3, 0))
        painter.restore()

    def _draw_arrow(self, painter, option, up: bool) -> None:
        center = QRectF(option.rect).center()
        offset = 1.6 if up else -1.6
        path = QPainterPath(center + QPointF(-3, offset))
        path.lineTo(center + QPointF(0, -offset))
        path.lineTo(center + QPointF(3, offset))
        color = MUTED if option.state & self.StateFlag.State_Enabled else DISABLED
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QPen(QColor(color), 1.3, cap=Qt.PenCapStyle.RoundCap,
                            join=Qt.PenJoinStyle.RoundJoin))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawPath(path)
        painter.restore()


_STYLESHEET = f"""
QMainWindow, QDialog {{ background: {WINDOW}; }}
QToolTip {{
    background: {CONTROL}; color: {INK}; border: 1px solid {BORDER}; padding: 4px;
}}
QPushButton, QToolButton {{
    background: {CONTROL}; color: {INK}; border: 1px solid {BORDER};
    border-radius: 5px; padding: 4px 8px;
}}
QPushButton:hover, QToolButton:hover {{ background: {HOVER}; }}
QPushButton:pressed, QToolButton:pressed, QToolButton:checked {{ background: {SELECTION}; }}
QPushButton:focus, QToolButton:focus {{ border-color: {ACCENT}; }}
QPushButton[primary="true"]:enabled {{
    background: {ACCENT}; color: {ON_ACCENT}; border-color: {ACCENT}; font-weight: 600;
}}
QPushButton[primary="true"]:enabled:hover {{ background: {ACCENT_HOVER}; }}
QPushButton[primary="true"]:enabled:pressed {{ background: {ACCENT_PRESSED}; }}
QPushButton[primary="true"]:focus {{ border-color: {ON_ACCENT}; }}
QPushButton:disabled, QToolButton:disabled {{
    color: {DISABLED}; background: {PANEL}; border-color: {GRID};
}}
QLineEdit, QAbstractSpinBox, QComboBox {{
    background: {BASE}; color: {INK}; border: 1px solid {BORDER};
    border-radius: 4px; padding: 3px 5px;
}}
QAbstractSpinBox QLineEdit {{ border: none; padding: 0; }}
QCheckBox:focus, QRadioButton:focus {{ color: {ACCENT}; }}
QLineEdit:focus, QAbstractSpinBox:focus, QComboBox:focus {{ border-color: {ACCENT}; }}
QLineEdit:disabled, QAbstractSpinBox:disabled, QComboBox:disabled {{
    background: {PANEL}; color: {DISABLED}; border-color: {GRID};
}}
QComboBox QAbstractItemView, QMenu {{
    background: {PANEL}; color: {INK}; border: 1px solid {BORDER};
    selection-background-color: {SELECTION}; selection-color: {INK};
}}
QMenu::item {{ padding: 4px 20px; }}
QMenu::item:selected {{ background: {SELECTION}; }}
QMenu::item:disabled {{ color: {DISABLED}; }}
QMenu::separator {{ height: 1px; background: {GRID}; margin: 3px 6px; }}
QTabWidget::pane {{ border: 1px solid {GRID}; border-radius: 5px; }}
QTabBar::tab {{
    color: {MUTED}; background: {WINDOW}; border-bottom: 2px solid {GRID};
    padding: 5px 12px; margin-right: 3px;
}}
QTabWidget#modeTabs > QTabBar::tab {{ padding: 8px 19px; font-weight: 600; }}
QTabBar::tab:hover {{ color: {INK}; background: {HOVER}; }}
QTabBar::tab:selected {{ color: {ACCENT}; background: {PANEL}; border-color: {ACCENT}; }}
QTabBar::tab:selected:focus {{ color: {ON_ACCENT}; background: {ACCENT}; }}
QTabBar::tab:disabled {{ color: {DISABLED}; }}
QGroupBox {{
    border: 1px solid {GRID}; border-radius: 6px; margin-top: 0.7em; padding-top: 5px;
}}
QGroupBox::title {{
    subcontrol-origin: margin; left: 9px; padding: 0 4px; color: {MUTED};
}}
QHeaderView {{ background: {PANEL}; }}
QHeaderView::section {{
    color: {MUTED}; background: {PANEL}; border: 0;
    border-bottom: 1px solid {GRID}; border-right: 1px solid {GRID}; padding: 3px 6px;
}}
QHeaderView::down-arrow, QHeaderView::up-arrow {{
    subcontrol-position: right; width: 12px; right: 4px;
}}
QTableView, QTreeView, QListView {{
    border: 1px solid {GRID}; gridline-color: {GRID};
    selection-background-color: {SELECTION}; selection-color: {INK};
}}
QTableCornerButton::section {{ background: {PANEL}; border: 1px solid {GRID}; }}
QScrollBar:vertical {{ width: 9px; background: {WINDOW}; }}
QScrollBar:horizontal {{ height: 9px; background: {WINDOW}; }}
QScrollBar::handle {{ border-radius: 4px; margin: 1px; background: {BORDER}; }}
QScrollBar::handle:vertical {{ min-height: 24px; }}
QScrollBar::handle:horizontal {{ min-width: 24px; }}
QScrollBar::handle:hover {{ background: {MUTED}; }}
QScrollBar::add-line, QScrollBar::sub-line {{ width: 0; height: 0; }}
QScrollBar::add-page, QScrollBar::sub-page {{ background: transparent; }}
QSplitter::handle {{ background: {GRID}; }}
QSplitter::handle:hover {{ background: {ACCENT}; }}
QFrame#routeCard {{ background: {PANEL}; border: 1px solid {GRID}; border-radius: 7px; }}
QLabel[role="heading"] {{ color: {ACCENT}; font-weight: 600; }}
QLabel[role="muted"] {{ color: {MUTED}; }}
QLabel[role="warning"] {{ color: {WARNING}; }}
"""
