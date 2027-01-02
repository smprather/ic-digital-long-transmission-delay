"""The Optimize tab: knobs, objective, a batched simulation search, best design."""

import html
import inspect
import math
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, replace
from decimal import Decimal
from pathlib import Path
from typing import cast

from PyQt6.QtCore import (
    QEvent,
    QMetaObject,
    QObject,
    QPoint,
    QRect,
    QRectF,
    QSize,
    Qt,
    QThread,
    QTimer,
    pyqtSignal,
    pyqtSlot,
)
from PyQt6.QtGui import (
    QAction,
    QColor,
    QFont,
    QFontMetrics,
    QIcon,
    QPainter,
    QPen,
    QPixmap,
)
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidgetItem,
    QMenu,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSplitter,
    QTableView,
    QTableWidget,
    QTableWidgetItem,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from longhaul.column_layout import OPTIMIZE_COLUMN_IDS, arrange
from longhaul.config import Range
from longhaul.cost_expr import (
    DISPLAY_UNITS as EXPR_DISPLAY_UNITS,
)
from longhaul.cost_expr import (
    SAFE_FUNCTIONS,
    compile_expression,
    expression_from_weights,
)
from longhaul.errors import (
    Cancelled,
    ConfigError,
    PlanError,
    RouteError,
    SimulationFailed,
)
from longhaul.execution import simulation_slots
from longhaul.gui import format as gui_format
from longhaul.gui.desktop import is_remote_display, sync_display
from longhaul.gui.filter_popup import DiscretePopup, FilterHeader, RangePopup
from longhaul.gui.jobs import OPTIMIZE, Job
from longhaul.gui.labels import (
    SETTING_UNITS,
    layer_choice_label,
    layer_rule_prose,
    setting_label,
    setting_unit,
    vdd_boost_readout,
    vdd_boost_tooltip,
)
from longhaul.gui.labels import (
    error_text as gui_error_text,
)
from longhaul.gui.log_viewer import bind_log_links
from longhaul.gui.rate import PointRate
from longhaul.gui.scatter import (
    DOT_PX,
    CategoryKey,
    HeatKey,
    ScatterView,
    Scene,
    SymbolKey,
    category_colours,
    category_symbols,
    dot_diameters,
    front_indices,
    heat_colours,
    size_key,
)
from longhaul.gui.session import format_log_link, study_log_dir
from longhaul.gui.side_routes import SideRoutesEditor
from longhaul.gui.table_filter import (
    ColumnFilter,
    Excluded,
    data_range,
    is_discrete,
    passes,
    summary,
    values_with_counts,
)
from longhaul.gui.table_filter import (
    Range as FilterRange,
)
from longhaul.gui.theme import current_theme
from longhaul.gui.widgets import (
    ABOVE_DENSITY_HELP,
    ABOVE_SCALE_HELP,
    BELOW_DENSITY_HELP,
    BELOW_SCALE_HELP,
    COL_VALUE,
    DENSITY_UNSUPPORTED_HELP,
    FOX_DENSITY_HELP,
    LAYER_ABOVE_HELP,
    LAYER_BELOW_HELP,
    NAME_WIDTH,
    NONE_ABOVE_DENSITY_HELP,
    CheckListWidget,
    ChoiceSlider,
    FloatSlider,
    LengthValidator,
    PlaneRow,
    SectionHeading,
    bottom_bar,
    format_input_length,
    format_length,
    labelled_row,
    locale_number,
    read_input_length,
    read_length,
    set_running_indicator,
)
from longhaul.logging_setup import log_tail, logger, study_log_context
from longhaul.model import RouteInputs, concrete_plane_error, default_route
from longhaul.optimize import (
    CandidateRow,
    LiveWeights,
    OptimizeResult,
    Schedule,
    ScoredCandidate,
    active_metrics,
    best_of,
    default_candidate_jobs,
    display,
    display_text,
    find_view,
    limits_vary,
    point_counts,
    score_text,
    scored_view,
    search,
)
from longhaul.optimize_spec import (
    CATEGORICAL,
    FIXED_FIELDS,
    KNOBS,
    METRICS,
    GraphViewSpec,
    KnobRange,
    Problem,
    TableFilterSpec,
    TableViewSpec,
    ViewSpec,
    WeightChange,
    check_problem,
    dump_problem,
    format_spec,
    format_value,
    knob_choices,
    load_problem,
    parse_free_spec,
    parse_number,
    parse_value,
    reference_limit,
    resolve_rules,
)
from longhaul.sides import SideRoutes

LEFT_WIDTH = 470
REFRESH_MS = 400  # the baseline pace at which a burst of waves rebuilds the table and plot
REMOTE_REFRESH_MS = 1000  # calmer baseline over forwarded/remote X11 displays
MAX_REFRESH_MS = 2000  # the slowest adaptive pace on a loaded machine
PROGRESS_MS = 1000  # minimum interval between progress-only status_label repaints
MAX_SHOWN_CHOICES = 6  # a list knob's choice box scrolls past this many rows
FILTERS = ("Feasible", "Failed", "All")
RESIZE_ROWS = 200  # columns fit the widest text among this many rows, not every row

MEASUREMENT_COLUMNS = ("Rank", "Stages", "Late variation delay (ps)",
                       "IR drop (%)", "Energy (pJ)", "Area (µm²)", "Objective",
                       "Window (ps)", "Base delay (ps)",
                       "Delay / length (ps/mm)", "Early sigma (ps)",
                       "Late sigma (ps)", "Worst transition (ps)")
_PRIMARY_KNOB_ORDER = ("family", "drive", "layer", "width_factor",
                       "spacing_factor", "shielded")
_TRAILING_KNOB_ORDER = ("max_tran_ns", "vth")
# How the status line says why a run ended; the saved tokens stay as they are.
STOP_LABELS = {
    "exhausted": "done: nothing left to try",
    "infeasible": "done: no design meets the limit",
    "no_feasible": "no feasible design found",
    "time_limit": "time limit reached",
    "cancelled": "stopped",
}
TICK_MS = 1000  # rate repaint interval while a run is in progress
WEIGHT_NOTICE_S = 10.0  # how long "weights changed at point N" stays on the status line
WEIGHT_LABELS = (("delay", "Late variation delay"),
                 ("window", "Arrival window"),
                 ("energy", "Energy"),
                 ("area", "Area"),
                 ("um_per_bit", "Signal pitch (µm/bit)"),
                 ("worst_tran", "Worst transition"),
                 ("ir_drop", "IR drop (%)"),
                 ("tracks_per_bit", "Tracks / bit"))
_CRITERIA_NAMES = {
    "delay": "late variation delay",
    "window": "arrival window",
    "energy": "energy",
    "area": "area",
    "um_per_bit": "signal pitch (µm/bit)",
    "worst_tran": "worst transition",
    "ir_drop": "IR drop (%)",
    "tracks_per_bit": "tracks/bit",
}


def _criteria_summary(metrics: tuple[str, ...]) -> str:
    """Human-readable join of active criterion names for the Pareto caption."""
    names = [_CRITERIA_NAMES.get(m, m) for m in metrics]
    if not names:
        return "selected criteria"
    if len(names) == 1:
        return names[0]
    return ", ".join(names[:-1]) + " and " + names[-1]


class _WeightSlider(FloatSlider):
    """Objective-weight slider with a fixed 0–1 range."""

    def __init__(self, label: str, value: float, grid: QGridLayout, row: int):
        super().__init__(label, "", Range(0.0, 0.0, 1.0, 0.01),
                         grid, row, editable_max=False, wrap_label=True)
        self.setToolTip(
            "Objective weight (0 to 1 by 0.01). "
            "Use Run or Apply criteria to use the edited objective.")
        self.setValue(float(value), preserve_exact=True)

    def setValue(self, value: float, *, preserve_exact: bool = False) -> None:
        super().setValue(value, preserve_exact=preserve_exact and 0.0 <= value <= 1.0)

    # Compatibility with callers that treated the weight as a plain entry.
    def setText(self, text: str) -> None:
        try:
            value = locale_number(text)
        except ValueError:
            return
        if math.isfinite(value) and value >= 0.0:
            self.setValue(value, preserve_exact=True)
            self._refresh()

    def text(self) -> str:
        return format_value(self.value())


def _same_weights(a: dict[str, float], b: dict[str, float]) -> bool:
    """Whether two objectives weigh every metric alike; an absent one is 0."""
    return all(a.get(metric, 0.0) == b.get(metric, 0.0) for metric in METRICS)


def _weights_for_sliders(weights: dict[str, float]) -> dict[str, float]:
    """Fit legacy weights to the slider range using one scale for the set."""
    scale = max(1.0, max(weights.values(), default=0.0))
    return {metric: weight / scale for metric, weight in weights.items()}


def _objective_for_sliders(problem: Problem) -> Problem:
    return replace(
        problem,
        weights=_weights_for_sliders(problem.weights),
        weight_changes=tuple(replace(change, weights=_weights_for_sliders(change.weights))
                             for change in problem.weight_changes),
    )


def _accepts_keyword(fn, name: str) -> bool:
    """Whether a search function accepts `name` as a keyword (or **kwargs)."""
    try:
        params = inspect.signature(fn).parameters.values()
    except (TypeError, ValueError):
        return False
    return any(p.name == name or p.kind is inspect.Parameter.VAR_KEYWORD
               for p in params)


def _delay_per_um_s(view: ScoredCandidate) -> float | None:
    """Late variation delay divided by route length, in canonical `s/µm`."""
    if view.delay_late_s is None or not view.route.length_um:
        return None
    return view.delay_late_s / view.route.length_um


def _delay_per_mm(view: ScoredCandidate) -> float | None:
    """Late variation delay per mm in the active delay-per-length unit (`ps/mm` or `ns/mm`)."""
    raw = _delay_per_um_s(view)
    if raw is None:
        return None
    _unit, scale = gui_format.delay_per_mm_column_unit()
    return raw * scale


@dataclass(frozen=True)
class _Column:
    """One results column: its text, its sort key and, when numeric, its plot
    value. `heat` colours by a continuous scale; otherwise equal values share a
    discrete colour. A column with no plot value is categorical. `lower_better`
    marks a measurement a design wants small, so two of them have a front."""

    header: str
    text: Callable[[ScoredCandidate], str]
    sort: Callable[[ScoredCandidate], float] | None = None
    plot: Callable[[ScoredCandidate], float | None] | None = None
    heat: bool = False
    lower_better: bool = False
    discrete: bool = False
    integer: bool = False
    key: str = ""  # stable id for [gui] column layout; empty for menu-only columns

    @property
    def menu(self) -> str:
        """The bare metric name for an axis menu, without its unit."""
        return self.header.split(" (", 1)[0]


#: The size choice that draws every dot the same size. It heads the list and
#: is the default, so size means nothing until the user asks it to.
_SIZE_NOTHING = "Nothing"
_SYMBOL_NOTHING = "Nothing"

#: Dot size measures a physical magnitude of the design: the measurements,
#: plus drive strength and route width when those knobs are free. Discrete
#: knobs (Vth, family, layer), stage counts, variation spreads and the
#: dimensionless objective do not belong here; they already have colour and axes.
_SIZE_MENUS = ("Area", "Cell area / mm", "Route area / mm", "Energy",
               "Late variation delay", "Base delay", "Window",
               "Worst transition", "IR drop", "Drive", "Width")


def _cell_area_per_mm(view: ScoredCandidate) -> float | None:
    if view.area_um2 is None or view.route.length_um <= 0:
        return None
    return view.area_um2 / (view.route.length_um / 1000.0)


def _route_area_per_mm(view: ScoredCandidate) -> float | None:
    pitch = view.metric("um_per_bit")
    return None if pitch is None else pitch * 1000.0


def _tracks_per_bit(view: ScoredCandidate) -> int | None:
    tracks = getattr(view, "tracks_per_bit", None)
    if tracks is not None:
        return int(tracks)
    pitch = view.metric("um_per_bit")
    track_pitch = getattr(view, "track_pitch_um", None)
    if pitch is not None and track_pitch is not None and track_pitch > 0:
        return round(pitch / track_pitch)
    return None


def _time_column(base: str, key: str, getter, views, *, heat: bool = True,
                 lower_better: bool = True) -> _Column:
    values = [getter(v) for v in (views or ()) if getter(v) is not None]
    unit, scale = gui_format.time_column_unit(max(values, default=None))

    # Four significant figures either way: 1620.3 ps reads 1.620 ns, so two
    # designs 24 ps apart never show the same number.
    decimals = 3 if unit == "ns" else 1

    def text(view, g=getter, s=scale, d=decimals):
        return gui_format.column_value(g(view), s, d)

    def plot(view, g=getter, s=scale):
        return None if g(view) is None else g(view) * s

    return _Column(f"{base} ({unit})", text, getter, plot, heat=heat,
                   lower_better=lower_better, key=key)


def _delay_per_length_column() -> _Column:
    unit, scale = gui_format.delay_per_mm_column_unit()
    decimals = 3 if unit == "ns/mm" else 1

    def text(view, s=scale, d=decimals):
        raw = _delay_per_um_s(view)
        return "" if raw is None else f"{raw * s:.{d}f}"

    def plot(view, s=scale):
        raw = _delay_per_um_s(view)
        return None if raw is None else raw * s

    return _Column(f"Delay / length ({unit})", text, _delay_per_um_s, plot,
                   heat=True, lower_better=True, key="delay_per_um_s")


def _knob_column(knob: str) -> _Column | None:
    if knob == "vth":
        return _Column(setting_label("vth"), lambda v: v.route.vth, key=knob)
    if knob == "family":
        return _Column(setting_label("family"), lambda v: v.route.family, key=knob)
    if knob == "drive":
        return _Column(setting_label("drive"), lambda v: str(v.route.drive),
                       lambda v: v.route.drive, lambda v: v.route.drive,
                       discrete=True, key=knob)
    if knob == "layer":
        return _Column(setting_label("layer"), lambda v: v.route.layer, key=knob)
    if knob == "width_factor":
        return _Column("Width (× min)",
                       lambda v: f"{v.route.width_factor:.1f}",
                       lambda v: v.route.width_factor,
                       lambda v: v.route.width_factor, heat=True, key=knob)
    if knob == "spacing_factor":
        return _Column("Spacing (× min)",
                       lambda v: f"{v.route.spacing_factor:.1f}",
                       lambda v: v.route.spacing_factor,
                       lambda v: v.route.spacing_factor, heat=True, key=knob)
    if knob == "shielded":
        return _Column("Shielded",
                       lambda v: "yes" if v.route.shielded else "no",
                       lambda v: 1 if v.route.shielded else 0,
                       key=knob)
    if knob == "max_tran_ns":
        units = gui_format.current_units()
        unit = units.input_time_unit
        scale = units.input_time_scale
        return _Column(f"Max transition ({unit})",
                       lambda v, s=scale: f"{v.max_tran_ns * s:.1f}",
                       lambda v: v.max_tran_ns,
                       lambda v, s=scale: v.max_tran_ns * s,
                       heat=True, key=knob)
    return None


def _column_specs(problem: Problem | None, views=None) -> list[_Column]:
    """The free knobs and the measurements, in table order.

    Only a live parameter earns a column; a locked knob stays in the base
    summary. Stages counts route stages, not a restorer."""
    free_set = set(problem.free_knobs) if problem is not None else set()
    specs: list[_Column] = []
    for knob in _PRIMARY_KNOB_ORDER:
        if knob in free_set:
            col = _knob_column(knob)
            if col is not None:
                specs.append(col)
    # Stages is a count with an order, so it colours by a scale like a measurement.
    specs.append(_Column("Stages", lambda v: "" if v.n_stages is None else str(v.n_stages),
                         lambda v: v.n_stages, lambda v: v.n_stages, heat=True,
                         discrete=True, integer=True, key="n_stages"))
    specs.extend((
        _time_column("Late variation delay", "delay_late_s",
                     lambda v: v.delay_late_s, views),
        _Column("IR drop (%)",
                lambda v: ("" if getattr(v, "ir_drop_pct", None) is None
                           else f"{v.ir_drop_pct:.2f}"),
                lambda v: getattr(v, "ir_drop_pct", None),
                lambda v: getattr(v, "ir_drop_pct", None),
                heat=True, lower_better=True, key="ir_drop_pct"),
        _Column("Energy (pJ)", lambda v: display_text("energy", v.energy_cycle_j, ".3g"),
                lambda v: v.energy_cycle_j,
                lambda v: None if v.energy_cycle_j is None else v.energy_cycle_j * 1e12,
                heat=True, lower_better=True, key="energy_cycle_j"),
        _Column("Area (µm²)", lambda v: "" if v.area_um2 is None else f"{v.area_um2:.4g}",
                lambda v: v.area_um2, lambda v: v.area_um2, heat=True,
                lower_better=True, key="area_um2"),
        _Column("Signal pitch (µm/bit)",
                lambda v: display_text("um_per_bit", v.metric("um_per_bit"), ".4g"),
                lambda v: (v.metric("um_per_bit") or 0.0),
                lambda v: v.metric("um_per_bit"),
                heat=True, lower_better=True, key="um_per_bit"),
        _Column("Tracks / bit",
                lambda v: "" if _tracks_per_bit(v) is None else str(_tracks_per_bit(v)),
                _tracks_per_bit, _tracks_per_bit,
                heat=True, lower_better=True, discrete=True, integer=True,
                key="tracks_per_bit"),
        _Column("Cell area / mm (µm²/mm)",
                lambda v: "" if _cell_area_per_mm(v) is None else f"{_cell_area_per_mm(v):.4g}",
                _cell_area_per_mm, _cell_area_per_mm,
                heat=True, lower_better=True, key="cell_area_per_mm_um2"),
        _Column("Route area / mm (µm²/mm)",
                lambda v: "" if _route_area_per_mm(v) is None else f"{_route_area_per_mm(v):.4g}",
                _route_area_per_mm, _route_area_per_mm,
                heat=True, lower_better=True, key="route_area_per_mm_um2"),
        _Column("Objective", lambda v: "" if v.score is None else score_text(v.score),
                lambda v: v.score, lambda v: v.score, heat=True, lower_better=True,
                key="objective"),
        _time_column("Window", "window_s", lambda v: v.window_s, views),
        _time_column("Base delay", "delay_base_s", lambda v: v.delay_base_s, views),
        _delay_per_length_column(),
        _time_column("Early sigma", "sigma_early_s",
                     lambda v: v.sigma_early_s, views, heat=False),
        _time_column("Late sigma", "sigma_late_s",
                     lambda v: v.sigma_late_s, views, heat=False),
        _time_column("Worst transition", "worst_tran_s",
                     lambda v: getattr(v, "worst_tran_s", None), views),
    ))
    for knob in _TRAILING_KNOB_ORDER:
        if knob in free_set:
            col = _knob_column(knob)
            if col is not None:
                specs.append(col)
    return specs



def _positive_integer(text: str, field: str) -> int:
    try:
        value = int(text)
    except ValueError:
        raise PlanError(f"{field}: enter a positive integer") from None
    if value < 1:
        raise PlanError(f"{field}: enter a positive integer")
    return value


def _scaled_text(value: float, power: int) -> str:
    if value == 0:
        return "0"
    return str(Decimal(format_value(value)).scaleb(power))


def _read_scaled(text: str, field: str, power: int, original: float | None) -> float:
    # Preserve a loaded value before converting it to and from the display unit.
    if original is not None and text.strip() == _scaled_text(original, power):
        return original
    return parse_number(text, field, number=locale_number) / 10**power


def _grid_default(knob: str, route: RouteInputs, cfg, main=None) -> str:
    if knob in CATEGORICAL:
        return "all"
    if knob == "max_tran_ns":
        # The Solve tab's transition slider bounds are derived from the chosen cell,
        # so ask it rather than inventing a range.
        step = cfg.max_tran_step_ns
        if main is not None:
            low, high = main.tran_bounds()
        else:
            low, high = step, step * 20
        return f"{low:g}:{high:g}:{step:g}"
    if knob == "length_um":
        step = cfg.length_step_um
        lo = max(step, round(route.length_um * 0.5 / step) * step)
        hi = max(lo + step, round(route.length_um * 2.0 / step) * step)
        return f"{lo:g}:{hi:g}:{step:g}"
    rng: Range = getattr(cfg, knob)
    return f"{rng.min:g}:{rng.max:g}:{rng.step:g}"


_PADLOCK_ICONS: dict[tuple[str, bool], QIcon] = {}


def _padlock_icon(open_: bool) -> QIcon:
    """A hand-drawn padlock for the knob lock toggles: the closed one's shackle
    legs sit in the body, the open one's swings clear of it, so the two states
    are unmistakable at button size. Drawn rather than taken from the icon
    theme, whose open/closed pair often differs by a hair (or is missing)."""
    theme = current_theme()
    key = (theme.name, open_)
    cached = _PADLOCK_ICONS.get(key)
    if cached is not None:
        return cached
    pix = QPixmap(48, 48)
    pix.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pix)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    arc = QRectF(15, 7, 18, 18)  # circle centre (24, 16), radius 9

    def draw_shackle(pen: QPen) -> None:
        painter.setPen(pen)
        if open_:
            painter.drawArc(arc, 35 * 16, 145 * 16)  # over the top, free at right
            painter.drawLine(15, 16, 15, 25)
        else:
            painter.drawArc(arc, 0, 180 * 16)
            painter.drawLine(15, 16, 15, 25)
            painter.drawLine(33, 16, 33, 25)

    # A light shackle on a dark halo, so its top reads on the button face.
    halo = QPen(QColor(theme.padlock_halo))
    halo.setWidthF(7.0)
    halo.setCapStyle(Qt.PenCapStyle.RoundCap)
    draw_shackle(halo)
    shackle = QPen(QColor(theme.padlock_shackle))
    shackle.setWidthF(4.0)
    shackle.setCapStyle(Qt.PenCapStyle.RoundCap)
    draw_shackle(shackle)
    body_colour = QColor(theme.padlock_locked if not open_
                         else theme.padlock_unlocked)
    painter.setPen(QPen(QColor(theme.padlock_halo), 2.5))
    painter.setBrush(body_colour)
    painter.drawRoundedRect(QRectF(12, 24, 24, 18), 3, 3)
    painter.setPen(QPen(Qt.PenStyle.NoPen))
    painter.setBrush(QColor(theme.padlock_halo))
    painter.drawEllipse(QRectF(21, 28, 6, 6))
    painter.drawPolygon(QPoint(23, 32), QPoint(25, 32), QPoint(24, 37))
    painter.end()
    icon = QIcon(pix)
    _PADLOCK_ICONS[key] = icon
    return icon


class KnobEdit(QWidget):
    """One knob: a Locked value, or a Search grid.

    The mode is typed rather than implied by the cell's text, so a value that
    happens to contain a colon is still a value. A numeric grid has separate
    editors for a range (min/max/step) and a list, and switching modes clears the
    editor being left so a stale half cannot be read as the current grid.

    A categorical knob (a name or a drive) searches the values ticked in a box of
    its `choices`: all of them the first time it is searched, and after that
    whatever was left ticked, through any number of Locked/Search toggles.
    While locked the box ticks the locked value only. A Boolean knob searches
    both values whenever it is unlocked. With a padlock, a searched row says
    what it searches where the locked value was.
    """

    changed = pyqtSignal(str)

    def __init__(self, knob: str, default_spec, choices: tuple = (),
                 *, padlock: bool = False) -> None:
        super().__init__()
        self.knob = knob
        self.numeric = knob not in CATEGORICAL
        self.boolean = bool(choices) and all(isinstance(value, bool) for value in choices)
        self._default_spec = default_spec
        self._sync = False
        self._searched = False  # a categorical knob ticks everything only once
        self._loaded: tuple | None = None  # a file's list, kept exactly while its ticks stand
        # The search ticks, while the box shows the locked value instead.
        self._search_ticks: list | None = None
        # A padlock toggle stands in for the Locked/Search dropdown (the combo
        # still holds the mode, hidden); an enumerated knob picks its locked
        # value from its choices instead of typing it. The locked editor is
        # greyed out, not hidden, while searching.
        self._padlock = padlock

        self.mode = QComboBox()
        self.mode.addItems(["Locked", "Search"])
        if padlock and choices:
            self.locked = QComboBox()
            for value in choices:
                self.locked.addItem(format_value(value), value)
        else:
            self.locked = QLineEdit()
        self.locked.setMinimumWidth(90)
        # Takes the locked editor's place, in its shape, while searching.
        self.searching = QLineEdit()
        self.searching.setReadOnly(True)
        self.searching.setEnabled(False)
        self.searching.setMinimumWidth(90)
        self.searching.hide()
        self.lock_toggle: QPushButton | None = None
        if padlock:
            self.lock_toggle = QPushButton()
            self.lock_toggle.setCheckable(True)
            self.lock_toggle.setChecked(True)  # closed padlock = Locked
            self.lock_toggle.setFixedSize(28, 28)
            self.lock_toggle.setIconSize(QSize(24, 24))
            self.lock_toggle.setToolTip("Locked: click to search")
            self.lock_toggle.setAccessibleName(f"{setting_label(knob)} lock")
            self.lock_toggle.toggled.connect(self._on_lock_toggle)
        self.kind = QComboBox()
        self.kind.addItems(["Range", "List"])
        self.lo = QLineEdit()
        self.hi = QLineEdit()
        self.step = QLineEdit()
        for edit in (self.lo, self.hi, self.step):
            edit.setFixedWidth(56)
        self.values = QLineEdit()
        self.values.setPlaceholderText("a, b, c")
        self.choices = CheckListWidget()
        search_choices = () if self.boolean else choices
        for value in search_choices:
            item = QListWidgetItem(format_value(value))
            item.setData(Qt.ItemDataRole.UserRole, value)
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Unchecked)
            self.choices.addItem(item)
        if search_choices:
            shown = min(len(search_choices), MAX_SHOWN_CHOICES)
            self.choices.setFixedHeight(shown * self.choices.sizeHintForRow(0)
                                        + 2 * self.choices.frameWidth())

        unit = setting_unit(knob)
        self._display_scale = (
            gui_format.current_units().input_time_scale
            if knob == "max_tran_ns" else 1.0
        )
        self.range_box = QWidget()
        range_row = QHBoxLayout(self.range_box)
        range_row.setContentsMargins(0, 0, 0, 0)
        for label, edit in (("Min", self.lo), ("Max", self.hi), ("Step", self.step)):
            range_row.addWidget(QLabel(label))
            range_row.addWidget(edit)
        range_row.addStretch(1)

        self.free_box = QWidget()
        free_column = QVBoxLayout(self.free_box)
        free_column.setContentsMargins(0, 0, 0, 0)
        free_column.setSpacing(3)
        first_line = QHBoxLayout()
        if self.numeric:
            first_line.addWidget(self.kind)
        first_line.addWidget(self.values, 1)
        free_column.addLayout(first_line)
        free_column.addWidget(self.range_box)
        free_column.addWidget(self.choices)

        # The unit is factored out beside the name ("Width × min", the unit in
        # muted grey) instead of trailing every editor on the row.
        name = QLabel(setting_label(knob))
        name.setMinimumWidth(108)
        name_row = QHBoxLayout()
        name_row.setContentsMargins(0, 0, 0, 0)
        name_row.setSpacing(4)
        name_row.addWidget(name)
        self.unit_label = None
        if unit:
            self.unit_label = QLabel(unit)
            self.unit_label.setProperty("role", "muted")
            name_row.addWidget(self.unit_label)
        name_row.addStretch(1)
        top = QHBoxLayout()
        top.setContentsMargins(0, 0, 0, 0)
        if self.lock_toggle is not None:
            # The padlock leads the row, left of the knob's name.
            top.addWidget(self.lock_toggle)
            self.mode.setVisible(False)
        top.addLayout(name_row)
        if self.lock_toggle is None:
            top.addWidget(self.mode)
        top.addWidget(self.locked, 1)
        top.addWidget(self.searching, 1)

        column = QVBoxLayout(self)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(3)
        column.addLayout(top)
        column.addWidget(self.free_box)

        self.mode.currentTextChanged.connect(self._on_mode)
        self.kind.currentTextChanged.connect(self._on_kind)
        self.choices.itemChanged.connect(self._on_tick)
        if isinstance(self.locked, QComboBox):
            self.locked.currentIndexChanged.connect(lambda _i: self._mirror_ticks())
        self._prefilled = False
        self._show_mode()

    def showEvent(self, event) -> None:  # noqa: N802 - Qt override name
        super().showEvent(event)
        if not self.boolean and not self._prefilled:
            # The search editors are visible (greyed) while locked, so fill
            # them with the default grid rather than leaving blank boxes.
            # Deferred to first show: the default may consult the Solve tab,
            # which does not exist yet while the window is being built.
            self._prefilled = True
            self._sync = True
            try:
                self._apply_text(self._default_spec(self.knob))
            finally:
                self._sync = False
            self._show_mode()

    # -- state --------------------------------------------------------------------

    def free(self) -> bool:
        return self.mode.currentText() == "Search"

    def set_mode(self, name: str) -> None:
        self.mode.setCurrentText(name)

    def set_kind(self, name: str) -> None:
        self.kind.setCurrentText(name)

    def set_locked(self, value) -> None:
        self._sync = True
        try:
            self.mode.setCurrentText("Locked")
            self._set_locked_value(value)
        finally:
            self._sync = False
        self._show_mode()

    def set_locked_value(self, value) -> None:
        """Update the locked value without changing Locked/Search mode or search specs."""
        self._sync = True
        self.locked.blockSignals(True)
        try:
            self._set_locked_value(value)
        finally:
            self.locked.blockSignals(False)
            self._sync = False
        if not self.free():
            self._show_mode()

    def locked_text(self) -> str:
        """The locked editor's text form, for a typed entry or a dropdown alike."""
        if isinstance(self.locked, QComboBox):
            value = self.locked.currentData()
            return format_value(value) if value is not None else self.locked.currentText()
        return self.locked.text()

    def set_locked_text(self, text: str) -> None:
        if isinstance(self.locked, QComboBox):
            index = self.locked.findText(text)
            if index >= 0:
                self.locked.setCurrentIndex(index)
                return
            self.locked.addItem(text, text)
            self.locked.setCurrentIndex(self.locked.count() - 1)
        else:
            self.locked.setText(text)

    def _format_scaled(self, value: float) -> str:
        if self._display_scale == 1.0:
            return format_value(value)
        scaled = float(Decimal(format_value(value)) * Decimal(str(self._display_scale)))
        return format_value(scaled)

    def _set_locked_value(self, value) -> None:
        if isinstance(self.locked, QComboBox):
            index = self.locked.findData(value)
            if index < 0:
                # A loaded value this tech's choices don't list: keep it
                # selectable rather than silently dropping it.
                self.locked.addItem(format_value(value), value)
                index = self.locked.count() - 1
            self.locked.setCurrentIndex(index)
        else:
            self.locked.setText(
                self._format_scaled(float(value)) if self.numeric else format_value(value))

    def refresh_units(self) -> None:
        """Update displayed unit and numeric text when global time units change."""
        if self.knob != "max_tran_ns":
            return
        units = gui_format.current_units()
        new_scale = units.input_time_scale
        if self.unit_label is not None:
            self.unit_label.setText(units.input_time_unit)
        old_scale = self._display_scale
        if new_scale == old_scale:
            return
        factor = Decimal(str(new_scale)) / Decimal(str(old_scale))

        def _convert_text(text: str) -> str:
            raw = text.strip()
            if not raw:
                return text
            try:
                num = locale_number(raw)
            except ValueError:
                return text
            converted = float(Decimal(repr(num)) * factor)
            return format_value(converted)

        self._sync = True
        try:
            if isinstance(self.locked, QLineEdit):
                self.locked.setText(_convert_text(self.locked.text()))
            self.lo.setText(_convert_text(self.lo.text()))
            self.hi.setText(_convert_text(self.hi.text()))
            self.step.setText(_convert_text(self.step.text()))
            raw_list = self.values.text().strip()
            if raw_list:
                pieces = [_convert_text(p) for p in raw_list.split(",")]
                self.values.setText(", ".join(pieces))
            self._display_scale = new_scale
        finally:
            self._sync = False

    def _on_lock_toggle(self, locked: bool) -> None:
        target = "Locked" if locked else "Search"
        if self.mode.currentText() != target:
            self.mode.setCurrentText(target)

    def set_spec(self, spec) -> None:
        """Show a typed free grid (a KnobRange, a tuple or "all")."""
        if self.boolean:
            self._loaded = None if spec == "all" else tuple(spec)
            # A legacy singleton is a lock. Keep an explicit two-value grid's
            # order since the optimizer uses it when choosing seed candidates.
            if self._loaded is not None and len(set(self._loaded)) == 1:
                value = self._loaded[0]
                self._loaded = None
                self.set_locked(value)
                return
            self.set_mode("Search")
            return
        self._prefilled = True
        self._sync = True
        try:
            self.mode.setCurrentText("Search")
            self._apply_spec(spec)
        finally:
            self._sync = False
        self._show_mode()

    def set_spec_text(self, text: str) -> None:
        """Show a grid written in the cells' own syntax."""
        if self.boolean:
            self.set_spec(parse_free_spec(self.knob, text))
            return
        self._prefilled = True
        self._sync = True
        try:
            self.mode.setCurrentText("Search")
            self._apply_text(text)
        finally:
            self._sync = False
        self._show_mode()

    def spec_text(self) -> str:
        if not self.numeric:
            return format_spec(self.chosen()) if self.boolean or self.ticked() else ""
        if self.kind.currentText() == "Range":
            return f"{self.lo.text()}:{self.hi.text()}:{self.step.text()}"
        return self.values.text()

    def ticked(self) -> list:
        """A categorical knob's searched values, in the choice box's order."""
        if self._search_ticks is not None:
            return list(self._search_ticks)
        return [self.choices.item(i).data(Qt.ItemDataRole.UserRole)
                for i in range(self.choices.count())
                if self.choices.item(i).checkState() == Qt.CheckState.Checked]

    def chosen(self):
        """The categorical grid: both Boolean values or the ticked choices.

        A file's checklist comes back in its original order while its ticks stand.
        """
        if self.boolean:
            return "all" if self._loaded is None else self._loaded
        ticked = self.ticked()
        if not ticked:
            raise PlanError(f"free.{self.knob}: tick at least one value to search")
        if self._loaded is not None and set(self._loaded) == set(ticked):
            return self._loaded
        return "all" if len(ticked) == self.choices.count() else tuple(ticked)

    # -- internals -----------------------------------------------------------------

    def _apply_spec(self, spec) -> None:
        if not self.numeric:
            self._tick(spec)
            return
        if isinstance(spec, KnobRange):
            self.kind.setCurrentText("Range")
            self.lo.setText(self._format_scaled(spec.min))
            self.hi.setText(self._format_scaled(spec.max))
            self.step.setText(self._format_scaled(spec.step))
        else:
            if self.numeric:
                self.kind.setCurrentText("List")
            if self._display_scale != 1.0 and isinstance(spec, (tuple, list)):
                self.values.setText(", ".join(self._format_scaled(float(v)) for v in spec))
            else:
                self.values.setText(format_spec(spec))

    def _tick(self, spec) -> None:
        """Tick exactly the values of a categorical grid ("all" or a tuple)."""
        wanted = None if spec == "all" else set(spec)
        known = {self.choices.item(i).data(Qt.ItemDataRole.UserRole)
                 for i in range(self.choices.count())}
        if wanted is not None and not wanted <= known:
            unknown = ", ".join(format_value(v) for v in spec if v not in known)
            raise PlanError(f"free.{self.knob}: {unknown} is not one of "
                            f"{', '.join(format_value(v) for v in known)}")
        self._search_ticks = None
        self._set_ticks(known if wanted is None else wanted)
        self._loaded = None if spec == "all" else tuple(spec)
        self._searched = True

    def _set_ticks(self, values) -> None:
        for i in range(self.choices.count()):
            item = self.choices.item(i)
            item.setCheckState(Qt.CheckState.Checked
                               if item.data(Qt.ItemDataRole.UserRole) in values
                               else Qt.CheckState.Unchecked)

    def _mirror_ticks(self) -> None:
        """Tick the locked value while locked, the search's values otherwise."""
        if self.boolean or self.numeric or not isinstance(self.locked, QComboBox):
            return
        free = self.free()
        if free and self._search_ticks is None:
            return
        if not free and self._search_ticks is None:
            self._search_ticks = self.ticked()
        values = self._search_ticks if free else [self.locked.currentData()]
        if free:
            self._search_ticks = None
        self.choices.blockSignals(True)
        try:
            self._set_ticks(values)
        finally:
            self.choices.blockSignals(False)

    def _search_summary(self) -> str:
        if self.boolean:
            return "searching true and false"
        if self.numeric:
            return "searching"
        return f"searching {len(self.ticked())} of {self.choices.count()}"

    def _apply_text(self, text: str) -> None:
        if not self.numeric:
            self._tick(parse_free_spec(self.knob, text))
            return
        if self._display_scale != 1.0:
            try:
                self._apply_spec(parse_free_spec(self.knob, text))
                return
            except PlanError:
                pass
        pieces = text.split(":")
        if len(pieces) == 3:
            self.kind.setCurrentText("Range")
            self.lo.setText(pieces[0].strip())
            self.hi.setText(pieces[1].strip())
            self.step.setText(pieces[2].strip())
            return
        self.kind.setCurrentText("List")
        self.values.setText(text.strip())

    def _on_mode(self, name: str) -> None:
        # A numeric knob starts from its default grid on every Search; a
        # categorical one ticks every choice the first time only, and keeps its
        # ticks after that.
        if (not self.boolean and not self._sync and name == "Search"
                and (self.numeric or not self._searched)):
            self._sync = True
            try:
                self._apply_text(self._default_spec(self.knob))
            finally:
                self._sync = False
        self._show_mode()
        self.changed.emit(self.knob)

    def _on_tick(self, _item) -> None:
        if self.free():
            self.searching.setText(self._search_summary())
        if not self._sync:
            self.changed.emit(self.knob)

    def _on_kind(self, name: str) -> None:
        if self._sync:
            return
        if name == "List":
            self.lo.clear()
            self.hi.clear()
            self.step.clear()
        else:
            self.values.clear()
        self._show_mode()
        self.changed.emit(self.knob)

    def _show_mode(self) -> None:
        free = self.free()
        self._mirror_ticks()
        if self.lock_toggle is not None:
            # A greyed stand-in of the same shape replaces the locked value
            # while searching, so the row does not jump and shows no leftover.
            if free:
                self.searching.setMinimumHeight(self.locked.sizeHint().height())
                self.searching.setText(self._search_summary())
            self.locked.setVisible(not free)
            self.searching.setVisible(free)
            self.locked.setEnabled(not free)
            self.lock_toggle.blockSignals(True)
            try:
                self.lock_toggle.setChecked(not free)
                self.lock_toggle.setIcon(_padlock_icon(free))
                self.lock_toggle.setText("")
            finally:
                self.lock_toggle.blockSignals(False)
            self.lock_toggle.setToolTip(
                "Searching: click to lock" if free
                else "Locked: click to search")
        else:
            self.locked.setVisible(not free)
        if self.boolean:
            self.free_box.hide()
            return
        # With a padlock the search editors never disappear: locking greys
        # them out in place, so the layout does not jump between modes.
        self.free_box.setVisible(free or self.lock_toggle is not None)
        if not self.numeric:
            self.kind.setVisible(False)
            self.range_box.setVisible(False)
            self.values.setVisible(False)
            self.choices.setVisible(True)
        else:
            self.choices.setVisible(False)
            self.kind.setVisible(True)
            ranged = self.kind.currentText() == "Range"
            self.range_box.setVisible(ranged)
            self.values.setVisible(not ranged)
        if self.lock_toggle is not None:
            for widget in (self.kind, self.values, self.lo, self.hi, self.step,
                           self.choices):
                widget.setEnabled(free)


class OptimizeWorker(QThread):
    """Run `search` off the GUI thread, coalescing its output into a mailbox.

    A fast burst (cached rows, LSF status lines) must not post one Qt event
    per item: `on_row` buffers into a deque, `on_progress` keeps only the
    latest string, and `updated` fires once when the mailbox goes from empty
    to dirty. The GUI thread drains the mailbox (`drain`) in one batch.
    The legacy `row`/`progress` signals stay defined for compatibility and
    are no longer emitted per item.
    """

    updated = pyqtSignal()
    row = pyqtSignal(object)
    progress = pyqtSignal(str)

    def __init__(self, search_fn, tech, problem: Problem, job: Job,
                 sigma: float | None = None, log_path: Path | None = None,
                 clock: Callable[[], float] | None = None,
                 live_weights: LiveWeights | None = None):
        super().__init__()
        self.search_fn = search_fn
        self.tech = tech
        self.problem = problem
        self.job = job
        self.token = job.token
        self.sigma = sigma
        self.live_weights = live_weights
        self._clock = time.monotonic if clock is None else clock
        self.log_path: Path = log_path or (
            study_log_dir(tech) / f"optimize-{job.id}-{uuid.uuid4().hex[:6]}.log"
        )
        self.refs: dict[str, float] = {}
        self.result: OptimizeResult | None = None
        self.error: str | None = None
        self._lock = threading.Lock()
        self._mailbox: deque = deque()
        self._row_times: deque[float] = deque()
        self._weight_events: deque[WeightChange] = deque()
        self._latest_progress: str | None = None
        self._latest_flight: int | None = None
        self._latest_simulations: int | None = None
        self._dirty = False  # an `updated` emission is pending its drain
        if live_weights is not None:
            live_weights.add_listener(self.on_weight_change)

    def on_row(self, row: CandidateRow) -> None:
        """Buffer one finished candidate; wake the GUI only when going dirty."""
        stamp = self._clock()
        with self._lock:
            self._mailbox.append(row)
            self._row_times.append(stamp)
            notify = not self._dirty
            self._dirty = True
        if notify:
            self._notify_updated()

    def on_progress(self, message: str) -> None:
        """Keep only the latest progress string; wake the GUI when going dirty."""
        with self._lock:
            self._latest_progress = message
            notify = not self._dirty
            self._dirty = True
        if notify:
            self._notify_updated()

    def on_flight(self, count: int) -> None:
        """Keep only the latest in-flight point count (latest value wins)."""
        with self._lock:
            self._latest_flight = int(count)
            notify = not self._dirty
            self._dirty = True
        if notify:
            self._notify_updated()

    def on_simulations(self, count: int) -> None:
        """Keep only the latest running simulation count (latest value wins)."""
        with self._lock:
            self._latest_simulations = int(count)
            notify = not self._dirty
            self._dirty = True
        if notify:
            self._notify_updated()

    def on_weight_change(self, change: WeightChange) -> None:
        """Queue a recorded live-weight change for the GUI thread."""
        with self._lock:
            self._weight_events.append(change)
            notify = not self._dirty
            self._dirty = True
        if notify:
            self._notify_updated()

    def drain_weight_changes(self) -> list[WeightChange]:
        with self._lock:
            changes = list(self._weight_events)
            self._weight_events.clear()
            self._dirty = False
        return changes

    def _notify_updated(self) -> None:
        # Queued, so the burst that follows this first item cannot deliver
        # (and drain) mid-burst however the producer was called: only here,
        # on the GUI thread, does `updated` fire and the dirty flag clear.
        QMetaObject.invokeMethod(self, "_emit_updated", Qt.ConnectionType.QueuedConnection)

    @pyqtSlot()
    def _emit_updated(self) -> None:
        self.updated.emit()

    def drain_all(self) -> tuple[list, str | None, int | None, int | None, list[float]]:
        """Take buffered rows, progress, flight, simulations and row timestamps."""
        with self._lock:
            rows = list(self._mailbox)
            self._mailbox.clear()
            times = list(self._row_times)
            self._row_times.clear()
            progress = self._latest_progress
            self._latest_progress = None
            flight = self._latest_flight
            self._latest_flight = None
            simulations = self._latest_simulations
            self._latest_simulations = None
            self._dirty = False
        return rows, progress, flight, simulations, times

    def drain(self) -> tuple[list, str | None]:
        """Take every buffered row and the latest progress, clearing the mailbox."""
        rows, progress, _flight, _sims, _times = self.drain_all()
        return rows, progress

    def has_pending(self) -> bool:
        with self._lock:
            return (bool(self._mailbox) or bool(self._weight_events)
                    or self._latest_progress is not None
                    or self._latest_flight is not None
                    or self._latest_simulations is not None)

    def run(self) -> None:
        try:
            self._run_search()
        finally:
            if self.live_weights is not None:
                self.live_weights.remove_listener(self.on_weight_change)

    def _run_search(self) -> None:
        with study_log_context(self.log_path):
            log_it = logger("gui.optimize")
            log_it.verbose("optimize start name=%s", self.problem.name)
            try:
                tech = self.job.technology(self.tech)
                if tech is not self.tech:
                    check_problem(self.problem, tech)
                with Schedule(tech, self.problem.jobs) as schedule:
                    extra: dict[str, object] = (
                        {"sigma": self.sigma} if self.sigma is not None else {})
                    if _accepts_keyword(self.search_fn, "on_flight"):
                        extra["on_flight"] = self.on_flight
                    if _accepts_keyword(self.search_fn, "on_simulations"):
                        extra["on_simulations"] = self.on_simulations
                    if (self.live_weights is not None
                            and _accepts_keyword(self.search_fn, "live_weights")):
                        extra["live_weights"] = self.live_weights
                    self.result = self.search_fn(
                        schedule, self.problem, cancel=self.token,
                        on_row=self.on_row, progress=self.on_progress, refs=self.refs,
                        **extra)
                log_it.verbose("optimize finished stopped=%s rows=%d",
                               self.result.stopped if self.result is not None else None,
                               len(self.result.rows) if self.result is not None else 0)
            except Cancelled:
                self.token.cancel()
                log_it.info("optimize cancelled")
            except Exception as e:
                log_it.info("optimize failed: %s", e, exc_info=True)
                known = isinstance(e, (ConfigError, RouteError, PlanError, SimulationFailed))
                self.error = str(e) if known else f"{type(e).__name__}: {e}"


class OptimizeTab(QWidget):
    def __init__(self, tech, main, search_fn=search, *,
                 clock: Callable[[], float] | None = None):
        super().__init__()
        self.tech = tech
        self.main = main
        self.search_fn = search_fn
        self._clock = clock
        self.current_path: Path | None = None
        self.rows: list[CandidateRow] = []
        self.all_views: list[ScoredCandidate] = []  # every row, before column filters
        self.views: list[ScoredCandidate] = []  # the one scored view every widget reads
        self.shown_best: ScoredCandidate | None = None
        self._column_filters: dict[str, ColumnFilter] = {}
        self._config_column_default = self._arranged_columns(tech.cfg)
        self.filter_popup: QFrame | None = None
        self.result: OptimizeResult | None = None
        self._problem: Problem | None = None
        self._points: list[ScoredCandidate] = []  # what the scatter draws, in its order
        self._worker: OptimizeWorker | None = None
        self._log_path: Path | None = None
        self._refs: dict[str, float] = {}
        # Running counters, maintained in O(1) per drained row so a status
        # tick never rescans every row seen so far.
        self._max_wave = 0
        self._simulated_total = 0
        self._capacity = 0
        self._in_flight = 0
        self._simulations = 0
        self._fresh_count = 0
        self._cached_points = 0
        self._rate: PointRate | None = None
        self._run_started_at: float | None = None
        self._finished_at: float | None = None
        self._last_refresh_ms = 0.0  # wall time of the last table+plot rebuild
        self._refresh_pending = False  # deferred live refresh while tab is hidden
        self._last_status_at = 0.0
        self._pending_progress: str | None = None
        self._columns_fitted = False  # live ticks skip the costly column fit
        # The typed problem a file supplied: its seed cap and provenance have no
        # editor, and its geometry is the source of truth for the fixed fields.
        self._study: Problem | None = None
        self._fixed: dict | None = None
        self._defaults: dict = {}
        self._base_source = "the Solve tab"
        self._filling = False
        self._applying_column_layout = False
        self._user_sorted = False
        self._sort_section = 0
        self._sort_order = Qt.SortOrder.AscendingOrder
        # Set by _on_sort_indicator when the header itself toggles for a
        # click, so _on_section_clicked does not toggle a second time.
        self._sort_from_header = False
        self._pending_sort: tuple[str, str] | None = None
        self._pending_graph: GraphViewSpec | None = None
        self._plot_headers: tuple[str, ...] = ()
        self._live_weights: LiveWeights | None = None
        self._run_weights: dict[str, float] | None = None
        self._run_expression: str | None = None
        self._objective_mode = "weighted"
        self._weight_changes: list[WeightChange] = []
        # A displayed run and the draft being saved can belong to different studies.
        self._weight_history_owned = False
        self._weight_notice: tuple[str, float] | None = None
        self._validation_error: str | None = None

        # -- objective -------------------------------------------------------------
        self._active_criteria: set[str] = {"delay"}
        self.weight_sliders: dict[str, _WeightSlider] = {}
        self.weight_share_labels: dict[str, QLabel] = {}
        self.weight_remove_buttons: dict[str, QToolButton] = {}
        self.weighted_box = QWidget()
        weights = QGridLayout(self.weighted_box)
        weights.setContentsMargins(0, 0, 0, 0)
        weights.setSpacing(6)
        for row, (metric, label) in enumerate(WEIGHT_LABELS):
            slider = _WeightSlider(label, 1.0 if metric == "delay" else 0.0, weights, row)
            self.weight_sliders[metric] = slider
            setattr(self, f"weight_{metric}", slider)
            share = QLabel("")
            share.setMinimumWidth(46)
            share.setAlignment(
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            share.setToolTip("Effective share of the objective (weight / sum)")
            self.weight_share_labels[metric] = share
            setattr(self, f"weight_{metric}_share", share)
            weights.addWidget(share, row, COL_VALUE + 1, alignment=Qt.AlignmentFlag.AlignVCenter)
            remove = QToolButton()
            remove.setText("×")
            remove.setAutoRaise(True)
            remove.setFixedSize(24, 24)
            remove.setStyleSheet("QToolButton { padding: 0px; font-size: 14px; }")
            remove.setToolTip(f"Remove {label} from objectives")
            remove.setAccessibleName(f"Remove {label}")
            remove.clicked.connect(
                lambda _checked=False, m=metric: self.set_criterion_active(m, False))
            self.weight_remove_buttons[metric] = remove
            weights.addWidget(remove, row, COL_VALUE + 2, alignment=Qt.AlignmentFlag.AlignVCenter)
            slider.valueChanged.connect(self._on_weight_edited)
        self.criteria_button = QPushButton("Criteria…")
        self.criteria_button.setToolTip(
            "Add or remove optimization criteria. Active criteria set both the "
            "weighted objective and the table/export Pareto front.")
        self.criteria_menu = QMenu(self.criteria_button)
        self.criteria_actions: dict[str, QAction] = {}
        for metric, label in WEIGHT_LABELS:
            action = QAction(label, self.criteria_menu)
            action.setCheckable(True)
            action.triggered.connect(
                lambda checked, m=metric: self.set_criterion_active(m, checked))
            self.criteria_menu.addAction(action)
            self.criteria_actions[metric] = action
        self.criteria_button.setMenu(self.criteria_menu)
        self.criteria_menu.aboutToShow.connect(self._sync_criteria_menu)
        self.objective_mode_weighted = QToolButton()
        self.objective_mode_weighted.setText("Weighted")
        self.objective_mode_weighted.setCheckable(True)
        self.objective_mode_weighted.setChecked(True)
        self.objective_mode_weighted.setAutoRaise(False)
        self.objective_mode_weighted.setToolTip("Optimize with weighted criterion sliders")
        self.objective_mode_equation = QToolButton()
        self.objective_mode_equation.setText("Equation")
        self.objective_mode_equation.setCheckable(True)
        self.objective_mode_equation.setAutoRaise(False)
        self.objective_mode_equation.setToolTip(
            "Optimize with a custom continuous cost expression")
        self._objective_mode_group = QButtonGroup(self)
        self._objective_mode_group.setExclusive(True)
        self._objective_mode_group.addButton(self.objective_mode_weighted)
        self._objective_mode_group.addButton(self.objective_mode_equation)
        self.objective_mode_weighted.clicked.connect(
            lambda: self.set_objective_mode("weighted"))
        self.objective_mode_equation.clicked.connect(
            lambda: self.set_objective_mode("equation"))

        self.equation_box = QWidget()
        eq_layout = QVBoxLayout(self.equation_box)
        eq_layout.setContentsMargins(0, 2, 0, 0)
        eq_layout.setSpacing(4)
        self.equation_edit = QPlainTextEdit()
        self.equation_edit.setPlaceholderText(
            "delay / delay_ref + 0.5 * max(0, ir_drop - 3.0)**2")
        self.equation_edit.setMinimumHeight(68)
        self.equation_edit.setMaximumHeight(110)
        self.equation_edit.setTabChangesFocus(True)
        self.equation_edit.textChanged.connect(self._on_equation_edited)
        eq_layout.addWidget(self.equation_edit)
        eq_actions = QHBoxLayout()
        eq_actions.setContentsMargins(0, 0, 0, 0)
        self.equation_from_sliders_button = QPushButton("From sliders")
        self.equation_from_sliders_button.setToolTip(
            "Replace the equation with the equivalent expression from the current sliders")
        self.equation_from_sliders_button.clicked.connect(
            self.prefill_equation_from_sliders)
        eq_actions.addWidget(self.equation_from_sliders_button)
        eq_actions.addStretch(1)
        eq_layout.addLayout(eq_actions)
        self.equation_status = QLabel("")
        self.equation_status.setWordWrap(True)
        eq_layout.addWidget(self.equation_status)
        chip_style = "QToolButton { padding: 1px 5px; font-size: 11px; }"
        chips_grid = QGridLayout()
        chips_grid.setContentsMargins(0, 0, 0, 0)
        chips_grid.setSpacing(3)
        self.equation_chips: dict[str, QToolButton] = {}
        chip_items = [
            (m, f"{m} ({EXPR_DISPLAY_UNITS[m][0]})", m) for m in METRICS
        ] + [
            (f"{m}_ref", f"{m}_ref", f"{m}_ref") for m in ("delay", "energy", "area")
        ] + [
            (fn, f"{fn}()", f"{fn}(") for fn in SAFE_FUNCTIONS
        ]
        for idx, (key, caption, insert_text) in enumerate(chip_items):
            chip = QToolButton()
            chip.setText(caption)
            chip.setAutoRaise(True)
            chip.setStyleSheet(chip_style)
            chip.setToolTip(f"Insert {insert_text}")
            chip.clicked.connect(
                lambda _checked=False, t=insert_text: self._insert_equation_token(t))
            self.equation_chips[key] = chip
            chips_grid.addWidget(chip, idx // 3, idx % 3)
        eq_layout.addLayout(chips_grid)
        self.equation_box.setVisible(False)

        self.weight_apply_button = QPushButton("Apply criteria")
        self.weight_apply_button.setEnabled(False)
        self.weight_apply_button.setToolTip(
            "Rank the designs with the edited criteria. A running search also "
            "steers by them; after it ends, the designs already solved are "
            "re-ranked and nothing is simulated.")
        self.weight_apply_button.clicked.connect(self.apply_weights)
        objective_header = QHBoxLayout()
        objective_header.setContentsMargins(0, 0, 0, 0)
        objective_header.addWidget(SectionHeading("Objectives", large=True))
        objective_header.addStretch(1)
        objective_header.addWidget(self.objective_mode_weighted)
        objective_header.addWidget(self.objective_mode_equation)
        objective_header.addWidget(self.criteria_button)
        objective_box = QWidget()
        objective_layout = QVBoxLayout(objective_box)
        objective_layout.setContentsMargins(0, 0, 0, 0)
        objective_layout.addLayout(objective_header)
        objective_layout.addWidget(self.weighted_box)
        objective_layout.addWidget(self.equation_box)
        objective_layout.addStretch(1)
        self._sync_criteria_visibility()
        self._update_weight_shares()

        # -- knobs -----------------------------------------------------------------
        self.knobs: dict[str, KnobEdit] = {}
        knob_box = QWidget()
        knob_layout = QVBoxLayout(knob_box)
        knob_layout.setContentsMargins(0, 0, 0, 0)
        knob_layout.addWidget(SectionHeading(
            "Search Parameters", large=True))
        for index, name in enumerate(KNOBS):
            choices = knob_choices(tech, name) if name in CATEGORICAL else ()
            row = KnobEdit(name, self._default_spec, choices, padlock=True)
            self.knobs[name] = row
            row.changed.connect(self._on_knob_changed)
            if isinstance(row.locked, QComboBox):
                row.locked.currentIndexChanged.connect(
                    lambda _i: self._on_knob_changed())
            if index:
                # A knob's tick list / editors end flush against the next row;
                # give every knob some air above it.
                knob_layout.addSpacing(10)
            knob_layout.addWidget(row)

        # -- fixed geometry --------------------------------------------------------
        # Anchored fields can be set but never searched. The plane rules follow
        # the candidate layer (FOX/none at the stack's ends); a concrete layer
        # bounds the layer grid.
        self.length_edit = self._entry(5000.0)
        self.length_edit.setText(format_input_length(5000.0))
        self.length_edit.setValidator(LengthValidator(self.length_edit))
        self.length_unit_label = QLabel(gui_format.current_units().input_length_unit)
        backend = getattr(tech, "wire_rc_backend", None)
        supports_planes = backend is None or backend.supports_over_under_planes()
        self.below_plane = PlaneRow(
            "Metal below", sentinel="fox", display=layer_choice_label,
            tooltip=LAYER_BELOW_HELP)
        self.below_combo = self.below_plane.combo
        self.below_check = self.below_plane.check
        self.below_metal_check = self.below_check
        self.below_plane.configure(
            ["one_below", *tech.stack.names()] if supports_planes else [],
            "one_below" if supports_planes else "fox",
            sentinel_available=True, default="one_below")
        self.above_plane = PlaneRow(
            "Metal above", sentinel="none", display=layer_choice_label,
            tooltip=LAYER_ABOVE_HELP)
        self.above_combo = self.above_plane.combo
        self.above_check = self.above_plane.check
        self.above_metal_check = self.above_check
        self.above_plane.configure(
            ["one_above", *tech.stack.names()] if supports_planes else [],
            "one_above" if supports_planes else "none",
            sentinel_available=True, default="one_above")
        self.below_density_slider = FloatSlider(
            "Density", "", tech.cfg.below_density,
            editable_max=False, editable_value=False)
        self.below_density_slider.setToolTip(BELOW_DENSITY_HELP)
        self.above_density_slider = FloatSlider(
            "Density", "", tech.cfg.above_density,
            editable_max=False, editable_value=False)
        self.above_density_slider.setToolTip(ABOVE_DENSITY_HELP)
        self.via_slider = ChoiceSlider(
            setting_label("via_cuts"), [str(cut) for cut in tech.cfg.via_cut_choices])
        self.supply_slider = FloatSlider(setting_label("supply_pin_ohms"), "Ω",
                                         tech.cfg.supply_pin_ohms,
                                         editable_value=False)
        self.vdd_boost_slider = FloatSlider(
            setting_label("vdd_boost_pct"), "%", tech.cfg.vdd_boost_pct,
            editable_max=False, editable_value=False)
        self.vdd_boost_slider.setToolTip(vdd_boost_tooltip(tech.pvt.voltage))
        self.vdd_boost_voltage_label = QLabel("")
        self.vdd_boost_voltage_label.setWordWrap(True)
        self.vdd_boost_voltage_label.setToolTip(vdd_boost_tooltip(tech.pvt.voltage))
        decap_names = (tech.catalog.decap_names()
                       if hasattr(tech.catalog, "decap_names") else ())
        decap_max = int(getattr(tech.cfg, "decap_count_max", 0))
        decap_default = (tech.catalog.resolve_decap(
            getattr(tech.cfg, "decap_default_cell", "auto"))
            if hasattr(tech.catalog, "resolve_decap") else None)
        decap_default_count = int(getattr(tech.cfg, "decap_count_default", 0))
        self.decap_combo = QComboBox()
        if decap_names:
            self.decap_combo.addItems(decap_names)
            if decap_default is not None:
                self.decap_combo.setCurrentText(decap_default.name)
        else:
            self.decap_combo.addItem("(none)")
            self.decap_combo.setEnabled(False)
        self.decap_combo.setToolTip(
            "Decap cell instantiated per stage across the driver's instance-side VDD/VSS rails"
        )
        self.decap_count_slider = FloatSlider(
            "Count / stage", "",
            Range(float(decap_default_count), 0.0, float(max(1, decap_max)), 1.0),
            editable_max=False, editable_value=False)
        self.decap_count_slider.setValue(float(decap_default_count), preserve_exact=True)
        decap_pin_rng = getattr(
            tech.cfg, "decap_pin_ohms", Range(0.0, 0.0, 500.0, 50.0))
        self.decap_pin_slider = FloatSlider(
            "Series R", "Ω", decap_pin_rng,
            editable_value=False)
        self.decap_pin_slider.setToolTip(
            "VDD and VSS resistance between the driver and each decap cell instance"
        )
        if not decap_names or decap_max <= 0:
            self.decap_count_slider.setEnabled(False)
            self.decap_pin_slider.setEnabled(False)
        self.below_scale_slider = FloatSlider(
            "Scale", "×", tech.cfg.below_scale,
            editable_value=False)
        self.above_scale_slider = FloatSlider(
            "Scale", "×", tech.cfg.above_scale,
            editable_value=False)
        self.below_scale_slider.setToolTip(BELOW_SCALE_HELP)
        self.above_scale_slider.setToolTip(ABOVE_SCALE_HELP)
        sigma_high = max(tech.cfg.variation_sigma_max, tech.cfg.variation_sigma)
        self.sigma_slider = FloatSlider(
            "N sigma", "", Range(min(tech.cfg.variation_sigma, sigma_high), 0.0,
                                 sigma_high, 0.5),
            editable_value=False)
        self.sigma_slider.setValue(tech.cfg.variation_sigma, preserve_exact=True)
        fixed_sliders = (
            self.sigma_slider, self.via_slider,
            self.below_density_slider, self.below_scale_slider,
            self.above_density_slider, self.above_scale_slider,
            self.supply_slider, self.vdd_boost_slider,
            self.decap_count_slider, self.decap_pin_slider,
        )
        fm = QFontMetrics(self.font())
        fixed_label_w = max(
            NAME_WIDTH,
            *(s.label_width_hint() for s in fixed_sliders),
            fm.horizontalAdvance(setting_label("length_um")),
            fm.horizontalAdvance(setting_label("predriver")),
            fm.horizontalAdvance(setting_label("decap_cell")),
        )
        for s in fixed_sliders:
            s.set_label_width(fixed_label_w)
        self.predriver_combo = QComboBox()
        boundary_names = tech.catalog.boundary_names()
        self.predriver_combo.addItems(boundary_names)
        default_pd = tech.catalog.resolve_predriver(
            tech.cfg.predriver, tech.catalog.vths()[0],
            tech.cfg.end_load_family, tech.cfg.end_load_drive)
        if default_pd.name in boundary_names:
            self.predriver_combo.setCurrentText(default_pd.name)
        self.predriver_combo.setToolTip(
            "Fixed pre-driver buffer or inverter (non-searchable). "
            "Configured by [cells] boundary_regex.")
        self.side_routes = SideRoutesEditor(self, plan=False)
        fixed_box = QWidget()
        fixed_layout = QVBoxLayout(fixed_box)
        fixed_layout.setContentsMargins(0, 0, 0, 0)
        fixed_layout.addWidget(SectionHeading("Fixed Parameters", large=True))
        fixed_content = QWidget()
        content_layout = QVBoxLayout(fixed_content)
        content_layout.setContentsMargins(0, 0, 0, 0)
        content_layout.addWidget(SectionHeading("Inputs"))
        content_layout.addLayout(labelled_row(
            setting_label("length_um"), self.length_edit, self.length_unit_label,
            label_width=fixed_label_w))
        content_layout.addWidget(self.sigma_slider)
        content_layout.addWidget(SectionHeading("Geometry"))
        content_layout.addWidget(self.via_slider)
        content_layout.addWidget(SectionHeading("Neighbor Routes"))
        content_layout.addWidget(self.side_routes)
        content_layout.addWidget(SectionHeading("Below"))
        content_layout.addWidget(self.below_plane)
        content_layout.addWidget(self.below_density_slider)
        content_layout.addWidget(self.below_scale_slider)
        content_layout.addWidget(SectionHeading("Above"))
        content_layout.addWidget(self.above_plane)
        content_layout.addWidget(self.above_density_slider)
        content_layout.addWidget(self.above_scale_slider)
        content_layout.addWidget(SectionHeading("Pre-driver & Load"))
        content_layout.addLayout(labelled_row(
            setting_label("predriver"), self.predriver_combo,
            label_width=fixed_label_w))
        self.end_load_label = QLabel("")
        self.end_load_label.setProperty("role", "muted")
        self._refresh_end_load_label()
        content_layout.addLayout(labelled_row(
            "End load", self.end_load_label, label_width=fixed_label_w))
        content_layout.addWidget(SectionHeading("Supply"))
        content_layout.addWidget(self.supply_slider)
        content_layout.addWidget(self.vdd_boost_slider)
        content_layout.addWidget(self.vdd_boost_voltage_label)
        content_layout.addWidget(SectionHeading("Decoupling Cap"))
        content_layout.addLayout(labelled_row(
            "Cell", self.decap_combo,
            label_width=fixed_label_w))
        content_layout.addWidget(self.decap_count_slider)
        content_layout.addWidget(self.decap_pin_slider)
        fixed_layout.addWidget(fixed_content)
        self.fixed_content = fixed_content
        self.length_edit.editingFinished.connect(self._on_length_edited)
        self.below_plane.changed.connect(self._on_below_changed)
        self.above_plane.changed.connect(self._on_above_changed)
        self.below_density_slider.valueChanged.connect(
            lambda value: self._set_fixed("below_density", value))
        self.above_density_slider.valueChanged.connect(
            lambda value: self._set_fixed("above_density", value))
        self.via_slider.changed.connect(
            lambda text: self._set_fixed("via_cuts", int(text)))
        self.supply_slider.valueChanged.connect(
            lambda value: self._set_fixed("supply_pin_ohms", value))
        self.vdd_boost_slider.valueChanged.connect(
            lambda value: self._set_fixed("vdd_boost_pct", value))
        self.vdd_boost_slider.valueChanged.connect(self._update_vdd_boost_voltage)
        self._update_vdd_boost_voltage()
        self.decap_combo.currentTextChanged.connect(
            lambda text: self._set_fixed(
                "decap_cell", text if self.decap_combo.isEnabled() else ""))
        self.decap_count_slider.valueChanged.connect(
            lambda value: self._set_fixed(
                "decap_count",
                int(round(value)) if self.decap_count_slider.isEnabled() else 0))
        self.decap_pin_slider.valueChanged.connect(
            lambda value: self._set_fixed(
                "decap_pin_ohms",
                value if self.decap_pin_slider.isEnabled() else 0.0))
        self.below_scale_slider.valueChanged.connect(
            lambda value: self._set_fixed("below_scale", value))
        self.above_scale_slider.valueChanged.connect(
            lambda value: self._set_fixed("above_scale", value))
        self.predriver_combo.currentTextChanged.connect(
            lambda text: self._set_fixed("predriver", text))

        # -- search ----------------------------------------------------------------
        self.name_edit = QLineEdit("optimize")
        self.name_edit.setToolTip(
            "Names this problem when it is saved, and its run directory.")
        self.jobs = self._entry("")
        self.refresh_job_limit()
        self.max_minutes = self._entry("")
        self.max_minutes.setPlaceholderText("no limit")
        self.max_minutes.setToolTip(
            "Optional maximum wall-clock runtime in minutes; stops with "
            "'time limit reached' and keeps completed candidates.")
        self.search = QComboBox()
        self.search.addItem("Pattern", "pattern")
        self.search.addItem("Batch", "batch")
        self.search.setCurrentIndex(self.search.findData("batch"))
        self.search.setToolTip(
            "Search strategy: batch async trust-region search with per-metric "
            "surrogates (default) or pattern neighbourhood descent.")
        self.explore_fraction = self._entry(0.1)
        self.explore_fraction.setToolTip(
            "Global exploration share for async batch search (0 to 1, default "
            "0.1). Pattern search ignores it.")
        search_box = QWidget()
        search_layout = QVBoxLayout(search_box)
        search_layout.setContentsMargins(0, 0, 0, 0)
        search_layout.addWidget(SectionHeading("Optimization Settings", large=True))
        search_rows = (("Name", self.name_edit),
                       ("Search", self.search),
                       ("Explore fraction", self.explore_fraction),
                       ("Candidates in flight", self.jobs),
                       ("Max minutes", self.max_minutes))
        search_label_w = max(self.fontMetrics().horizontalAdvance(lbl)
                             for lbl, _ in search_rows) + 8
        for label, widget in search_rows:
            row = QHBoxLayout()
            lbl = QLabel(label)
            lbl.setFixedWidth(search_label_w)
            row.addWidget(lbl)
            row.addWidget(widget, 1)
            search_layout.addLayout(row)

        # -- buttons and status ----------------------------------------------------
        self.run_button = QPushButton("Run optimization")
        self.run_button.setProperty("primary", True)
        self.copy_button = QPushButton("Import Solve tab parameters")
        self.apply_button = QPushButton("Solve best")
        self.apply_selected_button = QPushButton("Solve selected")
        self.remove_filters_button = QPushButton("Remove filters")
        self.remove_filters_button.setEnabled(False)
        self.columns_button = QPushButton("Columns…")
        self.columns_button.setToolTip(
            "Choose and order the Optimize results table columns")
        self.save_now_button = QPushButton("Save")
        self.save_now_button.setEnabled(False)
        self.save_now_button.setToolTip("Load a file or use Save as first")
        self.save_button = QPushButton("Save as…")
        self.load_button = QPushButton("Load…")
        self.apply_button.setEnabled(False)
        self.apply_selected_button.setEnabled(False)
        self.copy_button.clicked.connect(self.copy_from_main)
        self.side_routes.changed.connect(self._show_base)
        self.run_button.clicked.connect(self.run)
        self.apply_button.clicked.connect(self.apply_best)
        self.apply_selected_button.clicked.connect(self.apply_selected)
        self.remove_filters_button.clicked.connect(self.remove_filters)
        self.columns_button.clicked.connect(self.open_columns_dialog)
        self.save_now_button.clicked.connect(self.save_now)
        self.save_button.clicked.connect(self._save_dialog)
        self.load_button.clicked.connect(self._load_dialog)
        self.progress_label = QLabel("")
        self.progress_label.setWordWrap(True)
        self.status_label = self.progress_label  # the name the earlier views used

        self.base_label = QLabel("")
        self.base_label.setWordWrap(True)

        self.weights_scroll = QScrollArea()
        self.weights_scroll.setWidget(objective_box)
        self.weights_scroll.setWidgetResizable(True)
        self.weights_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.weights_scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.weights_scroll.setMinimumHeight(90)

        controls = QWidget()
        left = QVBoxLayout(controls)
        left.setSpacing(8)
        left.addWidget(knob_box)
        left.addWidget(fixed_box)
        left.addWidget(search_box)
        left.addStretch(1)
        self.settings_scroll = QScrollArea()
        self.settings_scroll.setWidget(controls)
        self.settings_scroll.setWidgetResizable(True)
        self.settings_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.settings_scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        config_pane = QWidget()
        config_pane_layout = QVBoxLayout(config_pane)
        config_pane_layout.setContentsMargins(0, 4, 0, 0)
        # base_label is kept updated but not displayed: its fixed-geometry
        # summary crowded the Import button.
        config_pane_layout.addWidget(self.copy_button)
        config_pane_layout.addWidget(self.settings_scroll, 1)

        self.config_split = QSplitter(Qt.Orientation.Vertical)
        self.config_split.addWidget(self.weights_scroll)
        self.config_split.addWidget(config_pane)
        self.config_split.setChildrenCollapsible(False)
        self.config_split.setHandleWidth(6)
        self.config_split.setStretchFactor(0, 0)
        self.config_split.setStretchFactor(1, 1)
        weights_height = max(180, min(objective_box.sizeHint().height() + 8, 380))
        self.config_split.setSizes([weights_height, 520])

        left_column = QWidget()
        left_column.setFixedWidth(LEFT_WIDTH)
        left_layout = QVBoxLayout(left_column)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.addWidget(self.config_split, 1)
        actions = QHBoxLayout()
        actions.addWidget(self.run_button)
        actions.addWidget(self.weight_apply_button)
        actions.addStretch(1)
        left_layout.addLayout(actions)

        # -- results ---------------------------------------------------------------
        self.summary_label = QLabel("Free the knobs to search, then Run optimization.")
        self.summary_label.setWordWrap(True)
        self.run_label = QLabel("")
        self.run_label.setWordWrap(True)
        self.run_label.setVisible(False)  # holds no line until it has a message
        self.log_label = QLabel("")
        bind_log_links(self.log_label, self)
        self.log_label.setWordWrap(True)
        self.log_label.setVisible(False)
        self.filter_combo = QComboBox()
        self.filter_combo.addItems(FILTERS)
        self.filter_combo.currentTextChanged.connect(
            lambda _text: self._refresh(resize_columns=True))
        self.x_combo = QComboBox()
        self.y_combo = QComboBox()
        self.color_combo = QComboBox()
        self.size_combo = QComboBox()
        self.symbol_combo = QComboBox()
        for combo in (self.x_combo, self.y_combo, self.color_combo,
                      self.size_combo, self.symbol_combo):
            combo.currentTextChanged.connect(self._on_plot_choice)
        self.log_x = QCheckBox("log")
        self.log_y = QCheckBox("log")
        for box, axis in ((self.log_x, "X"), (self.log_y, "Y")):
            box.setToolTip(f"Logarithmic {axis} axis; values at or below zero drop out")
            box.toggled.connect(self._on_plot_choice)
        self.reverse_x = QCheckBox("rev")
        self.reverse_y = QCheckBox("rev")
        for box, axis in ((self.reverse_x, "X"), (self.reverse_y, "Y")):
            box.setToolTip(f"Reverse the {axis} axis order")
            box.toggled.connect(self._on_plot_choice)
        self.results = QTableWidget(0, len(MEASUREMENT_COLUMNS))
        self.results.setHorizontalHeaderLabels(MEASUREMENT_COLUMNS)
        header = FilterHeader(Qt.Orientation.Horizontal, self.results)
        self.results.setHorizontalHeader(header)
        header.set_filterable(set(range(1, len(MEASUREMENT_COLUMNS))))
        self.results.setAlternatingRowColors(True)
        self.results.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.results.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.results.verticalHeader().setVisible(False)
        self.results.setSortingEnabled(True)
        # Fit the columns once per fill: ResizeToContents re-measures every row on
        # every inserted cell, which made a few hundred rows take seconds.
        header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        header.setResizeContentsPrecision(RESIZE_ROWS)
        header.setSortIndicatorShown(True)
        header.setSectionsMovable(True)
        header.sectionMoved.connect(self._on_column_section_moved)
        header.sortIndicatorChanged.connect(self._on_sort_indicator)
        header.sectionClicked.connect(self._on_section_clicked)
        header.funnelClicked.connect(self._open_filter_popup)
        header.contextMenuRequested.connect(self._show_column_context_menu)
        self._init_frozen_rank_column()
        # Built once, shared by every bold (pareto) cell of every fill.
        self._bold_font = QFont()
        self._bold_font.setBold(True)
        self.results.cellDoubleClicked.connect(self._apply_row)
        self.results.itemSelectionChanged.connect(self._on_selection_changed)
        self.results.currentItemChanged.connect(self._on_selection_changed)
        self.plot = ScatterView(hover_html=self._hover_html)
        self.plot.pointClicked.connect(self._on_point_clicked)
        result_actions = QHBoxLayout()
        result_actions.addWidget(QLabel("Show:"))
        result_actions.addWidget(self.filter_combo)
        result_actions.addWidget(self.remove_filters_button)
        result_actions.addWidget(self.columns_button)
        result_actions.addStretch(1)
        right = QWidget()
        right_layout = QVBoxLayout(right)
        right_layout.addWidget(self.run_label)
        right_layout.addWidget(self.log_label)
        # summary_label likewise stays updated but undisplayed: its text
        # crowded the Show: row below it.
        right_layout.addLayout(result_actions)
        plot_controls = QVBoxLayout()
        plot_controls.setContentsMargins(0, 4, 0, 0)
        plot_controls.setSpacing(4)
        plot_row1 = QHBoxLayout()
        plot_row1.setContentsMargins(0, 0, 0, 0)
        for label, combo, log, rev in (
            ("X:", self.x_combo, self.log_x, self.reverse_x),
            ("Y:", self.y_combo, self.log_y, self.reverse_y),
        ):
            plot_row1.addWidget(QLabel(label))
            plot_row1.addWidget(combo)
            plot_row1.addWidget(log)
            plot_row1.addWidget(rev)
        plot_row1.addStretch(1)
        plot_row2 = QHBoxLayout()
        plot_row2.setContentsMargins(0, 0, 0, 0)
        for label, combo in (("Color:", self.color_combo),
                             ("Size:", self.size_combo),
                             ("Symbol:", self.symbol_combo)):
            plot_row2.addWidget(QLabel(label))
            plot_row2.addWidget(combo)
        plot_row2.addStretch(1)
        plot_controls.addLayout(plot_row1)
        plot_controls.addLayout(plot_row2)
        plot_panel = QWidget()
        plot_layout = QVBoxLayout(plot_panel)
        plot_layout.setContentsMargins(0, 0, 0, 0)
        plot_layout.addLayout(plot_controls)
        plot_layout.addWidget(self.plot, 1)
        self.filter_status = QLabel("")
        self.filter_status.setWordWrap(True)
        table_panel = QWidget()
        table_layout = QVBoxLayout(table_panel)
        table_layout.setContentsMargins(0, 0, 0, 0)
        table_layout.setSpacing(2)
        table_layout.addWidget(self.results, 1)
        table_layout.addWidget(self.filter_status)
        # The table and the plot share the height; drag the divider to trade them.
        self.results_split = QSplitter(Qt.Orientation.Vertical)
        self.results_split.addWidget(table_panel)
        self.results_split.addWidget(plot_panel)
        self.results_split.setChildrenCollapsible(False)
        self.results_split.setStretchFactor(0, 1)
        self.results_split.setStretchFactor(1, 1)
        self.results_split.setSizes([450, 550])  # proportions; the plot a little taller
        right_layout.addWidget(self.results_split, 1)

        self.bottom_bar = bottom_bar(
            self.save_now_button, self.save_button, self.load_button,
            (self.apply_selected_button, self.apply_button), self.status_label)
        content = QHBoxLayout()
        content.addWidget(left_column)
        content.addWidget(right, 1)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(8, 8, 8, 8)
        outer.addLayout(content, 1)
        outer.addLayout(self.bottom_bar)
        self._refresh_timer = QTimer(self)
        self._refresh_timer.setSingleShot(True)
        self._refresh_timer.setInterval(REFRESH_MS)
        self._refresh_timer.timeout.connect(self._refresh)
        self._progress_timer = QTimer(self)
        self._progress_timer.setSingleShot(True)
        self._progress_timer.setInterval(PROGRESS_MS)
        self._progress_timer.timeout.connect(self._flush_progress)
        self._status_timer = QTimer(self)
        self._status_timer.setSingleShot(True)
        self._status_timer.timeout.connect(self._on_status_flush)
        self._tick_timer = QTimer(self)
        self._tick_timer.setInterval(TICK_MS)
        self._tick_timer.timeout.connect(self._on_rate_tick)
        self.main.jobs.changed.connect(self._on_jobs_changed)
        self._refresh_density_enabled()
        self._sync_side_routes_enabled()
        self._sync_plot_choices()
        self._refresh()
        self.apply_column_layout()

    # -- construction helpers -------------------------------------------------------

    @staticmethod
    def _entry(value: float | str) -> QLineEdit:
        """An exact numeric entry: the text keeps every digit of the value."""
        box = QLineEdit(format_value(value))
        box.setMaximumWidth(140)
        return box

    def _on_knob_changed(self, *_args) -> None:
        self._sync_side_routes_enabled()
        self._show_base()
        self._validate_draft()

    def _draft_plane_error(self) -> str | None:
        """The layer/plane domain error for the draft, or None.

        Only a free Routing layer meeting a concrete Metal below/above layer
        is checked here; Run's full validation still reports every other error.
        """
        layer = self.knobs.get("layer")
        if layer is None or not layer.free():
            return None
        try:
            chosen = layer.chosen()
        except PlanError:
            return None
        layers = (self.tech.stack.names() if chosen == "all"
                  else tuple(chosen))
        fixed = self._fixed_fields()
        return concrete_plane_error(
            layers, fixed["below_layer"], fixed["above_layer"], self.tech.stack,
            getattr(self.tech, "wire_rc_backend", None))

    def _validate_draft(self) -> None:
        """Show or clear the inline layer/plane or equation error and gate Run on it."""
        error = self._draft_plane_error()
        if error is None and self._objective_mode == "equation":
            try:
                compile_expression(self.equation_edit.toPlainText())
            except PlanError as exc:
                error = str(exc)
        if error is not None:
            shown = f"error: {gui_error_text(error)}"
            self._validation_error = shown
            self.status_label.setText(shown)
            self.run_button.setEnabled(False)
            return
        if self._validation_error is not None:
            if self.status_label.text() == self._validation_error:
                self.status_label.setText("")
            self._validation_error = None
            if not self.running:
                self.run_button.setEnabled(True)

    def _sync_side_routes_enabled(self) -> None:
        """The switching group is editable while unshielded designs are solved."""
        row = self.knobs.get("shielded")
        if row is None:
            return
        if row.free():
            shielded = False
            enabled = True
        else:
            try:
                value = parse_value("shielded", row.locked_text(),
                                    number=locale_number)
                shielded = bool(value)
            except PlanError:
                shielded = False
            enabled = not shielded
        self.side_routes.set_shielded(shielded)
        self.side_routes.set_switching_enabled(enabled)
        self.side_routes.set_shielded_editable(False)

    def _default_spec(self, knob: str) -> str:
        """The grid a knob starts with when it is switched to Search."""
        return _grid_default(knob, self._base_route(), self.tech.cfg, self.main)

    def _set_cell(self, knob: str, text: str) -> None:
        """The text form the tests and file helpers use, typed into the right editor."""
        row = self.knobs[knob]
        if row.free():
            row.set_spec_text(text)
        else:
            row.set_locked_text(text)

    def _free(self, knob: str) -> bool:
        return self.knobs[knob].free()

    def _set_free(self, knob: str, free: bool) -> None:
        self.knobs[knob].set_mode("Search" if free else "Locked")

    def _init_frozen_rank_column(self) -> None:
        """Pin column 0 ('Rank') over the results table so it stays visible on scroll."""
        overlay = QTableView(self.results)
        overlay.setObjectName("frozenRankColumn")
        overlay.setModel(self.results.model())
        overlay.setSelectionModel(self.results.selectionModel())
        overlay.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        overlay.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        overlay.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        overlay.setAlternatingRowColors(True)
        overlay.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        overlay.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        overlay.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        overlay.setFrameShape(QFrame.Shape.NoFrame)
        overlay.setStyleSheet(
            f"QTableView {{ border: none; border-right: 1px solid {current_theme().border}; }}")
        overlay.verticalHeader().setVisible(False)

        rank_hdr = overlay.horizontalHeader()
        rank_hdr.setSectionsClickable(True)
        rank_hdr.setHighlightSections(False)
        rank_hdr.setSortIndicatorShown(False)
        rank_hdr.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        rank_hdr.setDefaultAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        rank_hdr.sectionClicked.connect(self._on_rank_header_clicked)
        rank_hdr.sectionResized.connect(self._on_rank_resized)
        overlay.doubleClicked.connect(lambda idx: self._apply_row(idx.row(), 0))

        main_hdr = self.results.horizontalHeader()
        main_hdr.sectionResized.connect(self._on_main_col_resized)
        main_hdr.sortIndicatorChanged.connect(self._sync_rank_sort_indicator)

        main_vsb = self.results.verticalScrollBar()
        rank_vsb = overlay.verticalScrollBar()
        main_vsb.valueChanged.connect(rank_vsb.setValue)
        rank_vsb.valueChanged.connect(main_vsb.setValue)

        self._rank_overlay = overlay
        self._rank_resize_syncing = False
        self._rank_event_filter = _FrozenRankFilter(self)
        self.results.installEventFilter(self._rank_event_filter)
        self.results.viewport().installEventFilter(self._rank_event_filter)
        main_hdr.installEventFilter(self._rank_event_filter)
        self._sync_frozen_rank()

    def _on_rank_resized(self, section: int, _old: int, new: int) -> None:
        if section != 0 or self._rank_resize_syncing:
            return
        self._rank_resize_syncing = True
        try:
            self.results.setColumnWidth(0, new)
            self._sync_frozen_rank_geometry()
        finally:
            self._rank_resize_syncing = False

    def _on_main_col_resized(self, section: int, _old: int, new: int) -> None:
        if section != 0 or self._rank_resize_syncing:
            return
        self._rank_resize_syncing = True
        try:
            self._rank_overlay.setColumnWidth(0, new)
            self._sync_frozen_rank_geometry()
        finally:
            self._rank_resize_syncing = False

    def _on_rank_header_clicked(self, section: int) -> None:
        if section != 0 or self._filling:
            return
        main_hdr = self.results.horizontalHeader()
        if self.results.isSortingEnabled():
            next_order = (
                Qt.SortOrder.DescendingOrder
                if (main_hdr.sortIndicatorSection() == 0
                    and main_hdr.sortIndicatorOrder() == Qt.SortOrder.AscendingOrder)
                else Qt.SortOrder.AscendingOrder
            )
            self.results.sortByColumn(0, next_order)
        else:
            self._on_section_clicked(0)

    def _sync_rank_sort_indicator(self, section: int, order: Qt.SortOrder) -> None:
        rank_hdr = self._rank_overlay.horizontalHeader()
        rank_hdr.setSortIndicatorShown(section == 0)
        if section == 0:
            rank_hdr.setSortIndicator(0, order)

    def _sync_frozen_rank(self) -> None:
        overlay = getattr(self, "_rank_overlay", None)
        if overlay is None:
            return
        for c in range(self.results.columnCount()):
            overlay.setColumnHidden(c, c != 0)
        main_hdr = self.results.horizontalHeader()
        self._sync_rank_sort_indicator(
            main_hdr.sortIndicatorSection(), main_hdr.sortIndicatorOrder())
        self._sync_frozen_rank_geometry()

    def _sync_frozen_rank_geometry(self) -> None:
        overlay = getattr(self, "_rank_overlay", None)
        if overlay is None or self.results.columnCount() < 1:
            return
        main_hdr = self.results.horizontalHeader()
        rank_hdr = overlay.horizontalHeader()
        w0 = self.results.columnWidth(0)
        if not self._rank_resize_syncing:
            w0 = max(w0, main_hdr.sectionSizeHint(0))
        prev_sync = self._rank_resize_syncing
        if not prev_sync and (
            self.results.columnWidth(0) != w0 or overlay.columnWidth(0) != w0
        ):
            self._rank_resize_syncing = True
            try:
                if self.results.columnWidth(0) != w0:
                    self.results.setColumnWidth(0, w0)
                if overlay.columnWidth(0) != w0:
                    overlay.setColumnWidth(0, w0)
            finally:
                self._rank_resize_syncing = prev_sync
        elif overlay.columnWidth(0) != w0:
            overlay.setColumnWidth(0, w0)
        hdr_h = main_hdr.height()
        if hdr_h > 0 and rank_hdr.height() != hdr_h:
            rank_hdr.setFixedHeight(hdr_h)
        row_h = self.results.verticalHeader().defaultSectionSize()
        if overlay.verticalHeader().defaultSectionSize() != row_h:
            overlay.verticalHeader().setDefaultSectionSize(row_h)
        fw = self.results.frameWidth()
        vp = self.results.viewport()
        target = QRect(fw, fw, max(0, w0 + 1), max(0, vp.height() + hdr_h))
        if overlay.geometry() != target:
            overlay.setGeometry(target)
            overlay.raise_()

    # -- column layout -------------------------------------------------------------

    def _layout_specs(self) -> tuple[list[_Column], list[str], set[str]]:
        """Present specs and the configured visual order / hidden keys for them."""
        specs = self._specs()
        present = [column.key for column in specs]
        cfg = self.tech.cfg
        order, hidden = arrange(
            present, OPTIMIZE_COLUMN_IDS,
            cfg.optimize_column_order, cfg.optimize_hidden_columns)
        hidden = set(hidden)
        # At least one non-Rank column stays shown.
        if order and not (set(order) - hidden):
            hidden.discard(order[0])
        return specs, order, hidden

    def apply_column_layout(self) -> None:
        """Apply the in-memory config's column order and hidden set to the table."""
        if self._applying_column_layout:
            return
        header = self.results.horizontalHeader()
        if header is None:
            return
        specs, order, hidden = self._layout_specs()
        if len(specs) + 1 != self.results.columnCount():
            return
        by_key = {column.key: index + 1 for index, column in enumerate(specs)}
        desired = [0] + [by_key[key] for key in order if key in by_key]
        hidden_sections = {by_key[key] for key in hidden if key in by_key}
        self._applying_column_layout = True
        previous_blocked = header.blockSignals(True)
        try:
            for position, section in enumerate(desired):
                current = header.visualIndex(section)
                if current != position:
                    header.moveSection(current, position)
            if header.visualIndex(0) != 0:
                header.moveSection(header.visualIndex(0), 0)
            for section in range(1, self.results.columnCount()):
                header.setSectionHidden(section, section in hidden_sections)
            header.setSectionHidden(0, False)
        finally:
            header.blockSignals(previous_blocked)
            self._applying_column_layout = False
        sort_reset = self._ensure_visible_sort_column()
        self._sync_filter_controls()
        self._sync_frozen_rank()
        if sort_reset and not self._filling:
            self._fill_table(self.views)
            self._update_filter_status(self.results.rowCount())

    def _ensure_visible_sort_column(self) -> bool:
        """Fall back to Rank when the sort column is hidden or gone."""
        header = self.results.horizontalHeader()
        assert header is not None
        section = self._sort_section
        invalid = not 0 <= section < self.results.columnCount() or (
            section != 0 and header.isSectionHidden(section))
        if not invalid:
            return False
        self._sort_section = 0
        self._user_sorted = True
        previous_blocked = header.blockSignals(True)
        try:
            header.setSortIndicator(0, self._sort_order)
        finally:
            header.blockSignals(previous_blocked)
        self._sync_rank_sort_indicator(0, self._sort_order)
        return True

    def _layout_settings(self, order, hidden) -> dict:
        cfg = self.tech.cfg
        return {
            "algorithm": cfg.reduce_algorithm,
            "tau": cfg.reduce_tau,
            "max_fill": cfg.reduce_max_fill,
            "r_threshold": cfg.reduce_r_threshold,
            "short_body_to_rail": cfg.reduce_short_body_to_rail,
            "merge_options": cfg.reduce_merge_options(),
            "probe_window": cfg.probe_window,
            "stimulus_ramp_ns": cfg.stimulus_ramp_ns,
            "max_tran_range_ns": cfg.max_tran_range_ns,
            "local_max_jobs": cfg.local_max_jobs,
            "execution_lsf": cfg.execution_lsf,
            "optimize_column_order": list(order),
            "optimize_hidden_columns": list(hidden),
        }

    def _store_column_layout(self, order, hidden) -> None:
        """Adopt a layout through the same path the Configure dialog's Apply uses."""
        apply = getattr(self.main, "apply_config_settings", None)
        if callable(apply):
            apply(self._layout_settings(order, hidden), from_columns=True)
            return
        self.tech.cfg = replace(
            self.tech.cfg,
            optimize_column_order=tuple(order),
            optimize_hidden_columns=tuple(hidden),
        )
        self.apply_column_layout()

    def _on_column_section_moved(self, logical: int, old: int, new: int) -> None:
        """Header drag: Rank stays first; other moves update the in-memory config."""
        if self._applying_column_layout:
            return
        header = self.results.horizontalHeader()
        assert header is not None
        if old == 0 or new == 0 or logical == 0:
            self._applying_column_layout = True
            previous_blocked = header.blockSignals(True)
            try:
                header.moveSection(new, old)
                if header.visualIndex(0) != 0:
                    header.moveSection(header.visualIndex(0), 0)
            finally:
                header.blockSignals(previous_blocked)
                self._applying_column_layout = False
            return
        specs = self._specs()
        if len(specs) + 1 != self.results.columnCount():
            return
        cfg = self.tech.cfg
        present = [column.key for column in specs]
        full_order, _ = arrange(
            OPTIMIZE_COLUMN_IDS, OPTIMIZE_COLUMN_IDS,
            cfg.optimize_column_order, cfg.optimize_hidden_columns)
        by_logical = {index + 1: column.key for index, column in enumerate(specs)}
        new_present = []
        for visual in range(header.count()):
            section = header.logicalIndex(visual)
            if section in by_logical:
                new_present.append(by_logical[section])
        if len(new_present) != len(present) or set(new_present) != set(present):
            seen = set(new_present)
            new_present.extend(key for key in present if key not in seen)
        present_set = set(present)
        remaining = iter(new_present)
        new_full = [next(remaining) if key in present_set else key
                    for key in full_order]
        hidden_set = set(cfg.optimize_hidden_columns)
        hidden_list = [key for key in new_full if key in hidden_set]
        self._store_column_layout(new_full, hidden_list)

    def _build_column_menu(self) -> QMenu:
        menu = QMenu(self)
        header = self.results.horizontalHeader()
        assert header is not None
        specs = self._specs()
        by_logical = {index + 1: column for index, column in enumerate(specs)}
        actions = []
        for visual in range(header.count()):
            logical = header.logicalIndex(visual)
            column = by_logical.get(logical)
            if column is None:
                continue
            action = menu.addAction(column.header)
            assert action is not None
            action.setCheckable(True)
            action.setChecked(not header.isSectionHidden(logical))
            action.toggled.connect(
                lambda checked, key=column.key: self._on_column_menu_toggled(key, checked))
            actions.append(action)
        checked = [action for action in actions if action.isChecked()]
        if len(checked) == 1:
            checked[0].setEnabled(False)
        return menu

    def _show_column_context_menu(self, global_pos: QPoint) -> None:
        menu = self._build_column_menu()
        menu.exec(global_pos)
        menu.deleteLater()

    def _on_column_menu_toggled(self, key: str, checked: bool) -> None:
        if self._applying_column_layout:
            return
        cfg = self.tech.cfg
        specs = self._specs()
        present = [column.key for column in specs]
        order, hidden = arrange(
            present, OPTIMIZE_COLUMN_IDS,
            cfg.optimize_column_order, cfg.optimize_hidden_columns)
        hidden_present = set(hidden)
        visible = [item for item in order if item not in hidden_present]
        if not checked and key in visible and len(visible) <= 1:
            return
        full_order, _ = arrange(
            OPTIMIZE_COLUMN_IDS, OPTIMIZE_COLUMN_IDS,
            cfg.optimize_column_order, cfg.optimize_hidden_columns)
        hidden_full = set(cfg.optimize_hidden_columns)
        if checked:
            hidden_full.discard(key)
        else:
            hidden_full.add(key)
        hidden_list = [item for item in full_order if item in hidden_full]
        self._store_column_layout(full_order, hidden_list)

    def _on_sort_indicator(self, section: int, order: Qt.SortOrder) -> None:
        if self._filling:
            return
        self._user_sorted = True
        self._sort_section = section
        self._sort_order = order
        self._sort_from_header = True
        self._pending_sort = None

    def _on_section_clicked(self, section: int) -> None:
        """A header click while Qt sorting is off (a run is live).

        A real click toggles the indicator in QHeaderView first (recorded
        by `_on_sort_indicator`, flagged there): trust that order and just
        refill pre-sorted. A click with no header toggle behind it
        toggles here. While cancelling, the choice is only recorded; the
        finish fill applies it without a rebuild now.
        """
        if self._filling or self.results.isSortingEnabled():
            return
        if self._sort_from_header:
            self._sort_from_header = False
        elif self._user_sorted and section == self._sort_section:
            self._sort_order = (Qt.SortOrder.DescendingOrder
                                if self._sort_order == Qt.SortOrder.AscendingOrder
                                else Qt.SortOrder.AscendingOrder)
        else:
            self._user_sorted = True
            self._sort_section = section
            self._sort_order = Qt.SortOrder.AscendingOrder
        worker = self._worker
        if worker is not None and worker.token.cancelled:
            return
        self._refresh()

    def _route(self) -> RouteInputs:
        try:
            return self.main.route()
        except RouteError:
            return default_route(self.tech.cfg, self.tech.catalog, self.tech.stack)

    # -- the stored base snapshot ---------------------------------------------------

    def _base_route(self) -> RouteInputs:
        """The route the study is anchored to: its own stored snapshot, never the
        Solve tab's route once a file or an import has supplied one."""
        if self._fixed is None:
            return self._route()
        values = {k: v for k, v in self._defaults.items() if k != "max_tran_ns"}
        values.update(self._fixed)
        cfg, catalog, stack = self.tech.cfg, self.tech.catalog, self.tech.stack
        return resolve_rules(replace(default_route(cfg, catalog, stack), **values), stack)

    def _default_for(self, knob: str):
        if self._fixed is not None:
            return self._defaults[knob]
        if knob == "max_tran_ns":
            return self.main.max_tran_ns()
        return getattr(self._route(), knob)

    def _fixed_fields(self) -> dict:
        """The anchored geometry the study runs with."""
        if self._fixed is not None:
            return dict(self._fixed)
        return {name: getattr(self._route(), name) for name in FIXED_FIELDS}

    def _set_fixed(self, name: str, value) -> None:
        """One anchored field edited in place: it stays locked."""
        if self._fixed is None:
            self._fixed = {n: getattr(self._route(), n) for n in FIXED_FIELDS}
        self._fixed[name] = value
        self._show_base()

    def _update_vdd_boost_voltage(self, value: float | None = None) -> None:
        """Show the supply the VDD boost applies alongside the Liberty V."""
        if value is None:
            value = self.vdd_boost_slider.value()
        self.vdd_boost_voltage_label.setText(
            vdd_boost_readout(self.tech.pvt.voltage, value))
        self.vdd_boost_voltage_label.setStyleSheet(
            "font-weight: bold;" if value > 0 else "")

    def _commit_length(self) -> bool:
        """Commit the length editor text, or show its field error and refuse."""
        try:
            value = read_input_length(self.length_edit.text())
        except ValueError as exc:
            self.status_label.setText(f"{setting_label('length_um')}: {exc}")
            return False
        self._set_fixed("length_um", value)
        return True

    def _on_length_edited(self) -> None:
        self._commit_length()

    def _supports_density(self) -> bool:
        backend = getattr(self.tech, "wire_rc_backend", None)
        return backend is None or backend.supports_layer_density()

    def _supports_planes(self) -> bool:
        backend = getattr(self.tech, "wire_rc_backend", None)
        return backend is None or backend.supports_over_under_planes()

    def _below_plane_choices(self) -> list[str]:
        return ["one_below", *self.tech.stack.names()] if self._supports_planes() else []

    def _above_plane_choices(self) -> list[str]:
        return ["one_above", *self.tech.stack.names()] if self._supports_planes() else []

    def _on_below_changed(self, *_args) -> None:
        self._set_fixed("below_layer", self.below_plane.value())
        self._refresh_density_enabled()
        self._validate_draft()

    def _on_above_changed(self, *_args) -> None:
        self._set_fixed("above_layer", self.above_plane.value())
        self._refresh_density_enabled()
        self._validate_draft()

    def _refresh_density_enabled(self) -> None:
        supports = self._supports_density()
        below_is_metal = self.below_check.isChecked()
        above_is_metal = self.above_check.isChecked()
        self.below_density_slider.setEnabled(supports and below_is_metal)
        self.above_density_slider.setEnabled(supports and above_is_metal)
        self.below_scale_slider.setEnabled(below_is_metal)
        self.above_scale_slider.setEnabled(above_is_metal)
        if not self._supports_planes():
            self.below_check.setToolTip(DENSITY_UNSUPPORTED_HELP)
            self.above_check.setToolTip(DENSITY_UNSUPPORTED_HELP)
        else:
            self.below_check.setToolTip("")
            self.above_check.setToolTip("")
        if not supports:
            self.below_density_slider.setToolTip(DENSITY_UNSUPPORTED_HELP)
            self.above_density_slider.setToolTip(DENSITY_UNSUPPORTED_HELP)
        else:
            self.below_density_slider.setToolTip(
                BELOW_DENSITY_HELP if below_is_metal else FOX_DENSITY_HELP)
            self.above_density_slider.setToolTip(
                ABOVE_DENSITY_HELP if above_is_metal else NONE_ABOVE_DENSITY_HELP)

    def _sync_fixed_editors(self) -> None:
        """Show the stored fixed geometry; writing it must not look like an edit."""
        fixed = self._fixed_fields()
        widgets = (self.length_edit,
                   self.below_density_slider, self.above_density_slider,
                   self.via_slider, self.supply_slider,
                   self.vdd_boost_slider, self.decap_combo, self.decap_count_slider,
                   self.decap_pin_slider,
                   self.below_scale_slider, self.above_scale_slider,
                   self.predriver_combo)
        for widget in widgets:
            widget.blockSignals(True)
        self.length_edit.setText(format_input_length(fixed["length_um"]))
        self.below_plane.configure(
            self._below_plane_choices(), fixed["below_layer"],
            sentinel_available=True, default="one_below", reset=True)
        self.above_plane.configure(
            self._above_plane_choices(), fixed["above_layer"],
            sentinel_available=True, default="one_above", reset=True)
        self.below_density_slider.setValue(fixed["below_density"], preserve_exact=True)
        self.above_density_slider.setValue(fixed["above_density"], preserve_exact=True)
        self.via_slider.setValue(str(fixed["via_cuts"]))
        self.supply_slider.setValue(fixed["supply_pin_ohms"], preserve_exact=True)
        self.vdd_boost_slider.setValue(fixed["vdd_boost_pct"], preserve_exact=True)
        if self.decap_combo.isEnabled():
            decap = self.tech.catalog.resolve_decap(fixed["decap_cell"])
            if decap is not None:
                self.decap_combo.setCurrentText(decap.name)
        self.decap_count_slider.setValue(
            float(fixed["decap_count"]), preserve_exact=True)
        self.decap_pin_slider.setValue(
            float(fixed["decap_pin_ohms"]), preserve_exact=True)
        self.below_scale_slider.setValue(fixed["below_scale"], preserve_exact=True)
        self.above_scale_slider.setValue(fixed["above_scale"], preserve_exact=True)
        if fixed["predriver"]:
            self.predriver_combo.setCurrentText(fixed["predriver"])
        else:
            default_pd = self.tech.catalog.resolve_predriver(
                self.tech.cfg.predriver, self.tech.catalog.vths()[0],
                self.tech.cfg.end_load_family, self.tech.cfg.end_load_drive)
            self.predriver_combo.setCurrentText(default_pd.name)
        for widget in widgets:
            widget.blockSignals(False)
        self._update_vdd_boost_voltage()
        if self._fixed is not None:
            self._fixed["below_layer"] = self.below_plane.value()
            self._fixed["above_layer"] = self.above_plane.value()
        self._refresh_density_enabled()

    def sigma(self) -> float:
        """The N-sigma value this study runs with."""
        return self.sigma_slider.value()

    def _set_sigma(self, value: float) -> None:
        self.sigma_slider.blockSignals(True)
        self.sigma_slider.setValue(value, preserve_exact=True)
        self.sigma_slider.blockSignals(False)

    def sigma_override(self) -> float | None:
        """The study's N-sigma when it differs from the config's."""
        value = self.sigma()
        return None if value == self.tech.cfg.variation_sigma else value

    @staticmethod
    def _select_layer(combo: QComboBox, token: str) -> None:
        index = combo.findData(token)
        if index < 0 and isinstance(token, str):
            index = combo.findData(token.lower())
        if index < 0 and isinstance(token, str):
            index = combo.findData(token.upper())
        if index >= 0:
            combo.setCurrentIndex(index)

    def _show_base(self) -> None:
        fixed = self._fixed_fields()
        try:
            base = self._base_route()
            layer = base.layer
        except RouteError:
            layer = getattr(self._route(), "layer", "")
        below_resolved = resolve_rules(
            replace(default_route(self.tech.cfg, self.tech.catalog, self.tech.stack),
                    layer=layer, below_layer=fixed["below_layer"],
                    above_layer=fixed["above_layer"]),
            self.tech.stack).below_layer
        above_resolved = resolve_rules(
            replace(default_route(self.tech.cfg, self.tech.catalog, self.tech.stack),
                    layer=layer, below_layer=fixed["below_layer"],
                    above_layer=fixed["above_layer"]),
            self.tech.stack).above_layer

        def side_text(side: str, rule: str, resolved: str, density, scale) -> str:
            if resolved == "FOX":
                return f"{side} FOX"
            if resolved == "none":
                return f"{side} None"
            plane = f"{format_value(density)}, ×{format_value(scale)}"
            if rule in ("one_below", "one_above"):
                return f"{side} {resolved} ({layer_rule_prose(rule)}, {plane})"
            return f"{side} {resolved} ({plane})"

        below_txt = side_text("below", fixed["below_layer"], below_resolved,
                              fixed["below_density"], fixed["below_scale"])
        above_txt = side_text("above", fixed["above_layer"], above_resolved,
                              fixed["above_density"], fixed["above_scale"])
        base_route = self._base_route()
        side_aggr = self.side_routes.settings()
        side_desc = ("shielded" if self.side_routes.shielded()
                     else side_aggr.mode)
        length_um = fixed["length_um"]
        length_mode = gui_format.current_units().length
        length_txt = (
            gui_format.format_route_length(length_um, exact=True)
            if length_mode == "mm" or (length_mode == "auto" and abs(length_um) >= 1000.0)
            else f"{format_value(length_um)} µm"
        )
        parts = [f"length {length_txt}",
                 f"spacing ×{format_value(base_route.spacing_factor)}",
                 below_txt, above_txt,
                 gui_format.count_noun(fixed["via_cuts"], "cut"),
                 f"supply {format_value(fixed['supply_pin_ohms'])} Ω",
                 f"side routes {side_desc}",
                 f"pre-driver {fixed['predriver'] or 'default'}",
                 "end load on"]
        if fixed["vdd_boost_pct"] != 0:
            parts.append(f"VDD boost {format_value(fixed['vdd_boost_pct'])}%")
        if fixed["decap_count"] > 0:
            decap = self.tech.catalog.resolve_decap(fixed["decap_cell"])
            decap_label = decap.name if decap is not None else (fixed["decap_cell"] or "auto")
            decap_msg = f"decap {fixed['decap_count']}×{decap_label}"
            if fixed["decap_pin_ohms"] > 0:
                decap_msg += f" ({format_value(fixed['decap_pin_ohms'])} Ω)"
            parts.append(decap_msg)
        self.base_label.setText(f"Fixed geometry from {self._base_source}: " + ", ".join(parts))

    # -- state ---------------------------------------------------------------------

    def side_settings(self) -> SideRoutes:
        """The entered neighbor settings (side routes are always simulated)."""
        return self.side_routes.settings()

    def _set_sides(self, sides: SideRoutes, shielded: bool | None = None) -> None:
        """Show entered settings; problem() reads the result."""
        self.side_routes.set_settings(sides, shielded=shielded)
        self._sync_side_routes_enabled()
        self._show_base()

    def copy_from_main(self) -> None:
        """Explicitly replace the optimizer's base snapshot with the Solve tab's
        route and its concrete reference layers."""
        try:
            route = self.main.route()
        except RouteError as exc:
            self.status_label.setText(gui_error_text(str(exc)))
            return
        self._weight_history_owned = False
        self._fixed = {name: getattr(route, name) for name in FIXED_FIELDS}
        self._defaults = {knob: getattr(route, knob) for knob in KNOBS
                          if knob != "max_tran_ns"}
        self._defaults["max_tran_ns"] = self.main.max_tran_ns()
        self._base_source = "the Solve tab"
        self._set_sides(self.main.side_settings(), shielded=route.shielded)
        for knob in KNOBS:
            if self._free(knob):
                self.knobs[knob].set_locked_value(self._defaults[knob])
                continue
            self.knobs[knob].set_locked(self._defaults[knob])
        self._sync_side_routes_enabled()
        self._sync_fixed_editors()
        self._show_base()
        self._validate_draft()

    def set_problem(self, problem: Problem) -> None:
        """Load a typed problem. It is refused whole, before any control moves."""
        check_problem(problem, self.tech)
        problem = _objective_for_sliders(problem)
        base = problem.base_route(self.tech.cfg, self.tech.catalog, self.tech.stack)
        self._weight_history_owned = False
        self._study = problem
        self._set_sides(problem.sides)
        # Keep the raw rule (an explicit lock or the config's inherited default)
        # so Save and Run preserve "top"/"one_below" rather than materializing
        # the layer they happened to resolve to for this base.
        rules = problem.rules(self.tech.cfg)
        self._fixed = {name: (rules[name] if name in rules
                              else problem.locked.get(name, getattr(base, name)))
                       for name in FIXED_FIELDS}
        self._defaults = {knob: problem.locked.get(knob, getattr(base, knob))
                          for knob in KNOBS if knob != "max_tran_ns"}
        self._defaults["max_tran_ns"] = problem.max_tran_ns
        self._base_source = f"the file {problem.name!r}"
        for knob in KNOBS:
            row = self.knobs[knob]
            if knob in problem.free:
                row.set_locked_value(self._defaults[knob])
                row.set_spec(problem.free[knob])
            elif knob in problem.locked:
                row.set_locked(problem.locked[knob])
            elif knob == "max_tran_ns":
                row.set_locked(problem.max_tran_ns)
            else:
                row.set_locked(getattr(base, knob))
        self.name_edit.setText(problem.name)
        for metric, slider in self.weight_sliders.items():
            slider.setValue(float(problem.weights.get(metric, 0.0)),
                            preserve_exact=True)
        if problem.expression is not None:
            self.equation_edit.blockSignals(True)
            self.equation_edit.setPlainText(problem.expression)
            self.equation_edit.blockSignals(False)
            self._active_criteria = set(active_metrics(problem.weights, problem.expression))
            self.set_objective_mode("equation")
        else:
            self._active_criteria = set(active_metrics(problem.weights)) or {"delay"}
            self.set_objective_mode("weighted")
        self._sync_criteria_visibility()
        self._update_weight_shares()
        self.jobs.setText("" if problem.jobs is None else str(problem.jobs))
        self.max_minutes.setText(
            "" if problem.max_minutes is None else format_value(problem.max_minutes))
        self.search.setCurrentIndex(max(0, self.search.findData(problem.search)))
        self.explore_fraction.setText(format_value(problem.explore_fraction))
        self._sync_side_routes_enabled()
        self._sync_fixed_editors()
        self._show_base()
        self._validate_draft()
        self._refresh_end_load_label()
        self._set_sigma(problem.sigma if problem.sigma is not None
                        else self.tech.cfg.variation_sigma)
        self._apply_view_spec(problem)

    def _resolved_end_load_name(self, vth: str | None = None) -> str:
        cfg = self.tech.cfg
        target_vth = vth
        if not target_vth:
            vth_row = self.knobs.get("vth")
            if vth_row is not None and not vth_row.free():
                target_vth = vth_row.locked_text()
        if not target_vth:
            vths = self.tech.catalog.vths()
            target_vth = vths[0] if vths else ""
        try:
            return self.tech.catalog.boundary_cell(
                target_vth, cfg.end_load_family, cfg.end_load_drive).name
        except (ConfigError, KeyError):
            return f"{cfg.end_load_family}_{cfg.end_load_drive}"

    def _refresh_end_load_label(self) -> None:
        label = getattr(self, "end_load_label", None)
        if label is not None:
            label.setText(self._resolved_end_load_name())

    @staticmethod
    def _arranged_columns(cfg) -> tuple[tuple[str, ...], tuple[str, ...]]:
        order, hidden = arrange(
            OPTIMIZE_COLUMN_IDS, OPTIMIZE_COLUMN_IDS,
            cfg.optimize_column_order, cfg.optimize_hidden_columns)
        return tuple(order), tuple(hidden)

    def note_config_column_default(self, cfg) -> None:
        """Record the tool config's column layout as the baseline for study overrides."""
        self._config_column_default = self._arranged_columns(cfg)

    def _view_spec(self) -> ViewSpec:
        """Capture the table and graph view settings for saving into `optimize.toml`.

        Column layout is written only when it diverges from the tool config
        default, so studies inherit each user's `config.toml` layout unless
        overridden.
        """
        order, hidden = self._arranged_columns(self.tech.cfg)
        default_order, default_hidden = self._config_column_default
        sort_column: str | None = None
        sort_order: str | None = None
        if self._user_sorted:
            specs = self._specs()
            if self._sort_section == 0:
                sort_column = "rank"
            elif 1 <= self._sort_section <= len(specs):
                sort_column = specs[self._sort_section - 1].key or None
            if sort_column is not None:
                sort_order = (
                    "desc" if self._sort_order == Qt.SortOrder.DescendingOrder else "asc")
        elif self._pending_sort is not None:
            sort_column, sort_order = self._pending_sort

        filters: dict[str, TableFilterSpec] = {}
        for header, cf in self._column_filters.items():
            if isinstance(cf, Excluded):
                filters[header] = TableFilterSpec(
                    kind="excluded", values=tuple(sorted(cf.values)))
            else:
                filters[header] = TableFilterSpec(
                    kind="range", lo=cf.lo, hi=cf.hi, keep_missing=cf.keep_missing)

        table_spec = TableViewSpec(
            show=self.filter_combo.currentText() or None,
            column_order=order if order != default_order else None,
            hidden_columns=hidden if hidden != default_hidden else None,
            sort_column=sort_column,
            sort_order=sort_order,
            filters=filters,
        )

        def _combo_val(combo: QComboBox, attr: str) -> str | None:
            data = combo.currentData()
            if isinstance(data, str) and data:
                return data
            if self._pending_graph is not None:
                return getattr(self._pending_graph, attr)
            return None

        graph_spec = GraphViewSpec(
            x=_combo_val(self.x_combo, "x"),
            y=_combo_val(self.y_combo, "y"),
            color=_combo_val(self.color_combo, "color"),
            size=_combo_val(self.size_combo, "size"),
            symbol=_combo_val(self.symbol_combo, "symbol"),
            log_x=self.log_x.isChecked(),
            log_y=self.log_y.isChecked(),
            reverse_x=self.reverse_x.isChecked(),
            reverse_y=self.reverse_y.isChecked(),
        )
        return ViewSpec(table=table_spec, graph=graph_spec)

    def _apply_pending_sort(self) -> bool:
        """Resolve `self._pending_sort` against current table columns, if present."""
        if self._pending_sort is None:
            return False
        sort_col, sort_dir = self._pending_sort
        specs = self._specs()
        if sort_col == "rank":
            section = 0
        else:
            section = next(
                (i + 1 for i, col in enumerate(specs) if col.key == sort_col), -1)
        if section < 0:
            return False
        self._user_sorted = True
        self._sort_section = section
        self._sort_order = (
            Qt.SortOrder.DescendingOrder if sort_dir == "desc"
            else Qt.SortOrder.AscendingOrder)
        return True

    def _apply_graph_spec(self, graph: GraphViewSpec) -> None:
        """Apply saved X/Y/Color/Size/Symbol and log-axis settings to the scatter controls."""
        for combo, value in (
            (self.x_combo, graph.x),
            (self.y_combo, graph.y),
            (self.color_combo, graph.color),
            (self.size_combo, graph.size),
            (self.symbol_combo, graph.symbol),
        ):
            if value is None:
                continue
            idx = combo.findData(value)
            if idx < 0:
                menu = value.split(" (", 1)[0]
                for i in range(combo.count()):
                    item_data = combo.itemData(i)
                    if isinstance(item_data, str) and item_data.split(" (", 1)[0] == menu:
                        idx = i
                        break
            if idx >= 0:
                combo.blockSignals(True)
                combo.setCurrentIndex(idx)
                combo.blockSignals(False)
        for box, flag in (
            (self.log_x, graph.log_x),
            (self.log_y, graph.log_y),
            (self.reverse_x, graph.reverse_x),
            (self.reverse_y, graph.reverse_y),
        ):
            if flag is not None:
                box.blockSignals(True)
                box.setChecked(bool(flag))
                box.blockSignals(False)

    def _apply_view_spec(self, problem: Problem) -> None:
        """Restore `[view.table]` and `[view.graph]` from a loaded `Problem`."""
        self._sync_plot_choices()
        valid_headers = {column.header for column in _column_specs(problem, self.all_views)}
        view = problem.view
        table = view.table if view is not None else TableViewSpec()
        default_order, default_hidden = self._config_column_default
        new_order = (table.column_order
                     if table.column_order is not None else default_order)
        new_hidden = (table.hidden_columns
                      if table.hidden_columns is not None else default_hidden)
        if (new_order, new_hidden) != self._arranged_columns(self.tech.cfg):
            self._store_column_layout(new_order, new_hidden)
        if view is None:
            self._prune_filters(valid_headers)
            return

        if table.show is not None and self.filter_combo.findText(table.show) >= 0:
            self.filter_combo.blockSignals(True)
            self.filter_combo.setCurrentText(table.show)
            self.filter_combo.blockSignals(False)

        self._column_filters = {}
        for header, flt in table.filters.items():
            if flt.kind == "excluded":
                self._column_filters[header] = Excluded(frozenset(flt.values))
            else:
                self._column_filters[header] = FilterRange(
                    lo=flt.lo, hi=flt.hi, keep_missing=flt.keep_missing)
        self._prune_filters(valid_headers)

        if table.sort_column is not None:
            self._pending_sort = (table.sort_column, table.sort_order or "asc")
            self._apply_pending_sort()
        else:
            self._pending_sort = None

        self._pending_graph = view.graph if not view.graph.is_empty() else None
        if self._pending_graph is not None:
            self._apply_graph_spec(self._pending_graph)

        if self.rows:
            self._refresh(resize_columns=True)
            self.plot.fit()
        else:
            self._fill_table([])
            self._sync_filter_controls()
            self._update_filter_status(0)
            self._draw([])

    def _weights(self) -> dict[str, float]:
        out = {}
        for metric, slider in self.weight_sliders.items():
            value = float(slider.value())
            if not math.isfinite(value):
                raise PlanError(f"weight.{metric}: must be finite")
            if value < 0:
                raise PlanError(f"weight.{metric}: must be at least 0, got {value}")
            out[metric] = value
        return out

    def _sync_criteria_menu(self) -> None:
        only_one = len(self._active_criteria) <= 1
        for metric, action in self.criteria_actions.items():
            active = metric in self._active_criteria
            action.setChecked(active)
            action.setEnabled(not (active and only_one))

    def _sync_criteria_visibility(self) -> None:
        only_one = len(self._active_criteria) <= 1
        for metric, slider in self.weight_sliders.items():
            active = metric in self._active_criteria
            slider._name_label.setVisible(active)
            slider.track.setVisible(active)
            slider._readout.setVisible(active)
            self.weight_share_labels[metric].setVisible(active)
            remove = self.weight_remove_buttons[metric]
            remove.setVisible(active)
            remove.setEnabled(not (active and only_one))
        self._sync_criteria_menu()

    def set_criterion_active(self, metric: str, active: bool) -> None:
        """Enable or disable one criterion slider row (at least one stays active)."""
        if metric not in self.weight_sliders:
            return
        slider = self.weight_sliders[metric]
        if active:
            self._active_criteria.add(metric)
            if slider.value() <= 0.0:
                others_positive = any(
                    other != metric and s.value() > 0.0
                    for other, s in self.weight_sliders.items())
                slider.setValue(0.5 if others_positive else 1.0, preserve_exact=True)
        else:
            if len(self._active_criteria) <= 1 and metric in self._active_criteria:
                self._sync_criteria_visibility()
                return
            self._active_criteria.discard(metric)
            slider.setValue(0.0, preserve_exact=True)
        self._sync_criteria_visibility()
        self._on_weight_edited()

    def objective_mode(self) -> str:
        """Current Objectives mode: ``'weighted'`` or ``'equation'``."""
        return self._objective_mode

    def set_objective_mode(self, mode: str) -> None:
        """Switch between Weighted sliders and Equation mode without losing either."""
        if mode not in ("weighted", "equation"):
            return
        self._objective_mode = mode
        is_eq = mode == "equation"
        self.objective_mode_weighted.setChecked(not is_eq)
        self.objective_mode_equation.setChecked(is_eq)
        self.weighted_box.setVisible(not is_eq)
        self.equation_box.setVisible(is_eq)
        self.criteria_button.setEnabled(not is_eq)
        if is_eq and not self.equation_edit.toPlainText().strip():
            self.prefill_equation_from_sliders()
        if not self.running:
            self._weight_history_owned = False
        self._validate_equation()
        self._update_weight_apply_button()
        self._validate_draft()

    def prefill_equation_from_sliders(self) -> None:
        """Populate the equation editor from the current active slider weights."""
        try:
            weights = self._weights()
        except PlanError:
            weights = {"delay": 1.0}
        self.equation_edit.setPlainText(expression_from_weights(weights))

    def _insert_equation_token(self, token: str) -> None:
        cursor = self.equation_edit.textCursor()
        cursor.insertText(token)
        self.equation_edit.setTextCursor(cursor)
        self.equation_edit.setFocus()

    def _on_equation_edited(self) -> None:
        if not self.running:
            self._weight_history_owned = False
        self._validate_equation()
        self._update_weight_apply_button()
        self._validate_draft()

    def _validate_equation(self) -> str | None:
        label = getattr(self, "equation_status", None)
        if self._objective_mode != "equation":
            if label is not None:
                label.setText("")
            return None
        text = self.equation_edit.toPlainText().strip()
        try:
            compiled = compile_expression(text)
        except PlanError as exc:
            if label is not None:
                label.setText(str(exc))
            return None
        if label is not None:
            used = ", ".join(compiled.metrics)
            label.setText(f"valid · uses: {used}")
        return compiled.source

    def _on_weight_edited(self, *_args) -> None:
        """Live slider/entry feedback: shares and Apply enablement only."""
        if not self.running:
            self._weight_history_owned = False
        self._update_weight_shares()
        self._update_weight_apply_button()

    def _update_weight_shares(self) -> None:
        try:
            weights = self._weights()
        except PlanError:
            weights = {}
        total = sum(weights.values())
        for metric, label in self.weight_share_labels.items():
            value = weights.get(metric, 0.0)
            if total <= 0.0:
                label.setText("—")
                label.setToolTip("No objective weight set")
            else:
                pct = 100.0 * value / total
                label.setText(f"{pct:.1f}%")
                label.setToolTip(
                    f"{value:g} / {total:g} = {pct:.1f}% of the objective")

    def _update_weight_apply_button(self) -> None:
        button = getattr(self, "weight_apply_button", None)
        if button is None:
            return
        if not (self.running or self.rows):
            button.setEnabled(False)
            return
        if self._objective_mode == "equation":
            expr = self._validate_equation()
            button.setEnabled(expr is not None and expr != self._run_expression)
            return
        if self._run_weights is None and self._run_expression is None:
            button.setEnabled(False)
            return
        try:
            weights = self._weights()
        except PlanError:
            button.setEnabled(False)
            return
        changed = (self._run_expression is not None
                   or self._run_weights is None
                   or not _same_weights(weights, self._run_weights))
        button.setEnabled(changed)

    def _scoring_problem(self) -> Problem | None:
        """The run problem with the objective (weights or expression) in force."""
        problem = self._problem
        if problem is None:
            return None
        if self._run_expression is not None:
            if problem.expression != self._run_expression:
                return replace(
                    problem,
                    weights={m: 0.0 for m in METRICS},
                    expression=self._run_expression,
                )
            return problem
        weights = self._run_weights if self._run_weights is not None else problem.weights
        if weights != problem.weights or problem.expression is not None:
            return replace(problem, weights=dict(weights), expression=None)
        return problem

    def apply_weights(self) -> None:
        """Rank with the edited objective (weights or equation). A running search
        also steers by it; after it ends only solved designs are re-ranked."""
        if not (self.running or self.rows):
            return
        if self._objective_mode == "equation":
            try:
                expr = compile_expression(self.equation_edit.toPlainText()).source
            except PlanError as exc:
                self.status_label.setText(f"error: {gui_error_text(str(exc))}")
                return
            if expr == self._run_expression:
                self._update_weight_apply_button()
                return
            self._run_expression = expr
            self._run_weights = {m: 0.0 for m in METRICS}
            if self.running and self._live_weights is not None:
                try:
                    self._live_weights.apply_expression(expr)
                except PlanError as exc:
                    self.status_label.setText(f"error: {gui_error_text(str(exc))}")
                    return
            self._update_weight_apply_button()
            self._refresh(resize_columns=True)
            if self.running:
                self._update_running_status()
            return
        try:
            weights = self._weights()
        except PlanError as exc:
            self.status_label.setText(f"error: {gui_error_text(str(exc))}")
            return
        if not any(value > 0 for value in weights.values()):
            self.status_label.setText(
                "error: objective: weights must be at least 0 and not all 0")
            return
        if (self._run_expression is None and self._run_weights is not None
                and _same_weights(weights, self._run_weights)):
            self._update_weight_apply_button()
            return
        self._run_expression = None
        self._run_weights = dict(weights)
        self._active_criteria = set(active_metrics(weights)) or {"delay"}
        self._sync_criteria_visibility()
        if self.running and self._live_weights is not None:
            try:
                self._live_weights.apply(weights)
            except PlanError as exc:
                self.status_label.setText(f"error: {gui_error_text(str(exc))}")
                return
        self._update_weight_apply_button()
        # Table, best, Pareto and plot reflow at once with the new scores;
        # the frozen normalisers stay as they are.
        self._refresh(resize_columns=True)
        if self.running:
            self._update_running_status()

    def _max_minutes(self) -> float | None:
        text = self.max_minutes.text().strip()
        if not text:
            return None
        value = parse_number(text, "optimize.max_minutes", number=locale_number)
        if value <= 0:
            raise PlanError(f"optimize.max_minutes: must be above 0, got {value}")
        return value

    def _explore_fraction(self) -> float:
        text = self.explore_fraction.text().strip()
        if not text:
            raise PlanError("optimize.explore_fraction: a value is required")
        value = parse_number(text, "optimize.explore_fraction",
                             number=locale_number)
        if not 0.0 <= value <= 1.0:
            raise PlanError(
                f"optimize.explore_fraction: must be in [0, 1], got {value}")
        return value

    def problem(self) -> Problem:
        locked = self._fixed_fields()
        free = {}
        for knob in KNOBS:
            row = self.knobs[knob]
            scale = row._display_scale
            if not row.free():
                if scale != 1.0:
                    shown_val = parse_number(
                        row.locked_text(), f"locked.{knob}", number=locale_number)
                    canonical = float(Decimal(repr(shown_val)) / Decimal(str(scale)))
                    locked[knob] = parse_value(knob, repr(canonical))
                else:
                    locked[knob] = parse_value(
                        knob, row.locked_text(), number=locale_number)
            elif not row.numeric:
                free[knob] = row.chosen()
            elif row.kind.currentText() == "Range":
                low = parse_number(row.lo.text(), f"free.{knob}.min",
                                   number=locale_number)
                high = parse_number(row.hi.text(), f"free.{knob}.max",
                                    number=locale_number)
                step = parse_number(row.step.text(), f"free.{knob}.step",
                                    number=locale_number)
                if scale != 1.0:
                    div = Decimal(str(scale))
                    low = float(Decimal(repr(low)) / div)
                    high = float(Decimal(repr(high)) / div)
                    step = float(Decimal(repr(step)) / div)
                # Normalize the locale's decimal commas before the shared range
                # reader sees the text: a comma there separates list entries.
                free[knob] = parse_free_spec(knob, f"{low!r}:{high!r}:{step!r}")
            else:
                if scale != 1.0:
                    raw_text = row.values.text().strip()
                    if not raw_text:
                        free[knob] = parse_free_spec(knob, raw_text, number=locale_number)
                    else:
                        div = Decimal(str(scale))
                        parts_canon = []
                        for piece in raw_text.split(","):
                            num = parse_number(piece, f"free.{knob}", number=locale_number)
                            parts_canon.append(repr(float(Decimal(repr(num)) / div)))
                        free[knob] = parse_free_spec(knob, ", ".join(parts_canon))
                else:
                    free[knob] = parse_free_spec(knob, row.values.text(),
                                                 number=locale_number)
        # `max_tran_ns` is a knob in its own right: it stays in lock when it is
        # locked, so a saved file names it, and the reference limit follows the
        # loader's rule.
        limit = reference_limit(locked, free)
        study = self._study
        jobs = self.jobs.text().strip()
        expression = (
            compile_expression(self.equation_edit.toPlainText()).source
            if self._objective_mode == "equation" else None
        )
        weights = (
            {m: 0.0 for m in METRICS}
            if expression is not None else self._weights()
        )
        return Problem(
            name=self.name_edit.text().strip() or "optimize",
            locked=locked, free=free,
            weights=weights,
            expression=expression,
            max_tran_ns=limit,
            jobs=_positive_integer(jobs, "optimize.jobs") if jobs else None,
            max_minutes=self._max_minutes(),
            seed_max=study.seed_max if study is not None else 64,
            sigma=self.sigma(),
            provenance=study.provenance if study is not None else None,
            sides=self.side_settings(),
            search=self.search.currentData() or "batch",
            explore_fraction=self._explore_fraction(),
            weight_changes=(study.weight_changes if study is not None else ()),
            view=self._view_spec())

    # -- the run -------------------------------------------------------------------

    @property
    def running(self) -> bool:
        return self._worker is not None

    @property
    def worker(self) -> OptimizeWorker | None:
        return self._worker

    @property
    def run_problem(self) -> Problem | None:
        """The frozen input snapshot the shown rows were produced from."""
        return self._problem

    def _set_run_label(self, text: str) -> None:
        """Set the run line's text; an empty line holds no space in the layout."""
        self.run_label.setText(text)
        self.run_label.setVisible(bool(text))

    def run(self) -> None:
        if self.running:
            return
        if not self._commit_length():
            return
        self._validate_draft()
        if self._validation_error is not None:
            return
        try:
            problem = self.problem()
            check_problem(problem, self.tech)
        except (PlanError, RouteError) as exc:
            self.status_label.setText(f"error: {gui_error_text(str(exc))}")
            return
        job = self.main.jobs.acquire(OPTIMIZE)
        if job is None:
            active = self.main.jobs.job(OPTIMIZE)
            self.status_label.setText(
                f"busy: {active.mode} is running" if active is not None else "closing")
            return
        self._refresh_timer.stop()
        self._progress_timer.stop()
        self._status_timer.stop()
        self._tick_timer.stop()
        self._pending_progress = None
        self._refresh_pending = False
        self._last_status_at = 0.0
        self.rows = []
        self.views = []
        self.result = None
        self._refs = {}
        self._max_wave = 0
        self._simulated_total = 0
        self._capacity = simulation_slots(self.tech)
        self._in_flight = 0
        self._simulations = 0
        self._fresh_count = 0
        self._cached_points = 0
        self._run_started_at = self._now()
        self._finished_at = None
        self._rate = PointRate(clock=self._now, start=self._run_started_at)
        self._last_refresh_ms = 0.0
        self._columns_fitted = False
        self._problem = problem
        self._weight_history_owned = True
        self._run_weights = dict(problem.weights)
        self._run_expression = problem.expression
        self._weight_changes = []
        self._weight_notice = None
        self._live_weights = LiveWeights(problem.weights,
                                         scheduled=problem.weight_changes,
                                         expression=problem.expression)
        self._update_weight_shares()
        self._prune_filters({column.header for column in self._specs()})
        self.shown_best = None
        self._sync_plot_choices()
        self._user_sorted = False
        self._sort_from_header = False
        if self._pending_sort is not None:
            self._apply_pending_sort()
        self._fill_table([])
        self._draw([])
        self._update_filter_status(0)
        self.plot.fit()  # a new run starts fitted: an old zoom belongs to the old data
        self.apply_button.setEnabled(False)
        self.apply_selected_button.setEnabled(False)
        self.summary_label.setText("")
        self._set_run_label(f"running {problem.name!r}...")
        worker = OptimizeWorker(self.search_fn, self.tech, problem, job,
                                sigma=self.sigma_override(), clock=self._now,
                                live_weights=self._live_weights)
        job.worker = worker
        worker.updated.connect(self._on_updated)
        worker.finished.connect(self._on_finished)
        self._worker = worker
        self._update_weight_apply_button()
        self._log_path = worker.log_path
        self.log_label.setToolTip("")
        self.log_label.setText(format_log_link(worker.log_path))
        self.log_label.setVisible(True)
        self.run_button.setEnabled(False)
        self._update_running_status(force=True)
        self._tick_timer.start()
        worker.start()
        save_state = getattr(self.main, "save_session_state", None)
        if save_state is not None:
            save_state()

    def cancel(self) -> None:
        worker = self._worker
        if worker is not None and self.main.jobs.owns(worker.job.id):
            self.main.cancel_job(OPTIMIZE)
            self._show_cancelling()

    def _show_cancelling(self) -> None:
        """Immediate feedback while the worker drains: stop spending the main
        thread on intermediate redraws, and let no later "running" tick
        overwrite the cancelling state."""
        self._refresh_timer.stop()
        self._progress_timer.stop()
        self._status_timer.stop()
        self._tick_timer.stop()
        self._pending_progress = None
        self._refresh_pending = False
        set_running_indicator(self.status_label, True)
        waiting = (
            f" · waiting on {self._in_flight}" if self._in_flight > 0 else "")
        self._set_status_text(
            f"Stopping… {gui_format.count_noun(len(self.rows), 'point')} done{waiting}")

    def refresh_job_limit(self) -> None:
        self.jobs.setPlaceholderText(f"Auto ({default_candidate_jobs(self.tech)})")

    def _on_jobs_changed(self) -> None:
        # Cancelling from the shared footer button reaches this tab through
        # the coordinator's signal.
        worker = self._worker
        if worker is not None and worker.token.cancelled:
            self._show_cancelling()

    def _is_front_tab(self) -> bool:
        tabs = getattr(self.main, "main_tabs", None)
        return tabs is None or tabs.currentWidget() is self

    def flush_pending_refresh(self) -> None:
        """Rebuild once when the user switches back to Optimize during a live run."""
        if self._refresh_pending:
            self._refresh_pending = False
            self._refresh()

    def _now(self) -> float:
        return self._clock() if self._clock is not None else time.monotonic()

    def _set_status_text(self, text: str) -> None:
        if self.status_label.text() != text:
            self.status_label.setText(text)
        self._last_status_at = time.monotonic()

    def _flush_progress(self) -> None:
        # Forwarded wave/progress strings are log-only now; an event still
        # recomputes the running summary (e.g. the rate) instead of painting
        # that string into the status line.
        self._pending_progress = None
        worker = self._worker
        if worker is None or worker.token.cancelled:
            return
        self._update_running_status()

    def _on_status_flush(self) -> None:
        worker = self._worker
        if worker is None or worker.token.cancelled:
            return
        self._update_running_status()

    def _on_rate_tick(self) -> None:
        worker = self._worker
        if worker is None or worker.token.cancelled:
            return
        self._update_running_status()

    def _next_refresh_delay(self) -> int:
        """Adaptive pace: a rebuild that took T ms earns 4T ms of calm after it,
        so the main thread (and any remote display) keeps room for mouse input."""
        floor = REMOTE_REFRESH_MS if is_remote_display() else REFRESH_MS
        return min(MAX_REFRESH_MS, max(floor, int(self._last_refresh_ms * 4)))

    def _on_updated(self) -> None:
        worker = self.sender()
        if worker is not self._worker or not self.main.jobs.owns(worker.job.id):
            return  # a late wake from a finished run
        self.drain()

    def drain(self, worker: OptimizeWorker | None = None, *, arm: bool = True) -> list:
        """Empty the worker mailbox on the GUI thread, in one batch.

        Appends rows, maintains the O(1) counters and refreshes the running
        status once per batch. While cancelling, rows are kept silently:
        no status update and no timer, so the finish flush draws them once.
        """
        worker = self._worker if worker is None else worker
        if worker is None:
            return []
        new_rows, progress, flight, simulations, times = worker.drain_all()
        weight_events = worker.drain_weight_changes()
        if len(times) < len(new_rows):
            times = times + [self._now()] * (len(new_rows) - len(times))
        now = self._now()
        if flight is not None:
            self._in_flight = int(flight)
        if simulations is not None:
            self._simulations = int(simulations)
        if new_rows:
            self.rows.extend(new_rows)
            for row, stamp in zip(new_rows, times):
                if row.wave > self._max_wave:
                    self._max_wave = row.wave
                self._simulated_total += row.simulated
                if row.simulated > 0:
                    self._fresh_count += 1
                    if self._rate is not None:
                        self._rate.add(stamp)
                elif row.cached > 0:
                    self._cached_points += 1
            self._refs = worker.refs
        if weight_events:
            for change in weight_events:
                self._record_weight_change(change)
            if not worker.token.cancelled:
                latest = weight_events[-1]
                self._weight_notice = (
                    f"weights changed at point {latest.after_points}",
                    now + WEIGHT_NOTICE_S)
                self._set_status_text(self._weight_notice[0])
        if worker.token.cancelled:
            return new_rows
        if new_rows or flight is not None or simulations is not None or weight_events:
            self._pending_progress = None
            self._progress_timer.stop()
            self._update_running_status(now)
        elif progress is not None:
            # The forwarded wave/progress string stays in the log only; the
            # event still refreshes the running summary (rate/time).
            self._update_running_status(now)
        if arm and new_rows and not self._refresh_timer.isActive():
            # A burst rebuilds the table and plot once per paced interval,
            # not once per row; the finish flushes the last one. Skip hidden
            # rebuilds while another main tab is in front.
            if self._is_front_tab():
                self._refresh_timer.start(self._next_refresh_delay())
            else:
                self._refresh_pending = True
        if new_rows:
            schedule_save = getattr(self.main, "schedule_session_state_save", None)
            if schedule_save is not None:
                schedule_save()
        return new_rows

    # Kept for callers that drove the tab row-by-row: they now feed the
    # worker mailbox exactly as `search` itself does.
    def _on_row(self, row: CandidateRow) -> None:
        worker = self._worker
        if worker is not None and self.main.jobs.owns(worker.job.id):
            worker.on_row(row)
            self.drain()

    def _on_progress(self, message: str) -> None:
        worker = self._worker
        if worker is not None and self.main.jobs.owns(worker.job.id):
            worker.on_progress(message)
            self.drain()

    def _running_rate_text(self, now: float | None = None) -> str | None:
        current = self._now() if now is None else now
        rate = None if self._rate is None else self._rate.seconds_per_point(current)
        if rate is None:
            return None
        return f"{rate:.1f} s/point"

    def _record_weight_change(self, change: WeightChange) -> None:
        if any(existing.after_points == change.after_points
               and existing.weights == change.weights
               and existing.expression == change.expression
               for existing in self._weight_changes):
            return
        self._weight_changes.append(change)
        self._run_weights = dict(change.weights)
        self._run_expression = change.expression
        if self._problem is not None:
            self._problem = replace(
                self._problem, weight_changes=tuple(self._weight_changes))
        self._update_weight_apply_button()

    def _update_running_status(self, now: float | None = None, *, force: bool = False) -> None:
        current = self._now() if now is None else now
        notice = self._weight_notice
        notice_expired = notice is not None and current >= notice[1]
        wall = time.monotonic()
        if not force and not notice_expired and self._last_status_at > 0.0:
            since = wall - self._last_status_at
            if since < 1.0:
                if not self._status_timer.isActive():
                    self._status_timer.start(max(1, math.ceil((1.0 - since) * 1000)))
                return
        self._status_timer.stop()
        if notice is not None and current < notice[1]:
            set_running_indicator(self.status_label, True)
            self._set_status_text(notice[0])
            if self._worker is not None:
                self.main.jobs.report(
                    self._worker.job.id,
                    f"{gui_format.count_noun(len(self.rows), 'point')} done · "
                    f"{self._simulations} of {self._capacity} ngspice jobs")
            return
        if notice is not None:
            self._weight_notice = None
        points = len(self.rows)
        cached = self._cached_points
        cached_part = f" ({cached:,} cached)" if cached else ""
        set_running_indicator(self.status_label, True)
        if points == 0 and self._in_flight == 0 and self._simulations == 0:
            status_text = "Starting optimize… (0 points done)"
            footer_text = "Starting optimize…"
        else:
            parts = [f"{gui_format.count_noun(points, 'point')} done{cached_part}"]
            if self._in_flight > 0:
                parts.append(f"{self._in_flight} in progress")
            if self._simulations > 0 or points == 0:
                parts.append(
                    f"{self._simulations} of {self._capacity} ngspice jobs running")
            rate = self._running_rate_text(current)
            if rate is not None:
                parts.append(rate)
            status_text = " · ".join(parts)
            footer_text = (
                f"{gui_format.count_noun(points, 'point')} done · "
                f"{self._simulations} of {self._capacity} ngspice jobs")
        self._set_status_text(status_text)
        if self._worker is not None:
            self.main.jobs.report(self._worker.job.id, footer_text)

    def _cancelled_summary(self, points: int, fresh: int, elapsed: float,
                           slot_part: str | None = None) -> str:
        parts = [f"Stopped: {gui_format.count_noun(points, 'point')} kept"]
        if fresh > 0:
            parts.append(f"{elapsed / fresh:.1f} s/point")
        if slot_part is not None:
            parts.append(slot_part)
        return " · ".join(parts)

    def _finished_summary_text(self, result: OptimizeResult, elapsed: float) -> str:
        points, cached, fresh = point_counts(result.rows)
        slot_pct = result.slot_use_pct
        slot_part = (None if slot_pct is None
                     else f"{slot_pct:.0f}% of ngspice slots busy")
        if result.stopped == "cancelled":
            return self._cancelled_summary(points, fresh, elapsed, slot_part)
        stopped_label = STOP_LABELS.get(result.stopped, result.stopped)
        cached_part = f" ({cached:,} cached)" if cached else ""
        parts = [stopped_label,
                 f"{gui_format.count_noun(points, 'point')} done{cached_part}"]
        if fresh > 0:
            parts.append(f"{elapsed / fresh:.1f} s/point")
        if slot_part is not None:
            parts.append(slot_part)
        for change in self._weight_changes:
            if change.expression is not None:
                parts.append(
                    f"weights changed at point {change.after_points}: "
                    f"expression={change.expression}")
            else:
                weights_text = ", ".join(
                    f"{metric}={change.weights.get(metric, 0.0):g}"
                    for metric in METRICS)
                parts.append(
                    f"weights changed at point {change.after_points}: {weights_text}")
        if (result.stopped == "aborted" and result.aborted_by is not None
                and result.aborted_by.reason):
            parts.append(result.aborted_by.reason)
        return " · ".join(parts)

    def _on_finished(self) -> None:
        worker = cast(OptimizeWorker, self.sender())
        worker.wait()
        worker.job.finish()  # every finished worker closes its client, owner or not
        if worker is not self._worker:
            return  # a late finish from a run this tab has already left behind
        self._finished_at = self._now()
        self._refresh_timer.stop()
        self._progress_timer.stop()
        self._status_timer.stop()
        self._tick_timer.stop()
        self._pending_progress = None
        self._refresh_pending = False
        # Flush anything still buffered: the last coalesced `updated` may
        # not have been delivered yet, and its rows are kept either way.
        self.drain(worker, arm=False)
        self._weight_notice = None
        self.main.jobs.release(worker.job.id)  # only the owning job frees the slot
        self._worker = None
        set_running_indicator(self.status_label, False)
        name = self._problem.name if self._problem is not None else "run"
        if worker.error is not None:
            self.status_label.setText(f"error: {worker.error}")
            self.summary_label.setText(f"error: {worker.error}")
            self._set_run_label(f"run {name!r}: failed")
            tail = log_tail(worker.log_path, 20)
            self.log_label.setToolTip(tail)
            if tail:
                self.log_label.setText(
                    f"{format_log_link(worker.log_path)}<pre>{html.escape(tail)}</pre>"
                )
            self._refresh()
        elif worker.token.cancelled and worker.result is None:
            if self.rows:
                elapsed = max(0.0, (self._finished_at or self._now())
                              - (self._run_started_at or 0.0))
                self.status_label.setText(
                    self._cancelled_summary(len(self.rows), self._fresh_count, elapsed))
            else:
                self.status_label.setText("stopped before the first wave")
            self.summary_label.setText("")
            self._set_run_label(f"run {name!r}: stopped")
            self._refresh()
        else:
            self.result = worker.result
            self._refs = worker.result.refs if worker.result is not None else self._refs
            if self.result is not None:
                if self.result.weight_changes:
                    self._weight_changes = list(self.result.weight_changes)
                if self.result.weights is not None:
                    self._run_weights = dict(self.result.weights)
                self._run_expression = self.result.expression
                if self._problem is not None:
                    self._problem = replace(
                        self._problem, weight_changes=tuple(self._weight_changes))
                if self.result.stopped == "aborted":
                    tail = log_tail(worker.log_path, 20)
                    self.log_label.setToolTip(tail)
                    if tail:
                        self.log_label.setText(
                            f"{format_log_link(worker.log_path)}<pre>{html.escape(tail)}</pre>"
                        )
                self._refresh()
                self._show_summary()
        self._update_weight_apply_button()
        self.run_button.setEnabled(self._validation_error is None)
        save_state = getattr(self.main, "save_session_state", None)
        if save_state is not None:
            save_state()

    def _show_summary(self) -> None:
        result = self.result
        if result is None:
            return
        if self._finished_at is not None and self._run_started_at is not None:
            elapsed = max(0.0, self._finished_at - self._run_started_at)
        else:
            elapsed = max(0.0, result.elapsed_s)
        ran_with = result.weights
        if ran_with is None and self._problem is not None:
            ran_with = self._problem.weights
        ran_expr = (result.expression if result.expression is not None
                    else (self._problem.expression if self._problem is not None
                          and result.weights is None else None))
        # Weights/expression applied after the run re-rank its designs, so its
        # winner may no longer be the best one.
        rescored = (
            self._run_expression != ran_expr
            or (self._run_expression is None and self._run_weights is not None
                and ran_with is not None and not _same_weights(self._run_weights, ran_with))
        )
        status = self._finished_summary_text(result, elapsed)
        if rescored:
            status += " · ranked with the new weights"
        self.status_label.setText(status)
        name = self._problem.name if self._problem is not None else "run"
        stopped_label = STOP_LABELS.get(result.stopped, result.stopped)
        self._set_run_label(
            f"run {name!r}: {gui_format.count_noun(len(result.rows), 'candidate')} · "
            f"{stopped_label}")
        filters = bool(self._column_filters)
        best = (self.shown_best if filters or rescored else
                (find_view(self.views, result.best) if result.best is not None else None))
        if best is None:
            self.summary_label.setText(
                "no feasible design matching the filters" if filters else
                "no feasible design in the searched space")
            self.apply_button.setEnabled(False)
            return

        scoring = self._scoring_problem()
        active_set = set(active_metrics(
            scoring.weights, scoring.expression) if scoring is not None
            else ("delay",))
        extra_bits = ""
        if "ir_drop" in active_set:
            ir = getattr(best, "ir_drop_pct", None)
            extra_bits += f"IR drop {'n/a %' if ir is None else f'{ir:.2f}%'} · "
        if "tracks_per_bit" in active_set:
            extra_bits += f"Tracks / bit {_shown(_tracks_per_bit(best), 'tracks_per_bit')} · "
        design = (f"{best.route.layer} {best.route.family}_{best.route.drive} "
                  f"w={best.route.width_factor:g} s={best.route.spacing_factor:g}"
                  f"{' shielded' if best.route.shielded else ''} "
                  f"Stages {best.n_stages} · Late variation delay {_shown(best.delay_late_s, 'delay')} · "
                  f"Window {_shown(best.window_s, 'window')} · "
                  f"Energy {_shown(best.energy_cycle_j, 'energy')} · "
                  f"Area {_shown(best.area_um2, 'area')} · "
                  f"Signal pitch {_shown(best.metric('um_per_bit'), 'um_per_bit')} · "
                  f"Worst transition {_shown(getattr(best, 'worst_tran_s', None), 'worst_tran')} · "
                  f"{extra_bits}"
                  f"Objective {score_text(best.score)}")
        if limits_vary(result.rows):
            design += f" · limit {gui_format.format_limit_ns(best.max_tran_ns * 1e-9)}"
        rejected = [v for v in self.views if not v.feasible]
        if rejected:
            design += f" · {len(rejected)} rejected"
        if filters:
            text = f"best of {len(self.views)} matching the filters: {design}"
            if (not rescored and result.best is not None
                    and find_view(self.views, result.best) is None):
                winner = result.best
                text += (f" · the run's winner, {winner.route.layer} "
                         f"{winner.route.family}_{winner.route.drive} "
                         f"w={winner.route.width_factor:g}, is filtered out")
        else:
            text = f"best: {design}"
        self.summary_label.setText(text)
        self.apply_button.setEnabled(self.shown_best is not None)

    # -- column filters ------------------------------------------------------------

    def column_filters(self) -> dict[str, ColumnFilter]:
        return dict(self._column_filters)

    def set_column_filter(self, header: str, column_filter: ColumnFilter | None) -> None:
        """Set or clear one column's filter; an empty filter clears it."""
        empty_excluded = (isinstance(column_filter, Excluded)
                          and not column_filter.values)
        empty_range = (isinstance(column_filter, FilterRange)
                       and column_filter.lo is None and column_filter.hi is None)
        if empty_excluded or empty_range:
            column_filter = None
        if column_filter is None:
            self._column_filters.pop(header, None)
        else:
            self._column_filters[header] = column_filter
        self._sync_filter_controls()
        self._refresh(resize_columns=True)
        self.plot.fit()

    def remove_filters(self) -> None:
        """Clear every column filter, leaving the Show combo alone."""
        self._column_filters.clear()
        self._sync_filter_controls()
        self._refresh(resize_columns=True)
        self.plot.fit()

    def _specs(self) -> list[_Column]:
        return _column_specs(self._problem if self._problem is not None else self._study,
                             self.all_views)

    def column_labels(self) -> dict[str, str]:
        """Every stable column id with its current header label (display units)."""
        labels = {column.key: column.header for column in self._specs()}
        for key in OPTIMIZE_COLUMN_IDS:
            if key in labels:
                continue
            knob = _knob_column(key)
            labels[key] = knob.header if knob is not None else key
        return labels

    def open_columns_dialog(self):
        opener = getattr(self.main, "open_config_dialog", None)
        if not callable(opener):
            return None
        dialog = opener()
        dialog.tabs.setCurrentWidget(dialog.optimize_table_page)
        return dialog

    def _filter_order(self) -> list[str]:
        specs, order, _hidden = self._layout_specs()
        by_key = {column.key: column.header for column in specs}
        return [by_key[key] for key in order if key in by_key]

    def _open_filter_popup(self, section: int, global_pos: QPoint) -> None:
        specs = self._specs()
        index = section - 1
        if not 0 <= index < len(specs):
            return
        column = specs[index]
        columns = {candidate.header: candidate for candidate in specs}
        others = [view for view in self.all_views
                  if passes(view, self._column_filters, columns, skip=column.header)]
        if self.filter_popup is not None:
            self.filter_popup.close()
            self.filter_popup.deleteLater()
        current = self._column_filters.get(column.header)
        if is_discrete(column):
            excluded = current.values if isinstance(current, Excluded) else frozenset()
            popup: DiscretePopup | RangePopup = DiscretePopup(
                column.header, values_with_counts(others, column, keep=excluded),
                excluded, self)
        else:
            popup = RangePopup(
                column.header, current if isinstance(current, FilterRange) else None,
                data_range(others, column), self)
        popup.chosen.connect(
            lambda value, header=column.header: self.set_column_filter(header, value))
        self.filter_popup = popup
        popup.adjustSize()
        # Keep the popup on screen under a funnel near the right edge.
        screen = self.screen()
        if screen is not None:
            area = screen.availableGeometry()
            global_pos = QPoint(
                max(area.left(), min(global_pos.x(), area.right() - popup.width())),
                max(area.top(), min(global_pos.y(), area.bottom() - popup.height())))
        popup.move(global_pos)
        popup.show()

    def _prune_filters(self, headers: set[str]) -> bool:
        # Remap time & delay-per-length filters seamlessly when units switch (ns <-> ps).
        suffixes = (
            (" (ns)", "ns"),
            (" (ps)", "ps"),
            (" (ns/mm)", "ns/mm"),
            (" (ps/mm)", "ps/mm"),
        )
        conversions = {
            ("ns", "ps"): 1000.0,
            ("ps", "ns"): 1e-3,
            ("ns/mm", "ps/mm"): 1000.0,
            ("ps/mm", "ns/mm"): 1e-3,
        }
        by_base: dict[str, tuple[str, str]] = {}
        for h in headers:
            for suf, unit in suffixes:
                if h.endswith(suf):
                    by_base[h[:-len(suf)]] = (h, unit)
                    break

        changed = False
        remapped: dict[str, ColumnFilter] = {}
        for header, cf in list(self._column_filters.items()):
            if header in headers:
                remapped[header] = cf
                continue
            target = None
            scale = 1.0
            for suf, old_u in suffixes:
                if header.endswith(suf):
                    base = header[:-len(suf)]
                    if base in by_base:
                        new_h, new_u = by_base[base]
                        if (old_u, new_u) in conversions:
                            target, scale = new_h, conversions[(old_u, new_u)]
                    break
            if target is not None:
                changed = True
                if isinstance(cf, FilterRange):
                    remapped[target] = FilterRange(
                        lo=None if cf.lo is None else cf.lo * scale,
                        hi=None if cf.hi is None else cf.hi * scale,
                        keep_missing=cf.keep_missing,
                    )
                else:
                    remapped[target] = cf
            else:
                changed = True
        if not changed:
            return False
        self._column_filters = remapped
        self._sync_filter_controls()
        return True

    def refresh_units(self, old_units: gui_format.DisplayUnits | None = None) -> None:
        """Refresh inputs, knobs, table headers/cells, and scatter plot for active units."""
        new_units = gui_format.current_units()
        self.length_unit_label.setText(new_units.input_length_unit)
        if old_units is not None and old_units.input_length_unit != new_units.input_length_unit:
            raw_text = self.length_edit.text().strip()
            converted: str | None = None
            if raw_text:
                try:
                    raw_val = read_length(raw_text)
                    length_um = (
                        raw_val * 1000.0 if old_units.input_length_unit == "mm"
                        else raw_val
                    )
                    converted = format_input_length(length_um)
                except ValueError:
                    converted = None
            self.length_edit.blockSignals(True)
            try:
                if converted is not None:
                    self.length_edit.setText(converted)
                else:
                    self.length_edit.setText(
                        format_input_length(self._fixed_fields()["length_um"]))
            finally:
                self.length_edit.blockSignals(False)
        for row in self.knobs.values():
            row.refresh_units()
        self.side_routes.refresh_units()
        self._show_base()
        if self._column_filters:
            self._prune_filters({column.header for column in self._specs()})
        self._refresh()

    def _sync_filter_controls(self) -> None:
        active = bool(self._column_filters)
        self.remove_filters_button.setEnabled(active)
        self.apply_button.setText("Solve best shown" if active else "Solve best")
        header = self.results.horizontalHeader()
        if isinstance(header, FilterHeader):
            header.set_filterable({
                section for section in range(1, self.results.columnCount())
                if not header.isSectionHidden(section)})
            header.set_active({
                1 + index for index, column in enumerate(self._specs())
                if column.header in self._column_filters})

    def _update_filter_status(self, listed: int) -> None:
        total = len(self.rows)
        # The bold key only means something once there is a row to be bold.
        scoring = self._scoring_problem()
        front_metrics = (active_metrics(scoring.weights, scoring.expression)
                         if scoring is not None else ("delay",))
        front_names = _criteria_summary(front_metrics)
        note = (f" · bold = Pareto front over {front_names} (eligible designs)"
                if total else "")
        count = gui_format.count_noun(total, "candidate")
        if self._column_filters:
            filters = summary(self._column_filters, self._filter_order())
            self.filter_status.setText(
                f"showing {listed} of {total} · {filters}{note}")
        else:
            self.filter_status.setText(f"{count}{note}")

    # -- the table and the plot ----------------------------------------------------

    def _refresh(self, *_args, resize_columns: bool = False) -> None:
        """One scored view per displayed update: the table and the scatter both read
        it, so they cannot disagree about a candidate.

        The rebuild is timed so the next wake can back off adaptively: if
        rows arrived while this one ran, the timer re-arms at a pace that
        leaves the main thread mostly free for mouse input.
        """
        started = time.monotonic()
        self.drain(arm=False)
        if self._worker is not None and not resize_columns and not self._is_front_tab():
            self._refresh_pending = True
            return
        self._refresh_pending = False
        if self._worker is not None:
            # Wait for the X11 server to finish the previous frame before
            # building the next one, so a fast compute host never pipelines
            # frames into a weak remote desktop VM.
            sync_display()
        problem = self._scoring_problem()
        pruned = False
        if problem is not None:
            all_views = scored_view(problem, self.rows, self._refs)
            self.all_views = all_views
            columns = {column.header: column for column in self._specs()}
            pruned = self._prune_filters(set(columns))
            if tuple(column.header for column in self._specs()) != self._plot_headers:
                self._sync_plot_choices()
            pool = [view.row for view in all_views
                    if passes(view, self._column_filters, columns)]
            self.views = scored_view(problem, pool, self._refs)
        else:
            self.all_views = []
            self.views = []
        self.shown_best = best_of(self.views)
        # The plain call keeps one-argument fill replacements (test spies)
        # working; only an explicit resize request passes the keyword.
        if resize_columns:
            self._fill_table(self.views, resize_columns=True)
        else:
            self._fill_table(self.views)
        self._draw(self.views)
        self._sync_filter_controls()
        self.apply_button.setEnabled(self.shown_best is not None)
        self._update_selection_mark()
        self._update_filter_status(self.results.rowCount())
        if self.result is not None and self._worker is None:
            self._show_summary()
        if pruned:
            self.plot.fit()
        self._last_refresh_ms = (time.monotonic() - started) * 1000.0
        worker = self._worker
        if worker is not None and not worker.token.cancelled \
                and worker.has_pending() and not self._refresh_timer.isActive():
            self._refresh_timer.start(self._next_refresh_delay())

    def _filtered(self, views: list[ScoredCandidate]) -> list[ScoredCandidate]:
        mode = self.filter_combo.currentText()
        if mode == "All":
            return list(views)
        if mode == "Feasible":
            return [v for v in views if v.feasible]
        return [v for v in views if not v.transition_met]

    def _fill_table(self, views: list[ScoredCandidate], *,
                    resize_columns: bool = False) -> None:
        shown = self._filtered(views)
        specs = self._specs()
        selected = self.selected_candidate()
        identity = None if selected is None else selected.identity
        current_column = self.results.currentColumn()
        headers = ["Rank"] + [spec.header for spec in specs]
        # Rank mirrors the winner: eligible scored candidates by (score,
        # identity), best first. Everyone else shows no rank.
        ranked = sorted((v for v in views if v.eligible and v.score is not None),
                        key=lambda v: (v.score, v.identity.key()))
        ranks = {id(v): rank for rank, v in enumerate(ranked, start=1)}
        flags = Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable
        self._filling = True
        self.results.setUpdatesEnabled(False)
        try:
            self.results.setSortingEnabled(False)
            columns_changed = [self.results.horizontalHeaderItem(c).text()
                               for c in range(self.results.columnCount())] != headers
            if columns_changed:
                self._columns_fitted = False
                self.results.setColumnCount(len(headers))
                self.results.setHorizontalHeaderLabels(headers)
                header = self.results.horizontalHeader()
                if isinstance(header, FilterHeader):
                    # Before the fit, so every filterable column makes room for its funnel.
                    header.set_filterable(set(range(1, len(headers))))
                self.apply_column_layout()
                if self._pending_sort is not None:
                    self._apply_pending_sort()
            if self._user_sorted and 0 <= self._sort_section < len(headers):
                section, order = self._sort_section, self._sort_order
            else:
                scoring = self._scoring_problem()
                active = set(active_metrics(
                    scoring.weights, scoring.expression) if scoring is not None
                    else ("delay",))
                default_name = ("Late variation delay"
                                if active == {"delay"} and (scoring is None or scoring.expression is None)
                                else "Objective")
                section = next((i for i, header in enumerate(headers)
                                if header.split(" (", 1)[0] == default_name),
                               headers.index("Objective"))
                order = Qt.SortOrder.AscendingOrder

            def sort_key(view: ScoredCandidate):
                # Mirrors _ResultItem ordering: a missing value sorts after
                # every real one, and a text-only column compares by text.
                if section == 0:
                    value = ranks.get(id(view))
                    text = "" if value is None else str(value)
                else:
                    column = specs[section - 1]
                    value = column.sort(view) if column.sort else None
                    text = column.text(view)
                # Text breaks ties only where there is no value to compare;
                # equal values keep stable order, as _ResultItem.__lt__ does.
                return (value is None, value if value is not None else 0,
                        text if value is None else "")

            # Rows are populated in indicator order, so Qt never has to sort
            # a freshly filled table (least of all on every live tick).
            shown = sorted(shown, key=sort_key,
                           reverse=(order == Qt.SortOrder.DescendingOrder))
            self.results.setRowCount(len(shown))

            def place(r: int, c: int, text: str, sort_value, reason: str,
                      pareto: bool, view: ScoredCandidate) -> None:
                # Reuse the cell already at (r, c): only newly added rows
                # (or a changed column layout) allocate an item and call
                # setItem; reused items take only what actually changed.
                # Every cell still remembers its candidate, so sorting
                # cannot pair a row with another design when Apply reads it.
                tip = f"{text}\n{reason}" if (reason and text) else (reason or text)
                item = None if columns_changed else self.results.item(r, c)
                if item is None or not isinstance(item, _ResultItem):
                    item = _ResultItem(text, sort_value)
                    item.setFlags(flags)
                    item.setToolTip(tip)
                    if pareto:
                        item.setFont(self._bold_font)
                    item.setData(Qt.ItemDataRole.UserRole, view)
                    self.results.setItem(r, c, item)
                    return
                if item.text() != text:
                    item.setText(text)
                if item._sort_value != sort_value:
                    item._sort_value = sort_value
                if item.toolTip() != tip:
                    item.setToolTip(tip)
                if item.font().bold() != pareto:
                    # Bold is the shared prebuilt font; non-bold returns to
                    # a fresh default font (built only on this transition).
                    item.setFont(self._bold_font if pareto else QFont())
                if item.data(Qt.ItemDataRole.UserRole) is not view:
                    item.setData(Qt.ItemDataRole.UserRole, view)

            for r, view in enumerate(shown):
                reason = "" if view.feasible else (
                    "; ".join(view.rejections) or view.reason or view.status)
                rank = ranks.get(id(view))
                place(r, 0, "" if rank is None else str(rank), rank,
                      reason, view.pareto, view)
                for c, column in enumerate(specs, start=1):
                    place(r, c, column.text(view),
                          column.sort(view) if column.sort else None,
                          reason, view.pareto, view)
            header = self.results.horizontalHeader()
            header.setSortIndicatorShown(True)
            header.setSortIndicator(section, order)
            if self._worker is None:
                # The run is over (or never started): Qt sorting takes over
                # from the pre-sorted rows. While live it stays off, so a
                # tick never pays a redundant Qt sort on top of ours.
                self.results.setSortingEnabled(True)
            self._sort_from_header = False
            # Fitting columns re-measures text: pay it when the columns
            # change, on the first non-empty populate, when the user asks
            # (a filter change), and when the run is over -- never on every
            # live tick while a search is still running.
            if resize_columns or columns_changed or self._worker is None \
                    or (shown and not self._columns_fitted):
                self.results.resizeColumnsToContents()
                if shown:
                    self._columns_fitted = True
            self._sync_rank_sort_indicator(section, order)
            self._sync_frozen_rank()
        finally:
            self.results.setUpdatesEnabled(True)
            self._filling = False
        self._restore_selection(identity, current_column)
        self._update_selection_mark()

    def _restore_selection(self, identity, column: int) -> None:
        if identity is None:
            self._clear_current_index()
            return
        column = max(0, min(column, self.results.columnCount() - 1))
        header = self.results.horizontalHeader()
        assert header is not None
        if column and header.isSectionHidden(column):
            column = 0
        for row in range(self.results.rowCount()):
            item = self.results.item(row, 0)
            candidate = None if item is None else item.data(Qt.ItemDataRole.UserRole)
            if candidate is not None and candidate.identity == identity:
                self.results.setCurrentCell(row, column)
                break
        else:
            # The selected identity left the visible rows: currentRow alone can
            # still point at whatever row now sits there, so clear it as well.
            self._clear_current_index()
            return
        self._on_selection_changed()

    def _clear_current_index(self) -> None:
        self.results.clearSelection()
        self.results.setCurrentCell(-1, -1)
        self._on_selection_changed()

    def selected_candidate(self) -> ScoredCandidate | None:
        """The active candidate, provided its current cell is selected."""
        item = self.results.currentItem()
        if item is None or not item.isSelected():
            return None
        return item.data(Qt.ItemDataRole.UserRole)

    def _sync_plot_choices(self) -> None:
        """Offer every table column as an axis (numeric or ordered categorical)
        and colour; discrete columns can also set marker symbols."""
        specs = self._specs()
        everything = specs
        discrete = [_Column(_SYMBOL_NOTHING, lambda v: "")] + [
            c for c in specs if c.plot is None or c.discrete]
        by_menu = {c.menu: c for c in specs}
        sized = [_Column(_SIZE_NOTHING, lambda v: "")] + [
            by_menu[menu] for menu in _SIZE_MENUS if menu in by_menu]
        for combo, columns, default_menu in (
                (self.x_combo, everything, "Late variation delay"),
                (self.y_combo, everything, "Energy"),
                (self.color_combo, everything, "Stages"),
                (self.size_combo, sized, None),
                (self.symbol_combo, discrete, None)):
            current = combo.currentData()
            current_menu = current.split(" (", 1)[0] if isinstance(current, str) else None
            combo.blockSignals(True)
            combo.clear()
            shown_columns = columns or specs
            for column in shown_columns:
                combo.addItem(column.header, column.header)
            headers = [column.header for column in shown_columns]
            if current in headers:
                combo.setCurrentIndex(headers.index(current))
            elif current_menu in [c.menu for c in shown_columns]:
                combo.setCurrentIndex(
                    next(i for i, c in enumerate(shown_columns) if c.menu == current_menu))
            elif default_menu:
                matches = [i for i, c in enumerate(shown_columns) if c.menu == default_menu]
                if matches:
                    combo.setCurrentIndex(matches[0])
                elif _SIZE_NOTHING in headers:
                    combo.setCurrentIndex(headers.index(_SIZE_NOTHING))
            elif _SIZE_NOTHING in headers:
                combo.setCurrentIndex(headers.index(_SIZE_NOTHING))
            if combo.currentIndex() < 0 and shown_columns:
                combo.setCurrentIndex(0)
            combo.blockSignals(False)
        if self._pending_graph is not None:
            self._apply_graph_spec(self._pending_graph)
        self._plot_headers = tuple(c.header for c in specs)

    def _on_plot_choice(self, *_args) -> None:
        # The scatter keeps a user zoom across a colour or size change and drops
        # it when an axis or its scale changes, since the old view is in old units.
        self._pending_graph = None
        self._draw(self.views)
        self._update_selection_mark()

    def _plot_columns(self) -> tuple[_Column, _Column, _Column]:
        specs = self._specs()
        by_header = {c.header: c for c in specs}
        by_menu = {c.menu: c for c in specs}
        fallback = specs

        def pick(combo, default_menu):
            data = combo.currentData()
            return (by_header.get(data)
                    or by_menu.get(data.split(" (", 1)[0] if isinstance(data, str) else "")
                    or by_menu.get(default_menu)
                    or fallback[-1])

        return (pick(self.x_combo, "Late variation delay"), pick(self.y_combo, "Energy"),
                pick(self.color_combo, "Stages"))

    def _size_column(self) -> _Column | None:
        """The chosen size column, or None when Size is Nothing (uniform dots)."""
        data = self.size_combo.currentData()
        if data == _SIZE_NOTHING:
            return None
        specs = self._specs()
        by_header = {c.header: c for c in specs}
        by_menu = {c.menu: c for c in specs}
        return (by_header.get(data)
                or by_menu.get(data.split(" (", 1)[0] if isinstance(data, str) else "")
                or by_menu.get("Area")
                or specs[0])

    def _symbol_column(self) -> _Column | None:
        """The chosen symbol column, or None when Symbol is Nothing."""
        data = self.symbol_combo.currentData()
        if not data or data == _SYMBOL_NOTHING:
            return None
        specs = self._specs()
        by_header = {c.header: c for c in specs}
        by_menu = {c.menu: c for c in specs}
        col = (by_header.get(data)
               or by_menu.get(data.split(" (", 1)[0] if isinstance(data, str) else ""))
        return col if (col is not None and (col.plot is None or col.discrete)) else None

    def _on_selection_changed(self) -> None:
        if self._filling:
            return
        self._update_selection_mark()

    def _update_selection_mark(self) -> None:
        """Ring the selected design on the scatter, so row and point agree."""
        view = self.selected_candidate()
        self.apply_selected_button.setEnabled(view is not None)
        self.plot.set_selected(None if view is None else view.identity)

    def _on_point_clicked(self, view: ScoredCandidate) -> None:
        """A click on a dot selects that design's row, keeping the current column."""
        for row in range(self.results.rowCount()):
            item = self.results.item(row, 0)
            candidate = None if item is None else item.data(Qt.ItemDataRole.UserRole)
            if candidate is not None and candidate.identity == view.identity:
                column = max(0, self.results.currentColumn())
                header = self.results.horizontalHeader()
                assert header is not None
                if column and header.isSectionHidden(column):
                    column = 0
                self.results.setCurrentCell(row, column)
                self.results.scrollToItem(self.results.item(row, column))
                return

    def plotted(self) -> list[ScoredCandidate]:
        """The candidates the scatter draws, in the scene's point order."""
        return list(self._points)

    def _axis_categories(
        self, col: _Column, views: Sequence[ScoredCandidate]
    ) -> tuple[str, ...]:
        """Ordered category labels for a non-numeric axis, or () when numeric."""
        if col.plot is not None:
            return ()
        present = {col.text(v) for v in views if col.text(v)}
        if not present:
            return ()
        if col.key == "layer":
            preferred = list(self.tech.stack.names())
        elif col.key == "vth":
            preferred = list(self.tech.catalog.vths())
        elif col.key == "shielded":
            preferred = ["no", "yes"]
        else:
            preferred = []
        ordered = [item for item in preferred if item in present]
        extras = sorted(present - set(ordered))
        return tuple(ordered + extras)

    def _draw(self, views: list[ScoredCandidate]) -> None:
        """Describe the scatter for the current choices and hand it to the plot.

        The plot follows the table's Show filter, so every dot has a row to select.
        A design is drawn when it met its limit and has both plotted values."""
        xcol, ycol, colour = self._plot_columns()
        x_cat = xcol.plot is None
        y_cat = ycol.plot is None
        self.log_x.setEnabled(not x_cat)
        self.log_y.setEnabled(not y_cat)
        log_x = False if x_cat else self.log_x.isChecked()
        log_y = False if y_cat else self.log_y.isChecked()
        reverse_x = self.reverse_x.isChecked()
        reverse_y = self.reverse_y.isChecked()

        def _has_value(col: _Column, v: ScoredCandidate) -> bool:
            return bool(col.text(v)) if col.plot is None else col.plot(v) is not None

        points = [v for v in self._filtered(views) if v.feasible
                  and _has_value(xcol, v) and _has_value(ycol, v)]
        hidden = 0
        if log_x or log_y:
            kept = [v for v in points if (not log_x or xcol.plot(v) > 0)
                    and (not log_y or ycol.plot(v) > 0)]
            hidden, points = len(points) - len(kept), kept
        self._points = points
        x_categories = self._axis_categories(xcol, points)
        y_categories = self._axis_categories(ycol, points)
        if x_categories:
            x_index = {name: i for i, name in enumerate(x_categories)}
            xs = tuple(float(x_index[xcol.text(v)]) for v in points)
        else:
            xs = tuple(float(xcol.plot(v)) for v in points)
        if y_categories:
            y_index = {name: i for i, name in enumerate(y_categories)}
            ys = tuple(float(y_index[ycol.text(v)]) for v in points)
        else:
            ys = tuple(float(ycol.plot(v)) for v in points)
        size_col = self._size_column()
        if size_col is None or size_col.plot is None:
            sizes, sizing = (DOT_PX,) * len(points), None
        else:
            values = [size_col.plot(v) for v in points]
            sizes, sizing = tuple(dot_diameters(values)), size_key(size_col.header, values)
        colours, colour_key = _colour_points(colour, points)
        symbols, symbol_key = _symbol_points(self._symbol_column(), points)
        best = self.shown_best
        best_index = None if best is None else next(
            (i for i, v in enumerate(points) if v.identity == best.identity), None)
        both_minimized = (not x_categories and not y_categories
                          and xcol.lower_better and ycol.lower_better
                          and xcol is not ycol)
        front = front_indices(xs, ys) if both_minimized and len(points) > 1 else ()
        if points:
            message = ""
        elif not any(v.feasible for v in views):
            message = "no feasible candidate yet"
        elif hidden:
            message = "no value above zero for the log axis"
        else:
            message = "no feasible candidate under this Show filter"
        self.plot.set_scene(Scene(
            items=tuple(points), keys=tuple(v.identity for v in points), xs=xs, ys=ys,
            colours=colours, sizes=sizes, symbols=symbols,
            x_label=xcol.header, y_label=ycol.header,
            log_x=log_x, log_y=log_y,
            x_categories=x_categories, y_categories=y_categories,
            reverse_x=reverse_x, reverse_y=reverse_y,
            colour_key=colour_key, size_key=sizing,
            symbol_key=symbol_key, best=best_index, front=front, hidden=hidden,
            message=message))

    def _hover_html(self, view: ScoredCandidate) -> str:
        """The hover card for one dot: the plotted pair first, then the rest."""
        xcol, ycol, _ = self._plot_columns()
        is_best = (self.shown_best is not None
                   and view.identity == self.shown_best.identity)
        return hover_card(
            view, self._scoring_problem(), is_best,
            (xcol.menu, ycol.menu),
            end_load_name=self._resolved_end_load_name(view.route.vth),
        ).html()

    def _apply_row(self, row: int, column: int) -> None:
        item = self.results.item(row, column) or self.results.item(row, 0)
        candidate = None if item is None else item.data(Qt.ItemDataRole.UserRole)
        if candidate is not None:
            self._apply(candidate)

    def apply_best(self) -> None:
        best = self.shown_best
        if best is None:
            self.status_label.setText("no best design to solve")
            return
        self._apply(best.row)

    def apply_selected(self) -> None:
        view = self.selected_candidate()
        if view is None:
            self.status_label.setText("select a candidate first")
            return
        self._apply(view.row)

    def _apply(self, candidate: CandidateRow) -> None:
        try:
            # The candidate's own result rides along: Solve best/selected
            # presents it from the cache instead of re-solving the route.
            self.main.show_route(candidate.route, candidate.max_tran_ns,
                                 result=candidate.result)
        except RouteError as exc:
            self.status_label.setText(f"error: {gui_error_text(str(exc))}")
            return
        self.main.main_tabs.setCurrentIndex(0)

    # -- files ---------------------------------------------------------------------

    def _refresh_save_now(self) -> None:
        enabled = self.current_path is not None
        self.save_now_button.setEnabled(enabled)
        self.save_now_button.setToolTip(
            f"Save to {self.current_path}" if enabled
            else "Load a file or use Save as first")

    def _set_current_path(self, path) -> None:
        self.current_path = Path(path).resolve() if path is not None else None
        self._refresh_save_now()
        self.main._study_path_changed("optimize", self.current_path)

    def save_to(self, path) -> None:
        problem = self.problem()
        # Preserve the starting objective for replay. A new or edited draft
        # carries its own weights and any schedule explicitly loaded with it.
        if (self._weight_history_owned and self._weight_changes and self._problem is not None
                and _study_inputs(problem) == _study_inputs(self._problem)
                and (
                    (problem.expression is not None
                     and problem.expression in (self._problem.expression, self._run_expression))
                    or (problem.expression is None and self._problem.expression is None
                        and problem.weights in (_weights_for_sliders(self._problem.weights),
                                                _weights_for_sliders(self._run_weights or {})))
                )):
            problem = _objective_for_sliders(replace(
                problem,
                weights=self._problem.weights,
                expression=self._problem.expression,
                weight_changes=tuple(self._weight_changes),
            ))
        Path(path).write_text(dump_problem(problem))

    def load_from(self, path) -> None:
        problem = load_problem(Path(path))
        check_problem(problem, self.tech)
        self.set_problem(problem)

    # -- session resume ------------------------------------------------------------

    def capture_state(self) -> dict:
        """Snapshot setup controls, evaluated candidates, filters, sort and plot state."""
        from longhaul.gui.state import (
            candidate_row_to_json,
            column_filter_to_json,
            optimize_result_to_json,
            weight_change_to_json,
        )

        setup_toml: str | None = None
        try:
            setup_toml = dump_problem(self.problem())
        except (PlanError, RouteError):
            setup_toml = None

        selected_index: int | None = None
        selected = self.selected_candidate()
        if selected is not None:
            for idx, row in enumerate(self.rows):
                if row is selected.row or row.identity == selected.identity:
                    selected_index = idx
                    break

        run_data = None
        if self._problem is not None and (self.rows or self.result is not None):
            run_data = {
                "problem_toml": dump_problem(self._problem),
                "weights": (dict(self._run_weights)
                            if self._run_weights is not None else None),
                "expression": self._run_expression,
                "weight_changes": [weight_change_to_json(change)
                                   for change in self._weight_changes],
                # Whether the draft controls still describe this run, so a
                # resumed Save applies the run's history only to its own study.
                "history_owned": bool(self._weight_history_owned),
                "rows": [candidate_row_to_json(row) for row in self.rows],
                "refs": dict(self._refs),
                "result": (optimize_result_to_json(self.result, self.rows)
                           if self.result is not None else None),
                "log_path": str(self._log_path) if self._log_path is not None else None,
                "status_text": self.status_label.text(),
                "run_text": self.run_label.text(),
            }

        return {
            "current_path": str(self.current_path) if self.current_path is not None else None,
            "setup_problem_toml": setup_toml,
            "sigma": self.sigma(),
            "run": run_data,
            "ui": {
                "filter_mode": self.filter_combo.currentText(),
                "column_filters": {
                    header: column_filter_to_json(cf)
                    for header, cf in self._column_filters.items()
                },
                "plot": {
                    "x": self.x_combo.currentData(),
                    "y": self.y_combo.currentData(),
                    "color": self.color_combo.currentData(),
                    "size": self.size_combo.currentData(),
                    "symbol": self.symbol_combo.currentData(),
                    "log_x": self.log_x.isChecked(),
                    "log_y": self.log_y.isChecked(),
                    "reverse_x": self.reverse_x.isChecked(),
                    "reverse_y": self.reverse_y.isChecked(),
                },
                "sort": {
                    "user_sorted": self._user_sorted,
                    "section": self._sort_section,
                    "order": ("desc"
                              if self._sort_order == Qt.SortOrder.DescendingOrder
                              else "asc"),
                },
                "selected_index": selected_index,
            },
        }

    def restore_state(self, data: dict, *, restore_run: bool = True) -> None:
        """Restore setup controls, evaluated results, filters, sort and plot state."""
        if not isinstance(data, dict):
            return
        import tomllib

        from longhaul.gui.state import (
            candidate_row_from_json,
            column_filter_from_json,
            optimize_result_from_json,
            weight_change_from_json,
            weight_values_from_json,
        )
        from longhaul.optimize_spec import parse_problem

        setup_toml = data.get("setup_problem_toml")
        if isinstance(setup_toml, str) and setup_toml:
            try:
                problem = parse_problem(tomllib.loads(setup_toml))
                check_problem(problem, self.tech)
                self.set_problem(problem)
            except (
                tomllib.TOMLDecodeError,
                ConfigError,
                PlanError,
                RouteError,
                ValueError,
                TypeError,
            ) as exc:
                logger("gui").warning("ignoring invalid optimize setup state: %s", exc)

        sigma_val = data.get("sigma")
        if sigma_val is not None:
            try:
                if isinstance(sigma_val, bool):
                    raise TypeError(f"sigma must be numeric, got {sigma_val!r}")
                sigma_float = float(sigma_val)
                if not math.isfinite(sigma_float):
                    raise ValueError(f"sigma must be finite, got {sigma_float!r}")
            except (TypeError, ValueError) as exc:
                logger("gui").warning("ignoring invalid optimize sigma state: %s", exc)
            else:
                self._set_sigma(sigma_float)

        raw_path = data.get("current_path")
        if isinstance(raw_path, str) and raw_path:
            self._set_current_path(Path(raw_path))

        ui = data.get("ui")
        if not isinstance(ui, dict):
            if ui is not None:
                logger("gui").warning("ignoring invalid optimize UI state: %r", ui)
            ui = {}

        run_data = data.get("run")
        if restore_run and isinstance(run_data, dict) and isinstance(run_data.get("problem_toml"), str):
            try:
                problem = parse_problem(tomllib.loads(run_data["problem_toml"]))
                check_problem(problem, self.tech)

                rows_raw = run_data.get("rows", ())
                if not isinstance(rows_raw, (list, tuple)) or not all(
                    isinstance(r, dict) for r in rows_raw
                ):
                    raise TypeError("optimize rows must be a list or tuple of dicts")
                for r in rows_raw:
                    if not isinstance(r.get("route"), dict):
                        raise TypeError("optimize row route must be a dict")
                rows = [candidate_row_from_json(r) for r in rows_raw]
                if rows and all(row.finish_order > 0 for row in rows):
                    rows.sort(key=lambda row: row.finish_order)

                refs_raw = run_data.get("refs")
                if refs_raw is None:
                    refs_raw = {}
                if not isinstance(refs_raw, dict):
                    raise TypeError("optimize refs must be a dict")
                refs = {str(k): float(v) for k, v in refs_raw.items()}

                max_wave = max((r.wave for r in rows), default=0)
                simulated_total = sum(r.simulated for r in rows)

                raw_result = run_data.get("result")
                if isinstance(raw_result, dict) and raw_result.get("refs") is not None and not isinstance(
                    raw_result.get("refs"), dict
                ):
                    raise TypeError("optimize result refs must be a dict")
                result = (optimize_result_from_json(raw_result, rows)
                          if isinstance(raw_result, dict) else None)

                raw_log = run_data.get("log_path")
                if raw_log is not None and not isinstance(raw_log, str):
                    raise TypeError("optimize log_path must be a string or None")
                log_path = Path(raw_log) if isinstance(raw_log, str) and raw_log else None

                raw_filters = ui.get("column_filters")
                if raw_filters is not None and not isinstance(raw_filters, dict):
                    raise TypeError("optimize column_filters must be a dict")
                restored_filters = {}
                for header, raw_filter in (raw_filters or {}).items():
                    if isinstance(raw_filter, dict):
                        parsed = column_filter_from_json(raw_filter)
                        if parsed is not None:
                            restored_filters[str(header)] = parsed

                raw_sort = ui.get("sort")
                if raw_sort is not None and not isinstance(raw_sort, dict):
                    raise TypeError("optimize sort state must be a dict")
                sort_info = raw_sort or {}
                user_sorted = bool(sort_info.get("user_sorted"))
                sort_section: int | None = None
                sort_order: Qt.SortOrder | None = None
                if user_sorted:
                    raw_section = sort_info.get("section", 0)
                    if isinstance(raw_section, bool) or not isinstance(raw_section, int):
                        raise TypeError(f"optimize sort section must be an int, got {raw_section!r}")
                    sort_section = int(raw_section)
                    sort_order = (
                        Qt.SortOrder.DescendingOrder
                        if sort_info.get("order") == "desc"
                        else Qt.SortOrder.AscendingOrder
                    )

                raw_plot = ui.get("plot")
                if raw_plot is not None and not isinstance(raw_plot, dict):
                    raise TypeError("optimize plot state must be a dict")
                plot_info = raw_plot or {}

                # All run weight metadata is parsed before any tab state moves,
                # so one bad value drops the saved run instead of half applying
                # it or escaping the resume path.
                raw_changes = run_data.get("weight_changes")
                if raw_changes is None:
                    changes = tuple(problem.weight_changes)
                elif isinstance(raw_changes, (list, tuple)):
                    changes = tuple(weight_change_from_json(item)
                                    for item in raw_changes)
                else:
                    raise TypeError("optimize weight_changes must be a list or tuple")
                # Replay recorded changes from the initial weights: each change
                # replaces the objective weights in force, the last one winning.
                replay_weights = dict(problem.weights)
                replay_expr = problem.expression
                for change in changes:
                    if change.expression is not None:
                        replay_expr = change.expression
                        replay_weights = {m: 0.0 for m in METRICS}
                    else:
                        replay_expr = None
                        replay_weights = dict(change.weights)
                raw_expr = run_data.get("expression")
                if raw_expr is not None:
                    replay_expr = compile_expression(str(raw_expr)).source
                    replay_weights = {m: 0.0 for m in METRICS}
                else:
                    raw_weights = run_data.get("weights")
                    if raw_weights is not None:
                        if not isinstance(raw_weights, dict):
                            raise TypeError("optimize weights must be a dict")
                        parsed_weights = weight_values_from_json(
                            raw_weights, "optimize.weights")
                        if parsed_weights:
                            replay_weights = parsed_weights
                            replay_expr = None
            except (
                tomllib.TOMLDecodeError,
                ConfigError,
                PlanError,
                RouteError,
                ValueError,
                KeyError,
                TypeError,
            ) as exc:
                logger("gui").warning("ignoring invalid optimize run state: %s", exc)
                return

            self._problem = problem
            # Only an explicit True owns the history: a snapshot without the
            # field (or with any other value) never applies the old run's
            # weights to the loaded study.
            self._weight_history_owned = run_data.get("history_owned") is True
            self._weight_changes = list(changes)
            self._run_weights = replay_weights
            self._run_expression = replay_expr
            self._live_weights = None
            self._weight_notice = None
            self.rows = rows
            self._refs = refs
            self._max_wave = max_wave
            self._simulated_total = simulated_total
            self.result = result
            self._log_path = log_path
            self._update_weight_shares()
            self._update_weight_apply_button()
            if self._log_path is not None and self._log_path.is_file():
                self.log_label.setToolTip("")
                self.log_label.setText(format_log_link(self._log_path))
                self.log_label.setVisible(True)

            filter_mode = ui.get("filter_mode")
            if isinstance(filter_mode, str) and self.filter_combo.findText(filter_mode) >= 0:
                self.filter_combo.blockSignals(True)
                self.filter_combo.setCurrentText(filter_mode)
                self.filter_combo.blockSignals(False)

            self._column_filters = restored_filters

            if user_sorted and sort_section is not None and sort_order is not None:
                self._user_sorted = True
                self._sort_section = sort_section
                self._sort_order = sort_order

            self._refresh(resize_columns=True)

            for combo, key in ((self.x_combo, "x"), (self.y_combo, "y"),
                               (self.color_combo, "color"), (self.size_combo, "size"),
                               (self.symbol_combo, "symbol")):
                value = plot_info.get(key)
                if value is not None:
                    idx = combo.findData(value)
                    if idx >= 0:
                        combo.blockSignals(True)
                        combo.setCurrentIndex(idx)
                        combo.blockSignals(False)
            for box, key in (
                (self.log_x, "log_x"),
                (self.log_y, "log_y"),
                (self.reverse_x, "reverse_x"),
                (self.reverse_y, "reverse_y"),
            ):
                if key in plot_info:
                    box.blockSignals(True)
                    box.setChecked(bool(plot_info[key]))
                    box.blockSignals(False)
            self._draw(self.views)
            self.plot.fit()

            if self.result is None:
                status_text = run_data.get("status_text")
                if isinstance(status_text, str):
                    if gui_format.is_unfinished_status(status_text):
                        status_text = (
                            f"interrupted run recovered: "
                            f"{gui_format.count_noun(len(self.rows), 'point')} kept"
                        )
                    self.status_label.setText(status_text)
                run_text = run_data.get("run_text")
                if isinstance(run_text, str):
                    if run_text.startswith("running "):
                        run_text = f"run {problem.name!r}: interrupted (recovered)"
                    self._set_run_label(run_text)

            sel_idx = ui.get("selected_index")
            if (
                isinstance(sel_idx, int)
                and not isinstance(sel_idx, bool)
                and 0 <= sel_idx < len(self.rows)
            ):
                target_id = self.rows[sel_idx].identity
                for row in range(self.results.rowCount()):
                    item = self.results.item(row, 0)
                    cand = None if item is None else item.data(Qt.ItemDataRole.UserRole)
                    if cand is not None and cand.identity == target_id:
                        self.results.setCurrentCell(row, 0)
                        break

    def save_now(self) -> None:
        if self.current_path is None:
            return
        if not self._commit_length():
            return
        try:
            self.save_to(self.current_path)
        except (PlanError, OSError) as exc:
            self.status_label.setText(f"error: {gui_error_text(str(exc))}")
            return
        self.status_label.setText(f"Saved {self.current_path}")

    def _save_dialog(self) -> None:
        path, _ = QFileDialog.getSaveFileName(self, "Save problem", "optimize.toml",
                                              "Optimizer files (*.toml)")
        if not path or not self._commit_length():
            return
        try:
            self.save_to(path)
        except (PlanError, OSError) as exc:
            self.status_label.setText(f"error: {gui_error_text(str(exc))}")
            return
        self._set_current_path(path)
        self.status_label.setText(f"Saved {self.current_path}")

    def _load_dialog(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Load problem", "optimize.toml",
                                              "Optimizer files (*.toml)")
        if not path:
            return
        try:
            self.load_from(path)
        except (PlanError, RouteError, OSError) as exc:
            self.status_label.setText(f"error: {gui_error_text(str(exc))}")
            return
        self._set_current_path(path)


class _FrozenRankFilter(QObject):
    """Keep the frozen Rank overlay aligned whenever `results` resizes or lays out."""

    def __init__(self, tab: OptimizeTab) -> None:
        super().__init__(tab)
        self._tab = tab

    def eventFilter(self, _obj, event) -> bool:
        if event is not None and event.type() in (
            QEvent.Type.Resize,
            QEvent.Type.Show,
            QEvent.Type.StyleChange,
        ):
            self._tab._sync_frozen_rank_geometry()
        return False


class _ResultItem(QTableWidgetItem):
    """A cell that sorts by the number behind its text, not the text itself.

    A plain QTableWidgetItem on a Delay column compares "1174.1" and "687.8" as
    strings, so 687.8 sorts after 1174.1. The sort key is the parsed value."""

    def __init__(self, shown: str, sort_value):
        super().__init__(shown)
        self._sort_value = sort_value

    def __lt__(self, other) -> bool:
        a = self._sort_value
        b = getattr(other, "_sort_value", None)
        if a is None and b is None:  # a text column: compare what is shown
            return self.text() < other.text()
        # A missing value sorts after every real one.
        if a is None or b is None:
            return a is not None and b is None
        try:
            return a < b
        except TypeError:  # mixed types in one column: fall back to the text
            return self.text() < other.text()


LOCKED_LINE_CHARS = 54  # the hover card wraps its locked parameters at about this width


@dataclass(frozen=True)
class HoverCard:
    """What the scatter's hover card says about one design.

    The plotted pair comes first, so the card answers "what is this dot" before
    anything else; then the other measurements and the searched knobs; then the
    locked parameters, small, because they are the same for every dot."""

    title: str
    tags: tuple[str, ...]
    plotted: tuple[tuple[str, str], ...]
    details: tuple[tuple[str, str], ...]
    locked: tuple[tuple[str, str], ...]
    rejections: tuple[str, ...]

    def text(self) -> str:
        """The card as plain lines: one parameter per line, locked ones marked."""
        lines = [" ".join((self.title, *self.tags))]
        lines += [f"{label} {value}" for label, value in self.plotted + self.details]
        lines += [f"{label} {value} (locked)" for label, value in self.locked]
        if self.rejections:
            lines.append("rejected: " + "; ".join(self.rejections))
        return "\n".join(lines)

    def html(self) -> str:
        """The card as Qt rich text: a title, two tables and a small locked line."""
        e = html.escape
        plot = current_theme().plot
        muted, accent = plot.muted, plot.accent
        tags = "".join(f"&nbsp;&nbsp;<span style='color:{accent}'>{e(t)}</span>"
                       for t in self.tags)
        parts = [f"<div style='font-weight:600'>{e(self.title)}{tags}</div>"]

        def table(rows: list[str]) -> str:
            return ("<table cellspacing='0' cellpadding='1' style='margin-top:4px'>"
                    + "".join(rows) + "</table>")

        def cell(label: str, value: str, strong: bool = False) -> str:
            weight = "font-weight:600;" if strong else ""
            return (f"<td style='color:{muted}; padding-right:6px'>{e(label)}</td>"
                    f"<td style='{weight} padding-right:14px'>{e(value)}</td>")

        if self.plotted:
            parts.append(table([f"<tr>{cell(label, value, True)}</tr>"
                                for label, value in self.plotted]))
        if self.details:
            pairs = list(self.details)
            parts.append(table([
                "<tr>" + "".join(cell(label, value) for label, value in pairs[i:i + 2])
                + "</tr>" for i in range(0, len(pairs), 2)]))
        if self.locked:
            lines = _wrap_items([f"{label} {value}" for label, value in self.locked],
                                LOCKED_LINE_CHARS)
            parts.append(f"<div style='color:{muted}; font-size:8pt; margin-top:5px'>"
                         "Locked: " + "<br>".join(e(line) for line in lines) + "</div>")
        if self.rejections:
            parts.append(f"<div style='color:{plot.failed}; margin-top:4px'>"
                         f"rejected: {e('; '.join(self.rejections))}</div>")
        return "".join(parts)


def hover_card(view: ScoredCandidate, problem, is_best: bool,
               plotted: tuple[str, ...] = (), *,
               end_load_name: str | None = None) -> HoverCard:
    """The hover card for one design, with the axes named in `plotted` (menu
    names, such as "Energy") first.

    Values use the units the rest of the tool shows. A searched knob sits with the
    measurements; a locked one goes to the locked line, so the reader knows why it
    never varies. The tested transition limit is always named, because the same
    route at another limit is another design."""
    r = view.route
    free = set(problem.free_knobs) if problem is not None else set()
    base = view.delay_worst_s if view.delay_base_s is None else view.delay_base_s
    per_mm = _delay_per_mm(view)
    delay_per_mm_unit, _ = gui_format.delay_per_mm_column_unit()
    delay_per_mm_decimals = 3 if delay_per_mm_unit == "ns/mm" else 1
    ir_drop = getattr(view, "ir_drop_pct", None)
    measured = [
        ("Late variation delay", _shown(view.delay_late_s, "delay")),
        ("IR drop", "n/a %" if ir_drop is None else f"{ir_drop:.2f} %"),
        ("Base delay", _shown(base, "delay")),
        ("Window", _shown(view.window_s, "window")),
        ("Early sigma", _shown(view.sigma_early_s, "delay")),
        ("Late sigma", _shown(view.sigma_late_s, "delay")),
        ("Worst transition", _shown(getattr(view, "worst_tran_s", None), "worst_tran")),
        ("Delay / length",
         f"n/a {delay_per_mm_unit}" if per_mm is None
         else f"{per_mm:.{delay_per_mm_decimals}f} {delay_per_mm_unit}"),
        ("Energy", _shown(view.energy_cycle_j, "energy")),
        ("Area", _shown(view.area_um2, "area")),
        ("Signal pitch", ("n/a µm/bit"
                          if view.metric("um_per_bit") is None
                          else f"{view.metric('um_per_bit'):.4g} µm/bit")),
        ("Tracks / bit", ("n/a" if _tracks_per_bit(view) is None
                          else str(_tracks_per_bit(view)))),
        ("Stages", f"{view.n_stages}"
         + ("" if view.polarity_fix is None else f" ({view.polarity_fix})")),
        ("Objective", score_text(view.score)),
    ]
    knobs = [
        ("layer", setting_label("layer"), r.layer),
        ("drive", setting_label("drive"), str(r.drive)),
        ("width_factor", setting_label("width_factor"),
         gui_format.format_multiplier(r.width_factor)),
        ("max_tran_ns", setting_label("max_tran_ns"),
         gui_format.format_limit_ns(view.max_tran_ns * 1e-9)),
        ("vth", setting_label("vth"), r.vth),
        ("family", setting_label("family"), r.family),
        ("spacing_factor", setting_label("spacing_factor"),
         gui_format.format_multiplier(r.spacing_factor)),
        ("shielded", setting_label("shielded"), "yes" if r.shielded else "no"),
    ]
    below_desc = (r.below_layer if r.below_layer == "FOX"
                  else f"{r.below_layer} ({r.below_density:g}, ×{format_value(r.below_scale)})")
    above_desc = ("None" if r.above_layer == "none"
                  else f"{r.above_layer} ({r.above_density:g}, ×{format_value(r.above_scale)})")
    fixed = [
        ("Below / above", f"{below_desc} / {above_desc}"),
        (setting_label("predriver"), r.predriver or "default"),
        ("End load", end_load_name or "on"),
        (setting_label("via_cuts"), f"{r.via_cuts}"),
        (setting_label("supply_pin_ohms"), f"{r.supply_pin_ohms:g} Ω"),
        (setting_label("length_um"), gui_format.format_route_length(r.length_um)),
    ]
    if r.vdd_boost_pct != 0:
        fixed.append((setting_label("vdd_boost_pct"),
                      f"{r.vdd_boost_pct:g}%"))
    if r.decap_count > 0:
        fixed.append((setting_label("decap_cell"), r.decap_cell or "auto"))
        fixed.append((setting_label("decap_count"), f"{r.decap_count}"))
        fixed.append((setting_label("decap_pin_ohms"), f"{r.decap_pin_ohms:g} Ω"))
    live = measured + [(label, value) for knob, label, value in knobs if knob in free]
    locked = [(label, value) for knob, label, value in knobs if knob not in free] + fixed
    by_label = dict(live)
    first = tuple(dict.fromkeys(name for name in plotted if name in by_label))
    tags = (("\u2605 best",) if is_best else ()) + (("Pareto",) if view.pareto else ())
    return HoverCard(
        title=f"{r.layer} \u00b7 {r.family}_{r.drive}",
        tags=tags,
        plotted=tuple((name, by_label[name]) for name in first),
        details=tuple((label, value) for label, value in live if label not in first),
        locked=tuple(locked),
        rejections=tuple(view.rejections))


def _wrap_items(items: list[str], width: int) -> list[str]:
    """Join items with " \u00b7 " into lines of about `width` characters."""
    lines: list[str] = []
    for item in items:
        if lines and len(lines[-1]) + 3 + len(item) <= width:
            lines[-1] += " \u00b7 " + item
        else:
            lines.append(item)
    return lines


def _category_key(text) -> tuple[float, str]:
    """Legend order: numeric labels by value (3 before 12), the rest by name."""
    try:
        return (float(text), str(text))
    except (TypeError, ValueError):
        return (math.inf, str(text))


def _colour_points(colour: _Column, points: list[ScoredCandidate]):
    """Each point's colour and the key that explains them.

    A heat column, or a numeric one with more values than the palette has
    colours, gets a continuous scale; anything else gets one colour per value."""
    if not points:
        return (), None
    plot = current_theme().plot
    if colour.plot is not None:
        values = [colour.plot(v) for v in points]
        distinct = {value for value in values if value is not None}
        if colour.heat or len(distinct) > len(plot.series):
            known = [value for value in values if value is not None and math.isfinite(value)]
            if not known:  # e.g. scores before the reference design is in
                return (plot.muted,) * len(points), None
            low, high = min(known), max(known)
            return (tuple(heat_colours(values, low, high)),
                    HeatKey(colour.header, low, high, integer=colour.integer))
    labels = [colour.text(v) for v in points]
    categories = sorted(set(labels), key=_category_key)
    palette = category_colours(categories)
    return (tuple(palette[label] for label in labels),
            CategoryKey(colour.header, tuple((c, palette[c]) for c in categories)))


def _symbol_points(symbol_col: _Column | None, points: list[ScoredCandidate]):
    """Each point's marker symbol and the legend explaining them."""
    if symbol_col is None or not points:
        return ("o",) * len(points), None
    labels = [symbol_col.text(v) for v in points]
    categories = sorted(set(labels), key=_category_key)
    mapping, entries = category_symbols(categories)
    return (tuple(mapping[label] for label in labels),
            SymbolKey(symbol_col.header, entries))


def _study_inputs(problem: Problem) -> tuple:
    """What a recorded weight schedule was recorded against: everything that
    steers the search apart from the weights themselves."""
    return (problem.locked, problem.free, problem.max_tran_ns, problem.seed_max,
            problem.sigma, problem.sides, problem.search, problem.explore_fraction)


def _shown(value: float | None, metric: str) -> str:
    """A metric with its unit, through the GUI formatter; n/a stays n/a."""
    units = {"delay": "s", "window": "s", "energy": "J", "area": "um2",
             "um_per_bit": "um/bit", "worst_tran": "s",
             "ir_drop": "%", "tracks_per_bit": "tracks/bit"}
    unit = units[metric]
    if value is None:
        _, display_unit = display(metric, value)
        return f"n/a {gui_format.unit_text(display_unit)}"
    if unit == "s":
        return gui_format.format_time(value)
    if unit == "um/bit":
        return f"{value:.4g} µm/bit"
    if unit == "%":
        return f"{value:.2f}%"
    if unit == "tracks/bit":
        return f"{int(value) if float(value).is_integer() else value:g} tracks/bit"
    return gui_format.format_si(value, unit)
