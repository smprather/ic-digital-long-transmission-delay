"""The main window: controls on the left, results below, debounced cancellable solves."""

import html
import json
import re
from pathlib import Path

from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg
from matplotlib.figure import Figure
from matplotlib.ticker import MaxNLocator
from PyQt6.QtCore import Qt, QThread, QTimer, pyqtSignal
from PyQt6.QtGui import (
    QCloseEvent,
    QDoubleValidator,
    QFont,
    QGuiApplication,
    QPalette,
)
from PyQt6.QtWidgets import (
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMainWindow,
    QPushButton,
    QRadioButton,
    QScrollArea,
    QSizePolicy,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from longhaul import outputs
from longhaul.config import Range
from longhaul.errors import ConfigError, RouteError, SimulationFailed
from longhaul.gui.optimize_tab import OptimizeTab
from longhaul.gui.sweep_tab import SweepTab
from longhaul.gui.widgets import (
    COL_NAME,
    COL_TRACK,
    GRID_COLUMNS,
    ChoiceSlider,
    FloatSlider,
)
from longhaul.liberty import find_libraries
from longhaul.model import (
    RouteInputs,
    default_route,
    resolve_over,
    tran_bounds_ns,
    validate_route,
)
from longhaul.ngspice import CancelToken
from longhaul.optimize import search
from longhaul.solve import SolveResult, solve
from longhaul.tech import Tech

# The Results panel: groups flow down one column then the next, so a label and
# its number are always side by side inside their own column.
PANEL_COLUMNS = 2
# The Results tab's minimum height: two columns of a full result need about this,
# and a shorter window scrolls the controls rather than the numbers.
PANEL_MIN_HEIGHT = 360
PANEL_ROW_PAD = 0  # px above and below the text: a dense, spreadsheet-like row


def _read_wave(path: Path) -> list[tuple[float, float, float]]:
    """The numeric samples of a decimated waveform, or an empty list."""
    try:
        text = path.read_text()
    except OSError:
        return []
    rows = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) != 3:
            continue
        try:
            rows.append((float(parts[0]), float(parts[1]), float(parts[2])))
        except ValueError:
            continue
    return rows


def _first_crossing_s(times: list[float], values: list[float], level: float) -> float | None:
    """The first time `values` crosses `level`, interpolated linearly, or None."""
    for t0, v0, t1, v1 in zip(times, values, times[1:], values[1:]):
        if v0 != v1 and (v0 - level) * (v1 - level) <= 0:
            return t0 + (level - v0) * (t1 - t0) / (v1 - v0)
    return None


class SolveWorker(QThread):
    """Runs one solve. Every exception is captured in `error`, never raised."""

    progress = pyqtSignal(str)

    def __init__(self, solve_fn, tech, route: RouteInputs, max_tran_ns: float) -> None:
        super().__init__()
        self.token = CancelToken()
        self.result: SolveResult | None = None
        self.error: str | None = None
        self._solve_fn = solve_fn
        self._args = (tech, route, max_tran_ns)

    def run(self) -> None:
        try:
            # progress runs on pool threads; emitting a signal is the only thing it does.
            self.result = self._solve_fn(*self._args, cancel=self.token,
                                         progress=self.progress.emit)
        except Exception as e:
            known = isinstance(e, (ConfigError, RouteError, SimulationFailed))
            self.error = str(e) if known else f"{type(e).__name__}: {e}"


def _title(tech) -> str:
    libs = find_libraries(tech.cfg)
    prefix = ""
    if libs:
        stem = libs[0][0].stem
        prefix = re.sub(tech.cfg.pvt_regex, "", stem).rstrip("_-. ") or stem
    pvt = tech.pvt
    return (f"Long-haul delay · {prefix} · "
            f"{pvt.corner} {pvt.voltage:g} V {pvt.temperature:.1f} C")


class MainWindow(QMainWindow):
    def __init__(self, tech: Tech, solve_fn=solve, debounce_ms: int = 300,
                 sweep_solve_fn=None, optimize_search_fn=None) -> None:
        super().__init__()
        self.tech = tech
        self._solve_fn = solve_fn
        # The newest non-cancelled result of any status (met, cannot_meet or failed).
        self.last_result: SolveResult | None = None
        self._shown: SolveResult | None = None  # the met result the label and chart show
        self._workers: list[SolveWorker] = []
        self._current: SolveWorker | None = None
        self._building = True
        self._result_base = ""
        self._cut_error: str | None = None
        self._stale = False
        self._paused = False  # a sweep is running: no solves start
        self._pending = False  # a solve was wanted while paused
        self._status_before = ("", Qt.TextFormat.PlainText)
        self._pause_text = "sweep running"
        self.setWindowTitle(_title(tech))

        cfg, catalog, stack = tech.cfg, tech.catalog, tech.stack
        start = default_route(cfg, catalog, stack)

        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(debounce_ms)
        self._timer.timeout.connect(self._start_solve)

        central = QWidget()
        column = QVBoxLayout(central)
        grid = QGridLayout()
        controls = QWidget()
        controls.setLayout(grid)
        control_scroll = QScrollArea()
        control_scroll.setWidget(controls)
        control_scroll.setWidgetResizable(True)
        control_scroll.setFrameShape(QFrame.Shape.NoFrame)
        control_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        column.addWidget(control_scroll, 1)
        self._grid = grid
        self._next_row = 0
        grid.setColumnStretch(COL_TRACK, 1)
        grid.setVerticalSpacing(6)

        # Cell
        self._section(grid, "Cell")
        self.vth_combo = QComboBox()
        self.vth_combo.addItems(catalog.vths())
        self.vth_combo.setCurrentText(start.vth)
        self._labelled_row(grid, "Vth", self.vth_combo)
        self.family_buttons: dict[str, QRadioButton] = {}
        self._family_group = QButtonGroup(self)
        families = QHBoxLayout()
        for family in sorted({f for v in catalog.vths() for f in catalog.families(v)}):
            button = QRadioButton(family)
            self.family_buttons[family] = button
            self._family_group.addButton(button)
            families.addWidget(button)
        self.family_buttons[start.family].setChecked(True)
        self._labelled_row(grid, "Family", families)
        self.drive_slider = ChoiceSlider("Drive", [], grid, self._take_row())

        # Route
        self._section(grid, "Route")
        self.length_edit = QLineEdit(f"{start.length_um:g}")
        self.length_edit.setMaximumWidth(120)
        validator = QDoubleValidator(1e-9, 1e12, 6)
        validator.setNotation(QDoubleValidator.Notation.StandardNotation)
        self.length_edit.setValidator(validator)
        length = QHBoxLayout()
        length.addWidget(self.length_edit)
        length.addWidget(QLabel("um"))
        self._labelled_row(grid, "Length", length)
        # Max transition; real bounds are set from the cell below.
        low, high = self._tran_bounds(start.vth, start.family, start.drive)
        step = cfg.max_tran_step_ns
        default = min(max(round(cfg.default_max_tran_ns / step) * step, low), high)
        self.tran_slider = FloatSlider("Max tran", "ns", Range(default, low, high, step),
                                       grid, self._take_row())

        # Wire
        self._section(grid, "Wire")
        self.layer_slider = ChoiceSlider("Layer", stack.names(), grid, self._take_row())
        self.layer_slider.setValue(start.layer)
        self.plane_combo = QComboBox()
        self.over_combo = QComboBox()
        planes = QHBoxLayout()
        planes.addWidget(self.plane_combo)
        planes.addWidget(QLabel("Over"))
        planes.addWidget(self.over_combo)
        self._labelled_row(grid, "Plane", planes)
        self.width_slider = FloatSlider("Width", "x min", cfg.width_factor,
                                        grid, self._take_row())
        self.spacing_slider = FloatSlider("Spacing", "x min", cfg.spacing_factor,
                                          grid, self._take_row())
        self.cap_slider = FloatSlider("Cap mult", "", cfg.cap_multiplier,
                                      grid, self._take_row())
        self.cut_buttons: dict[int, QRadioButton] = {}
        self._cut_group = QButtonGroup(self)
        cuts_row = QHBoxLayout()
        for cuts in cfg.via_cut_choices:
            button = QRadioButton(str(cuts))
            self.cut_buttons[cuts] = button
            self._cut_group.addButton(button)
            cuts_row.addWidget(button)
        self.cut_buttons[start.via_cuts].setChecked(True)
        self._labelled_row(grid, "Via cuts", cuts_row)

        # Supply and load
        self._section(grid, "Supply and load")
        self.supply_slider = FloatSlider("Supply R", "ohm", cfg.supply_pin_ohms,
                                         grid, self._take_row())
        self.end_load_check = QCheckBox(
            f"End load ({cfg.end_load_family}_{cfg.end_load_drive})")
        self.end_load_check.setChecked(start.end_load)
        end_load = QHBoxLayout()
        end_load.addWidget(self.end_load_check)
        self._labelled_row(grid, "", end_load)

        # Results: a grouped panel, the stage-transition chart and the waveform.
        self.result_label = QLabel("")
        self.result_label.setWordWrap(True)
        self.figure = Figure(figsize=(6, 2.5), tight_layout=True)
        self.canvas = FigureCanvasQTAgg(self.figure)
        self.wave_figure = Figure(figsize=(6, 2.5), tight_layout=True)
        self.wave_canvas = FigureCanvasQTAgg(self.wave_figure)
        self.status_label = QLabel("")
        self.status_label.setOpenExternalLinks(True)
        self.copy_button = QPushButton("Copy results")
        self.copy_button.clicked.connect(self._copy_results)

        panel = QWidget()
        self.panel = panel
        self.panel_columns = QHBoxLayout(panel)
        self.panel_columns.setContentsMargins(0, 0, 0, 0)
        self.panel_columns.setSpacing(14)
        self.panel_tables: list[QTableWidget] = []
        for _ in range(PANEL_COLUMNS):
            table = self._result_table()
            self.panel_tables.append(table)
            self.panel_columns.addWidget(table, 1)
        panel.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        self.panel_columns.setSizeConstraint(QHBoxLayout.SizeConstraint.SetMinimumSize)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(panel)
        # Shown above the greyed values while they belong to an older route.
        self.stale_label = QLabel("(stale: the inputs changed since this result)")
        self.stale_label.setVisible(False)
        results = QWidget()
        results_column = QVBoxLayout(results)
        results_column.setContentsMargins(0, 0, 0, 0)
        results_column.addWidget(self.stale_label)
        results_column.addWidget(scroll, 1)

        self.tabs = QTabWidget()
        self.tabs.addTab(results, "Results")
        self.tabs.addTab(self.canvas, "Stage transitions")
        self.tabs.addTab(self.wave_canvas, "End-of-line waveform")
        # The results are the point of the tab: keep them a readable height even when
        # the window is short, and let the control block scroll instead of squeezing
        # the results into a few rows.
        self.tabs.setMinimumHeight(PANEL_MIN_HEIGHT)

        column.addWidget(self.tabs, 1)
        bottom = QHBoxLayout()
        bottom.addWidget(self.copy_button)
        bottom.addWidget(self.status_label, 1)
        column.addLayout(bottom)
        self.main_tabs = QTabWidget()
        self.main_tabs.addTab(central, "Solve")
        self.sweep_tab = SweepTab(tech, self, sweep_solve_fn or solve_fn)
        self.main_tabs.addTab(self.sweep_tab, "Sweep")
        self.optimize_tab = OptimizeTab(tech, self, optimize_search_fn or search)
        self.main_tabs.addTab(self.optimize_tab, "Optimize")
        self._sweep_opened = False
        self._optimize_opened = False
        self.main_tabs.currentChanged.connect(self._on_main_tab_changed)
        self.setCentralWidget(self.main_tabs)

        self._refresh_family_buttons()
        self._refresh_drives(start.drive)
        self._refresh_layer_choices(start.ground_plane, start.over_layer)
        self._refresh_cuts()

        self.vth_combo.currentTextChanged.connect(self._on_cell_changed)
        self._family_group.buttonToggled.connect(self._on_family_toggled)
        self.drive_slider.changed.connect(self._on_drive_changed)
        self.layer_slider.changed.connect(self._on_layer_changed)
        self.length_edit.textChanged.connect(self._schedule)
        self.tran_slider.valueChanged.connect(self._schedule)
        self.plane_combo.currentTextChanged.connect(self._schedule)
        self.over_combo.currentTextChanged.connect(self._schedule)
        self.width_slider.valueChanged.connect(self._on_width_changed)
        self.spacing_slider.valueChanged.connect(self._schedule)
        self.cap_slider.valueChanged.connect(self._schedule)
        self.supply_slider.valueChanged.connect(self._schedule)
        self._cut_group.buttonToggled.connect(self._schedule)
        self.end_load_check.toggled.connect(self._schedule)

        self._panel_pairs: list[tuple[str, str, str]] = []
        self._building = False
        self._schedule()

    def _on_main_tab_changed(self, index: int) -> None:
        if index == 1 and not self._sweep_opened:
            self._sweep_opened = True
            self.sweep_tab.copy_from_main()
        if index == 2 and not self._optimize_opened:
            self._optimize_opened = True
            self.optimize_tab.copy_from_main()

    # -- layout helpers -----------------------------------------------------------

    def _take_row(self) -> int:
        row = self._next_row
        self._next_row += 1
        return row

    def _section(self, grid: QGridLayout, title: str) -> None:
        header = QLabel(title)
        font = QFont(header.font())
        font.setBold(True)
        header.setFont(font)
        row = self._take_row()
        grid.addWidget(header, row, 0, 1, GRID_COLUMNS)
        if row:
            grid.setRowMinimumHeight(row, header.sizeHint().height() + 10)
            header.setAlignment(Qt.AlignmentFlag.AlignBottom)

    def _labelled_row(self, grid: QGridLayout, label: str, content: QHBoxLayout | QWidget) -> None:
        """A name in the first column, left-packed controls across the rest."""
        row = self._take_row()
        if label:
            grid.addWidget(QLabel(label), row, COL_NAME)
        if isinstance(content, QWidget):
            box = QHBoxLayout()
            box.addWidget(content)
            content = box
        content.setContentsMargins(0, 0, 0, 0)
        content.addStretch(1)
        grid.addLayout(content, row, COL_TRACK, 1, GRID_COLUMNS - COL_TRACK)

    # -- public state -------------------------------------------------------------

    def route(self) -> RouteInputs:
        try:
            length = float(self.length_edit.text())
        except ValueError:
            raise RouteError(f"length_um: {self.length_edit.text()!r} is not a number") from None
        cuts = next(c for c, b in self.cut_buttons.items() if b.isChecked())
        family = next(f for f, b in self.family_buttons.items() if b.isChecked())
        return RouteInputs(
            vth=self.vth_combo.currentText(), family=family,
            drive=int(self.drive_slider.value()), length_um=length,
            layer=self.layer_slider.value(), ground_plane=self.plane_combo.currentText(),
            over_layer=self.over_combo.currentText(),
            width_factor=self.width_slider.value(), spacing_factor=self.spacing_slider.value(),
            cap_multiplier=self.cap_slider.value(), via_cuts=cuts,
            supply_pin_ohms=self.supply_slider.value(), end_load=self.end_load_check.isChecked())

    def max_tran_ns(self) -> float:
        return self.tran_slider.value()

    def tran_bounds(self) -> tuple[float, float]:
        """The transition slider's current bounds, for the optimizer's grid default."""
        return self.tran_slider.minimum(), self.tran_slider.maximum()

    def show_route(self, route: RouteInputs, max_tran_ns: float) -> None:
        """Set every control from a route, then solve. Used by Apply best."""
        self._building = True
        try:
            self.vth_combo.setCurrentText(route.vth)
            self._refresh_family_buttons()
            self.family_buttons[route.family].setChecked(True)
            self._refresh_drives(route.drive)
            self.drive_slider.setValue(str(route.drive))
            self.length_edit.setText(f"{route.length_um:g}")
            self.layer_slider.setValue(route.layer)
            self._refresh_layer_choices(route.ground_plane, route.over_layer)
            self.plane_combo.setCurrentText(route.ground_plane)
            self.over_combo.setCurrentText(route.over_layer)
            self.width_slider.setValue(route.width_factor)
            self.spacing_slider.setValue(route.spacing_factor)
            self.cap_slider.setValue(route.cap_multiplier)
            self._refresh_cuts()
            if route.via_cuts in self.cut_buttons:
                self.cut_buttons[route.via_cuts].setChecked(True)
            self.supply_slider.setValue(route.supply_pin_ohms)
            self.end_load_check.setChecked(route.end_load)
            self._refresh_tran_bounds()
            self.tran_slider.setValue(max_tran_ns)
        finally:
            self._building = False
        self._schedule()

    def result_text(self) -> str:
        return self.result_label.text()

    def status_text(self) -> str:
        return self.status_label.text()

    # -- control coupling ---------------------------------------------------------

    def _selected_family(self) -> str:
        return next(f for f, b in self.family_buttons.items() if b.isChecked())

    def _refresh_family_buttons(self) -> None:
        """Disable families the chosen Vth lacks; move off one that became unavailable."""
        vth = self.vth_combo.currentText()
        available = self.tech.catalog.families(vth)
        for family, button in self.family_buttons.items():
            button.setEnabled(family in available)
        if self._selected_family() not in available:
            self.family_buttons[available[0]].setChecked(True)

    def _refresh_drives(self, wanted: int) -> None:
        vth, family = self.vth_combo.currentText(), self._selected_family()
        drives = self.tech.catalog.drives(vth, family)
        keep = self.tech.catalog.nearest_drive(vth, family, wanted)
        self.drive_slider.setChoices([str(d) for d in drives], keep=str(keep))

    def _tran_bounds(self, vth: str, family: str, drive: int) -> tuple[float, float]:
        return tran_bounds_ns(self.tech.cfg, self.tech.th,
                              self.tech.catalog.get(vth, family, drive))

    def _refresh_tran_bounds(self) -> None:
        self.tran_slider.setBounds(*self._tran_bounds(
            self.vth_combo.currentText(), self._selected_family(),
            int(self.drive_slider.value())))

    def _refresh_layer_choices(self, plane: str, over: str) -> None:
        stack = self.tech.stack
        names = stack.names()
        layer = self.layer_slider.value()
        index = stack.index(layer)
        planes = ["FOX", *names[:index]]
        overs = [*names[index + 1:], "none"]
        if plane not in planes:
            plane = names[index - 1] if index > 0 else "FOX"
        if over not in overs:
            over = resolve_over(stack, layer, "top")
        for combo, choices, value in ((self.plane_combo, planes, plane),
                                      (self.over_combo, overs, over)):
            combo.blockSignals(True)
            combo.clear()
            combo.addItems(choices)
            combo.setCurrentText(value)
            combo.blockSignals(False)

    def _refresh_cuts(self) -> None:
        """Disable cut counts below MINIMUMCUT. Return an error message if none is feasible."""
        name = self.layer_slider.value()
        layer = self.tech.stack.layer(name)
        width = self.width_slider.value() * layer.min_width_um
        needed = layer.min_cuts(width)
        choices = sorted(self.cut_buttons)
        allowed = [c for c in choices if c >= needed]
        self._cut_group.blockSignals(True)
        for cuts, button in self.cut_buttons.items():
            button.setEnabled(cuts in allowed)
        checked = next(c for c, b in self.cut_buttons.items() if b.isChecked())
        if allowed and checked not in allowed:
            above = [c for c in allowed if c >= checked]
            self.cut_buttons[above[0] if above else allowed[-1]].setChecked(True)
        self._cut_group.blockSignals(False)
        self._cut_error = None if allowed else (
            f"via cuts: {width:g} um on {name} needs {needed} cuts; choices are {choices}")

    def _on_cell_changed(self, *_) -> None:
        if self._building:
            return
        self._refresh_family_buttons()
        self._refresh_drives(int(self.drive_slider.value()))
        self._refresh_tran_bounds()
        self._schedule()

    def _on_family_toggled(self, _button, checked: bool) -> None:
        if checked:
            self._on_cell_changed()

    def _on_drive_changed(self, _value: str) -> None:
        self._refresh_tran_bounds()
        self._schedule()

    def _on_layer_changed(self, _value: str) -> None:
        self._refresh_layer_choices(self.plane_combo.currentText(),
                                    self.over_combo.currentText())
        self._refresh_cuts()
        self._schedule()

    def _on_width_changed(self, _value: float) -> None:
        self._refresh_cuts()
        self._schedule()

    # -- solving ------------------------------------------------------------------

    def _schedule(self, *_) -> None:
        if self._building:
            return
        self._mark_stale()
        if self._paused:
            self._pending = True
            return
        self._timer.start()

    def pause_auto_solve(self, text: str = "sweep running") -> None:
        """Stop solving while a sweep or optimization runs; remember that an edit
        still wants a solve."""
        self._paused = True
        self._pause_text = text
        self._status_before = (self.status_label.text(), self.status_label.textFormat())
        if self._timer.isActive():
            self._timer.stop()
            self._pending = True
        if self._current is not None:
            self._current.token.cancel()
            self._current = None
            self._pending = True
        self._set_status(text)

    def resume_auto_solve(self) -> None:
        self._paused = False
        if self._pending:
            self._pending = False
            self._schedule()
        elif self.status_label.text() == "sweep running":
            text, fmt = self._status_before
            self.status_label.setTextFormat(fmt)
            self.status_label.setText(text)

    def _mark_stale(self) -> None:
        """Flag the displayed result, if any, as belonging to an older route."""
        if self._shown is not None and not self._stale:
            self._stale = True
            self._refresh_result_text()
            self._draw_chart(self._shown, stale=True)
            self._draw_waveform(self._shown, stale=True)

    def _start_solve(self) -> None:
        self._mark_stale()
        if self._current is not None:
            self._current.token.cancel()
            self._current = None
        if self._cut_error is not None:
            self._set_status(self._cut_error)
            return
        try:
            route = self.route()
            validate_route(self.tech.cfg, self.tech.catalog, self.tech.stack, route)
        except RouteError as e:
            self._set_status(str(e))
            return
        worker = SolveWorker(self._solve_fn, self.tech, route, self.max_tran_ns())
        worker.progress.connect(self._on_progress)
        worker.finished.connect(self._on_finished)
        self._workers.append(worker)
        self._current = worker
        self._set_status("solving …")
        worker.start()

    def _set_status(self, text: str, rich: bool = False) -> None:
        self.status_label.setTextFormat(
            Qt.TextFormat.RichText if rich else Qt.TextFormat.PlainText)
        self.status_label.setText(text)

    def _on_progress(self, message: str) -> None:
        if self.sender() is self._current:
            self._set_status(f"solving: {message}")

    def _on_finished(self) -> None:
        worker = self.sender()
        worker.wait()
        if worker in self._workers:
            self._workers.remove(worker)
        if worker is self._current:
            self._current = None
        if worker.token.cancelled:
            return
        if worker.error is not None:
            self._set_status(f"error: {worker.error}")
            return
        result = worker.result
        if result is None or result.status == "cancelled":
            return
        self.last_result = result
        if result.status == "met":
            # A pending debounce means the controls already moved past this result's route.
            self._show_result(result, stale=self._timer.isActive())
            return
        self._clear_result()
        if result.status == "cannot_meet":
            if result.best_n is None:
                self._set_status("cannot meet: no stage count was tried")
            else:
                self._set_status(
                    f"cannot meet: best {result.best_n} stages, "
                    f"worst {result.best_worst_tran_s * 1e9:.4g} ns")
        else:
            text = html.escape(f"error: {result.error}")
            if result.error_logs:
                path = Path(result.error_logs[0])
                if path.is_absolute():
                    text += f' (<a href="{path.as_uri()}">log</a>)'
                else:
                    text += f" (log: {html.escape(str(path))})"
            self._set_status(text, rich=True)

    def _refresh_result_text(self) -> None:
        """The plain-text rendering of the panel; the stale marker lives here."""
        lines, group = [], None
        for name, label, shown in self._panel_pairs:
            if name != group:
                group = name
                lines.append(f"{name.capitalize()}:")
            lines.append(f"  {label}: {shown}")
        text = "\n".join(lines)
        if self._stale:
            text += "\n(stale)"
        self._result_base = text
        self.result_label.setText(text)
        self.stale_label.setVisible(self._stale)
        self.panel.setEnabled(not self._stale)

    def _clear_result(self) -> None:
        self._shown = None
        self._stale = False
        self._result_base = ""
        self._panel_pairs = []
        self.result_label.setText("")
        self.stale_label.setVisible(False)
        self.panel.setEnabled(True)
        self.figure.clear()
        self.canvas.draw_idle()
        self.wave_figure.clear()
        self.wave_canvas.draw_idle()

    def panel_values(self) -> dict[str, str]:
        """The formatted label -> value pairs the panel shows."""
        return {label: shown for _group, label, shown in self._panel_pairs}

    def _result_table(self) -> QTableWidget:
        """One results column: a heading row per group, then label and value cells.

        A table (not a grid of labels) gives the aligned columns, banding and
        selection a spreadsheet has, and the value cell sits immediately right
        of its label so the pairing is unambiguous."""
        table = QTableWidget(0, 2)
        table.setHorizontalHeaderLabels(["", ""])
        table.horizontalHeader().setVisible(False)
        table.verticalHeader().setVisible(False)
        table.setShowGrid(False)
        table.setAlternatingRowColors(True)
        table.setWordWrap(False)
        table.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        table.setSelectionMode(QTableWidget.SelectionMode.NoSelection)
        table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        header = table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        header.setFixedHeight(0)
        table.verticalHeader().setMinimumSectionSize(0)
        table.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        def content_height() -> int:
            """The height every row needs, so the table never scrolls itself."""
            metrics = table.fontMetrics()
            row = metrics.height() + PANEL_ROW_PAD
            return row * max(1, table.rowCount()) + 2 * table.frameWidth() + 2

        table._content_height = content_height
        table.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        return table

    def _build_panel(self, result: SolveResult) -> None:
        """Fill the two results columns from the registry, grouped, em dash for a
        missing value. Groups go down the left column, then down the right, so the
        reader never scans a wide gap to pair a label with its number."""
        blocks: list[tuple[str, list[tuple[str, str]]]] = []
        for group in outputs.groups():
            entries = [o for o in outputs.in_group(group) if outputs.shown(o, result)]
            if not entries:
                continue
            rows = [(output.label, outputs.format_output(output, output.derive(result)))
                    for output in entries]
            blocks.append((group.capitalize(), rows))
        # Balance by row count, not group count: one tall group must not push its
        # column past the bottom while the other column has room to spare.
        columns = self._balanced_columns(blocks)
        for table, column in zip(self.panel_tables, columns + [[]] * PANEL_COLUMNS):
            self._fill_table(table, column)
        self._panel_pairs = [(group, label, shown)
                             for group, rows in blocks for label, shown in rows]
        self.panel.adjustSize()

    @staticmethod
    def _balanced_columns(blocks: list) -> list[list]:
        """Split consecutive groups into PANEL_COLUMNS columns with similar row counts,
        keeping each group whole and in registry order."""
        def height(chunk) -> int:
            return sum(1 + len(rows) for _heading, rows in chunk)

        best, best_cost = [blocks] + [[]] * (PANEL_COLUMNS - 1), None
        for cut in range(1, len(blocks)):
            candidate = [blocks[:cut], blocks[cut:]]
            candidate += [[]] * (PANEL_COLUMNS - len(candidate))
            counts = [height(c) for c in candidate]
            cost = max(counts) - min(counts)
            if best_cost is None or cost < best_cost:
                best, best_cost = candidate, cost
        return best

    def _fill_table(self, table: QTableWidget, blocks: list[tuple[str, list]]) -> None:
        rows = sum(1 + len(entries) for _heading, entries in blocks)
        table.setRowCount(max(rows, 1))
        # Both colours come from the palette, so they follow a dark theme instead of
        # putting a light band on a dark surface.
        palette = table.palette()
        heading_fill = palette.color(QPalette.ColorRole.Button)
        label_colour = palette.color(QPalette.ColorRole.PlaceholderText)
        if label_colour.alpha() == 0:  # some styles leave it unset
            label_colour = palette.color(QPalette.ColorRole.WindowText)
        text = palette.color(QPalette.ColorRole.Text)
        r = 0
        for heading, entries in blocks:
            head = QTableWidgetItem(heading)
            font = head.font()
            font.setBold(True)
            head.setFont(font)
            head.setBackground(heading_fill)
            head.setForeground(text)
            head.setFlags(Qt.ItemFlag.ItemIsEnabled)
            table.setItem(r, 0, head)
            table.setSpan(r, 0, 1, 2)
            r += 1
            for label, shown in entries:
                name = QTableWidgetItem(label)
                name.setFlags(Qt.ItemFlag.ItemIsEnabled)
                name.setForeground(label_colour)
                amount = QTableWidgetItem(shown)
                amount.setFlags(Qt.ItemFlag.ItemIsEnabled)
                amount.setForeground(text)
                amount.setTextAlignment(Qt.AlignmentFlag.AlignLeft
                                        | Qt.AlignmentFlag.AlignVCenter)
                table.setItem(r, 0, name)
                table.setItem(r, 1, amount)
                r += 1
        while r < table.rowCount():  # blank filler keeps both columns the same height
            for c in (0, 1):
                item = QTableWidgetItem("")
                item.setFlags(Qt.ItemFlag.NoItemFlags)
                table.setItem(r, c, item)
            r += 1
        row_height = table.fontMetrics().height() + PANEL_ROW_PAD
        for i in range(table.rowCount()):
            table.setRowHeight(i, row_height)
        table.setFixedHeight(table._content_height())

    def _show_result(self, result: SolveResult, stale: bool = False) -> None:
        self._shown = result
        self._stale = stale
        self._build_panel(result)
        self._draw_chart(result, stale)
        self._draw_waveform(result, stale)
        warning = next((w for w in result.warnings if "[polarity]" in w), None)
        self._set_status(
            warning or f"done: {result.simulated} simulated, {result.cached} cached, "
                       f"{result.seconds:.1f} s")
        # The text view is the panel's own rendering, so there is one format only.
        self._refresh_result_text()

    def _draw_chart(self, result: SolveResult, stale: bool = False) -> None:
        probe = result.probe
        worst = [max(r, f) * 1e9 for r, f in zip(probe.tran_rise_s, probe.tran_fall_s)]
        self.figure.clear()
        ax = self.figure.add_subplot()
        if stale:
            ax.bar(range(1, len(worst) + 1), worst, color="grey", alpha=0.4)
        else:
            ax.bar(range(1, len(worst) + 1), worst)
        ax.axhline(result.max_tran_s * 1e9, color="red", linestyle="--", label="limit",
                   alpha=0.4 if stale else 1.0)
        ax.xaxis.set_major_locator(MaxNLocator(integer=True))
        ax.set_xlabel("stage")
        ax.set_ylabel("worst transition (ns)")
        # Headroom keeps the legend clear of the tallest bar; the y label stays inside.
        ax.set_ylim(0, max(max(worst, default=0) * 1.25, result.max_tran_s * 1e9 * 1.25))
        ax.legend(loc="upper right")
        self.figure.set_layout_engine("constrained")
        self.canvas.draw_idle()

    def _draw_waveform(self, result: SolveResult, stale: bool = False) -> None:
        """Both edges against time in ns, with the levels and the delays marked."""
        probe = result.probe
        self.wave_figure.clear()
        ax = self.wave_figure.add_subplot()
        drew = False
        vdd = result.facts.vdd if result.facts is not None else None
        pct = self.tech.cfg.delay_target_swing_pct
        for edge, colour in (("rise", "tab:blue"), ("fall", "tab:orange")):
            rows = _read_wave(probe.run_dir / f"{edge}_wave.dat")
            if not rows:
                continue
            times = [r[0] * 1e9 for r in rows]
            end = [r[2] for r in rows]
            ax.plot(times, end, color=colour, label=f"{edge} end of line",
                    alpha=0.4 if stale else None)
            drew = True
            delay = probe.delay_rise_s if edge == "rise" else probe.delay_fall_s
            # The deck measures the delay from the input's Liberty threshold
            # crossing, so the marker goes there plus the delay: where the
            # end-of-line trace crosses its swing level.
            v_in = [r[1] for r in rows]
            in_pct = self.tech.th.input_rise if edge == "rise" else self.tech.th.input_fall
            level = min(v_in) + (max(v_in) - min(v_in)) * in_pct / 100
            start = _first_crossing_s(times, v_in, level) or 0.0
            at = start + delay * 1e9
            ax.axvline(at, color=colour, linestyle=":", alpha=0.7)
            ax.annotate(f"{edge} delay {outputs.format_si(delay, 's')}", (at, end[-1]),
                        xytext=(4, 0), textcoords="offset points", color=colour,
                        fontsize="small", va="center")
        if vdd is not None:
            ax.axhline(vdd / 2, color="grey", linestyle="--", linewidth=0.8, label="VDD/2")
            # The deck measures a rise at x% of VDD and a fall at (100 - x)%; at
            # x = 50 the two levels coincide, so draw the line once.
            levels = {vdd * pct / 100, vdd * (100 - pct) / 100}
            for level in sorted(levels):
                ax.axhline(level, color="grey", linestyle=":", linewidth=0.8,
                           label=f"{level / vdd * 100:.4g}% swing")
        if drew:
            ax.set_xlabel("time (ns)")
            ax.set_ylabel("voltage (V)")
            ax.legend(loc="lower right", fontsize="small")
        else:
            ax.set_xticks([])
            ax.set_yticks([])
            ax.text(0.5, 0.5, "no waveform recorded", ha="center", va="center",
                    transform=ax.transAxes)
        self.wave_axes = ax
        self.wave_figure.set_layout_engine("constrained")
        self.wave_canvas.draw_idle()

    def _copy_results(self) -> None:
        """Put the text rendering and the JSON on the clipboard."""
        if self._shown is None:
            return
        text = self._result_base.replace("\n(stale)", "")
        payload = f"{text}\n\n{json.dumps(self._shown.to_json(), indent=2, sort_keys=True)}"
        QGuiApplication.clipboard().setText(payload)

    def closeEvent(self, event: QCloseEvent) -> None:
        self.sweep_tab.shutdown()
        self._timer.stop()
        for worker in list(self._workers):
            worker.token.cancel()
        for worker in list(self._workers):
            worker.wait()
        super().closeEvent(event)
