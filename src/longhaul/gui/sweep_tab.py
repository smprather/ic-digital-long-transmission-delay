"""The Sweep tab: build a sweep, plan it, run it with live plots, save, load, export."""

import shutil
from dataclasses import asdict
from pathlib import Path

from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg
from matplotlib.figure import Figure
from PyQt6.QtCore import Qt, QThread, QTimer, pyqtSignal
from PyQt6.QtWidgets import (
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from longhaul import outputs
from longhaul.errors import ConfigError, PlanError, RouteError, SimulationFailed
from longhaul.gui.jobs import SWEEP, Job
from longhaul.sweep import (
    PointResult,
    SweepPlan,
    describe,
    fixed_defaults,
    plan_sweep,
    preview,
    run_sweep,
)
from longhaul.sweep_io import PointsCsv, new_sweep_dir, write_sweep_toml
from longhaul.sweep_plot import SURFACE, draw, legend_handles, write_html, write_pngs
from longhaul.sweep_spec import (
    DEFAULT_COUNT,
    DEFAULT_MAX_POINTS,
    MAX_GROUP_BY,
    NUMERIC,
    PARAMS,
    Axis,
    SweepSpec,
    dump_sweep,
    load_sweep,
    value_from_text,
)

NONE_ITEM = "(none)"
LEFT_WIDTH = 400
REDRAW_MS = 200  # live plots redraw at most this often
PLOT_COLUMNS = 3
DIALOG_SIZE = (900, 600)
PREVIEW_SKIPS = 8  # skip lines the preview shows before "... and N more"
PREVIEW_HEIGHT = 170  # the preview scrolls past this, so the controls keep their space


def _text(value) -> str:
    """A value as the text of an edit box; floats keep every digit."""
    if isinstance(value, bool):
        return "true" if value else "false"
    return repr(value) if isinstance(value, float) else str(value)


class SweepWorker(QThread):
    """Runs a sweep into `directory`. Every exception is captured in `error`."""

    point = pyqtSignal(object)

    def __init__(self, solve_fn, tech, plan: SweepPlan, directory: Path,
                 job: Job) -> None:
        super().__init__()
        self.job = job
        self.token = job.token
        self.error: str | None = None
        self.directory = directory
        self._solve_fn, self._tech, self._plan = solve_fn, tech, plan

    def run(self) -> None:
        sweep_id = self.directory.name
        try:
            write_sweep_toml(self.directory, self._plan, self._tech, sweep_id)
            with PointsCsv(self.directory / "points.csv") as csv_out:
                for result in run_sweep(self._tech, self._plan, sweep_id,
                                        cancel=self.token, solve_fn=self._solve_fn):
                    csv_out.write(result, sweep_id)
                    self.point.emit(result)
        except Exception as e:  # noqa: BLE001 - an exception escaping QThread.run is fatal
            known = isinstance(e, (ConfigError, RouteError, SimulationFailed, PlanError))
            self.error = str(e) if known else f"{type(e).__name__}: {e}"


class AxisEdit(QWidget):
    """Values, or from/to (and a count for a group-by), for one parameter."""

    def __init__(self, with_count: bool) -> None:
        super().__init__()
        self.values = QLineEdit()
        self.values.setPlaceholderText("a, b, c (empty: all, or the range)")
        self.start = QLineEdit()
        self.stop = QLineEdit()
        self.count = QSpinBox()
        self.count.setRange(2, 1000)
        self.count.setValue(DEFAULT_COUNT)
        self.count.setToolTip("Number of values between from and to")
        self.range_box = QWidget()
        row = QHBoxLayout(self.range_box)
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(QLabel("from"))
        row.addWidget(self.start, 1)
        row.addWidget(QLabel("to"))
        row.addWidget(self.stop, 1)
        if with_count:
            row.addWidget(QLabel("n"))
            row.addWidget(self.count)
        self.column = QVBoxLayout(self)
        self.column.setContentsMargins(0, 0, 0, 0)
        self.column.setSpacing(4)
        self.column.addWidget(self.values)
        self.column.addWidget(self.range_box)

    def set_param(self, param: str | None) -> None:
        """Re-target the boxes at `param`: clear them and show the range for numbers."""
        for edit in (self.values, self.start, self.stop):
            edit.clear()
        self.count.setValue(DEFAULT_COUNT)
        self.range_box.setVisible(param in NUMERIC)
        self.setEnabled(param is not None)

    def fill(self, axis: Axis) -> None:
        if axis.values is not None:
            self.values.setText(", ".join(_text(v) for v in axis.values))
        if axis.start is not None:
            self.start.setText(_text(axis.start))
            self.stop.setText(_text(axis.stop))
        if axis.count is not None:
            self.count.setValue(axis.count)

    def axis(self, param: str, key: str, *, with_count: bool) -> Axis:
        text = self.values.text().strip()
        start, stop = self.start.text().strip(), self.stop.text().strip()
        if param not in NUMERIC:
            start = stop = ""
        if text:
            if start or stop:
                raise PlanError(f"{key}: give either values or from/to, not both")
            pieces = [p.strip() for p in text.split(",")]
            if not all(pieces):
                raise PlanError(f"{key}.values: empty entry in {text!r}")
            return Axis(param, values=tuple(
                value_from_text(param, p, f"{key}.values") for p in pieces))
        if not (start or stop):
            return Axis(param)
        if not (start and stop):
            raise PlanError(f"{key}: a range needs both from and to")
        return Axis(param, start=value_from_text(param, start, f"{key}.from"),
                    stop=value_from_text(param, stop, f"{key}.to"),
                    count=self.count.value() if with_count else None)


class GroupRow(QGroupBox):
    def __init__(self, number: int) -> None:
        super().__init__(f"Group by {number}")
        self.param = QComboBox()
        self.param.addItems([NONE_ITEM, *PARAMS])
        self._axis = AxisEdit(with_count=True)
        self.values = self._axis.values
        self.start = self._axis.start
        self.stop = self._axis.stop
        self.count = self._axis.count
        column = QVBoxLayout(self)
        column.setSpacing(4)
        column.addWidget(self.param)
        column.addWidget(self._axis)
        self.param.currentTextChanged.connect(self._retarget)
        self._retarget(self.param.currentText())

    def _retarget(self, name: str) -> None:
        self._axis.set_param(None if name == NONE_ITEM else name)

    def chosen(self) -> str | None:
        name = self.param.currentText()
        return None if name == NONE_ITEM else name

    def axis(self, key: str) -> Axis | None:
        name = self.chosen()
        return None if name is None else self._axis.axis(name, key, with_count=True)

    def set_axis(self, axis: Axis | None) -> None:
        self.param.setCurrentText(NONE_ITEM if axis is None else axis.param)
        self._retarget(self.param.currentText())  # also when the param did not change
        if axis is not None:
            self._axis.fill(axis)


class SweepTab(QWidget):
    def __init__(self, tech, main, solve_fn) -> None:
        super().__init__()
        self.tech = tech
        self.main = main
        self.solve_fn = solve_fn
        self.plan: SweepPlan | None = None
        self._name = "sweep"
        names = tech.stack.names()

        # x axis
        self.x_combo = QComboBox()
        self.x_combo.addItems(PARAMS)
        self._x = AxisEdit(with_count=False)
        self.x_values, self.x_from, self.x_to = self._x.values, self._x.start, self._x.stop
        self._x.set_param(self.x_combo.currentText())
        x_box = QGroupBox("X axis")
        column = QVBoxLayout(x_box)
        column.setSpacing(4)
        column.addWidget(self.x_combo)
        column.addWidget(self._x)

        self.group_rows = [GroupRow(i + 1) for i in range(MAX_GROUP_BY)]

        # layer rules
        self.plane_combo = QComboBox()
        self.plane_combo.addItems(["one_below", "fox", *names])
        self.over_combo = QComboBox()
        self.over_combo.addItems(["top", "none", "one_above", *names])
        self.rules_row = QGroupBox("While layer varies")
        rules = QGridLayout(self.rules_row)
        rules.addWidget(QLabel("ground plane"), 0, 0)
        rules.addWidget(self.plane_combo, 0, 1)
        rules.addWidget(QLabel("over layer"), 1, 0)
        rules.addWidget(self.over_combo, 1, 1)
        rules.setColumnStretch(1, 1)

        self.max_points = QSpinBox()
        self.max_points.setRange(1, 1_000_000)
        self.max_points.setValue(DEFAULT_MAX_POINTS)
        budget = QHBoxLayout()
        budget.addWidget(QLabel("Max points"))
        budget.addWidget(self.max_points)
        budget.addStretch(1)

        self.outputs_list = QListWidget()
        self.outputs_list.setFixedHeight(130)
        for name in outputs.plottable_names():
            item = QListWidgetItem(outputs.by_name(name).label)
            item.setData(Qt.ItemDataRole.UserRole, name)
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Checked)
            self.outputs_list.addItem(item)

        self.fixed_table = QTableWidget(len(PARAMS), 2)
        self.fixed_table.setHorizontalHeaderLabels(["Parameter", "Fixed value"])
        self.fixed_table.verticalHeader().setVisible(False)
        header = self.fixed_table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.fixed_table.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        for r, name in enumerate(PARAMS):
            label = QTableWidgetItem(name)
            label.setFlags(Qt.ItemFlag.ItemIsEnabled)
            self.fixed_table.setItem(r, 0, label)
            self.fixed_table.setItem(r, 1, QTableWidgetItem(""))
        self.fixed_table.setFixedHeight(
            header.sizeHint().height() + sum(
                self.fixed_table.rowHeight(r) for r in range(len(PARAMS))) + 6)
        self._fixed_row = {name: r for r, name in enumerate(PARAMS)}

        self.copy_button = QPushButton("Copy from main tab")
        self.plan_button = QPushButton("Plan")
        self.run_button = QPushButton("Run")
        self.cancel_button = QPushButton("Cancel")
        self.save_button = QPushButton("Save...")
        self.load_button = QPushButton("Load...")
        self.export_button = QPushButton("Export...")
        for b in (self.cancel_button, self.export_button):
            b.setEnabled(False)
        self.preview_label = QLabel()
        self.preview_label.setWordWrap(True)
        self.preview_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.preview_label.setMinimumHeight(70)
        self.preview_label.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft)

        controls = QWidget()
        left = QVBoxLayout(controls)
        left.setSpacing(8)
        left.addWidget(x_box)
        for row in self.group_rows:
            left.addWidget(row)
        left.addWidget(self.rules_row)
        left.addLayout(budget)
        left.addWidget(QLabel("Outputs to plot"))
        left.addWidget(self.outputs_list)
        left.addWidget(QLabel("Fixed values"))
        left.addWidget(self.fixed_table)
        left.addWidget(self.copy_button)
        left.addStretch(1)

        scroll = self.controls_scroll = QScrollArea()
        scroll.setWidget(controls)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        # The buttons and the preview stay in view below the scrolling controls.
        bottom = QVBoxLayout()
        for buttons in ((self.plan_button, self.run_button, self.cancel_button),
                        (self.save_button, self.load_button, self.export_button)):
            line = QHBoxLayout()
            for b in buttons:
                line.addWidget(b)
            bottom.addLayout(line)
        preview_scroll = QScrollArea()
        preview_scroll.setWidget(self.preview_label)
        preview_scroll.setWidgetResizable(True)
        preview_scroll.setFrameShape(QFrame.Shape.NoFrame)
        preview_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        preview_scroll.setMaximumHeight(PREVIEW_HEIGHT)
        bottom.addWidget(preview_scroll)
        left_column = QWidget()
        left_column.setFixedWidth(LEFT_WIDTH)
        column = QVBoxLayout(left_column)
        column.setContentsMargins(0, 0, 0, 0)
        column.addWidget(scroll, 1)
        column.addLayout(bottom)

        self.points: list[PointResult] = []
        self.plot_canvases: dict[str, FigureCanvasQTAgg] = {}
        self._worker: SweepWorker | None = None
        self._last_directory: Path | None = None
        self._run_plan: SweepPlan | None = None
        self._total = 0
        self._dialogs: list[tuple[QDialog, Figure, str]] = []
        self._redraw_timer = QTimer(self)
        self._redraw_timer.setSingleShot(True)
        self._redraw_timer.setInterval(REDRAW_MS)
        self._redraw_timer.timeout.connect(self._redraw)

        self.legend_figure = Figure(figsize=(6, 0.8))
        self.legend_canvas = FigureCanvasQTAgg(self.legend_figure)
        self.legend_canvas.setFixedHeight(70)
        self.status_label = QLabel("")
        self._grid = QGridLayout()
        grid_host = QWidget()
        grid_host.setLayout(self._grid)
        self._plot_scroll = QScrollArea()
        self._plot_scroll.setWidgetResizable(True)
        self._plot_scroll.setWidget(grid_host)
        self.plot_area = QWidget()
        plots = QVBoxLayout(self.plot_area)
        plots.setContentsMargins(0, 0, 0, 0)
        plots.addWidget(self.legend_canvas)
        plots.addWidget(self.status_label)
        plots.addWidget(self._plot_scroll, 1)
        outer = QHBoxLayout(self)
        outer.addWidget(left_column)
        outer.addWidget(self.plot_area, 1)

        self.x_combo.currentTextChanged.connect(self._on_x_changed)
        for row in self.group_rows:
            row.param.currentTextChanged.connect(self._refresh_rules)
        self._refresh_rules()
        self.plan_button.clicked.connect(self.make_plan)
        self.copy_button.clicked.connect(self.copy_from_main)
        self.save_button.clicked.connect(self._save_dialog)
        self.load_button.clicked.connect(self._load_dialog)
        self.run_button.clicked.connect(self.run)
        self.cancel_button.clicked.connect(self.cancel)
        self.export_button.clicked.connect(self._export_dialog)

    # -- layout state -------------------------------------------------------------

    def _on_x_changed(self, name: str) -> None:
        self._x.set_param(name)
        self._refresh_rules()

    def _group_count_max(self, i: int) -> int:
        return self.group_rows[i].count.maximum()

    def _swept(self) -> list[str]:
        return [self.x_combo.currentText(),
                *(g.chosen() for g in self.group_rows if g.chosen())]

    def _refresh_rules(self, *_) -> None:
        self.rules_row.setVisible("layer" in self._swept())

    # -- fixed values -------------------------------------------------------------

    def fixed_values(self) -> dict:
        return self._fixed(PARAMS)

    def _fixed(self, names) -> dict:
        out = {}
        for name in names:
            r = self._fixed_row[name]
            out[name] = value_from_text(name, self.fixed_table.item(r, 1).text(), name)
        return out

    def set_fixed(self, values: dict) -> None:
        # Names absent from `values` keep their current text; a load fills them first
        # with the config defaults (see set_spec).
        for name, value in values.items():
            self.fixed_table.item(self._fixed_row[name], 1).setText(_text(value))

    def copy_from_main(self) -> None:
        try:
            values = asdict(self.main.route())
        except RouteError as exc:
            self.preview_label.setText(str(exc))
            return
        values["max_tran_ns"] = self.main.max_tran_ns()
        self.set_fixed(values)

    # -- the spec -----------------------------------------------------------------

    def spec(self) -> SweepSpec:
        x_param = self.x_combo.currentText()
        x = self._x.axis(x_param, "sweep.x", with_count=False)
        groups = []
        for i, row in enumerate(self.group_rows):
            axis = row.axis(f"sweep.group_by[{i}]")
            if axis is not None:
                groups.append(axis)
        swept = {x_param, *(a.param for a in groups)}
        # A swept parameter has no fixed value, and a varying layer sets its own planes.
        # Their rows are not read, so an empty or bad row there cannot block planning.
        drop = swept | ({"ground_plane", "over_layer"} if "layer" in swept else set())
        fixed = self._fixed([k for k in PARAMS if k not in drop])
        chosen = tuple(
            self.outputs_list.item(i).data(Qt.ItemDataRole.UserRole)
            for i in range(self.outputs_list.count())
            if self.outputs_list.item(i).checkState() == Qt.CheckState.Checked)
        if not chosen:
            raise PlanError("outputs: tick at least one output to plot")
        return SweepSpec(
            name=self._name, max_points=self.max_points.value(), x=x,
            group_by=tuple(groups), plane=self.plane_combo.currentText(),
            over=self.over_combo.currentText(), outputs=chosen, fixed=fixed)

    def set_spec(self, spec: SweepSpec) -> None:
        # Check everything first: a failure must leave the controls as they were.
        for combo, value, key in ((self.plane_combo, spec.plane, "plane"),
                                  (self.over_combo, spec.over, "over")):
            if combo.findText(value) < 0:
                raise PlanError(f"sweep.{key}: {value!r} is not one of "
                                f"{', '.join(combo.itemText(i) for i in range(combo.count()))}")
        if spec.max_points > self.max_points.maximum():
            raise PlanError(f"sweep.max_points: at most {self.max_points.maximum()}")
        for i, axis in enumerate(spec.group_by):
            if axis.count is not None and axis.count > self._group_count_max(i):
                raise PlanError(f"sweep.group_by[{i}].count: at most "
                                f"{self._group_count_max(i)}")
        self._name = spec.name
        self.x_combo.setCurrentText(spec.x.param)
        self._x.set_param(spec.x.param)
        self._x.fill(spec.x)
        for i, row in enumerate(self.group_rows):
            row.set_axis(spec.group_by[i] if i < len(spec.group_by) else None)
        self.max_points.setValue(spec.max_points)
        self.plane_combo.setCurrentText(spec.plane)
        self.over_combo.setCurrentText(spec.over)
        wanted = set(spec.outputs)
        for i in range(self.outputs_list.count()):
            item = self.outputs_list.item(i)
            item.setCheckState(Qt.CheckState.Checked
                               if item.data(Qt.ItemDataRole.UserRole) in wanted
                               else Qt.CheckState.Unchecked)
        # A key the file leaves out takes the config default, as `longhaul sweep` fills it.
        tech = self.tech
        self.set_fixed({**fixed_defaults(tech.cfg, tech.catalog, tech.stack), **spec.fixed})
        self._refresh_rules()

    # -- planning, saving, loading ------------------------------------------------

    def make_plan(self) -> SweepPlan | None:
        self.plan = None
        try:
            spec = self.spec()
            plan = plan_sweep(spec, self.tech.cfg, self.tech.catalog, self.tech.stack,
                              self.tech.th)
            lines = describe(plan, preview(self.tech, plan), max_skip_lines=PREVIEW_SKIPS)
        except PlanError as exc:
            self.preview_label.setText(str(exc))
            return None
        self.plan = plan
        self.preview_label.setText("\n".join(lines))
        return plan

    def save_to(self, path) -> None:
        Path(path).write_text(dump_sweep(self.spec()))

    def load_from(self, path) -> None:
        self.set_spec(load_sweep(Path(path)))

    def _save_dialog(self) -> None:
        path, _ = QFileDialog.getSaveFileName(self, "Save sweep", "sweep.toml",
                                              "Sweep files (*.toml)")
        if not path:
            return
        try:
            self.save_to(path)
        except (PlanError, OSError) as exc:
            self.preview_label.setText(str(exc))

    def _load_dialog(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Load sweep", "", "Sweep files (*.toml)")
        if not path:
            return
        try:
            self.load_from(path)
        except PlanError as exc:
            self.preview_label.setText(str(exc))

    # -- running ------------------------------------------------------------------

    @property
    def worker(self) -> SweepWorker | None:
        return self._worker

    @property
    def running(self) -> bool:
        return self._worker is not None

    def _dark(self) -> bool:
        return self.palette().window().color().lightness() < 128

    def run(self) -> None:
        if self.running:
            return
        plan = self.make_plan()
        if plan is None:
            return
        try:
            directory = new_sweep_dir(self.tech.cache_dir / "sweeps", plan.spec.name)
        except OSError as exc:
            self.status_label.setText(f"error: {exc}")
            return
        job = self.main.jobs.acquire(SWEEP)
        if job is None:
            active = self.main.jobs.active
            self.status_label.setText(
                f"busy: {active.mode} is running" if active is not None else "closing")
            return
        self._run_plan, self._total, self.points = plan, plan.point_count, []
        self._build_plots(plan.spec.outputs)
        self._redraw()
        worker = SweepWorker(self.solve_fn, self.tech, plan, directory, job)
        job.worker = worker
        worker.point.connect(self._on_point)
        worker.finished.connect(self._on_finished)
        self._worker = worker
        self.run_button.setEnabled(False)
        self.cancel_button.setEnabled(True)
        self.export_button.setEnabled(False)
        self._set_running_status()
        worker.start()

    def cancel(self) -> None:
        worker = self._worker
        if worker is not None:
            self.main.jobs.cancel(worker.job.id)

    def _finished_count(self) -> int:
        return sum(p.status != "cancelled" for p in self.points)

    def _set_running_status(self) -> None:
        self.status_label.setText(
            f"running: {self._finished_count()} of {self._total} points")
        worker = self._worker
        if worker is not None:
            self.main.jobs.report(worker.job.id,
                                  f"{self._finished_count()} of {self._total} points")

    def _on_point(self, result: PointResult) -> None:
        worker = self.sender()
        if worker is not self._worker or not self.main.jobs.owns(worker.job.id):
            return  # a late point from a finished run
        self.points.append(result)
        self._set_running_status()
        if not self._redraw_timer.isActive():
            self._redraw_timer.start()

    def _on_finished(self) -> None:
        worker = self.sender()
        if worker is not self._worker:
            return  # a late finish from a run this tab has already left behind
        worker.wait()
        self.main.jobs.release(worker.job.id)  # only the owning job frees the slot
        self._end_run(worker)

    def _end_run(self, worker: SweepWorker) -> None:
        self._worker = None
        self._redraw_timer.stop()
        done = self._finished_count()
        if worker.error is not None:
            text = f"error: {worker.error}"
        elif worker.token.cancelled and done < self._total:
            text = f"cancelled after {done} of {self._total} points"
        else:
            results = [p.result for p in self.points if p.result is not None]
            text = (f"done: {self._total} points ({sum(r.simulated for r in results)} "
                    f"simulated, {sum(r.cached for r in results)} cached)")
        self.status_label.setText(text)
        self._last_directory = worker.directory
        self.run_button.setEnabled(True)
        self.cancel_button.setEnabled(False)
        self.export_button.setEnabled(True)
        self._redraw()

    def shutdown(self) -> None:
        """Cancel a running sweep and wait for its thread."""
        worker = self._worker
        if worker is None:
            return
        worker.finished.disconnect(self._on_finished)
        worker.point.disconnect(self._on_point)  # points still queued must not land
        self.main.jobs.cancel(worker.job.id)
        worker.wait()
        self.main.jobs.release(worker.job.id)
        self._end_run(worker)

    # -- plots --------------------------------------------------------------------

    def _build_plots(self, names) -> None:
        while self._grid.count():
            item = self._grid.takeAt(0)
            if item.widget() is not None:
                item.widget().deleteLater()
        self.plot_canvases = {}
        for k, name in enumerate(names):
            canvas = FigureCanvasQTAgg(Figure(figsize=(4, 3)))
            canvas.setMinimumSize(300, 240)
            canvas.mpl_connect("button_press_event",
                               lambda event, n=name: self._on_click(event, n))
            self.plot_canvases[name] = canvas
            self._grid.addWidget(canvas, k // PLOT_COLUMNS, k % PLOT_COLUMNS)

    def _on_click(self, event, name: str) -> None:
        if event.button == 1:
            self.enlarge(name)

    def _paint(self, fig: Figure, name: str, legend: bool) -> None:
        dark = self._dark()
        fig.clear()
        fig.set_facecolor(SURFACE[dark])
        draw(fig.add_subplot(), self._run_plan, self.points, name, dark)
        if legend:
            handles, labels = legend_handles(self._run_plan, self.points, dark)
            fig.legend(handles, labels, loc="outside right upper", frameon=False,
                       labelcolor="#9c9c9c" if dark else "#666666")
        fig.set_layout_engine("constrained")

    def _redraw(self) -> None:
        plan = self._run_plan
        if plan is None:
            return
        for name, canvas in self.plot_canvases.items():
            self._paint(canvas.figure, name, legend=False)
            canvas.draw_idle()
        dark = self._dark()
        fig = self.legend_figure
        fig.clear()
        fig.set_facecolor(SURFACE[dark])
        handles, labels = legend_handles(plan, self.points, dark)
        fig.legend(handles, labels, loc="center", ncols=max(1, min(len(labels), 4)),
                   frameon=False, labelcolor="#9c9c9c" if dark else "#666666")
        self.legend_canvas.draw_idle()
        for _dialog, dfig, name in self._dialogs:
            self._paint(dfig, name, legend=True)
            dfig.canvas.draw_idle()

    def enlarge(self, name: str) -> QDialog:
        """A non-modal window with one output and its legend."""
        dialog = QDialog(self)
        dialog.setWindowTitle(outputs.by_name(name).label)
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        fig = Figure(figsize=(9, 6))
        canvas = FigureCanvasQTAgg(fig)
        column = QVBoxLayout(dialog)
        column.setContentsMargins(0, 0, 0, 0)
        column.addWidget(canvas)
        dialog.resize(*DIALOG_SIZE)
        entry = (dialog, fig, name)
        self._dialogs.append(entry)
        dialog.destroyed.connect(lambda *_: self._dialogs.remove(entry)
                                 if entry in self._dialogs else None)
        self._paint(fig, name, legend=True)
        dialog.show()
        return dialog

    # -- export -------------------------------------------------------------------

    def export_to(self, directory) -> None:
        directory = Path(directory)
        directory.mkdir(parents=True, exist_ok=True)
        for name in ("points.csv", "sweep.toml"):
            shutil.copy(self._last_directory / name, directory / name)
        names = self._run_plan.spec.outputs
        write_pngs(directory, self._run_plan, self.points, names, dark=False)
        write_html(directory / "index.html", self._run_plan, self.points, names)

    def _export_dialog(self) -> None:
        path = QFileDialog.getExistingDirectory(self, "Export sweep")
        if not path:
            return
        try:
            self.export_to(path)
        except OSError as exc:
            self.status_label.setText(f"error: {exc}")
        except Exception as exc:  # noqa: BLE001 - an exception escaping a slot aborts the app
            self.status_label.setText(f"error: {type(exc).__name__}: {exc}")
