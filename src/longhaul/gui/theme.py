"""Longhaul's selectable desktop themes, widget styling, and plot colors."""

from dataclasses import dataclass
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

DEFAULT_THEME = "longhaul"


@dataclass(frozen=True)
class SchematicColors:
    """Theme-aware colors shared by the widget and the PNG/SVG exports."""

    bg: QColor
    panel: QColor
    panel_border: QColor
    victim: QColor
    neighbor: QColor
    outer: QColor
    shield: QColor
    static0: QColor
    coupling: QColor
    outer_coupling: QColor
    ink: QColor
    muted: QColor
    grid: QColor
    is_dark: bool

    @classmethod
    def dark(cls) -> SchematicColors:
        return cls(
            bg=QColor("#101826"),
            panel=QColor("#162235"),
            panel_border=QColor("#73ead3"),
            victim=QColor("#73ead3"),
            neighbor=QColor("#7aa2f7"),
            outer=QColor("#697e9c"),
            shield=QColor("#8ca2bb"),
            static0=QColor("#9aa8be"),
            coupling=QColor("#f2b866"),
            outer_coupling=QColor("#9e8355"),
            ink=QColor("#e6edf7"),
            muted=QColor("#a8bbd2"),
            grid=QColor("#293a50"),
            is_dark=True,
        )

    @classmethod
    def light(cls) -> SchematicColors:
        return cls(
            bg=QColor("#ffffff"),
            panel=QColor("#f4f7fb"),
            panel_border=QColor("#0b7a6b"),
            victim=QColor("#0b7a6b"),
            neighbor=QColor("#2354b5"),
            outer=QColor("#718096"),
            shield=QColor("#526075"),
            static0=QColor("#5b6b80"),
            coupling=QColor("#b86206"),
            outer_coupling=QColor("#9c7844"),
            ink=QColor("#141e2e"),
            muted=QColor("#47576e"),
            grid=QColor("#cbd5e1"),
            is_dark=False,
        )

    @classmethod
    def from_palette(cls, palette: QPalette | None) -> SchematicColors:
        if palette is None:
            return cls.dark()
        surface = palette.color(QPalette.ColorRole.Window)
        return cls.dark() if surface.lightness() < 128 else cls.light()

    def for_role(self, role: str) -> QColor:
        if role == "victim":
            return self.victim
        if role in ("outer_left", "outer_right", "outer"):
            return self.outer
        if role == "shield":
            return self.shield
        if role == "static0":
            return self.static0
        if role in ("left", "right", "neighbor"):
            return self.neighbor
        if role == "coupling":
            return self.coupling
        if role == "outer_coupling":
            return self.outer_coupling
        return self.ink


_TOKEN_ALIASES = {
    "WINDOW": "window",
    "BASE": "base",
    "PANEL": "panel",
    "CONTROL": "control",
    "HOVER": "hover",
    "BORDER": "border",
    "INDICATOR_BORDER": "indicator_border",
    "GRID": "grid",
    "INK": "ink",
    "MUTED": "muted",
    "DISABLED": "disabled",
    "ACCENT": "accent",
    "ACCENT_HOVER": "accent_hover",
    "ACCENT_PRESSED": "accent_pressed",
    "ON_ACCENT": "on_accent",
    "SELECTION": "selection",
    "WARNING": "warning",
    "ERROR": "error",
    "SERIES": "series",
    "PLOT_STYLE": "plot",
}


@dataclass(frozen=True)
class Theme:
    """Every color one GUI theme paints with (plus its export-independent plot style)."""

    name: str
    label: str
    window: str
    base: str
    panel: str
    control: str
    hover: str
    border: str
    indicator_border: str
    grid: str
    ink: str
    muted: str
    disabled: str
    accent: str
    accent_hover: str
    accent_pressed: str
    on_accent: str
    selection: str
    warning: str
    error: str
    plot: PlotStyle
    schematic: SchematicColors
    log_kv: str
    log_match_bg: str
    log_match_fg: str
    log_current_bg: str
    log_current_fg: str
    heat_stops: tuple[str, ...]
    padlock_halo: str
    padlock_shackle: str
    padlock_body: str

    @property
    def series(self) -> tuple[str, ...]:
        return self.plot.series

    @property
    def plot_style(self) -> PlotStyle:
        return self.plot

    def __getattr__(self, name: str):
        field = _TOKEN_ALIASES.get(name)
        if field is not None:
            return getattr(self, field)
        raise AttributeError(name)


_LONGHAUL_COLORS = {
    "name": "longhaul",
    "label": "Longhaul",
    "window": "#101826",
    "base": "#0c1421",
    "panel": "#162235",
    "control": "#202e44",
    "hover": "#2a3c56",
    "border": "#405472",
    "indicator_border": "#6d84a2",
    "grid": "#293a50",
    "ink": "#e6edf7",
    "muted": "#a8bbd2",
    "disabled": "#8595ac",
    "accent": "#73ead3",
    "accent_hover": "#a3f4e4",
    "accent_pressed": "#4fcbb6",
    "on_accent": "#0a2825",
    "selection": "#28536e",
    "warning": "#f4c474",
    "error": "#ff8c9e",
}

# Racing: the livery palette as published by third-party color references
# (no official guide exists): navy #131e39 (panels), yellow #fdd900 (accent)
# and silver #c0bfbf (muted text). The other tokens are derived from them
# for contrast; warning is orange so it never reads as the accent.
_RACING_COLORS = {
    "name": "racing",
    "label": "Racing",
    "window": "#0b1430",
    "base": "#0a1128",
    "panel": "#131e39",
    "control": "#18264f",
    "hover": "#22346a",
    "border": "#6375a5",
    "indicator_border": "#b9c4dd",
    "grid": "#243458",
    "ink": "#f1f5ff",
    "muted": "#c0bfbf",
    "disabled": "#8793b0",
    "accent": "#fdd900",
    "accent_hover": "#ffe54d",
    "accent_pressed": "#d9b800",
    "on_accent": "#0b1430",
    "selection": "#2a4d9b",
    "warning": "#ff9f43",
    "error": "#ffb3c1",
}

LIGHT_PLOT_STYLE = PlotStyle(
    figure="#ffffff",
    surface="#f4f7fb",
    ink="#141e2e",
    muted="#47576e",
    grid="#cbd5e1",
    accent="#0b7a6b",
    series=("#0b7a6b", "#c05621", "#2354b5", "#6b46c1", "#b83280",
            "#2f855a", "#975a16", "#2b6cb0"),
    failed="#c53030",
)


def _longhaul_theme() -> Theme:
    colors = _LONGHAUL_COLORS
    return Theme(
        **colors,
        plot=PlotStyle(
            figure=colors["window"], surface=colors["base"], ink=colors["ink"],
            muted=colors["muted"], grid=colors["grid"], accent=colors["accent"],
            series=("#62d9f4", colors["warning"], "#b7a2ff", colors["accent"],
                    "#fa99be", "#ff9b79", "#b6d980", "#93b8ff"),
            failed=colors["error"],
        ),
        schematic=SchematicColors.dark(),
        log_kv="#8ec5ff",
        log_match_bg="#4d4018",
        log_match_fg="#f9e79f",
        log_current_bg="#d49b24",
        log_current_fg="#0c1421",
        heat_stops=("#4b6bff", "#9b5de5", "#f15bb5", "#ff924c", "#fee440"),
        padlock_halo="#10151a",
        padlock_shackle="#f5f7f9",
        padlock_body="#12a594",
    )


def _racing_theme() -> Theme:
    colors = _RACING_COLORS
    return Theme(
        **colors,
        plot=PlotStyle(
            figure=colors["window"], surface=colors["base"], ink=colors["ink"],
            muted=colors["muted"], grid=colors["grid"], accent=colors["accent"],
            series=("#fdd900", "#ff8c42", "#c7d0e4", "#4da3ff",
                    "#7fe0ff", "#a78bfa", "#3ddc97", "#ff7ac8"),
            failed=colors["error"],
        ),
        schematic=SchematicColors(
            bg=QColor(colors["window"]),
            panel=QColor(colors["panel"]),
            panel_border=QColor(colors["accent"]),
            victim=QColor(colors["accent"]),
            neighbor=QColor("#4da3ff"),
            outer=QColor("#6375a5"),
            shield=QColor("#b9c4dd"),
            static0=QColor("#8793b0"),
            coupling=QColor("#ff8c42"),
            outer_coupling=QColor("#a8642a"),
            ink=QColor(colors["ink"]),
            muted=QColor(colors["muted"]),
            grid=QColor(colors["grid"]),
            is_dark=True,
        ),
        log_kv="#8fc7ff",
        log_match_bg="#4a3a00",
        log_match_fg="#ffe58a",
        log_current_bg="#fdd900",
        log_current_fg="#0b1430",
        heat_stops=("#4da3ff", "#7b61ff", "#ff7ac8", "#ff8c42", "#fdd900"),
        padlock_halo="#060b1c",
        padlock_shackle="#f1f5ff",
        padlock_body="#fdd900",
    )


THEMES: dict[str, Theme] = {
    "longhaul": _longhaul_theme(),
    "racing": _racing_theme(),
}

# Default-theme aliases for non-GUI callers and older tests; GUI painting code
# reads current_theme() (or a passed-in Theme) instead.
WINDOW = THEMES[DEFAULT_THEME].window
BASE = THEMES[DEFAULT_THEME].base
PANEL = THEMES[DEFAULT_THEME].panel
CONTROL = THEMES[DEFAULT_THEME].control
HOVER = THEMES[DEFAULT_THEME].hover
BORDER = THEMES[DEFAULT_THEME].border
INDICATOR_BORDER = THEMES[DEFAULT_THEME].indicator_border
GRID = THEMES[DEFAULT_THEME].grid
INK = THEMES[DEFAULT_THEME].ink
MUTED = THEMES[DEFAULT_THEME].muted
DISABLED = THEMES[DEFAULT_THEME].disabled
ACCENT = THEMES[DEFAULT_THEME].accent
ACCENT_HOVER = THEMES[DEFAULT_THEME].accent_hover
ACCENT_PRESSED = THEMES[DEFAULT_THEME].accent_pressed
ON_ACCENT = THEMES[DEFAULT_THEME].on_accent
SELECTION = THEMES[DEFAULT_THEME].selection
WARNING = THEMES[DEFAULT_THEME].warning
ERROR = THEMES[DEFAULT_THEME].error
PLOT_STYLE = THEMES[DEFAULT_THEME].plot

def current_theme() -> Theme:
    """The active GUI theme (defaults to Longhaul before any install).

    The installed theme's palette Window colour identifies it. A custom host
    palette (as some Qt hosts and tests set) is not one of our themes and
    falls back to the default, so host theming never recolours the GUI.
    """
    app = QApplication.instance()
    if isinstance(app, QApplication):
        try:
            window = app.palette().color(QPalette.ColorRole.Window).name().lower()
        except Exception:  # noqa: BLE001 - an unready app falls back to default
            window = ""
        for theme in THEMES.values():
            if theme.window.lower() == window:
                return theme
    return THEMES[DEFAULT_THEME]


def export_plot_style(theme_mode: str | None = "dark") -> PlotStyle:
    """The fixed export plot style (independent of the active GUI theme)."""
    return LIGHT_PLOT_STYLE if theme_mode == "light" else THEMES[DEFAULT_THEME].plot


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


def _resolve_theme(theme: str | Theme | None) -> Theme:
    if isinstance(theme, Theme):
        return theme
    if theme is None:
        return THEMES[DEFAULT_THEME]
    return THEMES.get(str(theme), THEMES[DEFAULT_THEME])


def _stylesheet(theme: Theme) -> str:
    return f"""
QMainWindow, QDialog {{ background: {theme.window}; }}
QToolTip {{
    background: {theme.control}; color: {theme.ink}; border: 1px solid {theme.border}; padding: 4px;
}}
QPushButton, QToolButton {{
    background: {theme.control}; color: {theme.ink}; border: 1px solid {theme.border};
    border-radius: 5px; padding: 4px 8px;
}}
QPushButton:hover, QToolButton:hover {{ background: {theme.hover}; }}
QPushButton:pressed, QToolButton:pressed, QToolButton:checked {{ background: {theme.selection}; }}
QPushButton:focus, QToolButton:focus {{ border-color: {theme.accent}; }}
QPushButton[primary="true"]:enabled {{
    background: {theme.accent}; color: {theme.on_accent}; border-color: {theme.accent}; font-weight: 600;
}}
QPushButton[primary="true"]:enabled:hover {{ background: {theme.accent_hover}; }}
QPushButton[primary="true"]:enabled:pressed {{ background: {theme.accent_pressed}; }}
QPushButton[primary="true"]:focus {{ border-color: {theme.on_accent}; }}
QPushButton:disabled, QToolButton:disabled {{
    color: {theme.disabled}; background: {theme.panel}; border-color: {theme.grid};
}}
QLineEdit, QAbstractSpinBox, QComboBox {{
    background: {theme.base}; color: {theme.ink}; border: 1px solid {theme.border};
    border-radius: 4px; padding: 3px 5px;
}}
QAbstractSpinBox QLineEdit {{ border: none; padding: 0; }}
QCheckBox:focus, QRadioButton:focus {{ color: {theme.accent}; }}
QLineEdit:focus, QAbstractSpinBox:focus, QComboBox:focus {{ border-color: {theme.accent}; }}
QLineEdit:disabled, QAbstractSpinBox:disabled, QComboBox:disabled {{
    background: {theme.panel}; color: {theme.disabled}; border-color: {theme.grid};
}}
QComboBox QAbstractItemView, QMenu {{
    background: {theme.panel}; color: {theme.ink}; border: 1px solid {theme.border};
    selection-background-color: {theme.selection}; selection-color: {theme.ink};
}}
QMenu::item {{ padding: 4px 20px; }}
QMenu::item:selected {{ background: {theme.selection}; }}
QMenu::item:disabled {{ color: {theme.disabled}; }}
QMenu::separator {{ height: 1px; background: {theme.grid}; margin: 3px 6px; }}
QTabWidget::pane {{ border: 1px solid {theme.grid}; border-radius: 5px; }}
QTabBar::tab {{
    color: {theme.muted}; background: {theme.window}; border-bottom: 2px solid {theme.grid};
    padding: 5px 12px; margin-right: 3px;
}}
QTabWidget#modeTabs > QTabBar::tab {{ padding: 8px 19px; font-weight: 600; }}
QTabBar::tab:hover {{ color: {theme.ink}; background: {theme.hover}; }}
QTabBar::tab:selected {{ color: {theme.accent}; background: {theme.panel}; border-color: {theme.accent}; }}
QTabBar::tab:selected:focus {{ color: {theme.on_accent}; background: {theme.accent}; }}
QTabBar::tab:disabled {{ color: {theme.disabled}; }}
QGroupBox {{
    border: 1px solid {theme.grid}; border-radius: 6px; margin-top: 0.7em; padding-top: 5px;
}}
QGroupBox::title {{
    subcontrol-origin: margin; left: 9px; padding: 0 4px; color: {theme.muted};
}}
QHeaderView {{ background: {theme.panel}; }}
QHeaderView::section {{
    color: {theme.muted}; background: {theme.panel}; border: 0;
    border-bottom: 1px solid {theme.grid}; border-right: 1px solid {theme.grid}; padding: 3px 6px;
}}
QHeaderView::down-arrow, QHeaderView::up-arrow {{
    subcontrol-position: right; width: 12px; right: 4px;
}}
QTableView, QTreeView, QListView {{
    border: 1px solid {theme.grid}; gridline-color: {theme.grid};
    selection-background-color: {theme.selection}; selection-color: {theme.ink};
}}
QTableCornerButton::section {{ background: {theme.panel}; border: 1px solid {theme.grid}; }}
QScrollBar:vertical {{ width: 9px; background: {theme.window}; }}
QScrollBar:horizontal {{ height: 9px; background: {theme.window}; }}
QScrollBar::handle {{ border-radius: 4px; margin: 1px; background: {theme.border}; }}
QScrollBar::handle:vertical {{ min-height: 24px; }}
QScrollBar::handle:horizontal {{ min-width: 24px; }}
QScrollBar::handle:hover {{ background: {theme.muted}; }}
QScrollBar::add-line, QScrollBar::sub-line {{ width: 0; height: 0; }}
QScrollBar::add-page, QScrollBar::sub-page {{ background: transparent; }}
QSplitter::handle {{ background: {theme.grid}; }}
QSplitter::handle:hover {{ background: {theme.accent}; }}
QFrame#routeCard {{ background: {theme.panel}; border: 1px solid {theme.grid}; border-radius: 7px; }}
QLabel[role="heading"] {{ color: {theme.accent}; font-weight: 600; }}
QLabel[role="muted"] {{ color: {theme.muted}; }}
QLabel[role="warning"] {{ color: {theme.warning}; }}
"""


_STYLESHEET = _stylesheet(THEMES[DEFAULT_THEME])


def install_theme(app: QApplication, theme: str | Theme | None = None) -> None:
    """Apply `theme` (default Longhaul) before constructing windows or dialogs."""
    chosen = _resolve_theme(theme)
    install_fonts()
    app.setStyle(_LonghaulStyle("Fusion", chosen))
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
        role.Window: chosen.window, role.WindowText: chosen.ink,
        role.Base: chosen.base, role.AlternateBase: chosen.panel, role.Text: chosen.ink,
        role.Button: chosen.control, role.ButtonText: chosen.ink,
        role.PlaceholderText: chosen.muted, role.BrightText: chosen.error,
        role.Light: chosen.border, role.Midlight: chosen.hover, role.Mid: chosen.border,
        role.Dark: chosen.grid, role.Shadow: chosen.base,
        role.Highlight: chosen.selection, role.HighlightedText: chosen.ink,
        role.Accent: chosen.accent,
        role.Link: chosen.accent, role.LinkVisited: chosen.plot.series[2],
        role.ToolTipBase: chosen.control, role.ToolTipText: chosen.ink,
    }.items():
        palette.setColor(key, QColor(color))
    for key in (role.WindowText, role.Text, role.ButtonText, role.PlaceholderText,
                role.HighlightedText, role.Accent):
        palette.setColor(QPalette.ColorGroup.Disabled, key, QColor(chosen.disabled))
    palette.setColor(QPalette.ColorGroup.Disabled, role.Highlight, QColor(chosen.control))
    app.setPalette(palette)
    app.setStyleSheet(_stylesheet(chosen))


class _LonghaulStyle(QProxyStyle):
    def __init__(self, key: str = "", theme: Theme | None = None) -> None:
        super().__init__(key)
        self.theme = THEMES[DEFAULT_THEME] if theme is None else theme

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
        theme = self.theme
        active_color = QColor(theme.accent if enabled else theme.disabled)
        edge = active_color if checked or mixed else QColor(
            theme.indicator_border if enabled else theme.border)
        rect = QRectF(option.rect).adjusted(1, 1, -1, -1)
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QPen(edge, 1))
        painter.setBrush(QColor(theme.hover if option.state & flag.State_MouseOver
                                else theme.base))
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
        theme = self.theme
        color = (theme.muted if option.state & self.StateFlag.State_Enabled
                 else theme.disabled)
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QPen(QColor(color), 1.3, cap=Qt.PenCapStyle.RoundCap,
                            join=Qt.PenJoinStyle.RoundJoin))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawPath(path)
        painter.restore()
