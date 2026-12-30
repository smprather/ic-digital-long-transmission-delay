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


def relative_luminance(colour: str) -> float:
    """WCAG relative luminance of a #rrggbb colour."""
    value = colour.lstrip("#")
    channels = [int(value[i:i + 2], 16) / 255.0 for i in (0, 2, 4)]
    linear = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4
              for c in channels]
    return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]


def contrast_ratio(foreground: str, background: str) -> float:
    """WCAG contrast ratio between two #rrggbb colours."""
    high, low = sorted((relative_luminance(foreground),
                        relative_luminance(background)), reverse=True)
    return (high + 0.05) / (low + 0.05)


@dataclass(frozen=True)
class PlotData:
    """Theme-independent plot data colours, before per-theme contrast filtering."""

    series: tuple[str, ...]
    heat_stops: tuple[str, ...]
    failed: str
    scatter_best: str
    scatter_front: str
    trace_text: tuple[str, ...]


_PLOT_DATA_SERIES = ("#62d9f4", "#f4c474", "#b7a2ff", "#73ead3",
                     "#fa99be", "#ff9b79", "#b6d980", "#93b8ff")
PLOT_DATA = PlotData(
    series=_PLOT_DATA_SERIES,
    heat_stops=("#4b6bff", "#9b5de5", "#f15bb5", "#ff924c", "#fee440"),
    failed="#ff8c9e",
    scatter_best="#73ead3",
    scatter_front="#73ead3",
    trace_text=_PLOT_DATA_SERIES,
)


@dataclass(frozen=True)
class ResolvedPlotData:
    """The fixed plot data palette after contrast filtering for one theme."""

    series: tuple[str, ...]
    heat_stops: tuple[str, ...]
    failed: str
    scatter_best: str
    scatter_front: str
    trace_text: tuple[str, ...]


def resolve_plot_data(surface: str, figure: str, ink: str,
                      data: PlotData = PLOT_DATA) -> ResolvedPlotData:
    """Filter the fixed plot data palette for one theme's plot surfaces.

    Series and heat-stop entries below 3:1 against either the plot surface or
    the figure are dropped in order; a single mark (best star, Pareto front,
    failed) below 3:1 raises instead of being replaced; trace-text entries
    below 4.5:1 fall back entry-by-entry to `ink`."""
    def meets(colour: str, minimum: float) -> bool:
        return (contrast_ratio(colour, surface) >= minimum
                and contrast_ratio(colour, figure) >= minimum)

    graphic = CONTRAST_MINIMUM[LARGE_TEXT_OR_GRAPHIC]
    body = CONTRAST_MINIMUM[BODY_TEXT]
    for role, colour in (("scatter best", data.scatter_best),
                         ("scatter front", data.scatter_front),
                         ("failed", data.failed)):
        if not meets(colour, graphic):
            raise ValueError(
                f"plot mark {role} colour {colour} has less than {graphic:g}:1 "
                f"contrast against plot surface {surface} and figure {figure}")
    return ResolvedPlotData(
        series=tuple(c for c in data.series if meets(c, graphic)),
        heat_stops=tuple(c for c in data.heat_stops if meets(c, graphic)),
        failed=data.failed,
        scatter_best=data.scatter_best,
        scatter_front=data.scatter_front,
        trace_text=tuple(c if meets(c, body) else ink for c in data.trace_text),
    )


@dataclass(frozen=True)
class SchematicColors:
    """Theme-aware colors shared by the widget and the PNG/SVG exports."""

    bg: QColor
    panel: QColor
    panel_border: QColor
    heading: QColor
    driver: QColor
    highlight: QColor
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
            heading=QColor("#73ead3"),
            driver=QColor("#73ead3"),
            highlight=QColor("#73ead3"),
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
            heading=QColor("#0b7a6b"),
            driver=QColor("#0b7a6b"),
            highlight=QColor("#0b7a6b"),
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


@dataclass(frozen=True)
class SyntaxPalette:
    """Foreground colours for the nine SPICE semantic token roles."""

    variable: str
    type: str
    function: str
    keyword: str
    property: str
    string: str
    number: str
    comment: str
    operator: str

    def color_for(self, role: str) -> str | None:
        return getattr(self, role, None)


# Dark palette tuned to match Longhaul's report.css / dark surfaces (#101826, #080e1f)
# with WCAG AA (>= 4.5:1) contrast on every role.
DARK_SYNTAX_PALETTE = SyntaxPalette(
    variable="#93b8ff",
    type="#62d9f4",
    function="#73ead3",
    keyword="#c699ff",
    property="#f4c474",
    string="#b6d980",
    number="#ff9b79",
    comment="#8aa2bf",
    operator="#c2d0e2",
)

LIGHT_SYNTAX_PALETTE = SyntaxPalette(
    variable="#1e40af",
    type="#0e7490",
    function="#0b7a6b",
    keyword="#6b21a8",
    property="#9a3412",
    string="#3f6212",
    number="#b45309",
    comment="#475569",
    operator="#334155",
)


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
    "HEADING": "heading",
    "TAB_SELECTED": "tab_selected",
    "TAB_SELECTED_FG": "tab_selected_fg",
    "TAB_SELECTED_HOVER": "tab_selected_hover",
    "TAB_SELECTED_BORDER": "tab_selected_border",
    "TAB_SELECTED_FOCUS_BG": "tab_selected_focus_bg",
    "TAB_SELECTED_FOCUS_FG": "tab_selected_focus_fg",
    "TAB_HOVER": "tab_hover",
    "TAB_HOVER_FG": "tab_hover_fg",
    "SLIDER_HANDLE": "slider_handle",
    "SLIDER_GROOVE": "slider_groove",
    "SLIDER_GROOVE_ACTIVE": "slider_groove_active",
    "CHECK_INDICATOR": "check_indicator",
    "FOCUS_RING": "focus_ring",
    "FOCUS_TEXT": "focus_text",
    "SCROLLBAR_HOVER": "scrollbar_hover",
    "MENU_SELECTION": "menu_selection",
    "RESULT_VALUE": "result_value",
    "LINK": "link",
    "LINK_VISITED": "link_visited",
    "LOG_INFO": "log_info",
    "SCATTER_BEST": "scatter_best",
    "SCATTER_FRONT": "scatter_front",
    "STATUS_RUNNING": "status_running",
    "SPLITTER_HOVER": "splitter_hover",
    "PADLOCK_LOCKED": "padlock_locked",
    "PADLOCK_UNLOCKED": "padlock_unlocked",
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
    heading: str
    heading_bold: bool
    tab_selected: str
    tab_selected_fg: str
    tab_selected_hover: str
    tab_selected_border: str
    tab_selected_focus_bg: str
    tab_selected_focus_fg: str
    tab_hover: str
    tab_hover_fg: str
    slider_handle: str
    slider_groove: str
    slider_groove_active: str
    check_indicator: str
    focus_ring: str
    focus_text: str
    scrollbar_hover: str
    menu_selection: str
    result_value: str
    link: str
    link_visited: str
    log_info: str
    scatter_best: str
    scatter_front: str
    status_running: str
    splitter_hover: str
    padlock_locked: str
    padlock_unlocked: str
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

    @property
    def series(self) -> tuple[str, ...]:
        return self.plot.series

    @property
    def plot_style(self) -> PlotStyle:
        return self.plot

    @property
    def primary_button(self) -> str:
        return self.accent

    @property
    def primary_button_hover(self) -> str:
        return self.accent_hover

    @property
    def primary_button_pressed(self) -> str:
        return self.accent_pressed

    @property
    def on_primary_button(self) -> str:
        return self.on_accent

    @property
    def padlock_body(self) -> str:
        return self.padlock_locked

    def __getattr__(self, name: str):
        field = _TOKEN_ALIASES.get(name)
        if field is not None:
            return getattr(self, field)
        raise AttributeError(name)


BODY_TEXT = "body-text"
LARGE_TEXT_OR_GRAPHIC = "large-text-or-graphic"
DECORATION = "decoration"
CONTRAST_MINIMUM = {BODY_TEXT: 4.5, LARGE_TEXT_OR_GRAPHIC: 3.0}

# Every colour slot declares its contrast class. Body text needs WCAG AA 4.5:1
# on each surface it sits on; large/bold text, graphics, borders, indicators
# and fills carrying text need 3:1; decorative fills are not constrained.
# Slots marked DECORATION either paint only a surface/fill (with its text
# colour covered separately by the foreground slot's rule) or are existing
# Longhaul separators/handles whose exact previous colour is below 3:1 and
# must stay unchanged.
SLOT_CLASSES: dict[str, str] = {
    "window": DECORATION,
    "base": DECORATION,
    "panel": DECORATION,
    "control": DECORATION,
    "hover": DECORATION,
    "border": DECORATION,
    "indicator_border": LARGE_TEXT_OR_GRAPHIC,
    "grid": DECORATION,
    "ink": BODY_TEXT,
    "muted": BODY_TEXT,
    "disabled": LARGE_TEXT_OR_GRAPHIC,
    "accent": LARGE_TEXT_OR_GRAPHIC,
    "accent_hover": LARGE_TEXT_OR_GRAPHIC,
    "accent_pressed": LARGE_TEXT_OR_GRAPHIC,
    "on_accent": BODY_TEXT,
    "selection": DECORATION,
    "warning": BODY_TEXT,
    "error": BODY_TEXT,
    "heading": LARGE_TEXT_OR_GRAPHIC,
    "tab_selected": DECORATION,
    "tab_selected_fg": BODY_TEXT,
    "tab_selected_hover": DECORATION,
    "tab_selected_border": LARGE_TEXT_OR_GRAPHIC,
    "tab_selected_focus_bg": LARGE_TEXT_OR_GRAPHIC,
    "tab_selected_focus_fg": BODY_TEXT,
    "tab_hover": DECORATION,
    "tab_hover_fg": BODY_TEXT,
    "slider_handle": LARGE_TEXT_OR_GRAPHIC,
    "slider_groove": DECORATION,
    "slider_groove_active": DECORATION,
    "check_indicator": LARGE_TEXT_OR_GRAPHIC,
    "focus_ring": LARGE_TEXT_OR_GRAPHIC,
    "focus_text": BODY_TEXT,
    "scrollbar_hover": LARGE_TEXT_OR_GRAPHIC,
    "menu_selection": DECORATION,
    "result_value": BODY_TEXT,
    "link": BODY_TEXT,
    "link_visited": BODY_TEXT,
    "log_info": BODY_TEXT,
    "scatter_best": LARGE_TEXT_OR_GRAPHIC,
    "scatter_front": LARGE_TEXT_OR_GRAPHIC,
    "status_running": LARGE_TEXT_OR_GRAPHIC,
    "splitter_hover": LARGE_TEXT_OR_GRAPHIC,
    "padlock_locked": LARGE_TEXT_OR_GRAPHIC,
    "padlock_unlocked": LARGE_TEXT_OR_GRAPHIC,
    "log_kv": BODY_TEXT,
    "log_match_bg": DECORATION,
    "log_match_fg": BODY_TEXT,
    "log_current_bg": DECORATION,
    "log_current_fg": BODY_TEXT,
    "heat_stops": LARGE_TEXT_OR_GRAPHIC,
    "padlock_halo": DECORATION,
    "padlock_shackle": LARGE_TEXT_OR_GRAPHIC,
    "plot.figure": DECORATION,
    "plot.surface": DECORATION,
    "plot.ink": BODY_TEXT,
    "plot.muted": BODY_TEXT,
    "plot.grid": DECORATION,
    "plot.accent": BODY_TEXT,
    "plot.series": LARGE_TEXT_OR_GRAPHIC,
    "plot.failed": LARGE_TEXT_OR_GRAPHIC,
    "plot.reference": LARGE_TEXT_OR_GRAPHIC,
    "plot.trace_text": BODY_TEXT,
    "schematic.bg": DECORATION,
    "schematic.panel": DECORATION,
    "schematic.panel_border": LARGE_TEXT_OR_GRAPHIC,
    "schematic.heading": LARGE_TEXT_OR_GRAPHIC,
    "schematic.driver": LARGE_TEXT_OR_GRAPHIC,
    "schematic.highlight": LARGE_TEXT_OR_GRAPHIC,
    "schematic.victim": LARGE_TEXT_OR_GRAPHIC,
    "schematic.neighbor": LARGE_TEXT_OR_GRAPHIC,
    "schematic.outer": LARGE_TEXT_OR_GRAPHIC,
    "schematic.shield": LARGE_TEXT_OR_GRAPHIC,
    "schematic.static0": LARGE_TEXT_OR_GRAPHIC,
    "schematic.coupling": LARGE_TEXT_OR_GRAPHIC,
    "schematic.outer_coupling": LARGE_TEXT_OR_GRAPHIC,
    "schematic.ink": BODY_TEXT,
    "schematic.muted": BODY_TEXT,
    "schematic.grid": DECORATION,
}

_CORE_SURFACES = ("window", "base", "panel", "control")
SLOT_SURFACES: dict[str, tuple[str, ...]] = {
    "indicator_border": _CORE_SURFACES,
    "ink": (*_CORE_SURFACES, "selection", "menu_selection"),
    "muted": _CORE_SURFACES,
    "disabled": _CORE_SURFACES,
    "accent": _CORE_SURFACES,
    "accent_hover": _CORE_SURFACES,
    "accent_pressed": _CORE_SURFACES,
    "on_accent": ("accent", "accent_hover", "accent_pressed"),
    "warning": _CORE_SURFACES,
    "error": _CORE_SURFACES,
    "heading": _CORE_SURFACES,
    "tab_selected_fg": ("tab_selected", "tab_selected_hover"),
    "tab_selected_border": ("window", "panel"),
    "tab_selected_focus_bg": ("window", "panel"),
    "tab_selected_focus_fg": ("tab_selected_focus_bg",),
    "tab_hover_fg": ("tab_hover",),
    "slider_handle": _CORE_SURFACES,
    "check_indicator": _CORE_SURFACES,
    "focus_ring": _CORE_SURFACES,
    "focus_text": _CORE_SURFACES,
    "scrollbar_hover": _CORE_SURFACES,
    "result_value": _CORE_SURFACES,
    "link": _CORE_SURFACES,
    "link_visited": _CORE_SURFACES,
    "log_info": ("base", "window", "panel"),
    "scatter_best": ("plot.surface", "plot.figure", "panel", "window"),
    "scatter_front": ("plot.surface", "plot.figure", "panel", "window"),
    "status_running": _CORE_SURFACES,
    "splitter_hover": ("window", "panel"),
    "padlock_locked": ("control", "panel"),
    "padlock_unlocked": ("control", "panel"),
    "log_kv": ("base", "window", "panel"),
    "log_match_fg": ("log_match_bg",),
    "log_current_fg": ("log_current_bg",),
    "heat_stops": ("plot.surface", "plot.figure"),
    "padlock_shackle": ("control", "panel"),
    "plot.ink": ("plot.surface", "plot.figure"),
    "plot.muted": ("plot.surface", "plot.figure"),
    "plot.accent": ("plot.surface", "plot.figure", "panel", "control"),
    "plot.series": ("plot.surface", "plot.figure"),
    "plot.failed": ("plot.surface", "plot.figure"),
    "plot.reference": ("plot.surface", "plot.figure"),
    "plot.trace_text": ("plot.surface", "plot.figure"),
    "schematic.panel_border": ("schematic.bg", "schematic.panel"),
    "schematic.heading": ("schematic.bg", "schematic.panel"),
    "schematic.driver": ("schematic.bg", "schematic.panel"),
    "schematic.highlight": ("schematic.bg", "schematic.panel"),
    "schematic.victim": ("schematic.bg", "schematic.panel"),
    "schematic.neighbor": ("schematic.bg", "schematic.panel"),
    "schematic.outer": ("schematic.bg", "schematic.panel"),
    "schematic.shield": ("schematic.bg", "schematic.panel"),
    "schematic.static0": ("schematic.bg", "schematic.panel"),
    "schematic.coupling": ("schematic.bg", "schematic.panel"),
    "schematic.outer_coupling": ("schematic.bg", "schematic.panel"),
    "schematic.ink": ("schematic.bg", "schematic.panel"),
    "schematic.muted": ("schematic.bg", "schematic.panel"),
}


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
    "heading": "#73ead3",
    "tab_selected": "#162235",
    "tab_selected_fg": "#73ead3",
    "tab_selected_hover": "#162235",
    "tab_selected_border": "#73ead3",
    "tab_selected_focus_bg": "#73ead3",
    "tab_selected_focus_fg": "#0a2825",
    "tab_hover": "#2a3c56",
    "tab_hover_fg": "#e6edf7",
    "slider_handle": "#73ead3",
    "slider_groove": "#405472",
    "slider_groove_active": "#405472",
    "check_indicator": "#73ead3",
    "focus_ring": "#73ead3",
    "focus_text": "#73ead3",
    "scrollbar_hover": "#a8bbd2",
    "menu_selection": "#28536e",
    "result_value": "#73ead3",
    "link": "#73ead3",
    "link_visited": "#b7a2ff",
    "log_info": "#73ead3",
    "status_running": "#e6edf7",
    "splitter_hover": "#73ead3",
    "padlock_locked": "#12a594",
    "padlock_unlocked": "#12a594",
}

# Racing: the livery palette as published by third-party color references
# (no official guide exists): navy #131e39 (panels), yellow #fdd900 (accent),
# silver #c0bfbf (muted text) and red #e30118. One job each: navy is every
# surface, yellow is the one working accent (buttons, handles, checks, focus,
# values, headings, running), silver is quiet detail, and red is a single
# stripe under the selected tab. The other tokens are derived for contrast;
# warning is orange so it never reads as the accent.
_RACING_COLORS = {
    "name": "racing",
    "label": "Racing",
    "window": "#0b1226",
    "base": "#080e1f",
    "panel": "#131e39",
    "control": "#1b2847",
    "hover": "#26365c",
    "border": "#34466f",
    "indicator_border": "#7f8fb8",
    "grid": "#223258",
    "ink": "#f1f5ff",
    "muted": "#c0bfbf",
    "disabled": "#7a87a8",
    "accent": "#fdd900",
    "accent_hover": "#ffe54d",
    "accent_pressed": "#d9b800",
    "on_accent": "#0b1226",
    "selection": "#2c4374",
    "warning": "#ff9f43",
    "error": "#ffb3c1",
    "heading": "#fdd900",
    "tab_selected": "#131e39",
    "tab_selected_fg": "#ffffff",
    "tab_selected_hover": "#131e39",
    "tab_selected_border": "#e30118",
    "tab_selected_focus_bg": "#fdd900",
    "tab_selected_focus_fg": "#0b1226",
    "tab_hover": "#26365c",
    "tab_hover_fg": "#f1f5ff",
    "slider_handle": "#fdd900",
    "slider_groove": "#34466f",
    "slider_groove_active": "#8793b0",
    "check_indicator": "#fdd900",
    "focus_ring": "#fdd900",
    "focus_text": "#fdd900",
    "scrollbar_hover": "#c0bfbf",
    "menu_selection": "#26365c",
    "result_value": "#fdd900",
    "link": "#fdd900",
    "link_visited": "#fdd900",
    "log_info": "#fdd900",
    "status_running": "#fdd900",
    "splitter_hover": "#8793b0",
    "padlock_locked": "#fdd900",
    "padlock_unlocked": "#c0bfbf",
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
    reference="#47576e",
    trace_text=("#0b7a6b", "#c05621", "#2354b5", "#6b46c1", "#b83280",
               "#2f855a", "#975a16", "#2b6cb0"),
)


def _plot_from_colors(colors: dict[str, str]) -> tuple[PlotStyle, tuple[str, ...], str, str]:
    """Build one theme's plot style/data marks from the fixed PLOT_DATA palette."""
    resolved = resolve_plot_data(colors["base"], colors["window"], colors["ink"])
    plot = PlotStyle(
        figure=colors["window"], surface=colors["base"], ink=colors["ink"],
        muted=colors["muted"], grid=colors["grid"],
        accent=resolved.scatter_best, series=resolved.series,
        failed=resolved.failed, reference=colors["muted"],
        trace_text=resolved.trace_text,
    )
    return plot, resolved.heat_stops, resolved.scatter_best, resolved.scatter_front


def _longhaul_theme() -> Theme:
    colors = _LONGHAUL_COLORS
    plot, heat_stops, scatter_best, scatter_front = _plot_from_colors(colors)
    return Theme(
        **colors,
        heading_bold=False,
        scatter_best=scatter_best,
        scatter_front=scatter_front,
        plot=plot,
        schematic=SchematicColors.dark(),
        log_kv="#8ec5ff",
        log_match_bg="#4d4018",
        log_match_fg="#f9e79f",
        log_current_bg="#d49b24",
        log_current_fg="#0c1421",
        heat_stops=heat_stops,
        padlock_halo="#10151a",
        padlock_shackle="#f5f7f9",
    )


def _racing_theme() -> Theme:
    colors = _RACING_COLORS
    plot, heat_stops, scatter_best, scatter_front = _plot_from_colors(colors)
    return Theme(
        **colors,
        heading_bold=True,
        scatter_best=scatter_best,
        scatter_front=scatter_front,
        plot=plot,
        schematic=SchematicColors(
            bg=QColor(colors["window"]),
            panel=QColor(colors["panel"]),
            panel_border=QColor("#6375a5"),
            heading=QColor(colors["heading"]),
            driver=QColor(colors["accent"]),
            highlight=QColor(colors["muted"]),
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
        heat_stops=heat_stops,
        padlock_halo="#060b1c",
        padlock_shackle="#f1f5ff",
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


def _extra_rules(theme: Theme) -> str:
    """Rules that only add anything when a theme gives a slot its own colour.

    Kept empty for Longhaul so its stylesheet is byte-identical to before the
    semantic slots existed."""
    rules = []
    if theme.tab_selected_border != theme.tab_selected_fg:
        # A stripe in its own colour is a livery line: give the mode tabs room for it.
        rules.append("QTabWidget#modeTabs > QTabBar::tab { border-bottom-width: 3px; }")
    if theme.tab_selected_hover != theme.tab_selected:
        rules.append(
            f"QTabBar::tab:selected:hover {{ color: {theme.tab_selected_fg}; "
            f"background: {theme.tab_selected_hover}; }}")
    if theme.scrollbar_hover != theme.muted:
        rules.append(
            f"QScrollBar::handle:pressed {{ background: {theme.scrollbar_hover}; }}")
    if theme.status_running != theme.ink:
        rules.append(
            f"QProgressBar::chunk {{ background: {theme.status_running}; }}")
    return "".join(rule + "\n" for rule in rules)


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
QPushButton:focus, QToolButton:focus {{ border-color: {theme.focus_ring}; }}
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
QCheckBox:focus, QRadioButton:focus {{ color: {theme.focus_text}; }}
QLineEdit:focus, QAbstractSpinBox:focus, QComboBox:focus {{ border-color: {theme.focus_ring}; }}
QLineEdit:disabled, QAbstractSpinBox:disabled, QComboBox:disabled {{
    background: {theme.panel}; color: {theme.disabled}; border-color: {theme.grid};
}}
QComboBox QAbstractItemView, QMenu {{
    background: {theme.panel}; color: {theme.ink}; border: 1px solid {theme.border};
    selection-background-color: {theme.menu_selection}; selection-color: {theme.ink};
}}
QMenu::item {{ padding: 4px 20px; }}
QMenu::item:selected {{ background: {theme.menu_selection}; }}
QMenu::item:disabled {{ color: {theme.disabled}; }}
QMenu::separator {{ height: 1px; background: {theme.grid}; margin: 3px 6px; }}
QTabWidget::pane {{ border: 1px solid {theme.grid}; border-radius: 5px; }}
QTabBar::tab {{
    color: {theme.muted}; background: {theme.window}; border-bottom: 2px solid {theme.grid};
    padding: 5px 12px; margin-right: 3px;
}}
QTabWidget#modeTabs > QTabBar::tab {{ padding: 8px 19px; font-weight: 600; }}
QTabBar::tab:hover {{ color: {theme.tab_hover_fg}; background: {theme.tab_hover}; }}
QTabBar::tab:selected {{ color: {theme.tab_selected_fg}; background: {theme.tab_selected}; border-color: {theme.tab_selected_border}; }}
QTabBar::tab:selected:focus {{ color: {theme.tab_selected_focus_fg}; background: {theme.tab_selected_focus_bg}; }}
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
QScrollBar::handle:hover {{ background: {theme.scrollbar_hover}; }}
QScrollBar::add-line, QScrollBar::sub-line {{ width: 0; height: 0; }}
QScrollBar::add-page, QScrollBar::sub-page {{ background: transparent; }}
QSplitter::handle {{ background: {theme.grid}; }}
QSplitter::handle:hover {{ background: {theme.splitter_hover}; }}
QFrame#routeCard {{ background: {theme.panel}; border: 1px solid {theme.grid}; border-radius: 7px; }}
QLabel[role="heading"] {{ color: {theme.heading}; font-weight: {700 if theme.heading_bold else 600}; }}
QLabel[role="muted"] {{ color: {theme.muted}; }}
QLabel[role="warning"] {{ color: {theme.warning}; }}
{_extra_rules(theme)}"""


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
        role.Light: chosen.border, role.Midlight: chosen.hover, role.Mid: chosen.slider_groove,
        role.Dark: chosen.grid, role.Shadow: chosen.base,
        role.Highlight: chosen.selection, role.HighlightedText: chosen.ink,
        role.Accent: chosen.slider_handle,
        role.Link: chosen.link, role.LinkVisited: chosen.link_visited,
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
        active_color = QColor(theme.check_indicator if enabled else theme.disabled)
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
