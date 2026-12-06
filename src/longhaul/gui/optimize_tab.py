"""The Optimize tab: knobs, objective, a batched simulation search, best design."""

from dataclasses import replace
from pathlib import Path

import mplcursors
from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg
from matplotlib.figure import Figure
from PyQt6.QtCore import Qt, QThread, pyqtSignal
from PyQt6.QtGui import QFont
from PyQt6.QtWidgets import (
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
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from longhaul.config import Range
from longhaul.errors import ConfigError, PlanError, RouteError, SimulationFailed
from longhaul.gui.jobs import OPTIMIZE, Job
from longhaul.gui.widgets import locale_number
from longhaul.model import RouteInputs, default_route
from longhaul.optimize import (
    CandidateRow,
    OptimizeResult,
    ScoredCandidate,
    Schedule,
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

KNOB_COLUMNS = ("Parameter", "Free", "Value / range")
RESULT_COLUMNS = ("Layer", "Drive", "Width", "Spacing", "Family", "N",
                  "Delay ps", "Energy pJ", "Area um2", "Objective")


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


class OptimizeWorker(QThread):
    """Run `search` off the GUI thread; emit each finished wave."""

    wave = pyqtSignal(object)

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
            with Schedule(self.tech, self.problem.jobs) as schedule:
                self.result = self.search_fn(
                    schedule, self.problem, cancel=self.token,
                    on_wave=self.wave.emit, refs=self.refs)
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
        self._artists: dict[object, list[ScoredCandidate]] = {}  # artist -> its candidates
        self._worker: OptimizeWorker | None = None
        self._refs: dict[str, float] = {}
        # The typed problem a file supplied: its seed cap and provenance have no
        # editor, and its geometry is the source of truth for the fixed fields.
        self._study: Problem | None = None
        self._fixed: dict | None = None
        self._defaults: dict = {}
        self._base_source = "the Solve tab"
        self._jobs: int | None = None

        # -- objective -------------------------------------------------------------
        self.weight_delay = self._entry(1.0)
        self.weight_energy = self._entry(0.0)
        self.weight_area = self._entry(0.0)
        objective_box = QGroupBox("Objective")
        weights = QVBoxLayout(objective_box)
        for label, spin in (("delay", self.weight_delay),
                            ("energy", self.weight_energy),
                            ("area", self.weight_area)):
            row = QHBoxLayout()
            row.addWidget(QLabel(label))
            row.addWidget(spin, 1)
            weights.addLayout(row)
        note = QLabel("Each term is divided by the locked base design's value.")
        note.setWordWrap(True)
        note.setStyleSheet("color: palette(mid);")
        weights.addWidget(note)

        # -- constraints -----------------------------------------------------------
        self.cap_energy = self._entry(0.0)
        self.cap_area = self._entry(0.0)
        constraint_box = QGroupBox("Constraints (0 = no cap)")
        constraints = QVBoxLayout(constraint_box)
        for label, spin in (("energy (pJ)", self.cap_energy), ("area (um2)", self.cap_area)):
            row = QHBoxLayout()
            row.addWidget(QLabel(label))
            row.addWidget(spin, 1)
            constraints.addLayout(row)

        # -- knobs -----------------------------------------------------------------
        self.table = QTableWidget(len(KNOBS), len(KNOB_COLUMNS))
        self.table.setHorizontalHeaderLabels(KNOB_COLUMNS)
        self.table.verticalHeader().setVisible(False)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self.table.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.table.resizeColumnsToContents()
        self._rows = {name: i for i, name in enumerate(KNOBS)}
        for r, name in enumerate(KNOBS):
            label = QTableWidgetItem(name)
            label.setFlags(Qt.ItemFlag.ItemIsEnabled)
            self.table.setItem(r, 0, label)
            free = QTableWidgetItem()
            free.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsUserCheckable)
            free.setCheckState(Qt.CheckState.Unchecked)
            self.table.setItem(r, 1, free)
            self.table.setItem(r, 2, QTableWidgetItem(""))
        self.table.itemChanged.connect(self._on_item_changed)
        self.table.setFixedHeight(
            header.sizeHint().height()
            + sum(self.table.rowHeight(r) for r in range(len(KNOBS))) + 8)
        knob_box = QGroupBox("Knobs (free = search; value = lock)")
        knob_layout = QVBoxLayout(knob_box)
        knob_layout.addWidget(self.table)
        tip = QLabel("A range is min:max:step; anything else is a list. "
                     "Plane/over accept one_below, fox, top, one_above, none, a layer, or all.")
        tip.setWordWrap(True)
        tip.setStyleSheet("color: palette(mid);")
        knob_layout.addWidget(tip)
        self.base_label = QLabel("")
        self.base_label.setWordWrap(True)
        self.base_label.setStyleSheet("color: palette(mid);")
        knob_layout.addWidget(self.base_label)

        # -- search ----------------------------------------------------------------
        self.name_edit = QLineEdit("optimize")
        self.budget = QSpinBox()
        self.budget.setRange(1, 1_000_000)
        self.budget.setValue(400)
        self.jobs = QSpinBox()
        # Wide enough to hold whatever a file asks for: a loaded value is never
        # clamped into the machine's worker count.
        self.jobs.setRange(1, 1024)
        self.jobs.setValue(max(1, (getattr(tech, "workers", 1) or 1) // 2))
        self.jobs.valueChanged.connect(self._on_jobs_edited)
        self.tol = self._entry(0.1)
        self.restarts = QSpinBox()
        self.restarts.setRange(1, 64)
        self.restarts.setValue(1)
        search_box = QGroupBox("Search")
        search_layout = QVBoxLayout(search_box)
        for label, widget in (("name", self.name_edit), ("budget (new probes)", self.budget),
                              ("candidates in flight", self.jobs),
                              ("improvement (%)", self.tol), ("restarts", self.restarts)):
            row = QHBoxLayout()
            row.addWidget(QLabel(label))
            row.addWidget(widget, 1)
            search_layout.addLayout(row)

        # -- buttons and status ----------------------------------------------------
        self.run_button = QPushButton("Run")
        self.cancel_button = QPushButton("Cancel")
        self.copy_button = QPushButton("Use Solve route")
        self.apply_button = QPushButton("Apply best")
        self.save_button = QPushButton("Save...")
        self.load_button = QPushButton("Load...")
        self.cancel_button.setEnabled(False)
        self.apply_button.setEnabled(False)
        self.copy_button.clicked.connect(self.copy_from_main)
        self.run_button.clicked.connect(self.run)
        self.cancel_button.clicked.connect(self.cancel)
        self.apply_button.clicked.connect(self.apply_best)
        self.save_button.clicked.connect(self._save_dialog)
        self.load_button.clicked.connect(self._load_dialog)
        self.status_label = QLabel("")
        self.status_label.setWordWrap(True)

        controls = QWidget()
        left = QVBoxLayout(controls)
        left.setSpacing(8)
        left.addWidget(objective_box)
        left.addWidget(constraint_box)
        left.addWidget(knob_box)
        left.addWidget(search_box)
        for buttons in ((self.run_button, self.cancel_button),
                        (self.copy_button, self.apply_button),
                        (self.save_button, self.load_button)):
            row = QHBoxLayout()
            for button in buttons:
                row.addWidget(button)
            left.addLayout(row)
        left.addStretch(1)
        scroll = QScrollArea()
        scroll.setWidget(controls)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        left_column = QWidget()
        left_column.setFixedWidth(LEFT_WIDTH)
        left_layout = QVBoxLayout(left_column)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.addWidget(scroll, 1)
        left_layout.addWidget(self.status_label)

        # -- results ---------------------------------------------------------------
        self.summary_label = QLabel("Free the knobs to search, then Run.")
        self.summary_label.setWordWrap(True)
        self.results = QTableWidget(0, len(RESULT_COLUMNS))
        self.results.setHorizontalHeaderLabels(RESULT_COLUMNS)
        self.results.verticalHeader().setVisible(False)
        self.results.setSortingEnabled(True)
        self.results.horizontalHeader().setSectionResizeMode(
            QHeaderView.ResizeMode.ResizeToContents)
        self.results.cellDoubleClicked.connect(self._apply_row)
        self.figure = Figure(figsize=(8, 3.0), tight_layout=True)
        self.canvas = FigureCanvasQTAgg(self.figure)
        self.canvas.setMinimumHeight(PLOT_HEIGHT)
        self.canvas.setSizePolicy(QSizePolicy.Policy.Expanding,
                                  QSizePolicy.Policy.Expanding)
        right = QWidget()
        right_layout = QVBoxLayout(right)
        right_layout.addWidget(self.summary_label)
        right_layout.addWidget(self.results, 3)
        right_layout.addWidget(self.canvas, 2)

        column = QHBoxLayout(self)
        column.setContentsMargins(0, 0, 0, 0)
        column.addWidget(left_column)
        column.addWidget(right, 1)
        self._refresh()

    # -- construction helpers -------------------------------------------------------

    @staticmethod
    def _entry(value: float) -> QLineEdit:
        """An exact numeric entry: the text keeps every digit of the value."""
        box = QLineEdit(format_value(value))
        box.setMaximumWidth(140)
        return box

    def _set_cell(self, knob: str, text: str) -> None:
        self.table.blockSignals(True)
        self.table.item(self._rows[knob], 2).setText(text)
        self.table.blockSignals(False)

    def _free(self, knob: str) -> bool:
        return self.table.item(self._rows[knob], 1).checkState() == Qt.CheckState.Checked

    def _set_free(self, knob: str, free: bool) -> None:
        self.table.blockSignals(True)
        item = self.table.item(self._rows[knob], 1)
        item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsUserCheckable)
        item.setCheckState(Qt.CheckState.Checked if free else Qt.CheckState.Unchecked)
        self.table.blockSignals(False)

    def _on_jobs_edited(self, value: int) -> None:
        self._jobs = value

    def _on_item_changed(self, item: QTableWidgetItem) -> None:
        if item.column() != 1:
            return
        knob = KNOBS[item.row()]
        if item.checkState() == Qt.CheckState.Checked:
            self._set_cell(knob, _grid_default(knob, self._base_route(), self.tech.cfg,
                                               self.main))
        else:
            self._set_cell(knob, format_value(self._default_for(knob)))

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
        route. The plane/over rules stay relative so a free layer keeps every
        candidate comparable."""
        try:
            route = self.main.route()
        except RouteError as exc:
            self.status_label.setText(str(exc))
            return
        self._fixed = {name: getattr(route, name) for name in FIXED_FIELDS}
        self._fixed["ground_plane"] = "one_below"
        self._fixed["over_layer"] = "top"
        self._defaults = {knob: getattr(route, knob) for knob in KNOBS
                          if knob != "max_tran_ns"}
        self._defaults["max_tran_ns"] = self.main.max_tran_ns()
        self._base_source = "the Solve tab"
        for knob in KNOBS:
            if self._free(knob):
                continue
            self._set_cell(knob, format_value(self._defaults[knob]))
        self._show_base()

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
            free = knob in problem.free
            self._set_free(knob, free)
            if free:
                self._set_cell(knob, format_spec(problem.free[knob]))
            elif knob in problem.locked:
                self._set_cell(knob, format_value(problem.locked[knob]))
            elif knob == "max_tran_ns":
                self._set_cell(knob, format_value(problem.max_tran_ns))
            else:
                self._set_cell(knob, format_value(getattr(base, knob)))
        self.name_edit.setText(problem.name)
        for box, metric in ((self.weight_delay, "delay"), (self.weight_energy, "energy"),
                            (self.weight_area, "area")):
            box.setText(format_value(problem.weights.get(metric, 0.0)))
        self.cap_energy.setText(format_value(problem.caps.get("max_energy_j", 0.0) * 1e12))
        self.cap_area.setText(format_value(problem.caps.get("max_area_um2", 0.0)))
        self.budget.setValue(problem.budget_sims)
        self._jobs = problem.jobs
        if problem.jobs is not None:
            self.jobs.blockSignals(True)
            self.jobs.setValue(problem.jobs)
            self.jobs.blockSignals(False)
        self.tol.setText(format_value(problem.tol * 100))
        self.restarts.setValue(problem.restarts)
        self._show_base()

    def _weights(self) -> dict[str, float]:
        out = {}
        for box, metric in ((self.weight_delay, "delay"), (self.weight_energy, "energy"),
                            (self.weight_area, "area")):
            value = parse_number(box.text(), f"weight.{metric}", number=locale_number)
            if value < 0:
                raise PlanError(f"weight.{metric}: must be at least 0, got {value}")
            out[metric] = value
        return out

    def _caps(self) -> dict[str, float]:
        out = {}
        for box, key in ((self.cap_energy, "max_energy_j"), (self.cap_area, "max_area_um2")):
            value = parse_number(box.text(), f"cap.{key}", number=locale_number)
            if value < 0:
                raise PlanError(f"cap.{key}: must be at least 0, got {value}")
            out[key] = value
        # The energy entry is in pJ; the problem carries joules.
        out["max_energy_j"] *= 1e-12
        return out

    def _tol(self) -> float:
        value = parse_number(self.tol.text(), "tol", number=locale_number) / 100.0
        if not 0 < value < 1:
            raise PlanError(f"tol: must lie between 0 and 1, got {value}")
        return value

    def problem(self) -> Problem:
        locked = self._fixed_fields()
        free = {}
        for knob in KNOBS:
            text = self.table.item(self._rows[knob], 2).text()
            if self._free(knob):
                free[knob] = parse_free_spec(knob, text)
            else:
                locked[knob] = parse_value(knob, text, number=locale_number)
        # `max_tran_ns` is a knob in its own right: it stays in lock when it is
        # locked, so a saved file names it, and the reference limit follows the
        # loader's rule.
        limit = reference_limit(locked, free)
        study = self._study
        return Problem(
            name=self.name_edit.text().strip() or "optimize",
            locked=locked, free=free,
            weights=self._weights(),
            caps=self._caps(),
            max_tran_ns=limit,
            jobs=self._jobs, budget_sims=self.budget.value(),
            tol=self._tol(), restarts=self.restarts.value(),
            seed_max=study.seed_max if study is not None else 64,
            provenance=study.provenance if study is not None else None)

    # -- the run -------------------------------------------------------------------

    @property
    def running(self) -> bool:
        return self._worker is not None

    @property
    def worker(self) -> OptimizeWorker | None:
        return self._worker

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
        self.rows = []
        self.result = None
        self._refs = {}
        self._problem = problem
        self.results.setRowCount(0)
        self.apply_button.setEnabled(False)
        self.summary_label.setText("running...")
        worker = OptimizeWorker(self.search_fn, self.tech, problem, job)
        job.worker = worker
        worker.wave.connect(self._on_wave)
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

    def _on_wave(self, rows: list[CandidateRow]) -> None:
        worker = self.sender()
        if worker is not self._worker or not self.main.jobs.owns(worker.job.id):
            return  # a late wave from a finished run
        self.rows.extend(rows)
        self._refs = self._worker.refs if self._worker is not None else {}
        self._refresh()
        wave = max((r.wave for r in self.rows), default=0)
        self.status_label.setText(
            f"running: wave {wave} · {len(self.rows)} candidates · "
            f"{sum(r.simulated for r in self.rows)} new probes")
        self.main.jobs.report(worker.job.id, f"wave {wave} · {len(self.rows)} candidates")

    def _on_finished(self) -> None:
        worker = self.sender()
        if worker is not self._worker:
            return  # a late finish from a run this tab has already left behind
        worker.wait()
        self.main.jobs.release(worker.job.id)  # only the owning job frees the slot
        self._worker = None
        if worker.error is not None:
            self.status_label.setText(f"error: {worker.error}")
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
        best = find_view(self.views, result.best) if result.best is not None else None
        if best is None:
            self.summary_label.setText("no feasible design in the searched space")
            return
        text = (f"best: {best.route.layer} {best.route.family}_{best.route.drive} "
                f"w={best.route.width_factor:g} s={best.route.spacing_factor:g} "
                f"N={best.n_stages} · delay {_shown(best.delay_worst_s, 'delay')} · "
                f"energy {_shown(best.energy_cycle_j, 'energy')} · "
                f"area {_shown(best.area_um2, 'area')} · "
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

    def _fill_table(self, views: list[ScoredCandidate]) -> None:
        shown = [v for v in views if v.feasible]

        def key(i):
            score = shown[i].score
            return (score is None, score if score is not None else 0.0,
                    shown[i].delay_worst_s or 0.0)
        order = sorted(range(len(shown)), key=key)
        self.results.setSortingEnabled(False)
        self.results.setRowCount(len(order))
        bold = QFont()
        bold.setBold(True)
        for r, index in enumerate(order):
            view = shown[index]
            row = view.row
            cells = (
                (row.route.layer, None),
                (str(row.route.drive), row.route.drive),
                (f"{row.route.width_factor:g}", row.route.width_factor),
                (f"{row.route.spacing_factor:g}", row.route.spacing_factor),
                (row.route.family, None),
                ("" if row.n_stages is None else str(row.n_stages), row.n_stages),
                (display_text("delay", row.delay_worst_s, ".1f"), row.delay_worst_s),
                (display_text("energy", row.energy_cycle_j, ".3g"), row.energy_cycle_j),
                (f"{row.area_um2:.4g}" if row.area_um2 is not None else "", row.area_um2),
                ("" if view.score is None else score_text(view.score), view.score),
            )
            for c, (text, sort_value) in enumerate(cells):
                item = _ResultItem(text, sort_value)
                item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
                if view.pareto:
                    item.setFont(bold)
                # Every cell remembers its candidate, so sorting cannot pair a row
                # with another candidate's design when Apply or a double-click reads it.
                item.setData(Qt.ItemDataRole.UserRole, view)
                self.results.setItem(r, c, item)
        self.results.setSortingEnabled(True)

    def _draw(self, views: list[ScoredCandidate]) -> None:
        self.figure.clear()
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
            for n in counts:
                group = [v for v in points if v.n_stages == n]
                front = [v for v in group if v.pareto]
                self._bind(ax.scatter([display("delay", v.delay_worst_s)[0] for v in group],
                                      [display("energy", v.energy_cycle_j)[0] for v in group],
                                      s=30, c=colours[n], edgecolors="none", alpha=0.9,
                                      label=f"N = {n}", zorder=2), group)
                if front:  # Pareto designs keep their colour, ringed in the theme's ink
                    self._bind(ax.scatter(
                        [display("delay", v.delay_worst_s)[0] for v in front],
                        [display("energy", v.energy_cycle_j)[0] for v in front],
                        s=72, facecolors="none", edgecolors=style.ink,
                        linewidths=0.9, zorder=3), front)
            ax.legend(loc="best", frameon=False, fontsize=8, title="stages",
                      title_fontsize=8, labelcolor=style.ink)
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
        self._attach_hover()
        self.canvas.draw_idle()

    def _bind(self, artist, views: list[ScoredCandidate]) -> None:
        """Remember which candidates one artist drew, in its own point order."""
        self._artists[artist] = list(views)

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
            self._cursors = mplcursors.cursor(list(self._artists), hover=1)
        except Exception:  # noqa: BLE001  a headless backend must not break the tab
            self._cursors = None
            return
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


def _shown(value: float | None, metric: str) -> str:
    """A metric with its unit, through the one display conversion; n/a stays n/a."""
    shown, unit = display(metric, value)
    return f"n/a {unit}" if shown is None else f"{display_text(metric, value)} {unit}"
