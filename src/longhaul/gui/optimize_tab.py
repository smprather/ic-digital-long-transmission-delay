"""The Optimize tab: knobs, objective, a batched simulation search, best design."""

from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import mplcursors
from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg
from matplotlib.figure import Figure
from matplotlib.lines import Line2D
from matplotlib.patches import Rectangle
from PyQt6.QtCore import Qt, QThread, QTimer, pyqtSignal
from PyQt6.QtGui import QFont
from PyQt6.QtWidgets import (
    QComboBox,
    QFileDialog,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QTableWidget,
    QTableWidgetItem,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from longhaul.config import Range
from longhaul.errors import (
    Cancelled,
    ConfigError,
    PlanError,
    RouteError,
    SimulationFailed,
)
from longhaul.gui.jobs import OPTIMIZE, Job
from longhaul.gui.widgets import locale_number
from longhaul.model import RouteInputs, default_route
from longhaul.optimize import (
    CandidateRow,
    OptimizeResult,
    Schedule,
    ScoredCandidate,
    display,
    display_text,
    find_view,
    limits_vary,
    score_text,
    scored_view,
    search,
)
from longhaul.optimize_spec import (
    CATEGORICAL,
    FIXED_FIELDS,
    KNOBS,
    KnobRange,
    Problem,
    check_problem,
    dump_problem,
    format_spec,
    format_value,
    load_problem,
    parse_free_spec,
    parse_number,
    parse_value,
    reference_limit,
    resolve_rules,
)
from longhaul.sweep_plot import PALETTE_LIGHT, apply_style, qt_style

LEFT_WIDTH = 470
PLOT_HEIGHT = 300
GREY = "#9aa4b2"
REFRESH_MS = 80  # the most often a burst of waves may rebuild the table and plot
FILTERS = ("Feasible", "Rejected", "Failed", "All")
DOT_MIN_PT2 = 12.0  # the smallest scatter dot, so a tiny design stays visible
DOT_MAX_PT2 = 160.0  # the largest, for the biggest design drawn
RING_EXTRA_PT2 = 42.0  # a Pareto ring encloses its dot
LEGEND_DOT_PT = 5.0  # the legend's dots, one size whatever the dots' areas are
ZOOM_STEP = 1.25  # one wheel notch widens or narrows the view by this factor

RESULT_COLUMNS = ("Layer", "Drive", "Width", "Spacing", "Family", "N",
                  "Delay ps", "Energy pJ", "Area um2", "Objective", "Reason")
REASON_COLUMN = len(RESULT_COLUMNS) - 1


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


class KnobEdit(QWidget):
    """One knob: a Locked value, or a Search grid with an explicit list/range editor.

    The mode is typed rather than implied by the cell's text, so a value that
    happens to contain a colon is still a value. A numeric grid has separate
    editors for a range (min/max/step) and a list, and switching modes clears the
    editor being left so a stale half cannot be read as the current grid.
    """

    changed = pyqtSignal(str)

    def __init__(self, knob: str, default_spec) -> None:
        super().__init__()
        self.knob = knob
        self.numeric = knob not in CATEGORICAL
        self._default_spec = default_spec
        self._sync = False

        self.mode = QComboBox()
        self.mode.addItems(["Locked", "Search"])
        self.locked = QLineEdit()
        self.locked.setMinimumWidth(90)
        self.kind = QComboBox()
        self.kind.addItems(["Range", "List"])
        self.lo = QLineEdit()
        self.hi = QLineEdit()
        self.step = QLineEdit()
        for edit in (self.lo, self.hi, self.step):
            edit.setFixedWidth(56)
        self.values = QLineEdit()
        self.values.setPlaceholderText("a, b, c or all")

        self.range_box = QWidget()
        range_row = QHBoxLayout(self.range_box)
        range_row.setContentsMargins(0, 0, 0, 0)
        for label, edit in (("min", self.lo), ("max", self.hi), ("step", self.step)):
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

        name = QLabel(knob)
        name.setMinimumWidth(108)
        top = QHBoxLayout()
        top.setContentsMargins(0, 0, 0, 0)
        top.addWidget(name)
        top.addWidget(self.mode)
        top.addWidget(self.locked, 1)

        column = QVBoxLayout(self)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(3)
        column.addLayout(top)
        column.addWidget(self.free_box)

        self.mode.currentTextChanged.connect(self._on_mode)
        self.kind.currentTextChanged.connect(self._on_kind)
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
            self.locked.setText(format_value(value))
        finally:
            self._sync = False
        self._show_mode()

    def set_spec(self, spec) -> None:
        """Show a typed free grid (a KnobRange, a tuple or "all")."""
        self._sync = True
        try:
            self.mode.setCurrentText("Search")
            self._apply_spec(spec)
        finally:
            self._sync = False
        self._show_mode()

    def set_spec_text(self, text: str) -> None:
        """Show a grid written in the cells' own syntax."""
        self._sync = True
        try:
            self.mode.setCurrentText("Search")
            self._apply_text(text)
        finally:
            self._sync = False
        self._show_mode()

    def spec_text(self) -> str:
        if self.numeric and self.kind.currentText() == "Range":
            return f"{self.lo.text()}:{self.hi.text()}:{self.step.text()}"
        return self.values.text()

    # -- internals -----------------------------------------------------------------

    def _apply_spec(self, spec) -> None:
        if self.numeric and isinstance(spec, KnobRange):
            self.kind.setCurrentText("Range")
            self.lo.setText(format_value(spec.min))
            self.hi.setText(format_value(spec.max))
            self.step.setText(format_value(spec.step))
        else:
            if self.numeric:
                self.kind.setCurrentText("List")
            self.values.setText(format_spec(spec))

    def _apply_text(self, text: str) -> None:
        if self.numeric:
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
        if not self._sync and name == "Search":
            self._sync = True
            try:
                self._apply_text(self._default_spec(self.knob))
            finally:
                self._sync = False
        self._show_mode()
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
        self.locked.setVisible(not free)
        self.free_box.setVisible(free)
        if not free:
            return
        if not self.numeric:
            self.kind.setVisible(False)
            self.range_box.setVisible(False)
            self.values.setVisible(True)
            return
        self.kind.setVisible(True)
        ranged = self.kind.currentText() == "Range"
        self.range_box.setVisible(ranged)
        self.values.setVisible(not ranged)


class OptimizeWorker(QThread):
    """Run `search` off the GUI thread; emit each candidate as it finishes."""

    row = pyqtSignal(object)
    progress = pyqtSignal(str)

    def __init__(self, search_fn, tech, problem: Problem, job: Job):
        super().__init__()
        self.search_fn = search_fn
        self.tech = tech
        self.problem = problem
        self.job = job
        self.token = job.token
        self.refs: dict[str, float] = {}
        self.result: OptimizeResult | None = None
        self.error: str | None = None

    def run(self) -> None:
        try:
            tech = self.job.technology(self.tech)
            if tech is not self.tech:
                check_problem(self.problem, tech)
            with Schedule(tech, self.problem.jobs) as schedule:
                self.result = self.search_fn(
                    schedule, self.problem, cancel=self.token,
                    on_row=self.row.emit, progress=self.progress.emit, refs=self.refs)
        except Cancelled:
            self.token.cancel()
        except Exception as e:  # noqa: BLE001 - a QThread.run exception is fatal
            known = isinstance(e, (ConfigError, RouteError, PlanError, SimulationFailed))
            self.error = str(e) if known else f"{type(e).__name__}: {e}"


class OptimizeTab(QWidget):
    def __init__(self, tech, main, search_fn=search):
        super().__init__()
        self.tech = tech
        self.main = main
        self.search_fn = search_fn
        self.rows: list[CandidateRow] = []
        self.views: list[ScoredCandidate] = []  # the one scored view every widget reads
        self.result: OptimizeResult | None = None
        self._problem: Problem | None = None
        self._cursors = None  # the scatter hover cursor, replaced on each redraw
        self._leave_cid = None  # the canvas-leave handler, connected once
        self._zoom = None  # the user's wheel zoom, ((x0, x1), (y0, y1)); None fits
        self._fit_limits = None  # the zero-based view of every point, last drawn
        self._pan = None  # (x, y, xlim, ylim) while the middle button is held
        self._zoom_box = None  # the (x, y) pixel anchor of a right-button drag
        self._box_patch = None  # the rubber band that drag draws
        self._artists: dict[object, list[ScoredCandidate]] = {}  # artist -> its candidates
        self._worker: OptimizeWorker | None = None
        self._refs: dict[str, float] = {}
        # The typed problem a file supplied: its seed cap and provenance have no
        # editor, and its geometry is the source of truth for the fixed fields.
        self._study: Problem | None = None
        self._fixed: dict | None = None
        self._defaults: dict = {}
        self._base_source = "the Solve tab"
        self.selection_mark = None  # the ring around the selected candidate
        self._filling = False
        self._user_sorted = False
        self._sort_section = 0
        self._sort_order = Qt.SortOrder.AscendingOrder

        # -- objective -------------------------------------------------------------
        self.weight_delay = self._entry(1.0)
        self.weight_energy = self._entry(0.0)
        self.weight_area = self._entry(0.0)
        self.objective_combo = QComboBox()
        self.objective_combo.addItems(["Minimize delay", "Weighted objective"])
        self.objective_combo.currentTextChanged.connect(self._on_objective_changed)
        self.weighted_box = QWidget()
        weights = QVBoxLayout(self.weighted_box)
        weights.setContentsMargins(0, 0, 0, 0)
        for label, spin in (("delay", self.weight_delay),
                            ("energy", self.weight_energy),
                            ("area", self.weight_area)):
            row = QHBoxLayout()
            row.addWidget(QLabel(label))
            row.addWidget(spin, 1)
            weights.addLayout(row)
        note = QLabel("Each term is divided by the locked base design's value.")
        note.setWordWrap(True)
        weights.addWidget(note)
        self.weighted_box.setVisible(False)
        objective_box = QGroupBox("Objective")
        objective_layout = QVBoxLayout(objective_box)
        goal = QHBoxLayout()
        goal.addWidget(QLabel("Goal"))
        goal.addWidget(self.objective_combo, 1)
        objective_layout.addLayout(goal)
        objective_layout.addWidget(self.weighted_box)

        # -- constraints -----------------------------------------------------------
        self.cap_energy = self._entry(0.0)
        self.cap_area = self._entry(0.0)
        constraint_box = QGroupBox("Constraints (optional caps; 0 = none)")
        constraints = QVBoxLayout(constraint_box)
        for label, spin in (("energy (pJ)", self.cap_energy), ("area (um2)", self.cap_area)):
            row = QHBoxLayout()
            row.addWidget(QLabel(label))
            row.addWidget(spin, 1)
            constraints.addLayout(row)

        # -- knobs -----------------------------------------------------------------
        self.knobs: dict[str, KnobEdit] = {}
        knob_box = QGroupBox("Knobs (Locked = one value; Search = a grid)")
        knob_layout = QVBoxLayout(knob_box)
        for name in KNOBS:
            row = KnobEdit(name, self._default_spec)
            self.knobs[name] = row
            knob_layout.addWidget(row)
        tip = QLabel("Search accepts all, a comma list, or min:max:step.")
        tip.setWordWrap(True)
        knob_layout.addWidget(tip)

        # -- fixed geometry --------------------------------------------------------
        # Anchored fields can be set but never searched. The plane rules follow
        # the candidate layer (FOX/none at the stack's ends); a concrete layer
        # bounds the layer grid.
        self.length_edit = self._entry(5000.0)
        self.plane_combo = QComboBox()
        self.plane_combo.addItems(("FOX", "one_below", *tech.stack.names()))
        self.over_combo = QComboBox()
        self.over_combo.addItems(("none", "one_above", *tech.stack.names()))
        fixed_box = QGroupBox("Fixed geometry (set once, never searched)")
        fixed_layout = QVBoxLayout(fixed_box)
        for label, widget in (("length (um)", self.length_edit),
                              ("ground plane", self.plane_combo),
                              ("over layer", self.over_combo)):
            row = QHBoxLayout()
            row.addWidget(QLabel(label))
            row.addWidget(widget, 1)
            fixed_layout.addLayout(row)
        self.length_edit.editingFinished.connect(self._on_length_edited)
        self.plane_combo.currentTextChanged.connect(
            lambda text: self._set_fixed("ground_plane", text))
        self.over_combo.currentTextChanged.connect(
            lambda text: self._set_fixed("over_layer", text))

        # -- search ----------------------------------------------------------------
        self.name_edit = QLineEdit("optimize")
        self.budget = self._entry(400)
        self.jobs = self._entry("")
        self.jobs.setPlaceholderText(f"Auto ({max(1, getattr(tech, 'workers', 1) // 2)})")
        self.tol = self._entry(0.1)
        self.restarts = self._entry(1)
        self.tuning_button = QToolButton()
        self.tuning_button.setText("Search tuning")
        self.tuning_button.setCheckable(True)
        self.tuning_button.setArrowType(Qt.ArrowType.RightArrow)
        self.tuning_button.setToolButtonStyle(
            Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.tuning_button.toggled.connect(self._on_tuning_toggled)
        self.search_box = QWidget()
        tuning_layout = QVBoxLayout(self.search_box)
        tuning_layout.setContentsMargins(0, 0, 0, 0)
        for label, widget in (("candidates in flight", self.jobs),
                              ("improvement (%)", self.tol), ("restarts", self.restarts)):
            row = QHBoxLayout()
            row.addWidget(QLabel(label))
            row.addWidget(widget, 1)
            tuning_layout.addLayout(row)
        self.search_box.setVisible(False)
        search_box = QGroupBox("Search")
        search_layout = QVBoxLayout(search_box)
        for label, widget in (("name", self.name_edit), ("budget (new probes)", self.budget)):
            row = QHBoxLayout()
            row.addWidget(QLabel(label))
            row.addWidget(widget, 1)
            search_layout.addLayout(row)
        search_layout.addWidget(self.tuning_button)
        search_layout.addWidget(self.search_box)

        # -- buttons and status ----------------------------------------------------
        self.run_button = QPushButton("Run")
        self.cancel_button = QPushButton("Cancel")
        self.copy_button = QPushButton("Use Solve route")
        self.apply_button = QPushButton("Apply best")
        self.apply_selected_button = QPushButton("Apply selected")
        self.save_button = QPushButton("Save...")
        self.load_button = QPushButton("Load...")
        self.cancel_button.setEnabled(False)
        self.apply_button.setEnabled(False)
        self.apply_selected_button.setEnabled(False)
        self.copy_button.clicked.connect(self.copy_from_main)
        self.run_button.clicked.connect(self.run)
        self.cancel_button.clicked.connect(self.cancel)
        self.apply_button.clicked.connect(self.apply_best)
        self.apply_selected_button.clicked.connect(self.apply_selected)
        self.save_button.clicked.connect(self._save_dialog)
        self.load_button.clicked.connect(self._load_dialog)
        self.progress_label = QLabel("")
        self.progress_label.setWordWrap(True)
        self.status_label = self.progress_label  # the name the earlier views used

        self.base_label = QLabel("")
        self.base_label.setWordWrap(True)

        controls = QWidget()
        left = QVBoxLayout(controls)
        left.setSpacing(8)
        left.addWidget(objective_box)
        left.addWidget(constraint_box)
        left.addWidget(knob_box)
        left.addWidget(fixed_box)
        left.addWidget(search_box)
        files = QHBoxLayout()
        files.addWidget(self.save_button)
        files.addWidget(self.load_button)
        left.addLayout(files)
        left.addStretch(1)
        self.settings_scroll = QScrollArea()
        self.settings_scroll.setWidget(controls)
        self.settings_scroll.setWidgetResizable(True)
        self.settings_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.settings_scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        left_column = QWidget()
        left_column.setFixedWidth(LEFT_WIDTH)
        left_layout = QVBoxLayout(left_column)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.addWidget(self.base_label)
        left_layout.addWidget(self.copy_button)
        left_layout.addWidget(self.settings_scroll, 1)
        left_layout.addWidget(self.progress_label)
        actions = QHBoxLayout()
        actions.addWidget(self.run_button)
        actions.addWidget(self.cancel_button)
        left_layout.addLayout(actions)

        # -- results ---------------------------------------------------------------
        self.summary_label = QLabel("Free the knobs to search, then Run.")
        self.summary_label.setWordWrap(True)
        self.run_label = QLabel("")
        self.run_label.setWordWrap(True)
        self.filter_combo = QComboBox()
        self.filter_combo.addItems(FILTERS)
        self.filter_combo.currentTextChanged.connect(self._refresh)
        self.results = QTableWidget(0, len(RESULT_COLUMNS))
        self.results.setHorizontalHeaderLabels(RESULT_COLUMNS)
        self.results.verticalHeader().setVisible(False)
        self.results.setSortingEnabled(True)
        self.results.horizontalHeader().setSectionResizeMode(
            QHeaderView.ResizeMode.ResizeToContents)
        self.results.horizontalHeader().sortIndicatorChanged.connect(
            self._on_sort_indicator)
        self.results.cellDoubleClicked.connect(self._apply_row)
        self.results.itemSelectionChanged.connect(self._on_selection_changed)
        self.figure = Figure(figsize=(8, 3.0), tight_layout=True)
        self.canvas = FigureCanvasQTAgg(self.figure)
        self.canvas.setMinimumHeight(PLOT_HEIGHT)
        self.canvas.setSizePolicy(QSizePolicy.Policy.Expanding,
                                  QSizePolicy.Policy.Expanding)
        self.canvas.setToolTip("Scroll to zoom; middle-drag to pan; right-drag for a "
                               "zoom box; f or double-click to fit")
        self.canvas.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        for signal, handler in (
                ("scroll_event", self._on_scroll),
                ("button_press_event", self._on_plot_press),
                ("motion_notify_event", self._on_plot_motion),
                ("button_release_event", self._on_plot_release),
                ("key_press_event", self._on_plot_key)):
            self.canvas.mpl_connect(signal, handler)
        result_actions = QHBoxLayout()
        result_actions.addWidget(QLabel("Show:"))
        result_actions.addWidget(self.filter_combo)
        result_actions.addStretch(1)
        result_actions.addWidget(self.apply_selected_button)
        result_actions.addWidget(self.apply_button)
        right = QWidget()
        right_layout = QVBoxLayout(right)
        right_layout.addWidget(self.run_label)
        right_layout.addWidget(self.summary_label)
        right_layout.addLayout(result_actions)
        right_layout.addWidget(self.results, 3)
        right_layout.addWidget(self.canvas, 2)

        column = QHBoxLayout(self)
        column.setContentsMargins(0, 0, 0, 0)
        column.addWidget(left_column)
        column.addWidget(right, 1)
        self._refresh_timer = QTimer(self)
        self._refresh_timer.setSingleShot(True)
        self._refresh_timer.setInterval(REFRESH_MS)
        self._refresh_timer.timeout.connect(self._refresh)
        self._refresh()

    # -- construction helpers -------------------------------------------------------

    @staticmethod
    def _entry(value: float | str) -> QLineEdit:
        """An exact numeric entry: the text keeps every digit of the value."""
        box = QLineEdit(format_value(value))
        box.setMaximumWidth(140)
        return box

    def _default_spec(self, knob: str) -> str:
        """The grid a knob starts with when it is switched to Search."""
        return _grid_default(knob, self._base_route(), self.tech.cfg, self.main)

    def _set_cell(self, knob: str, text: str) -> None:
        """The text form the tests and file helpers use, typed into the right editor."""
        row = self.knobs[knob]
        if row.free():
            row.set_spec_text(text)
        else:
            row.locked.setText(text)

    def _free(self, knob: str) -> bool:
        return self.knobs[knob].free()

    def _set_free(self, knob: str, free: bool) -> None:
        self.knobs[knob].set_mode("Search" if free else "Locked")

    def _on_objective_changed(self, text: str) -> None:
        self.weighted_box.setVisible(text == "Weighted objective")

    def _on_tuning_toggled(self, shown: bool) -> None:
        self.search_box.setVisible(shown)
        self.tuning_button.setArrowType(
            Qt.ArrowType.DownArrow if shown else Qt.ArrowType.RightArrow)

    def _on_sort_indicator(self, section: int, order: Qt.SortOrder) -> None:
        if self._filling:
            return
        self._user_sorted = True
        self._sort_section = section
        self._sort_order = order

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

    def _on_length_edited(self) -> None:
        try:
            value = parse_number(self.length_edit.text(), "length_um",
                                 number=locale_number)
        except PlanError as exc:
            self.status_label.setText(str(exc))
            return
        self._set_fixed("length_um", value)

    def _sync_fixed_editors(self) -> None:
        """Show the stored fixed geometry; writing it must not look like an edit."""
        fixed = self._fixed_fields()
        widgets = (self.length_edit, self.plane_combo, self.over_combo)
        for widget in widgets:
            widget.blockSignals(True)
        self.length_edit.setText(format_value(fixed["length_um"]))
        self.plane_combo.setCurrentText(
            "FOX" if fixed["ground_plane"] == "fox" else fixed["ground_plane"])
        self.over_combo.setCurrentText(fixed["over_layer"])
        for widget in widgets:
            widget.blockSignals(False)

    def _show_base(self) -> None:
        fixed = self._fixed_fields()
        parts = [f"length {format_value(fixed['length_um'])} um",
                 f"plane {fixed['ground_plane']}", f"over {fixed['over_layer']}",
                 f"{fixed['via_cuts']} cut(s)",
                 f"supply {format_value(fixed['supply_pin_ohms'])} ohm",
                 f"cap x{format_value(fixed['cap_multiplier'])}",
                 f"end load {'on' if fixed['end_load'] else 'off'}"]
        self.base_label.setText(f"Base geometry from {self._base_source}: " + ", ".join(parts))

    # -- state ---------------------------------------------------------------------

    def copy_from_main(self) -> None:
        """Explicitly replace the optimizer's base snapshot with the Solve tab's
        route and its concrete reference layers."""
        try:
            route = self.main.route()
        except RouteError as exc:
            self.status_label.setText(str(exc))
            return
        self._fixed = {name: getattr(route, name) for name in FIXED_FIELDS}
        self._defaults = {knob: getattr(route, knob) for knob in KNOBS
                          if knob != "max_tran_ns"}
        self._defaults["max_tran_ns"] = self.main.max_tran_ns()
        self._base_source = "the Solve tab"
        for knob in KNOBS:
            if self._free(knob):
                continue
            self.knobs[knob].set_locked(self._defaults[knob])
        self._show_base()
        self._sync_fixed_editors()

    def set_problem(self, problem: Problem) -> None:
        """Load a typed problem. It is refused whole, before any control moves."""
        check_problem(problem, self.tech)
        base = problem.base_route(self.tech.cfg, self.tech.catalog, self.tech.stack)
        self._study = problem
        self._fixed = {name: problem.locked.get(name, getattr(base, name))
                       for name in FIXED_FIELDS}
        self._defaults = {knob: problem.locked.get(knob, getattr(base, knob))
                          for knob in KNOBS if knob != "max_tran_ns"}
        self._defaults["max_tran_ns"] = problem.max_tran_ns
        self._base_source = f"the file {problem.name!r}"
        for knob in KNOBS:
            row = self.knobs[knob]
            if knob in problem.free:
                row.set_spec(problem.free[knob])
            elif knob in problem.locked:
                row.set_locked(problem.locked[knob])
            elif knob == "max_tran_ns":
                row.set_locked(problem.max_tran_ns)
            else:
                row.set_locked(getattr(base, knob))
        self.name_edit.setText(problem.name)
        defaults = {"delay": 1.0, "energy": 0.0, "area": 0.0}
        weighted = any(problem.weights.get(metric, 0.0) != value
                       for metric, value in defaults.items())
        self.objective_combo.setCurrentText(
            "Weighted objective" if weighted else "Minimize delay")
        for box, metric in ((self.weight_delay, "delay"), (self.weight_energy, "energy"),
                            (self.weight_area, "area")):
            box.setText(format_value(problem.weights.get(metric, 0.0)))
        self.cap_energy.setText(_scaled_text(problem.caps.get("max_energy_j", 0.0), 12))
        self.cap_area.setText(format_value(problem.caps.get("max_area_um2", 0.0)))
        self.budget.setText(str(problem.budget_sims))
        self.jobs.setText("" if problem.jobs is None else str(problem.jobs))
        self.tol.setText(_scaled_text(problem.tol, 2))
        self.restarts.setText(str(problem.restarts))
        self._show_base()
        self._sync_fixed_editors()

    def _weights(self) -> dict[str, float]:
        if self.objective_combo.currentText() == "Minimize delay":
            return {"delay": 1.0, "energy": 0.0, "area": 0.0}
        out = {}
        for box, metric in ((self.weight_delay, "delay"), (self.weight_energy, "energy"),
                            (self.weight_area, "area")):
            value = parse_number(box.text(), f"weight.{metric}", number=locale_number)
            if value < 0:
                raise PlanError(f"weight.{metric}: must be at least 0, got {value}")
            out[metric] = value
        return out

    def _caps(self) -> dict[str, float]:
        loaded_energy = (None if self._study is None
                         else self._study.caps.get("max_energy_j", 0.0))
        out = {
            "max_energy_j": _read_scaled(self.cap_energy.text(), "cap.max_energy_j", 12,
                                         loaded_energy),
            "max_area_um2": parse_number(self.cap_area.text(), "cap.max_area_um2",
                                         number=locale_number),
        }
        for key, value in out.items():
            if value < 0:
                raise PlanError(f"cap.{key}: must be at least 0, got {value}")
        return out

    def _tol(self) -> float:
        original = None if self._study is None else self._study.tol
        value = _read_scaled(self.tol.text(), "tol", 2, original)
        if not 0 < value < 1:
            raise PlanError(f"tol: must lie between 0 and 1, got {value}")
        return value

    def problem(self) -> Problem:
        locked = self._fixed_fields()
        free = {}
        for knob in KNOBS:
            row = self.knobs[knob]
            if not row.free():
                locked[knob] = parse_value(knob, row.locked.text(), number=locale_number)
            elif row.numeric and row.kind.currentText() == "Range":
                low = parse_number(row.lo.text(), f"free.{knob}.min",
                                   number=locale_number)
                high = parse_number(row.hi.text(), f"free.{knob}.max",
                                    number=locale_number)
                step = parse_number(row.step.text(), f"free.{knob}.step",
                                    number=locale_number)
                # Normalize the locale's decimal commas before the shared range
                # reader sees the text: a comma there separates list entries.
                free[knob] = parse_free_spec(knob, f"{low!r}:{high!r}:{step!r}")
            else:
                free[knob] = parse_free_spec(knob, row.values.text(),
                                             number=locale_number)
        # `max_tran_ns` is a knob in its own right: it stays in lock when it is
        # locked, so a saved file names it, and the reference limit follows the
        # loader's rule.
        limit = reference_limit(locked, free)
        study = self._study
        jobs = self.jobs.text().strip()
        return Problem(
            name=self.name_edit.text().strip() or "optimize",
            locked=locked, free=free,
            weights=self._weights(),
            caps=self._caps(),
            max_tran_ns=limit,
            jobs=_positive_integer(jobs, "optimize.jobs") if jobs else None,
            budget_sims=_positive_integer(self.budget.text(), "optimize.budget_sims"),
            tol=self._tol(), restarts=_positive_integer(self.restarts.text(), "search.restarts"),
            seed_max=study.seed_max if study is not None else 64,
            provenance=study.provenance if study is not None else None)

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

    def run(self) -> None:
        if self.running:
            return
        try:
            problem = self.problem()
            check_problem(problem, self.tech)
        except (PlanError, RouteError) as exc:
            self.status_label.setText(f"error: {exc}")
            return
        job = self.main.jobs.acquire(OPTIMIZE)
        if job is None:
            active = self.main.jobs.active
            self.status_label.setText(
                f"busy: {active.mode} is running" if active is not None else "closing")
            return
        self._refresh_timer.stop()
        self.rows = []
        self.views = []
        self.result = None
        self._refs = {}
        self._problem = problem
        self.results.setRowCount(0)
        self._draw([])
        self.apply_button.setEnabled(False)
        self.apply_selected_button.setEnabled(False)
        self.summary_label.setText("running...")
        self.run_label.setText(f"running {problem.name!r}...")
        worker = OptimizeWorker(self.search_fn, self.tech, problem, job)
        job.worker = worker
        worker.row.connect(self._on_row)
        worker.progress.connect(self._on_progress)
        worker.finished.connect(self._on_finished)
        self._worker = worker
        self.run_button.setEnabled(False)
        self.cancel_button.setEnabled(True)
        self.status_label.setText("running: wave 0")
        worker.start()

    def cancel(self) -> None:
        worker = self._worker
        if worker is not None:
            self.main.jobs.cancel(worker.job.id)

    def _on_row(self, row: CandidateRow) -> None:
        worker = self.sender()
        if worker is not self._worker or not self.main.jobs.owns(worker.job.id):
            return  # a late row from a finished run
        self.rows.append(row)
        self._refs = self._worker.refs if self._worker is not None else {}
        # A burst of completed candidates rebuilds the table and plot once per
        # interval, not once per row; the finish flushes the last one.
        if not self._refresh_timer.isActive():
            self._refresh_timer.start()
        self._update_running_status()

    def _on_progress(self, message: str) -> None:
        worker = self.sender()
        if worker is not self._worker or not self.main.jobs.owns(worker.job.id):
            return
        self.status_label.setText(f"running: {message}")

    def _update_running_status(self) -> None:
        wave = max((r.wave for r in self.rows), default=0)
        self.status_label.setText(
            f"running: wave {wave} · {len(self.rows)} candidates · "
            f"{sum(r.simulated for r in self.rows)} new probes")
        if self._worker is not None:
            self.main.jobs.report(
                self._worker.job.id, f"wave {wave} · {len(self.rows)} candidates")

    def _on_finished(self) -> None:
        worker = self.sender()
        if worker is not self._worker:
            return  # a late finish from a run this tab has already left behind
        self._refresh_timer.stop()
        worker.wait()
        self.main.jobs.release(worker.job.id)  # only the owning job frees the slot
        self._worker = None
        if worker.error is not None:
            self.status_label.setText(f"error: {worker.error}")
            self.summary_label.setText(f"error: {worker.error}")
            self.run_label.setText("run failed")
            self._refresh()
        elif worker.token.cancelled and worker.result is None:
            self.status_label.setText(
                f"cancelled: {len(self.rows)} candidates kept" if self.rows
                else "cancelled before the first wave")
            self.summary_label.setText("cancelled")
            self.run_label.setText("run cancelled")
            self._refresh()
        else:
            self.result = worker.result
            self._refs = worker.result.refs if worker.result is not None else self._refs
            if self.result is not None:
                self._refresh()
                self._show_summary()
        self.run_button.setEnabled(True)
        self.cancel_button.setEnabled(False)

    def _show_summary(self) -> None:
        result = self.result
        if result is None:
            return
        if result.stopped == "cancelled":
            self.status_label.setText(
                f"cancelled: {len(result.rows)} candidates kept · "
                f"{result.simulated} new probes · {result.cached} cached")
        else:
            self.status_label.setText(
                f"{result.stopped} · {len(result.rows)} candidates · "
                f"{result.simulated} new probes · {result.cached} cached · "
                f"{result.waves} waves")
        name = self._problem.name if self._problem is not None else "run"
        self.run_label.setText(
            f"run {name!r}: {len(result.rows)} candidates · {result.stopped}")
        best = find_view(self.views, result.best) if result.best is not None else None
        if best is None:
            self.summary_label.setText("no feasible design in the searched space")
            return

        def with_delta(value, metric: str) -> str:
            shown = _shown(value, metric)
            reference = self._refs.get(metric)
            if value is not None and reference:
                shown += f" ({100.0 * (value / reference - 1.0):+.0f}% vs base)"
            return shown

        text = (f"best: {best.route.layer} {best.route.family}_{best.route.drive} "
                f"w={best.route.width_factor:g} s={best.route.spacing_factor:g} "
                f"N={best.n_stages} · delay {with_delta(best.delay_worst_s, 'delay')} · "
                f"energy {with_delta(best.energy_cycle_j, 'energy')} · "
                f"area {with_delta(best.area_um2, 'area')} · "
                f"objective {score_text(best.score)}")
        if limits_vary(result.rows):
            text += f" · limit {best.max_tran_ns:g} ns"
        rejected = [v for v in self.views if not v.feasible]
        if rejected:
            text += f" · {len(rejected)} rejected"
        self.summary_label.setText(text)
        self.apply_button.setEnabled(True)

    # -- the table and the plot ----------------------------------------------------

    def _refresh(self) -> None:
        """One scored view per displayed update: the table and the scatter both read
        it, so they cannot disagree about a candidate."""
        self.views = (scored_view(self._problem, self.rows, self._refs)
                      if self._problem is not None else [])
        self._fill_table(self.views)
        self._draw(self.views)
        self._update_selection_mark()

    def _filtered(self, views: list[ScoredCandidate]) -> list[ScoredCandidate]:
        mode = self.filter_combo.currentText()
        if mode == "All":
            return list(views)
        if mode == "Feasible":
            return [v for v in views if v.feasible]
        if mode == "Rejected":
            return [v for v in views if v.transition_met and not v.feasible]
        return [v for v in views if not v.transition_met]

    def _fill_table(self, views: list[ScoredCandidate]) -> None:
        shown = self._filtered(views)

        def key(view: ScoredCandidate):
            score = view.score
            return (score is None, score if score is not None else 0.0,
                    view.delay_worst_s or 0.0)

        order = sorted(shown, key=key)
        selected = self.selected_candidate()
        identity = None if selected is None else selected.identity
        column = self.results.currentColumn()
        self._filling = True
        try:
            self.results.setSortingEnabled(False)
            self.results.setRowCount(len(order))
            bold = QFont()
            bold.setBold(True)
            for r, view in enumerate(order):
                row = view.row
                reason = "" if view.feasible else (
                    "; ".join(view.rejections) or view.reason or view.status)
                cells = (
                    (row.route.layer, None),
                    (str(row.route.drive), row.route.drive),
                    (f"{row.route.width_factor:g}", row.route.width_factor),
                    (f"{row.route.spacing_factor:g}", row.route.spacing_factor),
                    (row.route.family, None),
                    ("" if row.n_stages is None else str(row.n_stages), row.n_stages),
                    (display_text("delay", row.delay_worst_s, ".1f"), row.delay_worst_s),
                    (display_text("energy", row.energy_cycle_j, ".3g"),
                     row.energy_cycle_j),
                    (f"{row.area_um2:.4g}" if row.area_um2 is not None else "",
                     row.area_um2),
                    ("" if view.score is None else score_text(view.score), view.score),
                    (reason, None),
                )
                for c, (text, sort_value) in enumerate(cells):
                    item = _ResultItem(text, sort_value)
                    item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
                    if view.pareto:
                        item.setFont(bold)
                    # Every cell remembers its candidate, so sorting cannot pair a
                    # row with another candidate's design when Apply reads it.
                    item.setData(Qt.ItemDataRole.UserRole, view)
                    self.results.setItem(r, c, item)
            self.results.setSortingEnabled(True)
            if self._user_sorted:
                self.results.sortItems(self._sort_section, self._sort_order)
        finally:
            self._filling = False
        self._restore_selection(identity, column)
        self._update_selection_mark()

    def _restore_selection(self, identity, column: int) -> None:
        if identity is None:
            self.results.clearSelection()
            self._on_selection_changed()
            return
        column = max(0, min(column, self.results.columnCount() - 1))
        for row in range(self.results.rowCount()):
            item = self.results.item(row, 0)
            candidate = None if item is None else item.data(Qt.ItemDataRole.UserRole)
            if candidate is not None and candidate.identity == identity:
                self.results.setCurrentCell(row, column)
                break
        else:
            self.results.clearSelection()
        self._on_selection_changed()

    def selected_candidate(self) -> ScoredCandidate | None:
        row = self.results.currentRow()
        if row < 0:
            return None
        item = self.results.item(row, 0)
        return None if item is None else item.data(Qt.ItemDataRole.UserRole)

    def _on_selection_changed(self) -> None:
        if self._filling:
            return
        self.apply_selected_button.setEnabled(self.selected_candidate() is not None)
        self._update_selection_mark()

    def _clear_selection_mark(self) -> None:
        if self.selection_mark is not None:
            try:
                self.selection_mark.remove()
            except Exception:  # noqa: BLE001 - a redraw may already own the axes
                pass
            self.selection_mark = None

    def _update_selection_mark(self) -> None:
        """Ring the selected design on the scatter, so row and point agree."""
        self._clear_selection_mark()
        view = self.selected_candidate()
        if view is None:
            self.apply_selected_button.setEnabled(False)
            return
        self.apply_selected_button.setEnabled(True)
        if not (view.feasible and view.plottable()) or not self.figure.axes:
            return
        style = qt_style(self.palette())
        ax = self.figure.axes[0]
        self.selection_mark = ax.scatter(
            [display("delay", view.delay_worst_s)[0]],
            [display("energy", view.energy_cycle_j)[0]],
            s=150, facecolors="none", edgecolors=style.accent, linewidths=2.0,
            zorder=6)
        self.canvas.draw_idle()

    def _draw(self, views: list[ScoredCandidate]) -> None:
        self.figure.clear()
        self.selection_mark = None
        self._box_patch = None  # the rubber band died with the axes
        if self._cursors is not None:
            self._cursors.remove()  # disconnect the old artists' hover callbacks
        self._cursors = None
        self._artists = {}
        ax = self.figure.add_subplot()
        style = qt_style(self.palette())
        apply_style(self.figure, ax, style)
        points = [v for v in views if v.feasible and v.plottable()]
        if points:
            # Colour by the stage count the solver chose. A restorer is not a route
            # stage, so n_stages is the whole story even when polarity_fix adds one.
            counts = sorted({v.n_stages for v in points if v.n_stages})
            colours = stage_colours(counts, style.series)
            largest = max(v.area_um2 or 0.0 for v in points)
            for n in counts:
                group = [v for v in points if v.n_stages == n]
                front = [v for v in group if v.pareto]
                self._bind(ax.scatter([display("delay", v.delay_worst_s)[0] for v in group],
                                      [display("energy", v.energy_cycle_j)[0] for v in group],
                                      s=[dot_area_pt2(v.area_um2 or 0.0, largest) for v in group],
                                      c=colours[n], edgecolors="none", alpha=0.9,
                                      label=f"N = {n}", zorder=2), group)
                if front:  # Pareto designs keep their colour, ringed in the theme's ink
                    self._bind(ax.scatter(
                        [display("delay", v.delay_worst_s)[0] for v in front],
                        [display("energy", v.energy_cycle_j)[0] for v in front],
                        s=[dot_area_pt2(v.area_um2 or 0.0, largest) + RING_EXTRA_PT2
                           for v in front],
                        facecolors="none", edgecolors=style.ink,
                        linewidths=0.9, zorder=3), front)
            # A fixed handle size: the dots themselves vary with the area metric.
            handles = [Line2D([], [], linestyle="none", marker="o",
                              markersize=LEGEND_DOT_PT, markerfacecolor=colours[n],
                              markeredgecolor="none", label=f"N = {n}")
                       for n in counts]
            # A fixed corner: "best" moved the legend into the plot as points arrived.
            ax.legend(handles=handles, loc="upper right", frameon=False, fontsize=8,
                      title="stages", title_fontsize=8, labelcolor=style.ink)
        else:
            ax.text(0.5, 0.5, "no feasible candidate yet", ha="center", va="center",
                    transform=ax.transAxes, color=style.muted)
        ax.set_xlabel(f"delay ({display('delay', None)[1]})", fontsize=9, color=style.ink)
        ax.set_ylabel(f"energy per cycle ({display('energy', None)[1]})", fontsize=9,
                      color=style.ink)
        ax.tick_params(labelsize=8)
        best = (find_view(views, self.result.best)
                if self.result is not None and self.result.best is not None else None)
        if best is not None and best.plottable():
            self._bind(ax.scatter([display("delay", best.delay_worst_s)[0]],
                                  [display("energy", best.energy_cycle_j)[0]],
                                  s=170, facecolors="none", edgecolors=style.accent,
                                  linewidths=1.8, zorder=4, label="best"), [best])
        # Zero-based axes: a margin below the data hides how much of each metric a
        # design spends. A negative datum still shows rather than being clipped.
        ax.autoscale_view()
        x0, x1 = ax.get_xlim()
        y0, y1 = ax.get_ylim()
        self._fit_limits = ((min(0.0, x0), x1), (min(0.0, y0), y1))
        # A wheel zoom survives a wave's redraw; Fit drops it.
        self._show_view(ax)
        self._attach_hover()
        self.canvas.draw_idle()

    def _bind(self, artist, views: list[ScoredCandidate]) -> None:
        """Remember which candidates one artist drew, in its own point order."""
        self._artists[artist] = list(views)

    def _on_scroll(self, event) -> None:
        """Zoom about the pointer: the data under the cursor stays under it."""
        if event.inaxes is None or event.xdata is None or event.ydata is None:
            return
        if event.button == "up":
            factor = 1 / ZOOM_STEP
        elif event.button == "down":
            factor = ZOOM_STEP
        else:
            return
        x0, x1 = event.inaxes.get_xlim()
        y0, y1 = event.inaxes.get_ylim()
        fx = (event.xdata - x0) / (x1 - x0)
        fy = (event.ydata - y0) / (y1 - y0)
        width, height = (x1 - x0) * factor, (y1 - y0) * factor
        self._set_zoom((event.xdata - fx * width, event.xdata + (1 - fx) * width),
                       (event.ydata - fy * height, event.ydata + (1 - fy) * height))

    def _on_plot_press(self, event) -> None:
        """Middle-drag pans, right-drag draws a zoom box, double-click fits."""
        if event.inaxes is None or event.xdata is None or event.ydata is None:
            return
        if event.button == 2:
            self._pan = (event.xdata, event.ydata,
                         event.inaxes.get_xlim(), event.inaxes.get_ylim())
            self.canvas.setCursor(Qt.CursorShape.ClosedHandCursor)
        elif event.button == 3:
            self._zoom_box = (event.x, event.y)
            self.canvas.setCursor(Qt.CursorShape.CrossCursor)
        elif event.dblclick:
            self.fit_view()

    def _on_plot_motion(self, event) -> None:
        """Drag what a press started: pan the view, or stretch the zoom box."""
        if not self.figure.axes:
            return
        ax = self.figure.axes[0]
        if self._pan is not None:
            if event.xdata is None or event.ydata is None:
                return
            x, y, (x0, x1), (y0, y1) = self._pan
            self._set_zoom((x0 - (event.xdata - x), x1 - (event.xdata - x)),
                           (y0 - (event.ydata - y), y1 - (event.ydata - y)))
        elif self._zoom_box is not None and event.x is not None and event.y is not None:
            from_axes = ax.transAxes.inverted()
            start = from_axes.transform(self._zoom_box)
            now = from_axes.transform((event.x, event.y))
            bounds = (min(start[0], now[0]), min(start[1], now[1]),
                      abs(now[0] - start[0]), abs(now[1] - start[1]))
            if self._box_patch is None:
                self._box_patch = Rectangle(
                    bounds[:2], bounds[2], bounds[3], transform=ax.transAxes, fill=False,
                    edgecolor=qt_style(self.palette()).accent, linewidth=1.0)
                ax.add_patch(self._box_patch)
            else:
                self._box_patch.set_bounds(*bounds)
            self.canvas.draw_idle()

    def _on_plot_release(self, event) -> None:
        """End a pan, or apply the box a right-drag drew."""
        self.canvas.unsetCursor()
        self._pan = None
        if self._zoom_box is None:
            return
        start, self._zoom_box = self._zoom_box, None
        if self._box_patch is not None:
            self._box_patch.remove()
            self._box_patch = None
        if event.x is None or event.y is None or event.inaxes is None:
            self.canvas.draw_idle()
            return
        to_data = event.inaxes.transData.inverted()
        x0, y0 = to_data.transform(start)
        x1, y1 = to_data.transform((event.x, event.y))
        if x0 != x1 and y0 != y1:
            self._set_zoom((x0, x1), (y0, y1))
        else:
            self.canvas.draw_idle()

    def _on_plot_key(self, event) -> None:
        """`f` returns to the fitted view, like double-clicking."""
        if event.key in ("f", "F"):
            self.fit_view()

    def _set_zoom(self, xs, ys) -> None:
        """Remember and show a view, never starting below the fitted floor."""
        (floor_x, _), (floor_y, _) = self._fit_limits or ((0.0, 0.0), (0.0, 0.0))
        self._zoom = (_clamped(xs, floor_x), _clamped(ys, floor_y))
        if self.figure.axes:
            self._show_view(self.figure.axes[0])
        self.canvas.draw_idle()

    def fit_view(self) -> None:
        """Drop any zoom and show every point again."""
        self._zoom = None
        if self.figure.axes:
            self._show_view(self.figure.axes[0])
            self.canvas.draw_idle()

    def _show_view(self, ax) -> None:
        """The zoomed view when there is one, else the fitted zero-based view."""
        if self._fit_limits is None:
            return
        (x0, x1), (y0, y1) = self._zoom if self._zoom is not None else self._fit_limits
        ax.set_xlim(x0, x1)
        ax.set_ylim(y0, y1)

    def artist_candidates(self) -> dict[object, list[ScoredCandidate]]:
        """Every plot artist and the exact candidates its points stand for."""
        return dict(self._artists)

    def candidate_at(self, artist, index: int) -> ScoredCandidate | None:
        """The candidate one point of one artist stands for."""
        views = self._artists.get(artist)
        if not views or not 0 <= index < len(views):
            return None
        return views[index]

    def _attach_hover(self) -> None:
        """Hover a dot to see that design's live parameters.

        Each artist is bound to its own candidates, so a hovered (artist, index)
        names exactly the design that was drawn there."""
        if not self._artists:
            return
        try:
            # Transient: the text goes away when the mouse leaves the dot. The
            # default (hover=1, Persistent) leaves it on screen.
            self._cursors = mplcursors.cursor(list(self._artists),
                                              hover=mplcursors.HoverMode.Transient)
        except Exception:  # noqa: BLE001  a headless backend must not break the tab
            self._cursors = None
            return
        if self._leave_cid is None:
            # The pointer leaving the canvas sends no motion event, so mplcursors
            # cannot clear the hover text itself.
            self._leave_cid = self.canvas.mpl_connect("figure_leave_event",
                                                     self._hide_hover)
        problem = self._problem

        @self._cursors.connect("add")
        def _(sel) -> None:
            view = self.candidate_at(sel.artist, int(sel.index))
            if view is None:
                sel.annotation.set_text("")
                return
            is_best = (self.result is not None and self.result.best is not None
                       and view.identity == self.result.best.identity)
            sel.annotation.set_text(_hover_text(view, problem, is_best))
            sel.annotation.get_bbox_patch().set_alpha(0.92)

    def _hide_hover(self, _event=None) -> None:
        """Drop the hover text when the pointer leaves the canvas."""
        if self._cursors is None:
            return
        for sel in list(self._cursors.selections):
            self._cursors.remove_selection(sel)

    def _apply_row(self, row: int, column: int) -> None:
        item = self.results.item(row, column) or self.results.item(row, 0)
        candidate = None if item is None else item.data(Qt.ItemDataRole.UserRole)
        if candidate is not None:
            self._apply(candidate)

    def apply_best(self) -> None:
        best = self.result.best if self.result is not None else None
        if best is None:
            self.status_label.setText("no best design to apply")
            return
        self._apply(best)

    def apply_selected(self) -> None:
        view = self.selected_candidate()
        if view is None:
            self.status_label.setText("select a candidate first")
            return
        self._apply(view.row)

    def _apply(self, candidate: CandidateRow) -> None:
        try:
            self.main.show_route(candidate.route, candidate.max_tran_ns)
        except RouteError as exc:
            self.status_label.setText(f"error: {exc}")
            return
        self.main.main_tabs.setCurrentIndex(0)

    # -- files ---------------------------------------------------------------------

    def _save_dialog(self) -> None:
        path, _ = QFileDialog.getSaveFileName(self, "Save problem", "optimize.toml",
                                              "Optimizer files (*.toml)")
        if not path:
            return
        try:
            Path(path).write_text(dump_problem(self.problem()))
        except (PlanError, OSError) as exc:
            self.status_label.setText(f"error: {exc}")

    def _load_dialog(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Load problem", "optimize.toml",
                                              "Optimizer files (*.toml)")
        if not path:
            return
        try:
            problem = load_problem(Path(path))
            check_problem(problem, self.tech)
        except (PlanError, RouteError, OSError) as exc:
            self.status_label.setText(f"error: {exc}")
            return
        self.set_problem(problem)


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


def _hover_text(view: ScoredCandidate, problem, is_best: bool) -> str:
    """Every live parameter of a design, for the scatter's hover label.

    Values use the units the rest of the tool shows, and a locked knob is marked so
    the reader knows why it never varies. The tested transition limit is always
    named, because the same route at another limit is another design."""
    def mark(knob: str) -> str:
        return "" if knob in problem.free_knobs else "  (locked)"

    r = view.route
    lines = [
        f"{r.layer} \u00b7 {r.family}_{r.drive}" + ("   \u2605 best" if is_best else ""),
        f"delay {_shown(view.delay_worst_s, 'delay')}",
        f"energy {_shown(view.energy_cycle_j, 'energy')}",
        f"area {_shown(view.area_um2, 'area')}",
        f"N = {view.n_stages}"
        + ("" if view.polarity_fix is None else f"  ({view.polarity_fix})"),
        f"limit {view.max_tran_ns:g} ns{mark('max_tran_ns')}",
        f"width {r.width_factor:g} x min{mark('width_factor')}",
        f"spacing {r.spacing_factor:g} x min{mark('spacing_factor')}",
        f"plane {r.ground_plane} / over {r.over_layer}",
        f"vth {r.vth}, end load {r.end_load}",
        f"cap mult {r.cap_multiplier:g}, via cuts {r.via_cuts}",
        f"supply {r.supply_pin_ohms:g} ohm",
        f"length {r.length_um:g} um",
        f"objective {score_text(view.score)}",
    ]
    if view.rejections:
        lines.append("rejected: " + "; ".join(view.rejections))
    return "\n".join(lines)


def stage_colours(counts: list[int], series=PALETTE_LIGHT) -> dict[int, str]:
    """One colour per stage count, from the shared plot style's palette so the tools
    agree. A count beyond the palette repeats it, darker, so neighbours differ."""
    base = series
    out = {}
    for i, n in enumerate(counts):
        colour = base[i % len(base)]
        if i >= len(base):
            shade = 0.75 ** (i // len(base))
            rgb = tuple(round(int(colour[k:k + 2], 16) * shade) for k in (1, 3, 5))
            colour = "#" + "".join(f"{c:02x}" for c in rgb)
        out[n] = colour
    return out


def dot_area_pt2(area_um2: float, largest_um2: float) -> float:
    """One scatter dot's marker area (pt^2): proportional to the design's total
    area, scaled so the largest design drawn is DOT_MAX_PT2 and every dot stays
    at least DOT_MIN_PT2."""
    if largest_um2 <= 0:
        return DOT_MIN_PT2
    return max(DOT_MIN_PT2, DOT_MAX_PT2 * area_um2 / largest_um2)


def _clamped(limits: tuple[float, float], floor: float) -> tuple[float, float]:
    """`limits` in order, never starting below `floor`: a view pushed past it
    keeps its width."""
    low, high = sorted(limits)
    if high <= floor:
        return floor, floor + (high - low)
    return max(low, floor), high


def _shown(value: float | None, metric: str) -> str:
    """A metric with its unit, through the one display conversion; n/a stays n/a."""
    shown, unit = display(metric, value)
    return f"n/a {unit}" if shown is None else f"{display_text(metric, value)} {unit}"
