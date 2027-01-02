"""The Sweep tab: plan, geometry, run and plots in one view."""

import html
import math
import threading
import time
from collections import deque
from dataclasses import asdict, dataclass, field, replace
from decimal import Decimal
from functools import partial
from pathlib import Path
from typing import cast

from PyQt6.QtCore import QMetaObject, Qt, QThread, QTimer, pyqtSignal, pyqtSlot
from PyQt6.QtGui import QPalette
from PyQt6.QtWidgets import (
    QButtonGroup,
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidgetItem,
    QPushButton,
    QRadioButton,
    QScrollArea,
    QSpinBox,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from longhaul import outputs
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
from longhaul.gui.jobs import SWEEP, Job
from longhaul.gui.labels import (
    axis_error,
    layer_choice_label,
    layer_rule_prose,
    param_label,
    setting_label,
    setting_unit,
    translate_text,
    vdd_boost_readout,
    vdd_boost_tooltip,
)
from longhaul.gui.labels import (
    error_text as gui_error_text,
)
from longhaul.gui.log_viewer import bind_log_links
from longhaul.gui.session import format_log_link
from longhaul.gui.side_routes import SideRoutesEditor
from longhaul.gui.sweep_hover import (
    SweepHoverCard,
    SweepHoverDialog,
)
from longhaul.gui.sweep_pg import (
    SweepEnlargeDialog,
    SweepLegendWidget,
    SweepPanelPlot,
    point_key,
)
from longhaul.gui.sweep_results import SweepResultsTable
from longhaul.gui.widgets import (
    DENSITY_UNSUPPORTED_HELP,
    FOX_DENSITY_HELP,
    LAYER_ABOVE_HELP,
    LAYER_BELOW_HELP,
    NONE_ABOVE_DENSITY_HELP,
    CheckListWidget,
    PlaneRow,
    SectionHeading,
    bottom_bar,
    read_input_length,
    set_running_indicator,
)
from longhaul.logging_setup import log_tail, logger, study_log_context
from longhaul.model import rc_precheck
from longhaul.ngspice import CancelToken, raise_if_cancelled
from longhaul.sides import SideRoutes
from longhaul.sweep import (
    PlanPreview,
    PointResult,
    SweepPlan,
    cached_routes,
    describe,
    fixed_defaults,
    format_duration,
    full_values,
    pending_preview,
    plan_sweep,
    point_error,
    preview,
    run_sweep,
)
from longhaul.sweep_io import PointsCsv, copy_run_files, new_sweep_dir, write_sweep_toml
from longhaul.sweep_plot import (
    MIN_PLOT_WIDTH,
    plot_columns,
    write_html,
    write_pngs,
)
from longhaul.sweep_spec import (
    DEFAULT_COUNT,
    MAX_GROUP_BY,
    NUMERIC,
    PARAMS,
    Axis,
    HoverSpec,
    SweepSpec,
    dump_sweep,
    load_sweep,
    value_from_text,
)

NONE_ITEM = "(none)"
LEFT_WIDTH = 400
REDRAW_MS = 400  # live plots redraw at most this often, on an unloaded machine
REMOTE_REDRAW_MS = 1000  # calmer baseline over forwarded/remote X11 displays
MAX_REDRAW_MS = 2000  # the slowest adaptive redraw pace on a loaded machine
PLOT_MIN_HEIGHT = 240
DIALOG_SIZE = (900, 600)
PREVIEW_SKIPS = 8  # skip lines the preview shows before "... and N more"
PREVIEW_HEIGHT = 170  # the preview scrolls past this, so the controls keep their space
CHOICES_HEIGHT = 110
RANGE_MODE, LIST_MODE = "Range", "List"
# The GUI does not thin a plan; a loaded sweep file may carry its own budget.
GUI_MAX_POINTS = 1_000_000
COUNT_MS = 180
# A new study starts with the number the tool exists to answer.
DEFAULT_METRIC = "delay_base_s"


def _text(value) -> str:
    """A value as the text of an edit box; floats keep every digit."""
    if isinstance(value, bool):
        return "true" if value else "false"
    return repr(value) if isinstance(value, float) else str(value)


def _estimate(tech, plan: SweepPlan, token: CancelToken) -> PlanPreview | str:
    try:
        return preview(tech, plan, cancel=token)
    except Cancelled:
        raise
    except Exception as exc:  # noqa: BLE001 - a failed estimate must not end a sweep
        known = isinstance(exc, (PlanError, ConfigError))
        return str(exc) if known else f"{type(exc).__name__}: {exc}"


class SweepWorker(QThread):
    """Runs a sweep into `directory`. Every exception is captured in `error`.

    Finished points are coalesced into a mailbox, exactly as the Optimize
    worker does: `on_point` buffers, `updated` fires once when the mailbox
    goes from empty to dirty, and the GUI thread drains it in one batch.
    The legacy `point` signal stays defined for compatibility and is no
    longer emitted per point.
    """

    updated = pyqtSignal()
    point = pyqtSignal(object)
    estimated = pyqtSignal(object)
    phase = pyqtSignal(str)

    def __init__(self, solve_fn, tech, plan: SweepPlan, directory: Path,
                 job: Job, sigma: float | None = None) -> None:
        super().__init__()
        self.job = job
        self.token = job.token
        self.error: str | None = None
        self.has_output = False
        self.directory = directory
        self.sigma = sigma
        self._solve_fn, self._tech, self._plan = solve_fn, tech, plan
        self._lock = threading.Lock()
        self._mailbox: deque = deque()
        self._latest_simulations: int | None = None
        self._dirty = False  # an `updated` emission is pending its drain

    def on_point(self, result: PointResult) -> None:
        """Buffer one finished point; wake the GUI only when going dirty."""
        with self._lock:
            self._mailbox.append(result)
            notify = not self._dirty
            self._dirty = True
        if notify:
            self._notify_updated()

    def on_simulations(self, count: int) -> None:
        """Keep only the latest active simulation count; latest value wins."""
        with self._lock:
            self._latest_simulations = int(count)
            notify = not self._dirty
            self._dirty = True
        if notify:
            self._notify_updated()

    def _notify_updated(self) -> None:
        # Queued, so the burst that follows this first point cannot deliver
        # (and drain) mid-burst however the producer was called: only here,
        # on the GUI thread, does `updated` fire and the dirty flag clear.
        QMetaObject.invokeMethod(self, "_emit_updated", Qt.ConnectionType.QueuedConnection)

    @pyqtSlot()
    def _emit_updated(self) -> None:
        self.updated.emit()

    def drain_all(self) -> tuple[list, int | None]:
        """Take buffered points and the latest active simulation count."""
        with self._lock:
            points = list(self._mailbox)
            self._mailbox.clear()
            simulations = self._latest_simulations
            self._latest_simulations = None
            self._dirty = False
        return points, simulations

    def drain(self) -> list:
        """Take every buffered point, clearing the mailbox."""
        points, _simulations = self.drain_all()
        return points

    def has_pending(self) -> bool:
        with self._lock:
            return bool(self._mailbox) or self._latest_simulations is not None

    def run(self) -> None:
        sweep_id = self.directory.name
        log_path = self.directory / "sweep.log"
        self.log_path = log_path
        with study_log_context(log_path):
            log_it = logger("gui.sweep")
            log_it.verbose("sweep start id=%s dir=%s points=%d",
                           sweep_id, self.directory, self._plan.point_count)
            try:
                tech = self.job.technology(self._tech)
                plan = self._plan
                if tech is not self._tech:
                    self.phase.emit("Checking sweep plan…")
                    try:
                        verified = plan_sweep(plan.spec, tech.cfg, tech.catalog, tech.stack, tech.th,
                                              wire_rc_backend=tech.wire_rc_backend,
                                              rc_precheck=partial(rc_precheck, tech))
                    except PlanError as exc:
                        raise PlanError(f"technology changed the sweep plan: {exc}") from exc
                    if verified != plan:
                        raise PlanError("technology changed the sweep plan. Reopen Longhaul "
                                        "to plan with the current technology.")
                self.phase.emit("Checking cache…")
                self.estimated.emit(_estimate(tech, plan, self.token))
                raise_if_cancelled(self.token)
                self.phase.emit("Saving sweep plan…")
                write_sweep_toml(self.directory, plan, tech, sweep_id, sigma=self.sigma)
                self.phase.emit("")
                with PointsCsv(self.directory / "points.csv") as csv_out:
                    self.has_output = True
                    for result in run_sweep(
                            tech, plan, sweep_id, cancel=self.token,
                            solve_fn=self._solve_fn, sigma=self.sigma,
                            on_simulations=self.on_simulations):
                        csv_out.write(result, sweep_id)
                        self.on_point(result)
                log_it.verbose("sweep finished id=%s", sweep_id)
            except Cancelled:
                self.token.cancel()
                log_it.info("sweep cancelled id=%s", sweep_id)
            except Exception as e:
                log_it.info("sweep failed id=%s: %s", sweep_id, e, exc_info=True)
                known = isinstance(e, (ConfigError, RouteError, SimulationFailed, PlanError))
                self.error = str(e) if known else f"{type(e).__name__}: {e}"


class PreviewWorker(QThread):
    """Reads the solve history off the GUI thread. The tab discards an answer whose
    revision the draft has already left behind."""

    done = pyqtSignal(int, object)

    def __init__(self, revision: int, tech, plan: SweepPlan, token: CancelToken) -> None:
        super().__init__()
        self.revision = revision
        self.token = token
        self._tech, self._plan = tech, plan

    def run(self) -> None:
        try:
            payload = _estimate(self._tech, self._plan, self.token)
        except Cancelled:
            return
        self.done.emit(self.revision, payload)


def _axis_title(key: str) -> str:
    if key == "sweep.x":
        return "Primary axis"
    if key.startswith("sweep.group_by["):
        return "Group by " + str(int(key.split("[", 1)[1].split("]", 1)[0]) + 1)
    return key


def _param_display_scale(param: str | None) -> float:
    """Factor converting a canonical sweep parameter value into its active display unit."""
    if param == "length_um":
        return gui_format.current_units().input_length_scale
    if param == "max_tran_ns":
        return gui_format.current_units().input_time_scale
    return 1.0


def _scale_value(value, scale: float):
    if scale == 1.0 or not isinstance(value, (int, float)) or isinstance(value, bool):
        return value
    return float(Decimal(repr(float(value))) * Decimal(str(scale)))


def _unscale_value(value, scale: float):
    if scale == 1.0 or not isinstance(value, (int, float)) or isinstance(value, bool):
        return value
    return float(Decimal(repr(float(value))) / Decimal(str(scale)))


def _fixed_row_label(param: str) -> str:
    if param in ("length_um", "max_tran_ns"):
        return f"{setting_label(param)} ({setting_unit(param)})"
    return setting_label(param)


def _format_fixed_cell(param: str, canonical_text: str) -> str:
    scale = _param_display_scale(param)
    if scale == 1.0 or not canonical_text.strip():
        return canonical_text
    try:
        val = float(canonical_text)
    except ValueError:
        return canonical_text
    if not math.isfinite(val):
        return canonical_text
    return _text(_scale_value(val, scale))


def _unscale_fixed_cell(param: str, display_text: str) -> str:
    scale = _param_display_scale(param)
    if scale == 1.0 or not display_text.strip():
        return display_text
    try:
        val = float(display_text)
    except ValueError:
        return display_text
    if not math.isfinite(val):
        return display_text
    return _text(_unscale_value(val, scale))


class AxisEdit(QWidget):
    """One parameter's values: a typed choice list, a list, or a from/to range."""

    changed = pyqtSignal()

    def __init__(self, with_count: bool, step_of=None, prefiller=None) -> None:
        super().__init__()
        self._param: str | None = None
        self._sync = False
        self._step_of = step_of
        self._prefiller = prefiller

        self.mode = QComboBox()
        self.mode.addItems([RANGE_MODE, LIST_MODE])
        self.mode.setToolTip("Give a from/to range or an explicit list of values")
        self.values = QLineEdit()
        self.values.setPlaceholderText("a, b, c")
        self.start = QLineEdit()
        self.stop = QLineEdit()
        self.count = QSpinBox()
        self.count.setRange(2, 10_000)
        self.count.setValue(DEFAULT_COUNT)
        self.count.setToolTip("Number of values between from and to")
        self.step = QLineEdit()
        self.step.setPlaceholderText("Step")
        self.step.setToolTip("Spacing between values, in the parameter's units")
        self.by_count = QRadioButton("Number of points")
        self.by_step = QRadioButton("Step size")
        self._sampling = QButtonGroup(self)
        self._sampling.addButton(self.by_count)
        self._sampling.addButton(self.by_step)
        self.range_box = QWidget()
        column = QVBoxLayout(self.range_box)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(4)
        row = QHBoxLayout()
        row.addWidget(QLabel("From"))
        row.addWidget(self.start, 1)
        row.addWidget(QLabel("To"))
        row.addWidget(self.stop, 1)
        self.unit_label = QLabel("")
        self.unit_label.setProperty("role", "muted")
        row.addWidget(self.unit_label)
        column.addLayout(row)
        count_row = QHBoxLayout()
        count_row.addWidget(self.by_count)
        count_row.addWidget(self.count, 1)
        column.addLayout(count_row)
        step_row = QHBoxLayout()
        step_row.addWidget(self.by_step)
        step_row.addWidget(self.step, 1)
        column.addLayout(step_row)
        self.choices = CheckListWidget()
        self.choices.setMaximumHeight(CHOICES_HEIGHT)
        self.column = QVBoxLayout(self)
        self.column.setContentsMargins(0, 0, 0, 0)
        self.column.setSpacing(4)
        self.column.addWidget(self.mode)
        self.column.addWidget(self.values)
        self.column.addWidget(self.range_box)
        self.column.addWidget(self.choices)

        self.mode.currentTextChanged.connect(self._on_mode)
        self.values.textChanged.connect(self._on_values)
        self.start.textChanged.connect(lambda *_: self.changed.emit())
        self.stop.textChanged.connect(lambda *_: self.changed.emit())
        self.count.valueChanged.connect(lambda *_: self.changed.emit())
        self.step.textChanged.connect(lambda *_: self.changed.emit())
        self.by_count.toggled.connect(self._on_sampling)
        self.by_step.toggled.connect(self._on_sampling)
        self.choices.itemChanged.connect(self._on_choice)
        self.set_param(None)

    # -- which editor is showing --------------------------------------------------

    def _apply_mode(self) -> None:
        param = self._param
        if param is None:
            self.mode.setEnabled(False)
            self.values.setVisible(False)
            self.range_box.setVisible(False)
            self.choices.setVisible(False)
            return
        if param not in NUMERIC:
            # A categorical axis has values, not a from/to range. Keep the selector
            # in place so the panel does not jump, but pin it to List and disable it.
            self.mode.blockSignals(True)
            self.mode.setCurrentText(LIST_MODE)
            self.mode.blockSignals(False)
            self.mode.setEnabled(False)
            self.values.setVisible(False)
            self.range_box.setVisible(False)
            self.choices.setVisible(True)
            return
        self.mode.setEnabled(True)
        listing = self.mode.currentText() == LIST_MODE
        self.values.setVisible(listing)
        self.range_box.setVisible(not listing)
        self.choices.setVisible(False)
        self.count.setEnabled(self.by_count.isChecked())
        self.step.setEnabled(self.by_step.isChecked())

    def _on_sampling(self, _checked: bool) -> None:
        if self._sync:
            return
        self.count.setEnabled(self.by_count.isChecked())
        self.step.setEnabled(self.by_step.isChecked())
        if self.by_step.isChecked() and not self.step.text().strip():
            step = self._step_of(self._param) if self._step_of and self._param else None
            if step is not None:
                shown = _scale_value(step, self._display_scale)
                self.step.setText(f"{shown:g}")
        self.changed.emit()

    def set_param(self, param: str | None, choices: tuple = ()) -> None:
        """Re-target the editors at `param`: clear them and show the right one."""
        self._param = param
        self._display_scale = _param_display_scale(param)
        self._sync = True
        try:
            for edit in (self.values, self.start, self.stop, self.step):
                edit.clear()
            self.count.setValue(DEFAULT_COUNT)
            self._sampling.setExclusive(False)
            self.by_count.setChecked(True)
            self.by_step.setChecked(False)
            self._sampling.setExclusive(True)
            self.mode.setCurrentText(RANGE_MODE)
            self.choices.clear()
            for value in choices:
                item = QListWidgetItem(_text(value))
                item.setData(Qt.ItemDataRole.UserRole, value)
                item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                item.setCheckState(Qt.CheckState.Unchecked)
                self.choices.addItem(item)
            self.unit_label.setText(setting_unit(param) if param else "")
        finally:
            self._sync = False
        if self._prefiller is not None:
            self._prefiller(self, param)
        self._apply_mode()
        self.setEnabled(param is not None)

    def refresh_units(self) -> None:
        """Update displayed unit and convert numeric axis text when global units change."""
        param = self._param
        new_scale = _param_display_scale(param)
        self.unit_label.setText(setting_unit(param) if param else "")
        old_scale = getattr(self, "_display_scale", 1.0)
        if new_scale == old_scale:
            return
        factor = Decimal(str(new_scale)) / Decimal(str(old_scale))

        def _convert(text: str) -> str:
            raw = text.strip()
            if not raw:
                return text
            try:
                num = float(raw)
            except ValueError:
                return text
            if not math.isfinite(num):
                return text
            return _text(float(Decimal(repr(num)) * factor))

        self._sync = True
        try:
            for box in (self.start, self.stop, self.step):
                box.setText(_convert(box.text()))
            raw_vals = self.values.text().strip()
            if raw_vals and param in NUMERIC:
                self.values.setText(", ".join(_convert(p) for p in raw_vals.split(",")))
            self._display_scale = new_scale
        finally:
            self._sync = False

    def set_mode(self, name: str) -> None:
        """Switch between the two numeric editors, clearing the one being left."""
        if name == self.mode.currentText():
            return
        if name == LIST_MODE:
            self.start.clear()
            self.stop.clear()
        else:
            self.values.clear()
        self.mode.setCurrentText(name)

    def _on_mode(self, _name: str) -> None:
        self._apply_mode()
        self.changed.emit()

    # -- the typed choices and the list text agree --------------------------------

    def _on_values(self, _text: str) -> None:
        self._sync_checks()
        self.changed.emit()

    def _sync_checks(self) -> None:
        if self._sync:
            return
        self._sync = True
        try:
            wanted = {p.strip() for p in self.values.text().split(",") if p.strip()}
            for i in range(self.choices.count()):
                item = self.choices.item(i)
                item.setCheckState(
                    Qt.CheckState.Checked
                    if _text(item.data(Qt.ItemDataRole.UserRole)) in wanted
                    else Qt.CheckState.Unchecked)
        finally:
            self._sync = False

    def _on_choice(self, _item) -> None:
        if self._sync:
            return
        self._sync = True
        try:
            picked = [_text(self.choices.item(i).data(Qt.ItemDataRole.UserRole))
                      for i in range(self.choices.count())
                      if self.choices.item(i).checkState() == Qt.CheckState.Checked]
            self.values.setText(", ".join(picked))
        finally:
            self._sync = False
        self.changed.emit()

    # -- the axis ----------------------------------------------------------------

    def fill(self, axis: Axis) -> None:
        scale = getattr(self, "_display_scale", _param_display_scale(axis.param))
        self._sync = True
        try:
            if axis.values is not None:
                self.values.setText(
                    ", ".join(_text(_scale_value(v, scale)) for v in axis.values))
                if axis.param in NUMERIC:
                    self.mode.setCurrentText(LIST_MODE)
                    self.start.clear()
                    self.stop.clear()
            if axis.start is not None:
                if axis.param in NUMERIC:
                    self.mode.setCurrentText(RANGE_MODE)
                    self.values.clear()
                self.start.setText(_text(_scale_value(axis.start, scale)))
                self.stop.setText(_text(_scale_value(axis.stop, scale)))
            self._sampling.setExclusive(False)
            if axis.step is not None:
                self.by_count.setChecked(False)
                self.by_step.setChecked(True)
            else:
                self.by_count.setChecked(True)
                self.by_step.setChecked(False)
            self._sampling.setExclusive(True)
            if axis.step is not None:
                self.step.setText(_text(_scale_value(axis.step, scale)))
            else:
                self.count.setValue(axis.count if axis.count is not None else DEFAULT_COUNT)
        finally:
            self._sync = False
        self._apply_mode()
        self._sync_checks()

    def axis(self, param: str, key: str, *, with_count: bool) -> Axis:
        scale = getattr(self, "_display_scale", _param_display_scale(param))
        text = self.values.text().strip()
        start, stop = self.start.text().strip(), self.stop.text().strip()
        if param not in NUMERIC:
            start = stop = ""
        prefix = _axis_title(key)
        label = setting_label(param)
        if text:
            if start or stop:
                raise PlanError(f"{prefix}: {label} needs values or From and To, not both")
            pieces = [p.strip() for p in text.split(",")]
            if not all(pieces):
                raise PlanError(f"{prefix}: {label} has an empty list entry in {text!r}")
            return Axis(param, values=tuple(
                _unscale_value(value_from_text(param, p, f"{prefix}: {label}"), scale)
                for p in pieces))
        if not (start or stop):
            if self.mode.currentText() == LIST_MODE:
                return Axis(param)
            raise PlanError(axis_error(key, param, "needs From and To"))
        if not (start and stop):
            raise PlanError(axis_error(key, param, "needs From and To"))
        axis = Axis(
            param,
            start=_unscale_value(
                value_from_text(param, start, f"{prefix}: {label} From"), scale),
            stop=_unscale_value(
                value_from_text(param, stop, f"{prefix}: {label} To"), scale),
        )
        if self.by_step.isChecked():
            text = self.step.text().strip()
            if not text:
                raise PlanError(f"{prefix}: {label} needs a step size")
            step = _unscale_value(
                value_from_text(param, text, f"{prefix}: {label} Step"), scale)
            if not step > 0:
                raise PlanError(f"{prefix}: {label} step must be above 0")
            return replace(axis, step=step)
        if self.by_count.isChecked():
            return replace(axis, count=self.count.value())
        return replace(axis, count=DEFAULT_COUNT)


class GroupRow(QWidget):
    """One grouping axis, revealed by **Add grouping**."""

    def __init__(self, number: int, choices_of, step_of=None,
                 allowed_params: tuple[str, ...] = PARAMS, prefiller=None) -> None:
        super().__init__()
        self._choices_of = choices_of
        self.param = QComboBox()
        self.param.addItem("(None)", NONE_ITEM)
        for name in allowed_params:
            self.param.addItem(param_label(name), name)
        self.remove_button = QPushButton("Remove")
        self._axis = AxisEdit(with_count=True, step_of=step_of, prefiller=prefiller)
        self.values = self._axis.values
        self.start = self._axis.start
        self.stop = self._axis.stop
        self.count = self._axis.count
        self.mode = self._axis.mode
        self.choices = self._axis.choices
        head = QHBoxLayout()
        head.setContentsMargins(0, 0, 0, 0)
        head.addWidget(self.param, 1)
        head.addWidget(self.remove_button)
        column = QVBoxLayout(self)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(4)
        self.heading = SectionHeading(f"Group by {number}")
        column.addWidget(self.heading)
        column.addLayout(head)
        column.addWidget(self._axis)
        self.param.currentIndexChanged.connect(self._retarget)
        self._retarget()

    @property
    def changed(self):
        return self._axis.changed

    def _retarget(self, *_args) -> None:
        param = self.current_param()
        self._axis.set_param(param, self._choices_of(param) if param else ())

    def current_param(self) -> str | None:
        data = self.param.currentData()
        return None if data in (None, NONE_ITEM) else data

    def chosen(self) -> str | None:
        return self.current_param()

    def axis(self, key: str) -> Axis | None:
        name = self.chosen()
        return None if name is None else self._axis.axis(name, key, with_count=True)

    def set_axis(self, axis: Axis | None) -> None:
        index = self.param.findData(NONE_ITEM if axis is None else axis.param)
        self.param.setCurrentIndex(max(index, 0))
        self._retarget()  # also when the param did not change
        if axis is not None:
            self._axis.fill(axis)


@dataclass
class RunSnapshot:
    """One sweep run: the inputs it was planned from, its points and its directory.

    The plan is the run's own snapshot, so a later edit of the draft can never
    change what its plots and its export describe.
    """

    plan: SweepPlan
    spec: SweepSpec
    directory: Path
    preview: PlanPreview | str | None = None
    points: list[PointResult] = field(default_factory=list)
    error: str | None = None
    cancelled: bool = False
    finished: bool = False
    started: float = 0.0
    elapsed: float = 0.0

    @property
    def sweep_id(self) -> str:
        return self.directory.name


class SweepTab(QWidget):
    def __init__(self, tech, main, solve_fn) -> None:
        super().__init__()
        self.tech = tech
        self.main = main
        self.solve_fn = solve_fn
        self.current_path: Path | None = None
        self.plan: SweepPlan | None = None
        self._name = "sweep"
        self._revision = 0
        self._loading = True
        self._run: RunSnapshot | None = None  # the newest attempt
        self._shown: RunSnapshot | None = None  # the run the plots describe
        self._export_run: RunSnapshot | None = None  # the run Export writes
        self._log_path: Path | None = None
        self._redraw_pending = False
        self._displayed_plan: SweepPlan | None = None
        self._solve_ranges: dict[str, tuple[float, float]] = {}
        self._capture_solve_ranges()
        names = tech.stack.names()

        def choices_of(param: str | None) -> tuple:
            if param is None or param in NUMERIC:
                return ()
            return full_values(param, tech.cfg, tech.catalog, tech.stack,
                               tech.wire_rc_backend)

        backend = getattr(tech, "wire_rc_backend", None)
        supports_planes = backend is None or backend.supports_over_under_planes()
        supports_density = backend is None or backend.supports_layer_density()
        sweepable_params = tuple(
            p for p in PARAMS
            if supports_density or p not in ("below_density", "above_density"))

        # the primary axis
        self.x_combo = QComboBox()
        for name in sweepable_params:
            self.x_combo.addItem(param_label(name), name)
        self._x = AxisEdit(with_count=False, step_of=self._param_step,
                           prefiller=self._prefill_axis)
        self.x_values, self.x_from, self.x_to = self._x.values, self._x.start, self._x.stop
        self._x.set_param(self._x_param(), choices_of(self._x_param()))
        x_box = QWidget()
        column = QVBoxLayout(x_box)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(4)
        self.axis_heading = SectionHeading("Primary Axis")
        column.addWidget(self.axis_heading)
        column.addWidget(self.x_combo)
        column.addWidget(self._x)

        # grouping sits behind the first axis until it is asked for
        self.add_group_button = QPushButton("Add grouping")
        self.group_rows = [GroupRow(i + 1, choices_of, step_of=self._param_step,
                                    allowed_params=sweepable_params)
                           for i in range(MAX_GROUP_BY)]
        for row in self.group_rows:
            row.hide()

        # layer rules
        self.below_plane = PlaneRow(
            "Metal below", sentinel="fox", display=layer_choice_label,
            tooltip=LAYER_BELOW_HELP)
        self.below_combo = self.below_plane.combo
        self.below_check = self.below_plane.check
        self.below_metal_check = self.below_check
        self.below_plane.configure(
            ["one_below", *names] if supports_planes else [],
            "one_below" if supports_planes else "fox",
            sentinel_available=True, default="one_below")
        self.above_plane = PlaneRow(
            "Metal above", sentinel="none", display=layer_choice_label,
            tooltip=LAYER_ABOVE_HELP)
        self.above_combo = self.above_plane.combo
        self.above_check = self.above_plane.check
        self.above_metal_check = self.above_check
        self.above_plane.configure(
            ["one_above", *names] if supports_planes else [],
            "one_above" if supports_planes else "none",
            sentinel_available=True, default="one_above")
        self.rules_row = QWidget()
        rules_column = QVBoxLayout(self.rules_row)
        rules_column.setContentsMargins(0, 0, 0, 0)
        rules_column.setSpacing(4)
        self.rules_heading = SectionHeading("While Layer Varies")
        rules_column.addWidget(self.rules_heading)
        rules_column.addWidget(self.below_plane)
        rules_column.addWidget(self.above_plane)
        self.geometry_label = QLabel()
        self.geometry_label.setWordWrap(True)
        self.geometry_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)

        # The GUI plans the real sweep and shows its size; there is no thinning
        # budget to set here. A loaded sweep file keeps its own max_points.
        self._max_points = GUI_MAX_POINTS
        self.point_count_label = QLabel("—")
        budget = QHBoxLayout()
        budget.addWidget(QLabel("Total points"))
        budget.addWidget(self.point_count_label)
        budget.addStretch(1)

        self.outputs_list = CheckListWidget()
        self.outputs_list.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.outputs_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        for name in outputs.plottable_names():
            output = outputs.by_name(name)
            item = QListWidgetItem(gui_format.unit_text(output.label))
            item.setData(Qt.ItemDataRole.UserRole, name)
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Checked if name == DEFAULT_METRIC
                               else Qt.CheckState.Unchecked)
            self.outputs_list.addItem(item)
        list_rows = self.outputs_list.count()
        row_h = self.outputs_list.sizeHintForRow(0) if list_rows else 0
        if row_h <= 0:
            row_h = self.outputs_list.fontMetrics().height() + 4
        self.outputs_list.setFixedHeight(
            row_h * list_rows + 2 * self.outputs_list.frameWidth())
        self.copy_button = QPushButton("Import Solve tab parameters")
        self.side_routes = SideRoutesEditor(self, plan=False)
        # One table: every parameter and its fixed value, or the values the sweep
        # will try. A swept row is read-only and greyed; its cell says what varies.
        # N sigma sits in PARAMS like any other axis; it is not a route field,
        # so Import Solve tab parameters leaves its row alone.
        self.fixed_table = QTableWidget(len(PARAMS), 2)
        self.fixed_table.setHorizontalHeaderLabels(["Parameter", "Values"])
        self.fixed_table.verticalHeader().setVisible(False)
        header = self.fixed_table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.fixed_table.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.fixed_table.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._fixed_row = {name: r for r, name in enumerate(PARAMS)}
        self._fixed_text: dict[str, str] = {"sigma": _text(tech.cfg.variation_sigma)}
        for r, name in enumerate(PARAMS):
            label_text = _fixed_row_label(name)
            label = QTableWidgetItem(label_text)
            label.setData(Qt.ItemDataRole.UserRole, name)
            label.setFlags(Qt.ItemFlag.ItemIsEnabled)
            label.setToolTip(label_text)
            self.fixed_table.setItem(r, 0, label)
            self.fixed_table.setItem(r, 1, QTableWidgetItem(""))
        self.fixed_table.setFixedHeight(
            header.sizeHint().height() + sum(
                self.fixed_table.rowHeight(r) for r in range(self.fixed_table.rowCount()))
            + 2 * self.fixed_table.frameWidth() + 2)
        self.vdd_boost_voltage_label = QLabel("")
        self.vdd_boost_voltage_label.setWordWrap(True)
        _lib_v = getattr(getattr(tech, "pvt", None), "voltage", 1.08)
        self.vdd_boost_voltage_label.setToolTip(vdd_boost_tooltip(_lib_v))

        self.plan_button = QPushButton("Plan")
        self.plan_button.setToolTip(
            "Check the draft and list the routes it would solve; nothing runs.")
        self.run_button = QPushButton("Run sweep")
        self.run_button.setProperty("primary", True)
        self.save_now_button = QPushButton("Save")
        self.save_now_button.setEnabled(False)
        self.save_now_button.setToolTip("Load a file or use Save as first")
        self.save_button = QPushButton("Save as…")
        self.load_button = QPushButton("Load…")
        self.export_button = QPushButton("Export…")
        self.enlarge_button = QPushButton("Enlarge")
        self.hover_data_button = QPushButton("Hover data…")
        self.hover_data_button.setToolTip(
            "Choose which parameters and metrics appear when hovering over Sweep plots")
        self.enlarge_combo = QComboBox()
        self.enlarge_combo.setPlaceholderText("Plot")
        # Wide enough for the metric names it lists, never clipped to "Base de".
        self.enlarge_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToContents)
        self.enlarge_combo.setEnabled(False)
        for b in (self.export_button, self.enlarge_button):
            b.setEnabled(False)
        self.preview_label = QLabel()
        self.preview_label.setWordWrap(True)
        self.preview_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.preview_label.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft)
        self.status_label = QLabel("")
        self.log_label = QLabel("")
        bind_log_links(self.log_label, self)
        self.log_label.setWordWrap(True)
        self.log_label.setVisible(False)

        controls = QWidget()
        left = QVBoxLayout(controls)
        left.setSpacing(8)
        left.addWidget(x_box)
        left.addWidget(self.add_group_button)
        for row in self.group_rows:
            left.addWidget(row)
        left.addWidget(self.rules_row)
        left.addWidget(self.geometry_label)
        left.addLayout(budget)
        left.addWidget(SectionHeading("Metrics to Plot"))
        left.addWidget(self.outputs_list)
        left.addWidget(SectionHeading("Neighbor Routes"))
        left.addWidget(self.side_routes)
        left.addWidget(SectionHeading("Parameters and Values"))
        left.addWidget(self.fixed_table)
        left.addWidget(self.vdd_boost_voltage_label)
        left.addStretch(1)

        scroll = self.controls_scroll = self.settings_scroll = QScrollArea()
        scroll.setWidget(controls)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        # The action row, the run summary and the preview stay in view below the
        # scrolling controls, so Run sweep is always reachable.
        self.summary_label = QLabel("no run yet")
        self.summary_label.setWordWrap(True)
        self.draft_label = QLabel("")
        self.draft_label.setWordWrap(True)
        actions = QHBoxLayout()
        actions.addWidget(self.run_button)
        actions.addWidget(self.plan_button)
        actions.addStretch(1)
        bottom = QVBoxLayout()
        bottom.addLayout(actions)
        bottom.addWidget(self.summary_label)
        bottom.addWidget(self.draft_label)
        preview_scroll = self.preview_scroll = QScrollArea()
        preview_scroll.setWidget(self.preview_label)
        preview_scroll.setWidgetResizable(True)
        preview_scroll.setFrameShape(QFrame.Shape.NoFrame)
        preview_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        preview_scroll.setMaximumHeight(PREVIEW_HEIGHT)
        preview_scroll.setVisible(False)
        preview_scroll.setFixedHeight(0)
        bottom.addWidget(preview_scroll)
        left_column = QWidget()
        left_column.setFixedWidth(LEFT_WIDTH)
        column = QVBoxLayout(left_column)
        column.setContentsMargins(0, 0, 0, 0)
        column.addWidget(self.copy_button)
        column.addWidget(scroll, 1)
        column.addLayout(bottom)

        self.plot_panels: dict[str, SweepPanelPlot] = {}
        self._selected_point_key: tuple | None = None
        self._hover_spec: HoverSpec = HoverSpec()
        self._hover_card = SweepHoverCard(self)
        self._plots_dirty = False
        self._flush_scheduled = False
        self._columns = 1
        self._painted_run: RunSnapshot | None = None
        self._painted_count = -1
        self._painted_finished = False
        self._painted_names: set[str] = set()
        self._incremental_redraw = False
        self._worker: SweepWorker | None = None
        self._preview_worker: PreviewWorker | None = None
        self._preview_workers: set[PreviewWorker] = set()
        self._total = 0
        self._simulations = 0
        self._capacity = 0
        self._phase = ""
        self._last_status_at = 0.0
        self._last_redraw_ms = 0.0  # wall time of the last plot redraw
        self._dialogs: list[SweepEnlargeDialog] = []
        self._redraw_timer = QTimer(self)
        self._redraw_timer.setSingleShot(True)
        self._redraw_timer.setInterval(REDRAW_MS)
        self._redraw_timer.timeout.connect(self._redraw)
        self._status_timer = QTimer(self)
        self._status_timer.setSingleShot(True)
        self._status_timer.timeout.connect(self._on_status_flush)
        self._elapsed_timer = QTimer(self)
        self._elapsed_timer.setInterval(1000)
        self._elapsed_timer.timeout.connect(self._on_elapsed_tick)
        self.main.jobs.changed.connect(self._on_jobs_changed)
        self._count_timer = QTimer(self)
        self._count_timer.setSingleShot(True)
        self._count_timer.setInterval(COUNT_MS)
        self._count_timer.timeout.connect(self._preview_count)

        self.legend_widget = SweepLegendWidget(self)
        self._grid = QGridLayout()
        self._grid_host = QWidget()
        self._grid_host.setLayout(self._grid)
        self._plot_scroll = QScrollArea()
        self._plot_scroll.setWidgetResizable(True)
        self._plot_scroll.setWidget(self._grid_host)
        self._plot_scroll.setVisible(False)
        self.plot_area = QWidget()
        plots = QVBoxLayout(self.plot_area)
        plots.setContentsMargins(0, 0, 0, 0)
        self.plot_hint = QLabel(
            "Choose the axis and metrics, then Plan to preview or Run sweep.")
        self.plot_hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.plot_hint.setWordWrap(True)
        self.plot_hint.setProperty("role", "muted")
        plots.addWidget(self.plot_hint, 1)
        plots.addWidget(self.legend_widget)
        plots.addWidget(self._plot_scroll, 1)

        self.results_table = SweepResultsTable(self)
        self.results_table.pointSelected.connect(self._on_table_point_selected)
        self.results_table.solveRequested.connect(self.send_to_solve)
        self.results_table.columnsRequested.connect(self.open_columns_dialog)
        self.results_table.columnLayoutChanged.connect(self._store_column_layout)
        self.apply_column_layout()

        self.results_split = QSplitter(Qt.Orientation.Vertical)
        self.results_split.addWidget(self.results_table)
        self.results_split.addWidget(self.plot_area)
        self.results_split.setChildrenCollapsible(False)
        self.results_split.setHandleWidth(6)
        self.results_split.setStretchFactor(0, 0)
        self.results_split.setStretchFactor(1, 1)
        self.results_split.setSizes([220, 420])

        content = QHBoxLayout()
        content.addWidget(left_column)
        content.addWidget(self.results_split, 1)
        self.bottom_bar = bottom_bar(
            self.save_now_button, self.save_button, self.load_button,
            (self.export_button, self.enlarge_combo, self.enlarge_button,
             self.hover_data_button),
            self.status_label)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(8, 8, 8, 8)
        outer.addLayout(content, 1)
        outer.addWidget(self.log_label)
        outer.addLayout(self.bottom_bar)

        self.x_combo.currentIndexChanged.connect(self._on_x_changed)
        self._x.changed.connect(self._mark_changed)
        self._x.changed.connect(self._refresh_params_table)
        for row in self.group_rows:
            row.param.currentIndexChanged.connect(self._on_group_changed)
            row.changed.connect(self._mark_changed)
            row.changed.connect(self._refresh_params_table)
            row.remove_button.clicked.connect(lambda _=False, r=row: self._remove_group(r))
        self.add_group_button.clicked.connect(self.add_grouping)
        self.below_plane.changed.connect(self._on_rules_changed)
        self.above_plane.changed.connect(self._on_rules_changed)
        self.outputs_list.itemChanged.connect(self._on_metric_changed)
        self.fixed_table.itemChanged.connect(self._on_fixed_changed)
        self.plan_button.clicked.connect(self.make_plan)
        self.copy_button.clicked.connect(self.copy_from_main)
        self.side_routes.changed.connect(self._mark_changed)
        self.save_now_button.clicked.connect(self.save_now)
        self.save_button.clicked.connect(self._save_dialog)
        self.load_button.clicked.connect(self._load_dialog)
        self.run_button.clicked.connect(self.run)
        self.export_button.clicked.connect(self._export_dialog)
        self.enlarge_button.clicked.connect(self.enlarge_selected)
        self.hover_data_button.clicked.connect(self.open_hover_dialog)

        self._loading = False
        self._refresh_plane_enabled()
        self._refresh_rules()
        self._refresh_params_table()

    # -- layout state -------------------------------------------------------------

    def _capture_solve_ranges(self) -> dict[str, tuple[float, float]]:
        ranges: dict[str, tuple[float, float]] = {}
        try:
            length = self.main.route().length_um
        except (RouteError, AttributeError, IndexError, ValueError):
            try:
                length = read_input_length(self.main.length_edit.text())
            except (AttributeError, ValueError):
                length = None
        if length is not None:
            ranges["length_um"] = (length / 5.0, length)
        for name, attr in (
                ("width_factor", "width_slider"),
                ("spacing_factor", "spacing_slider"),
                ("below_scale", "below_scale_slider"),
                ("above_scale", "above_scale_slider"),
                ("below_density", "below_density_slider"),
                ("above_density", "above_density_slider"),
                ("supply_pin_ohms", "supply_slider"),
                ("vdd_boost_pct", "vdd_boost_slider"),
                ("decap_pin_ohms", "decap_pin_slider"),
                ("max_tran_ns", "tran_slider"),
                ("sigma", "sigma_slider")):
            slider = getattr(self.main, attr, None)
            if slider is not None:
                ranges[name] = (slider.minimum(), slider.maximum())
        self._solve_ranges = ranges
        return ranges

    def _prefill_axis(self, edit: AxisEdit, param: str | None) -> None:
        if param not in self._solve_ranges:
            return
        if edit.start.text().strip() or edit.stop.text().strip():
            return
        start, stop = self._solve_ranges[param]
        scale = getattr(edit, "_display_scale", _param_display_scale(param))
        edit.start.blockSignals(True)
        edit.stop.blockSignals(True)
        try:
            edit.start.setText(_text(_scale_value(start, scale)))
            edit.stop.setText(_text(_scale_value(stop, scale)))
        finally:
            edit.start.blockSignals(False)
            edit.stop.blockSignals(False)

    def _x_param(self) -> str | None:
        return self.x_combo.currentData()

    def _on_x_changed(self, _index: int) -> None:
        name = self._x_param()
        self._x.set_param(name, self._choices_of(name))
        self._refresh_rules()
        self._refresh_params_table()
        self._mark_changed()

    def _on_group_changed(self, *_args) -> None:
        self._refresh_rules()
        self._refresh_params_table()
        self._mark_changed()

    def _choices_of(self, param: str | None) -> tuple:
        if param is None or param in NUMERIC:
            return ()
        return full_values(param, self.tech.cfg, self.tech.catalog, self.tech.stack,
                           self.tech.wire_rc_backend)

    def _group_count_max(self, i: int) -> int:
        return self.group_rows[i].count.maximum()

    def _swept(self) -> list[str]:
        return [self._x_param(),
                *(g.chosen() for g in self.group_rows if g.chosen())]

    def _refresh_rules(self, *_) -> None:
        self.rules_row.setVisible("layer" in self._swept())

    def add_grouping(self) -> None:
        """Reveal the next grouping axis behind the primary one."""
        for row in self.group_rows:
            if row.isHidden():
                row.show()
                self._mark_changed()
                return

    def _remove_group(self, row: GroupRow) -> None:
        row.set_axis(None)
        row.hide()
        self._refresh_rules()
        self._mark_changed()

    def _mark_changed(self, *_args) -> None:
        if self._loading:
            return
        self._revision += 1
        self._stop_preview()
        self._displayed_plan = None
        self.geometry_label.clear()
        self._set_preview_text("")
        self.point_count_label.setText("planning…")
        self._count_timer.start()
        self._refresh_draft()

    @property
    def revision(self) -> int:
        """The draft's revision: every control edit starts the next one."""
        return self._revision

    # -- fixed values -------------------------------------------------------------

    def set_max_points(self, value: int) -> None:
        """Set the planning budget programmatically; the GUI itself does not expose it."""
        self._max_points = int(value)
        self._mark_changed()

    def sigma(self) -> float:
        """The N-sigma value this sweep runs with, from the table's last row."""
        text = self._fixed_text.get("sigma", "")
        try:
            value = float(text)
        except ValueError:
            raise PlanError(f"N sigma: {text!r} is not a number") from None
        if value < 0:
            raise PlanError(f"N sigma must be non-negative, got {value:g}")
        return value

    def sigma_override(self) -> float | None:
        """The sweep's N-sigma when it differs from the config's."""
        value = self.sigma()
        return None if value == self.tech.cfg.variation_sigma else value

    def fixed_values(self) -> dict:
        """Every stored fixed value, including one currently swept: the plan drops
        the swept rows, but an import still replaces the underlying value."""
        return self._fixed(PARAMS)

    def _fixed(self, names) -> dict:
        out = {}
        for name in names:
            out[name] = value_from_text(name, self._fixed_text.get(name, ""),
                                        setting_label(name))
        return out

    def set_fixed(self, values: dict) -> None:
        # Names absent from `values` keep their current text; a load fills them first
        # with the config defaults (see set_spec).
        swept = self._swept()
        for name, value in values.items():
            self._fixed_text[name] = _text(value)
        self._refresh_params_table(keep=set(values) - swept)

    def _swept(self) -> set[str]:
        swept = {self._x_param()}
        for row in self.group_rows:
            if row.chosen() in PARAMS:
                swept.add(row.chosen())
        return swept

    def _edit_text(self, param: str, edit, with_count: bool) -> str:
        """The axis editor's current text, without validating a half-typed range."""
        values = edit.values.text().strip()
        if param in NUMERIC:
            if values:
                return values
            start, stop = edit.start.text().strip(), edit.stop.text().strip()
            if not (start or stop):
                return "all"
            if not (start and stop):
                return f"{start or '?'}:{stop or '?'}"
            try:
                if edit.by_step.isChecked() and edit.step.text().strip():
                    return f"{start}:{stop}:{edit.step.text().strip()}"
                if edit.by_count.isChecked() or with_count:
                    count = (edit.count.value() if edit.by_count.isChecked()
                             else DEFAULT_COUNT)
                    step = ((float(stop) - float(start)) / (count - 1)
                            if count > 1 else 0.0)
                else:  # auto: show the parameter's own step
                    step = self._param_step(param) or 0.0
            except ValueError:
                return f"{start}:{stop}"
            return f"{start}:{stop}:{step:g}"
        return values or "all"

    def _param_step(self, param: str) -> float | None:
        cfg = self.tech.cfg
        if param == "sigma":
            return 0.5
        if param == "length_um":
            return cfg.length_step_um
        if param == "max_tran_ns":
            return cfg.max_tran_step_ns
        rng = getattr(cfg, param, None)
        return getattr(rng, "step", None)

    def _on_rules_changed(self, *_args) -> None:
        self._refresh_plane_enabled()
        self._refresh_params_table()
        self._mark_changed()

    def _supports_density(self) -> bool:
        backend = getattr(self.tech, "wire_rc_backend", None)
        return backend is None or backend.supports_layer_density()

    def _supports_planes(self) -> bool:
        backend = getattr(self.tech, "wire_rc_backend", None)
        return backend is None or backend.supports_over_under_planes()

    def _below_plane_choices(self) -> list[str]:
        return (["one_below", *self.tech.stack.names()]
                if self._supports_planes() else [])

    def _above_plane_choices(self) -> list[str]:
        return (["one_above", *self.tech.stack.names()]
                if self._supports_planes() else [])

    def _refresh_plane_enabled(self) -> None:
        if not self._supports_planes():
            self.below_check.setToolTip(DENSITY_UNSUPPORTED_HELP)
            self.above_check.setToolTip(DENSITY_UNSUPPORTED_HELP)
        else:
            self.below_check.setToolTip("")
            self.above_check.setToolTip("")

    def _plane_absent(self, name: str, swept: set[str]) -> bool:
        if name == "below_density" or name == "below_scale":
            if "layer" in swept:
                return self.below_plane.value().lower() == "fox"
            return ("below_layer" not in swept
                    and str(self._fixed_text.get("below_layer", "")).upper() == "FOX")
        if "layer" in swept:
            return self.above_plane.value() == "none"
        return ("above_layer" not in swept
                and self._fixed_text.get("above_layer", "") == "none")

    def _density_disabled_reason(self, name: str, swept: set[str]) -> str | None:
        if name not in ("below_density", "above_density"):
            return None
        if not self._supports_density():
            return DENSITY_UNSUPPORTED_HELP
        if self._plane_absent(name, swept):
            return (FOX_DENSITY_HELP if name == "below_density"
                    else NONE_ABOVE_DENSITY_HELP)
        return None

    def _scale_disabled_reason(self, name: str, swept: set[str]) -> str | None:
        if name not in ("below_scale", "above_scale"):
            return None
        if self._plane_absent(name, swept):
            return ("FOX substrate is never scaled." if name == "below_scale"
                    else "No metal layer is selected above the route.")
        return None

    def _refresh_params_table(self, keep=()) -> None:
        """Show fixed values in editable cells; swept rows become grey read-only
        summaries of what the axis will try."""
        axes = {self._x_param(): (self._x, False)}
        for row in self.group_rows:
            if row.chosen() in PARAMS:
                axes[row.chosen()] = (row._axis, True)
        swept = {name for name in axes if name is not None}
        muted = self.palette().color(QPalette.ColorRole.PlaceholderText)
        self.fixed_table.blockSignals(True)
        try:
            for name in PARAMS:
                row_idx = self._fixed_row[name]
                label_item = self.fixed_table.item(row_idx, 0)
                if label_item is not None:
                    label_text = _fixed_row_label(name)
                    label_item.setText(label_text)
                    label_item.setToolTip(label_text)
                item = self.fixed_table.item(row_idx, 1)
                disabled_reason = (self._density_disabled_reason(name, swept)
                                   or self._scale_disabled_reason(name, swept))
                if name in axes:
                    edit, with_count = axes[name]
                    text = self._edit_text(name, edit, with_count)
                    item.setText(text)
                    item.setFlags(Qt.ItemFlag.ItemIsEnabled)
                    item.setForeground(muted)
                    item.setToolTip(
                        f"{text}\nswept by the plan" if text else "swept by the plan")
                elif disabled_reason is not None:
                    text = _format_fixed_cell(name, self._fixed_text.get(name, ""))
                    item.setText(text)
                    item.setFlags(Qt.ItemFlag.NoItemFlags)
                    item.setForeground(muted)
                    item.setToolTip(
                        f"{text}\n{disabled_reason}" if text else disabled_reason)
                else:
                    text = _format_fixed_cell(name, self._fixed_text.get(name, ""))
                    item.setText(text)
                    item.setFlags(Qt.ItemFlag.ItemIsEnabled
                                  | Qt.ItemFlag.ItemIsEditable)
                    item.setData(Qt.ItemDataRole.ForegroundRole, None)
                    item.setToolTip(text)
        finally:
            self.fixed_table.blockSignals(False)
        self._sync_sides_from_params()
        self._update_vdd_boost_voltage()

    def _sync_sides_from_params(self) -> None:
        """Reflect the fixed/axis shielded parameter on the neighbor editor.

        Shielded fixed true -> the switching group is disabled; fixed false or
        a shielded axis -> enabled (unshielded points are solved with it)."""
        editor = getattr(self, "side_routes", None)
        if editor is None:
            return
        if "shielded" in self._swept():
            shielded = False
            enabled = True
        else:
            text = str(self._fixed_text.get("shielded", "false")).strip() or "false"
            try:
                shielded = bool(value_from_text("shielded", text, "fixed.shielded"))
            except PlanError:
                shielded = False
            enabled = not shielded
        editor.set_shielded(shielded)
        editor.set_switching_enabled(enabled)
        editor.set_shielded_editable(False)

    def _update_vdd_boost_voltage(self) -> None:
        """Show the supply the fixed VDD boost applies (bold above Liberty).

        Hidden while `vdd_boost_pct` is swept (there is no single applied
        voltage then), and cleared for an unparseable or impossible entry.
        """
        label = getattr(self, "vdd_boost_voltage_label", None)
        if label is None:
            return
        if "vdd_boost_pct" in self._swept():
            label.setVisible(False)
            return
        label.setVisible(True)
        raw = str(self._fixed_text.get("vdd_boost_pct", "")).strip()
        default = self.tech.cfg.vdd_boost_pct.default
        try:
            value = float(raw) if raw else default
        except ValueError:
            value = None
        if value is None or not math.isfinite(value) or value <= -100.0:
            label.setText("")
            label.setStyleSheet("")
            return
        lib = getattr(getattr(self.tech, "pvt", None), "voltage", 1.08)
        label.setText(vdd_boost_readout(lib, value))
        label.setStyleSheet("font-weight: bold;" if value > 0 else "")

    def _on_fixed_changed(self, item) -> None:
        if item.column() != 1:
            return
        name = self.fixed_table.item(item.row(), 0).data(Qt.ItemDataRole.UserRole)
        if name not in self._swept():
            text = item.text()
            self._fixed_text[name] = _unscale_fixed_cell(name, text)
            self.fixed_table.blockSignals(True)
            try:
                item.setToolTip(text)
            finally:
                self.fixed_table.blockSignals(False)
        if name in ("below_layer", "above_layer", "shielded"):
            self._refresh_params_table()
        elif name == "vdd_boost_pct":
            self._update_vdd_boost_voltage()
        self._mark_changed()

    def side_settings(self) -> SideRoutes:
        """The entered neighbor settings (side routes are always simulated)."""
        return self.side_routes.settings()

    def _set_sides(self, sides: SideRoutes) -> None:
        """Show entered settings without marking a draft edit."""
        self.side_routes.set_settings(sides)

    def copy_from_main(self) -> None:
        try:
            values = asdict(self.main.route())
            values.pop("sides", None)  # copied as entered settings below, not a fixed row
        except RouteError as exc:
            self._set_preview_text(gui_error_text(str(exc)))
            return
        values["max_tran_ns"] = self.main.max_tran_ns()
        old_ranges = dict(self._solve_ranges)
        self._capture_solve_ranges()
        for edit in (self._x, *(row._axis for row in self.group_rows)):
            param = edit._param
            if param not in self._solve_ranges:
                continue
            scale = getattr(edit, "_display_scale", _param_display_scale(param))
            current = (edit.start.text().strip(), edit.stop.text().strip())
            old = old_ranges.get(param)
            empty_or_auto = (
                not any(current)
                or (old is not None
                    and current == (
                        _text(_scale_value(old[0], scale)),
                        _text(_scale_value(old[1], scale)))))
            if empty_or_auto:
                edit.start.blockSignals(True)
                edit.stop.blockSignals(True)
                try:
                    edit.start.setText(
                        _text(_scale_value(self._solve_ranges[param][0], scale)))
                    edit.stop.setText(
                        _text(_scale_value(self._solve_ranges[param][1], scale)))
                finally:
                    edit.start.blockSignals(False)
                    edit.stop.blockSignals(False)
        self.set_fixed(values)
        self._set_sides(self.main.side_settings())
        self._refresh_params_table()
        # An import is a draft edit: start the next revision, stop any preview
        # still reading the old draft, and leave the shown run and its export
        # bound to the snapshot they were recorded with.
        self._mark_changed()

    def refresh_units(self, _old_units: gui_format.DisplayUnits | None = None) -> None:
        """Refresh Sweep axis labels, editors, fixed table, and plots for active units."""
        for combo in (self.x_combo, *(row.param for row in self.group_rows)):
            for i in range(combo.count()):
                data = combo.itemData(i)
                if data in PARAMS:
                    combo.setItemText(i, param_label(data))
        self._x.refresh_units()
        for row in self.group_rows:
            row._axis.refresh_units()
        self.side_routes.refresh_units()
        self._refresh_params_table()
        self.results_table.refresh_units()
        self._redraw()

    def column_labels(self) -> dict[str, str]:
        """Human-readable labels for the Sweep Table column picker."""
        return self.results_table.column_labels()

    def apply_column_layout(self) -> None:
        """Apply ``[gui] sweep_column_order / sweep_hidden_columns`` to the table."""
        cfg = self.tech.cfg
        configured = bool(cfg.sweep_column_order or cfg.sweep_hidden_columns)
        self.results_table.set_column_layout(
            cfg.sweep_column_order, cfg.sweep_hidden_columns, configured=configured)

    def _store_column_layout(self, order, hidden) -> None:
        """Adopt a Sweep table layout through the same path Config dialog Apply uses."""
        cfg = self.tech.cfg
        settings = {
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
            "sweep_column_order": list(order),
            "sweep_hidden_columns": list(hidden),
        }
        apply = getattr(self.main, "apply_config_settings", None)
        if callable(apply):
            apply(settings, from_columns=True)
            return
        self.tech.cfg = replace(
            self.tech.cfg,
            sweep_column_order=tuple(order),
            sweep_hidden_columns=tuple(hidden),
        )
        self.apply_column_layout()

    def open_columns_dialog(self):
        opener = getattr(self.main, "open_config_dialog", None)
        if not callable(opener):
            return None
        dialog = opener()
        dialog.tabs.setCurrentWidget(dialog.sweep_table_page)
        return dialog

    def refresh_theme(self) -> None:
        """Re-tint every Sweep plot panel, legend, enlarged dialog, and table."""
        self.legend_widget.refresh_theme()
        for panel in self.plot_panels.values():
            panel.refresh_theme()
        for dialog in self._dialogs:
            dialog.refresh_theme()
        self.results_table.refresh_theme()

    # -- metrics ------------------------------------------------------------------

    def chosen_metrics(self) -> tuple[str, ...]:
        return tuple(
            self.outputs_list.item(i).data(Qt.ItemDataRole.UserRole)
            for i in range(self.outputs_list.count())
            if self.outputs_list.item(i).checkState() == Qt.CheckState.Checked)

    def add_metric(self, name: str | None) -> None:
        """Tick one more output to plot; the choice list follows."""
        if name is None:
            return
        for i in range(self.outputs_list.count()):
            item = self.outputs_list.item(i)
            if item.data(Qt.ItemDataRole.UserRole) == name:
                item.setCheckState(Qt.CheckState.Checked)
                self.outputs_list.scrollToItem(item)
                return

    def _on_metric_changed(self, *_args) -> None:
        if self._loading:
            return
        self.refresh_plots()
        self._refresh_draft()

    # -- the spec -----------------------------------------------------------------

    def _draft_spec(self, *, require_outputs: bool = True) -> SweepSpec:
        x_param = self._x_param()
        x = self._x.axis(x_param, "sweep.x", with_count=False)
        groups = []
        for i, row in enumerate(self.group_rows):
            axis = row.axis(f"sweep.group_by[{i}]")
            if axis is not None:
                groups.append(axis)
        swept = {x_param, *(a.param for a in groups)}
        # A swept parameter has no fixed value, and a varying layer sets its own
        # below/above layers. Their rows are not read, so an empty or bad row
        # there cannot block planning.
        drop = swept | ({"below_layer", "above_layer"} if "layer" in swept else set())
        fixed = self._fixed([k for k in PARAMS if k not in drop])
        self.sigma()  # a bad N-sigma cell fails planning here, not mid-run
        chosen = self.chosen_metrics()
        if require_outputs and not chosen:
            raise PlanError("Metrics to plot: tick at least one output")
        return SweepSpec(
            name=self._name, max_points=self._max_points, x=x,
            group_by=tuple(groups), below=self.below_plane.value(),
            above=self.above_plane.value(), outputs=chosen, fixed=fixed,
            sides=self.side_settings(), hover=self._hover_spec)

    def spec(self) -> SweepSpec:
        return self._draft_spec(require_outputs=True)

    @staticmethod
    def _token_index(combo: QComboBox, token: str) -> int:
        index = combo.findData(token)
        if index >= 0:
            return index
        return combo.findData(token.lower()) if isinstance(token, str) else -1

    def set_spec(self, spec: SweepSpec) -> None:
        # Check everything first: a failure must leave the controls as they were.
        for plane, value, key in ((self.below_plane, spec.below, "below"),
                                  (self.above_plane, spec.above, "above")):
            if plane.is_sentinel(value):
                continue
            tokens = [plane.combo.itemData(i) for i in range(plane.combo.count())]
            if value not in tokens:
                choices = [plane.sentinel, *tokens]
                raise PlanError(f"sweep.{key}: {value!r} is not one of "
                                f"{', '.join(choices)}")
        if self.x_combo.findData(spec.x.param) < 0:
            raise PlanError(f"sweep.x.param: {spec.x.param!r} is not supported by this backend")
        for i, axis in enumerate(spec.group_by):
            if self.group_rows[i].param.findData(axis.param) < 0:
                raise PlanError(
                    f"sweep.group_by[{i}].param: {axis.param!r} is not supported by this backend")
        if spec.x.count is not None and spec.x.count > self._x.count.maximum():
            raise PlanError(f"sweep.x.count: at most {self._x.count.maximum()}")
        for i, axis in enumerate(spec.group_by):
            if axis.count is not None and axis.count > self._group_count_max(i):
                raise PlanError(f"sweep.group_by[{i}].count: at most "
                                f"{self._group_count_max(i)}")
        self._loading = True
        try:
            self._name = spec.name
            self._hover_spec = spec.hover
            self._set_sides(spec.sides)
            self.x_combo.setCurrentIndex(max(self.x_combo.findData(spec.x.param), 0))
            self._x.set_param(spec.x.param, self._choices_of(spec.x.param))
            x_axis = spec.x
            if (x_axis.values is None and x_axis.start is not None
                    and x_axis.count is None and x_axis.step is None):
                curves = 1
                for group in spec.group_by:
                    count = len(group.values) if group.values is not None else (
                        group.count if group.count is not None else DEFAULT_COUNT)
                    curves *= max(1, count)
                x_axis = replace(x_axis, count=max(2, spec.max_points // curves))
            self._x.fill(x_axis)
            for i, row in enumerate(self.group_rows):
                axis = spec.group_by[i] if i < len(spec.group_by) else None
                row.set_axis(axis)
                row.setVisible(axis is not None)
            self._max_points = spec.max_points
            self.below_plane.configure(
                self._below_plane_choices(), spec.below,
                sentinel_available=True, default="one_below", reset=True)
            self.above_plane.configure(
                self._above_plane_choices(), spec.above,
                sentinel_available=True, default="one_above", reset=True)
            wanted = set(spec.outputs)
            for i in range(self.outputs_list.count()):
                item = self.outputs_list.item(i)
                item.setCheckState(Qt.CheckState.Checked
                                   if item.data(Qt.ItemDataRole.UserRole) in wanted
                                   else Qt.CheckState.Unchecked)
            # A key the file leaves out takes the config default, as `longhaul sweep` fills it.
            tech = self.tech
            self.set_fixed({**fixed_defaults(tech.cfg, tech.catalog, tech.stack), **spec.fixed})
        finally:
            self._loading = False
        self._refresh_plane_enabled()
        self._refresh_rules()
        self._refresh_params_table()
        self.refresh_plots()
        self._mark_changed()

    # -- planning, saving, loading ------------------------------------------------

    def _build_plan(self) -> SweepPlan | None:
        try:
            precheck = (partial(rc_precheck, self.tech)
                        if hasattr(self.tech, "rc_memo") else None)
            plan = plan_sweep(self.spec(), self.tech.cfg, self.tech.catalog,
                              self.tech.stack, self.tech.th,
                              wire_rc_backend=self.tech.wire_rc_backend,
                              rc_precheck=precheck)
        except PlanError as exc:
            self._displayed_plan = None
            self.geometry_label.clear()
            self._set_preview_text(gui_error_text(str(exc)))
            self.point_count_label.setText("—")
            if not self.running:
                self.run_button.setEnabled(False)
            return None
        if not self.running:
            self.run_button.setEnabled(True)
        return plan

    def _preview_count(self) -> None:
        """Refresh the plan's shape (and the total point count) without the cache."""
        plan = self._build_plan()
        if plan is not None:
            self._displayed_plan = plan
            self._show_preview(plan, pending_preview(plan))
            self._show_geometry(plan)

    def make_plan(self) -> SweepPlan | None:
        """Plan the draft. The plan itself is built here; the cache estimate needs
        the solve history, so it is read on a worker thread."""
        if self.main.jobs.closing:
            return None
        self._stop_preview()
        self._count_timer.stop()
        self.plan = self._build_plan()
        if self.plan is not None:
            self._display_plan(self.plan)
            self._start_preview(self.plan)
        return self.plan

    def _display_plan(self, plan: SweepPlan) -> None:
        self._displayed_plan = plan
        self._show_preview(plan, pending_preview(plan))
        self._show_geometry(plan)

    def _set_preview_text(self, text: str) -> None:
        """Show the preview only when it has text; it takes no height when empty."""
        self.preview_label.setText(text)
        visible = bool(text.strip())
        self.preview_scroll.setVisible(visible)
        if not visible:
            self.preview_scroll.setFixedHeight(0)
            return
        viewport = self.preview_scroll.viewport()
        width = viewport.width() if viewport is not None else 0
        if width <= 1:
            width = LEFT_WIDTH - 4
        height = self.preview_label.heightForWidth(width)
        if height < 0:
            height = self.preview_label.sizeHint().height()
        self.preview_scroll.setFixedHeight(
            min(PREVIEW_HEIGHT, max(height, self.preview_label.fontMetrics().height())))

    def _show_preview(self, plan: SweepPlan, payload: PlanPreview | str) -> None:
        estimate = pending_preview(plan) if isinstance(payload, str) else payload
        self.point_count_label.setText(
            f"{gui_format.count_noun(plan.point_count, 'point')} · "
            f"{gui_format.count_noun(len(plan.routes), 'route')}")
        if isinstance(payload, str):
            estimate_text = f"cache estimate unavailable ({payload})"
        elif estimate.known:
            estimate_text = f"{cached_routes(estimate)} · about {format_duration(estimate.seconds)}"
        else:
            estimate_text = "cache estimate pending"
        head = (f"x: {setting_label(plan.x_param)}, "
                f"{gui_format.count_noun(estimate.x_count, 'value')} · "
                f"{gui_format.count_noun(estimate.curves, 'curve')} · "
                f"{gui_format.count_noun(estimate.routes, 'route')} "
                f"({gui_format.count_noun(estimate.points, 'point')}) · {estimate_text}")
        lines = describe(plan, estimate, max_skip_lines=PREVIEW_SKIPS)
        raw_geo = {rule.text() for rule in plan.layer_rules}
        # Per-layer geometry lives in the settings pane; the preview keeps the
        # plan's shape, x values and skipped samples.
        lines = [head, *[line for line in lines[1:] if line not in raw_geo]]
        lines = [translate_text(gui_error_text(line)) for line in lines]
        self._set_preview_text("\n".join(lines))

    def _geometry_lines(self, plan: SweepPlan) -> list[str]:
        if plan.layer_rules:
            lines = []
            for rule in plan.layer_rules:
                if not rule.usable:
                    lines.append(f"{rule.layer}: skipped: "
                                 f"{translate_text(gui_error_text(rule.reason or ''))}")
                else:
                    lines.append(
                        f"{rule.layer}: layer below {rule.below} "
                        f"({layer_rule_prose(rule.below_rule)}) · "
                        f"layer above {rule.above} "
                        f"({layer_rule_prose(rule.above_rule)})")
            return lines
        if plan.routes:
            route = plan.routes[0].route
            return [(f"{route.layer}: layer below {route.below_layer} (fixed) · "
                     f"layer above {route.above_layer} (fixed)")]
        return []

    def _show_geometry(self, plan: SweepPlan) -> None:
        self.geometry_label.setText("\n".join(self._geometry_lines(plan)))

    @property
    def preview_busy(self) -> bool:
        return self._preview_worker is not None

    def _start_preview(self, plan: SweepPlan) -> None:
        worker = PreviewWorker(self._revision, self.tech, plan, CancelToken())
        worker.done.connect(self._on_preview)
        worker.finished.connect(self._on_preview_finished)
        self._preview_workers.add(worker)
        self._preview_worker = worker
        worker.start()

    def _stop_preview(self) -> None:
        if self._preview_worker is not None:
            self._preview_worker.token.cancel()
            self._preview_worker = None

    def stop_previews(self) -> list[QThread]:
        """Cancel the draft preview and return the threads still being tracked."""
        self._stop_preview()
        return list(self._preview_workers)

    def _on_preview_finished(self) -> None:
        worker = self.sender()
        if isinstance(worker, QThread):
            worker.wait()  # finished is queued before the thread stops running
        self._preview_workers.discard(worker)
        if worker is self._preview_worker:
            self._preview_worker = None

    def _on_preview(self, revision: int, payload) -> None:
        """Apply a preview only while it still describes the draft that asked for it."""
        worker = self.sender()
        if (worker is None or worker is not self._preview_worker
                or revision != self._revision or self.plan is not self._displayed_plan):
            return
        self._show_preview(self.plan, payload)

    def _refresh_save_now(self) -> None:
        enabled = self.current_path is not None
        self.save_now_button.setEnabled(enabled)
        self.save_now_button.setToolTip(
            f"Save to {self.current_path}" if enabled
            else "Load a file or use Save as first")

    def _set_current_path(self, path) -> None:
        self.current_path = Path(path).resolve() if path is not None else None
        self._refresh_save_now()
        self.main._study_path_changed("sweep", self.current_path)

    def save_to(self, path) -> None:
        Path(path).write_text(dump_sweep(self.spec()))

    def load_from(self, path) -> None:
        self.set_spec(load_sweep(Path(path)))

    # -- session resume ------------------------------------------------------------

    def capture_state(self) -> dict:
        """Snapshot sweep setup controls and the displayed sweep run."""
        from longhaul.gui.state import point_result_to_json

        setup_toml: str | None = None
        try:
            setup_toml = dump_sweep(self.spec())
        except (PlanError, RouteError):
            setup_toml = None

        run_data = None
        shown = self._shown
        if shown is not None and shown.points:
            run_data = {
                "spec_toml": dump_sweep(shown.spec),
                "directory": str(shown.directory),
                "points": [point_result_to_json(pr) for pr in shown.points],
                "error": shown.error,
                "cancelled": shown.cancelled,
                "finished": shown.finished,
                "elapsed": shown.elapsed,
                "status_text": self.status_label.text(),
                "log_path": str(self._log_path) if self._log_path is not None else None,
            }

        return {
            "current_path": str(self.current_path) if self.current_path is not None else None,
            "setup_spec_toml": setup_toml,
            "results_table": self.results_table.capture_state(),
            "splitter_sizes": self.results_split.sizes(),
            "run": run_data,
        }

    def restore_state(self, data: dict, *, restore_run: bool = True) -> None:
        """Restore sweep setup controls and the displayed sweep run and plots."""
        if not isinstance(data, dict):
            return
        import tomllib

        from longhaul.gui.state import point_result_from_json
        from longhaul.sweep_spec import parse_sweep

        setup_toml = data.get("setup_spec_toml")
        if isinstance(setup_toml, str) and setup_toml:
            try:
                self.set_spec(parse_sweep(tomllib.loads(setup_toml)))
            except (
                tomllib.TOMLDecodeError,
                ConfigError,
                PlanError,
                RouteError,
                ValueError,
                TypeError,
            ) as exc:
                logger("gui").warning("ignoring invalid sweep setup state: %s", exc)
        raw_path = data.get("current_path")
        if isinstance(raw_path, str) and raw_path:
            self._set_current_path(Path(raw_path))

        run_data = data.get("run")
        if restore_run and isinstance(run_data, dict) and isinstance(run_data.get("spec_toml"), str):
            try:
                spec = parse_sweep(tomllib.loads(run_data["spec_toml"]))
                precheck = (partial(rc_precheck, self.tech)
                            if hasattr(self.tech, "rc_memo") else None)
                plan = plan_sweep(spec, self.tech.cfg, self.tech.catalog,
                                  self.tech.stack, self.tech.th,
                                  wire_rc_backend=self.tech.wire_rc_backend,
                                  rc_precheck=precheck)
                raw_points = run_data.get("points", ())
                if not isinstance(raw_points, (list, tuple)) or not all(
                    isinstance(p, dict) for p in raw_points
                ):
                    raise TypeError("sweep points must be a list or tuple of dicts")
                points = [point_result_from_json(p) for p in raw_points]
                raw_directory = run_data["directory"]
                if not isinstance(raw_directory, str) or not raw_directory:
                    raise ValueError("sweep run directory must be a non-empty string")
                directory = Path(raw_directory)
                error = run_data.get("error")
                if error is not None and not isinstance(error, str):
                    raise TypeError("sweep run error must be a string or None")
                elapsed = float(run_data.get("elapsed", 0.0))
                raw_log = run_data.get("log_path")
                if raw_log is not None and not isinstance(raw_log, str):
                    raise TypeError("sweep log_path must be a string or None")
                log_path = Path(raw_log) if isinstance(raw_log, str) and raw_log else None
                snapshot = RunSnapshot(
                    plan=plan,
                    spec=spec,
                    directory=directory,
                    points=points,
                    error=error,
                    cancelled=bool(run_data.get("cancelled", False)),
                    finished=bool(run_data.get("finished", True)),
                    elapsed=elapsed,
                )
            except (
                tomllib.TOMLDecodeError,
                ConfigError,
                PlanError,
                RouteError,
                ValueError,
                KeyError,
                TypeError,
            ) as exc:
                logger("gui").warning("ignoring invalid sweep run state: %s", exc)
                return
            self._run = self._shown = self._export_run = snapshot
            self._total = plan.point_count
            self._display_plan(plan)
            self._build_plots(self.chosen_metrics())
            self.export_button.setEnabled(True)
            if isinstance(run_data.get("status_text"), str):
                status_text = run_data["status_text"]
                if not snapshot.finished and gui_format.is_unfinished_status(status_text):
                    status_text = (
                        f"interrupted run recovered: {len(snapshot.points)} of "
                        f"{gui_format.count_noun(plan.point_count, 'point')} kept"
                    )
                self.status_label.setText(status_text)
            self._log_path = log_path
            if self._log_path is not None and self._log_path.is_file():
                self.log_label.setToolTip("")
                self.log_label.setText(format_log_link(self._log_path))
                self.log_label.setVisible(True)
            self._refresh_summary()
            self._refresh_draft()
            self._redraw()
        table_state = data.get("results_table")
        if isinstance(table_state, dict):
            self.results_table.restore_state(table_state)
            selected = self.results_table.selected_point()
            self._selected_point_key = point_key(selected) if selected is not None else None
            self._sync_selected_point()
        sizes = data.get("splitter_sizes")
        if isinstance(sizes, (list, tuple)) and len(sizes) == 2 and all(
            isinstance(v, int) and v > 0 for v in sizes
        ):
            self.results_split.setSizes(list(sizes))

    def save_now(self) -> None:
        if self.current_path is None:
            return
        try:
            self.save_to(self.current_path)
        except (PlanError, OSError) as exc:
            self.status_label.setText(str(exc))
            return
        self.status_label.setText(f"Saved {self.current_path}")

    def _save_dialog(self) -> None:
        path, _ = QFileDialog.getSaveFileName(self, "Save sweep", "sweep.toml",
                                              "Sweep files (*.toml)")
        if not path:
            return
        try:
            self.save_to(path)
        except (PlanError, OSError) as exc:
            self.status_label.setText(str(exc))
            return
        self._set_current_path(path)
        self.status_label.setText(f"Saved {self.current_path}")

    def _load_dialog(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Load sweep", "", "Sweep files (*.toml)")
        if not path:
            return
        try:
            self.load_from(path)
        except PlanError as exc:
            self.status_label.setText(str(exc))
            return
        self._set_current_path(path)

    # -- running ------------------------------------------------------------------

    @property
    def worker(self) -> SweepWorker | None:
        return self._worker

    @property
    def running(self) -> bool:
        return self._worker is not None

    @property
    def last_run(self) -> RunSnapshot | None:
        """The run whose points the plots show and whose inputs Export writes."""
        return self._shown

    @property
    def points(self) -> list[PointResult]:
        return [] if self._shown is None else self._shown.points

    @property
    def run_is_current(self) -> bool:
        """Whether the shown run still matches the sweep's simulated inputs.
        Adding or removing plot metrics never invalidates a completed sweep."""
        run = self._shown
        if run is None:
            return False
        try:
            draft = self._draft_spec(require_outputs=False)
            return replace(draft, outputs=()) == replace(run.spec, outputs=())
        except PlanError:
            return False

    def _refresh_draft(self) -> None:
        run = self._shown
        if run is None or not run.finished or self.run_is_current:
            self.draft_label.setText("")
            return
        self.draft_label.setText(
            f"Draft — the controls changed since run {run.sweep_id}; "
            "the plots and Export describe that run.")

    def _refresh_summary(self) -> None:
        run = self._shown
        if run is None:
            self.summary_label.setText("no run yet")
            return
        plan = run.plan
        plotted = sum(p.status != "cancelled" for p in run.points)
        # Counted in points, as the status line counts its cache hits.
        cached = sum(1 for p in run.points
                     if p.result is not None and not p.result.simulated)
        if isinstance(run.preview, PlanPreview) and run.preview.known:
            label = "estimated" if run.finished else "cache estimate"
            estimate = f"{label} about {format_duration(run.preview.seconds)} · "
        else:
            pending = run.preview is None and not run.finished
            estimate = f"cache estimate {'pending' if pending else 'unavailable'} · "
        summary = (
            f"{gui_format.count_noun(len(plan.routes), 'route')} · "
            f"{plotted} of {gui_format.count_noun(plan.point_count, 'point')} plotted · "
            f"{estimate}"
            f"{gui_format.count_noun(cached, 'cached point')} · "
            f"{len(plan.skipped)} skipped · elapsed {gui_format.format_clock(run.elapsed)}")
        if self.summary_label.text() != summary:
            self.summary_label.setText(summary)

    def run(self) -> None:
        if self.running:
            return
        self._count_timer.stop()
        plan = self._build_plan()
        if plan is None:
            return
        try:
            sweeps_base = getattr(self.tech, "sweeps_dir", self.tech.cache_dir / "sweeps")
            directory = new_sweep_dir(sweeps_base, plan.spec.name)
        except OSError as exc:
            self.status_label.setText(f"error: {exc}")
            return
        job = self.main.jobs.acquire(SWEEP)
        if job is None:
            active = self.main.jobs.job(SWEEP)
            self.status_label.setText(
                f"busy: {active.mode} is running" if active is not None else "closing")
            return
        self._stop_preview()
        snapshot = RunSnapshot(plan, plan.spec, directory, started=time.monotonic())
        self._run = self._shown = snapshot
        self._display_plan(plan)
        self._total = plan.point_count
        self._simulations = 0
        self._capacity = simulation_slots(self.tech)
        self._phase = "Starting sweep…"
        self._last_status_at = 0.0
        self._last_redraw_ms = 0.0
        self._status_timer.stop()
        self._build_plots(plan.spec.outputs)
        self._redraw()
        worker = SweepWorker(self.solve_fn, self.tech, plan, directory, job,
                             sigma=self.sigma_override())
        worker.log_path = directory / "sweep.log"
        job.worker = worker
        worker.phase.connect(self._on_worker_phase)
        worker.estimated.connect(self._on_run_preview)
        worker.updated.connect(self._on_updated)
        worker.finished.connect(self._on_finished)
        self._worker = worker
        self._log_path = worker.log_path
        self.log_label.setToolTip("")
        self.log_label.setText(format_log_link(worker.log_path))
        self.log_label.setVisible(True)
        self.run_button.setEnabled(False)
        self.export_button.setEnabled(False)
        self.enlarge_button.setEnabled(False)
        self._elapsed_timer.start()
        self._set_running_status(force=True)
        self._refresh_draft()
        worker.start()
        save_state = getattr(self.main, "save_session_state", None)
        if save_state is not None:
            save_state()

    def cancel(self) -> None:
        worker = self._worker
        if worker is not None and self.main.jobs.owns(worker.job.id):
            self.main.cancel_job(SWEEP)
            self._show_cancelling()

    def _show_cancelling(self) -> None:
        """Immediate feedback while the worker drains: stop burning the main
        thread on intermediate redraws, and let no later "running" tick
        overwrite the cancelling state."""
        self._redraw_timer.stop()
        self._status_timer.stop()
        self._elapsed_timer.stop()
        set_running_indicator(self.status_label, True)
        self.status_label.setText(
            f"Stopping… {self._finished_count()} of {self._total} finished")

    def _on_jobs_changed(self) -> None:
        # Cancelling from the shared footer button reaches this tab through
        # the coordinator's signal.
        worker = self._worker
        if worker is not None and worker.token.cancelled:
            self._show_cancelling()

    def _on_worker_phase(self, phase: str) -> None:
        worker = self.sender()
        if worker is not self._worker or not self.main.jobs.owns(worker.job.id):
            return
        self._phase = phase
        self._set_running_status()

    def _on_status_flush(self) -> None:
        if self._worker is None or self._worker.token.cancelled:
            return
        self._set_running_status()

    def _on_elapsed_tick(self) -> None:
        if self._worker is None or self._worker.token.cancelled:
            self._elapsed_timer.stop()
            return
        self._set_running_status()

    def _finished_count(self) -> int:
        return sum(p.status != "cancelled" for p in self.points)

    def _set_running_status(self, *, force: bool = False) -> None:
        worker = self._worker
        if worker is not None and worker.token.cancelled:
            return  # draining after Cancel: the cancelling text stands
        wall = time.monotonic()
        if not force and self._last_status_at > 0.0:
            since = wall - self._last_status_at
            if since < 1.0:
                if not self._status_timer.isActive():
                    self._status_timer.start(max(1, math.ceil((1.0 - since) * 1000)))
                return
        self._status_timer.stop()
        self._last_status_at = wall
        run = self._run
        elapsed_s = 0.0
        if run is not None:
            run.elapsed = wall - run.started
            elapsed_s = run.elapsed
        clock = gui_format.format_clock(elapsed_s)
        done = self._finished_count()
        unsolvable = sum(p.status == "cannot_meet" for p in self.points)
        failed = sum(p.status == "failed" for p in self.points)
        if done == 0 and self._simulations == 0:
            lead = self._phase or f"Starting sweep (0 of {self._total} finished)"
            status_text = f"{lead} · {clock}"
            footer_text = self._phase or f"0 of {self._total} finished"
        else:
            parts = [f"{done} of {self._total} finished"]
            if unsolvable:
                parts.append(f"{unsolvable} unsolvable")
            if failed:
                parts.append(f"{failed} failed")
            if self._simulations > 0 or done == 0:
                parts.append(
                    f"{self._simulations} of {self._capacity} ngspice jobs running")
            footer_text = " · ".join(parts)
            status_text = f"{footer_text} · {clock}"
        set_running_indicator(self.status_label, True)
        if self.status_label.text() != status_text:
            self.status_label.setText(status_text)
        self._refresh_summary()
        if worker is not None:
            self.main.jobs.report(worker.job.id, footer_text)

    def _is_front_tab(self) -> bool:
        tabs = getattr(self.main, "main_tabs", None)
        return tabs is None or tabs.currentWidget() is self

    def flush_pending_redraw(self) -> None:
        """Redraw once when the user switches back to Sweep during a live run."""
        if self._redraw_pending:
            self._redraw_pending = False
            self._redraw()

    def _next_redraw_delay(self) -> int:
        """Adaptive pace: a redraw that took T ms earns 4T ms of calm after it."""
        floor = REMOTE_REDRAW_MS if is_remote_display() else REDRAW_MS
        return min(MAX_REDRAW_MS, max(floor, int(self._last_redraw_ms * 4)))

    def _on_updated(self) -> None:
        worker = self.sender()
        if worker is not self._worker or not self.main.jobs.owns(worker.job.id):
            return  # a late wake from a finished run
        self.drain()

    def drain(self, worker: SweepWorker | None = None, *, arm: bool = True) -> list:
        """Empty the worker mailbox on the GUI thread, in one batch.

        Appends points and refreshes the running status (and the job's
        progress line) once per batch, not once per point. While
        cancelling, points are kept silently and no timer is armed.
        """
        worker = self._worker if worker is None else worker
        if worker is None or self._run is None:
            return []
        points, simulations = worker.drain_all()
        if points:
            self._run.points.extend(points)
        if simulations is not None:
            self._simulations = int(simulations)
        if worker.token.cancelled:
            return points
        if points or simulations is not None:
            self._set_running_status()
        if points and arm and not self._redraw_timer.isActive():
            if self._is_front_tab():
                self._redraw_timer.start(self._next_redraw_delay())
            else:
                self._redraw_pending = True
        if points:
            schedule_save = getattr(self.main, "schedule_session_state_save", None)
            if schedule_save is not None:
                schedule_save()
        return points

    # Kept for callers that drove the tab point-by-point: they now feed the
    # worker mailbox exactly as the sweep itself does.
    def _on_point(self, result: PointResult) -> None:
        worker = self._worker
        if worker is not None and self.main.jobs.owns(worker.job.id):
            worker.on_point(result)
            self.drain()

    def _on_run_preview(self, payload: PlanPreview | str) -> None:
        worker = self.sender()
        if worker is not self._worker or not self.main.jobs.owns(worker.job.id):
            return
        run = self._run
        run.preview = payload
        if run.plan is self._displayed_plan:
            self._show_preview(run.plan, payload)
        self._refresh_summary()

    def _on_finished(self) -> None:
        worker = cast(SweepWorker, self.sender())
        worker.wait()
        worker.job.finish()  # every finished worker closes its client, owner or not
        if worker is not self._worker:
            return  # a late finish from a run this tab has already left behind
        self.main.jobs.release(worker.job.id)  # only the owning job frees the slot
        self._end_run(worker)

    def _end_run(self, worker: SweepWorker, *, flush: bool = True) -> None:
        if flush:
            # Points still buffered when the thread exited are kept: the
            # last coalesced `updated` may not have been delivered yet.
            self.drain(worker, arm=False)
        else:
            worker.drain()  # shutdown: points still queued must not land
        self._worker = None
        self._phase = ""
        self._redraw_timer.stop()
        self._status_timer.stop()
        self._elapsed_timer.stop()
        run = self._run
        elapsed_s = 0.0
        if run is not None:
            elapsed_s = run.elapsed
        clock = gui_format.format_clock(elapsed_s)
        done = self._finished_count()
        aborted = next((p for p in self.points if p.aborted), None)
        if worker.error is not None:
            text = f"error: {worker.error}"
        elif aborted is not None:
            reason = point_error(aborted) or "the solve failed"
            text = (f"Stopped on first failure after {done} of "
                    f"{self._total} finished: {reason}")
        elif worker.token.cancelled and done < self._total:
            text = f"Stopped after {done} of {self._total} finished · {clock}"
        else:
            results = [p.result for p in self.points if p.result is not None]
            # Count points, not probes: a point whose solve hit the cache entirely
            # is a cache hit, and the two counts add up to the points on screen.
            simulated = sum(1 for r in results if r.simulated)
            cached = len(results) - simulated
            met = sum(p.status == "met" for p in self.points)
            unsolvable = sum(p.status == "cannot_meet" for p in self.points)
            failed = sum(p.status == "failed" for p in self.points)
            detail_parts = []
            if unsolvable or failed:
                outcomes = [f"{met} met"]
                if unsolvable:
                    outcomes.append(f"{unsolvable} unsolvable")
                if failed:
                    outcomes.append(f"{failed} failed")
                detail_parts.append(", ".join(outcomes))
            detail_parts.append(
                f"{simulated} simulated, {gui_format.count_noun(cached, 'cache hit')}")
            detail = " · ".join(detail_parts)
            text = (f"Done: {gui_format.count_noun(self._total, 'point')} finished "
                    f"({detail}) · {clock}")
        set_running_indicator(self.status_label, False)
        self.status_label.setText(text)
        log_path = getattr(worker, "log_path", None)
        if log_path is not None and (worker.error is not None or aborted is not None):
            tail = log_tail(log_path, 20)
            self.log_label.setToolTip(tail)
            if tail:
                self.log_label.setText(
                    f"{format_log_link(log_path)}<pre>{html.escape(tail)}</pre>"
                )
            self.status_label.setToolTip(tail)
        else:
            self.status_label.setToolTip("")
        if run is not None:
            run.error = worker.error
            run.cancelled = worker.token.cancelled
            run.finished = True
            run.elapsed = time.monotonic() - run.started
            if run.plan is self._displayed_plan and run.preview is None:
                self._show_preview(
                    run.plan,
                    worker.error or ("stopped" if worker.token.cancelled
                                     else "cancelled"))
            # A run that failed before it produced anything leaves the previous
            # completed run's plots and export alone.
            if run.points or (worker.error is None and worker.has_output):
                self._shown = self._export_run = run
            else:
                self._shown = self._export_run
                self.refresh_plots()
        self.run_button.setEnabled(True)
        self.export_button.setEnabled(self._export_run is not None)
        self._refresh_enlarge_button()
        self.enlarge_combo.setEnabled(bool(self.plot_panels))
        if not self.plot_panels:
            self.enlarge_combo.setCurrentIndex(-1)
        self._refresh_summary()
        self._refresh_draft()
        self._redraw()
        if flush:
            save_state = getattr(self.main, "save_session_state", None)
            if save_state is not None:
                save_state()

    def shutdown(self) -> None:
        """Cancel a running sweep and wait for its thread."""
        for preview_worker in self.stop_previews():
            preview_worker.wait()
        worker = self._worker
        if worker is None:
            return
        worker.finished.disconnect(self._on_finished)
        worker.updated.disconnect(self._on_updated)  # points still queued must not land
        worker.estimated.disconnect(self._on_run_preview)
        self.main.jobs.cancel(worker.job.id)
        worker.wait()
        worker.job.finish()
        self.main.jobs.release(worker.job.id)
        self._end_run(worker, flush=False)

    # -- plots --------------------------------------------------------------------

    def plot_viewport_width(self) -> int:
        return self._plot_scroll.viewport().width()

    def plot_grid_width(self) -> int:
        return self._grid_host.width()

    def plot_columns(self) -> int:
        return self._columns

    def refresh_plots(self) -> None:
        """Show the ticked metrics for the displayed run, or the draft before the first run."""
        names = self.chosen_metrics()
        if tuple(self.plot_panels) != tuple(names):
            self._build_plots(names)
        self._sync_hover_configs()
        self._redraw_incremental()

    def hover_spec(self) -> HoverSpec:
        """The active Sweep plot hover configuration."""
        return self._hover_spec

    def set_hover_spec(self, spec: HoverSpec) -> None:
        """Apply a new hover configuration immediately to every grid and enlarged plot."""
        self._hover_spec = spec
        self._sync_hover_configs()

    def _sync_hover_configs(self) -> None:
        chosen = self.chosen_metrics()
        for panel in self.plot_panels.values():
            panel.set_hover_config(self._hover_spec, chosen)
        for dialog in self._dialogs:
            dialog.panel.set_hover_config(self._hover_spec, chosen)

    def _sync_selected_point(self) -> None:
        for panel in self.plot_panels.values():
            panel.set_selected_key(self._selected_point_key)
        for dialog in self._dialogs:
            dialog.set_selected_key(self._selected_point_key)

    def _on_plot_point_clicked(self, pr: PointResult | None) -> None:
        self._selected_point_key = point_key(pr) if pr is not None else None
        self._sync_selected_point()
        self.results_table.select_point(self._selected_point_key)

    def _on_table_point_selected(self, pr: PointResult | None) -> None:
        self._selected_point_key = point_key(pr) if pr is not None else None
        self._sync_selected_point()

    def send_to_solve(self, pr: PointResult) -> None:
        """Load any Sweep point (including unsolvable/failed) into the Solve tab."""
        try:
            self.main.show_route(pr.route, pr.point.max_tran_ns, result=pr.result)
        except RouteError as exc:
            self.status_label.setText(f"error: {gui_error_text(str(exc))}")
            return
        self.main.main_tabs.setCurrentIndex(0)

    def _current_auto_hover_params(self) -> tuple[str, ...]:
        if self._shown is not None:
            plan = self._shown.plan
            return tuple(dict.fromkeys((
                plan.x_param,
                *(ax.param for ax in plan.spec.group_by),
            )))
        params = [self._x_param()]
        for row in self.group_rows:
            if row.isVisible():
                p = row.param.currentData()
                if p:
                    params.append(p)
        return tuple(dict.fromkeys(params))

    def build_hover_dialog(self) -> SweepHoverDialog:
        """Create the Hover data dialog seeded with the current sweep's auto fields."""
        return SweepHoverDialog(
            self._hover_spec,
            auto_params=self._current_auto_hover_params(),
            auto_metrics=self.chosen_metrics(),
            parent=self,
        )

    def open_hover_dialog(self) -> None:
        dialog = self.build_hover_dialog()
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.set_hover_spec(dialog.hover_spec())

    def _redraw_incremental(self) -> None:
        self._incremental_redraw = True
        try:
            self._redraw()
        finally:
            self._incremental_redraw = False

    def _refresh_enlarge_button(self) -> None:
        self.enlarge_button.setEnabled(
            not self.running and self._shown is not None and bool(self.plot_panels))

    def _build_plots(self, names) -> None:
        wanted = list(dict.fromkeys(names))
        wanted_set = set(wanted)
        previous = self.plot_panels
        while self._grid.count():
            self._grid.takeAt(0)
        for name, panel in previous.items():
            if name not in wanted_set:
                self._painted_names.discard(name)
                panel.hide_card()
                panel.setParent(None)
                panel.deleteLater()
        self.plot_panels = {}
        for name in wanted:
            panel = previous.get(name)
            if panel is None:
                panel = SweepPanelPlot(name, self._hover_card, self)
                panel.setMinimumSize(MIN_PLOT_WIDTH, PLOT_MIN_HEIGHT)
                panel.pointClicked.connect(self._on_plot_point_clicked)
                panel.set_hover_config(self._hover_spec, wanted)
                panel.set_selected_key(self._selected_point_key)
            self.plot_panels[name] = panel
        self.plot_hint.setVisible(not self.plot_panels)
        self._plot_scroll.setVisible(bool(self.plot_panels))
        self._relayout_plots()
        self._fill_enlarge_combo()
        self._refresh_enlarge_button()

    def _relayout_plots(self) -> None:
        names = list(self.plot_panels)
        columns = plot_columns(self.plot_viewport_width(), len(names))
        for column in range(max(self._columns, columns)):
            self._grid.setColumnStretch(column, int(column < columns))
        self._columns = columns
        for panel in self.plot_panels.values():
            self._grid.removeWidget(panel)
        for k, name in enumerate(names):
            self._grid.addWidget(self.plot_panels[name],
                                 k // self._columns, k % self._columns)

    def _fill_enlarge_combo(self) -> None:
        previous = self.enlarge_combo.currentData()
        self.enlarge_combo.clear()
        for name in self.plot_panels:
            self.enlarge_combo.addItem(
                gui_format.output_label(outputs.by_name(name)), name)
        if self.plot_panels:
            index = self.enlarge_combo.findData(previous)
            self.enlarge_combo.setCurrentIndex(max(index, 0))
            self.enlarge_combo.setEnabled(True)
        else:
            self.enlarge_combo.setCurrentIndex(-1)
            self.enlarge_combo.setEnabled(False)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if plot_columns(self.plot_viewport_width(), len(self.plot_panels)) != self._columns:
            self._relayout_plots()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if self._plots_dirty:
            self._schedule_flush()

    def hideEvent(self, event) -> None:
        self._hover_card.hide()
        for panel in self.plot_panels.values():
            panel.hide_card()
        super().hideEvent(event)

    def _schedule_flush(self) -> None:
        if self._flush_scheduled:
            return
        self._flush_scheduled = True
        QTimer.singleShot(0, self._flush_dirty_plots)

    def _flush_dirty_plots(self) -> None:
        self._flush_scheduled = False
        if not self._plots_dirty or not self.isVisible():
            return
        self._redraw_incremental()

    def _redraw(self) -> None:
        started = time.monotonic()
        if self._worker is not None and not self._is_front_tab():
            self._redraw_pending = True
            return
        self._redraw_pending = False
        if self._worker is not None:
            sync_display()
        run = self._shown
        if run is None:
            self._painted_run = None
            self._painted_names.clear()
            for panel in self.plot_panels.values():
                panel.set_data(None, ())
            self.legend_widget.set_entries(None, ())
            self.results_table.clear()
            self._last_redraw_ms = (time.monotonic() - started) * 1000.0
            return
        same_run = self._incremental_redraw and run is self._painted_run
        same_state = (
            same_run
            and len(run.points) == self._painted_count
            and run.finished == self._painted_finished
        )
        if not same_state:
            self._painted_names.clear()
        self._painted_run = run
        self._painted_count = len(run.points)
        self._painted_finished = run.finished
        self._plots_dirty = False
        chosen = self.chosen_metrics()
        for name, panel in self.plot_panels.items():
            if same_state and name in self._painted_names:
                continue
            panel.set_hover_config(self._hover_spec, chosen)
            panel.set_data(run.plan, run.points, preserve_view=same_run)
            panel.set_selected_key(self._selected_point_key)
            self._painted_names.add(name)
        legend_shown = (bool(self.plot_panels) and bool(run.points)
                        and len(run.plan.curves) > 1)
        if legend_shown:
            self.legend_widget.set_entries(run.plan, run.points)
        else:
            self.legend_widget.set_entries(None, ())
        for dialog in self._dialogs:
            dialog.panel.set_hover_config(self._hover_spec, chosen)
            dialog.set_data(run.plan, run.points)
            dialog.set_selected_key(self._selected_point_key)
        self.results_table.set_points(run.plan, run.points, chosen)
        self._last_redraw_ms = (time.monotonic() - started) * 1000.0
        worker = self._worker
        if worker is not None and not worker.token.cancelled \
                and worker.has_pending() and not self._redraw_timer.isActive():
            self._redraw_timer.start(self._next_redraw_delay())

    def enlarge(self, name: str) -> SweepEnlargeDialog:
        """A non-modal window with one output, legend, hover, and synced selection."""
        dialog = SweepEnlargeDialog(name, self._hover_card, self)
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        dialog.panel.pointClicked.connect(self._on_plot_point_clicked)
        dialog.panel.set_hover_config(self._hover_spec, self.chosen_metrics())
        dialog.resize(*DIALOG_SIZE)
        self._dialogs.append(dialog)

        def _cleanup_dialog(*_args) -> None:
            if dialog in self._dialogs:
                self._dialogs.remove(dialog)

        dialog.destroyed.connect(_cleanup_dialog)
        run = self._shown
        if run is not None:
            dialog.set_data(run.plan, run.points)
            dialog.set_selected_key(self._selected_point_key)
        dialog.show()
        return dialog

    def enlarge_selected(self) -> SweepEnlargeDialog | None:
        """The explicit Enlarge action: the output named in the picker, kept by name."""
        name = self.enlarge_combo.currentData()
        return None if name is None else self.enlarge(name)

    # -- export -------------------------------------------------------------------

    def export_to(self, directory) -> None:
        """Write the shown run's own snapshot: its recorded inputs and provenance,
        its points (partial when the run was cancelled) and its plots."""
        run = self._export_run
        if run is None:
            raise PlanError("no run has finished, so there is nothing to export")
        directory = Path(directory)
        directory.mkdir(parents=True, exist_ok=True)
        copy_run_files(run.directory, directory)
        names = tuple(self.plot_panels) or self.chosen_metrics() or run.plan.spec.outputs
        write_pngs(directory, run.plan, run.points, names, dark=False)
        write_html(directory / "index.html", run.plan, run.points, names)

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
