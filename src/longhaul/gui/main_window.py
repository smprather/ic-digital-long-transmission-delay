"""The main window: controls on the left, results below, debounced cancellable solves."""

import html
import re
from pathlib import Path

from PyQt6.QtCore import Qt, QThread, QTimer, pyqtSignal
from PyQt6.QtGui import QCloseEvent, QDoubleValidator
from PyQt6.QtWidgets import (
    QButtonGroup, QCheckBox, QComboBox, QHBoxLayout, QLabel, QLineEdit, QMainWindow,
    QRadioButton, QVBoxLayout, QWidget,
)
from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg
from matplotlib.figure import Figure

from longhaul.config import Range
from longhaul.errors import RouteError
from longhaul.gui.widgets import ChoiceSlider, FloatSlider
from longhaul.liberty import find_libraries
from longhaul.model import RouteInputs, default_route, resolve_over, validate_route
from longhaul.ngspice import CancelToken
from longhaul.solve import SolveResult, solve
from longhaul.tech import Tech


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
            self.error = str(e)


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
    def __init__(self, tech: Tech, solve_fn=solve, debounce_ms: int = 300) -> None:
        super().__init__()
        self.tech = tech
        self._solve_fn = solve_fn
        self.last_result: SolveResult | None = None
        self._workers: list[SolveWorker] = []
        self._current: SolveWorker | None = None
        self._building = True
        self._result_base = ""
        self._cut_error: str | None = None
        self._stale = False
        self.setWindowTitle(_title(tech))

        cfg, catalog, stack = tech.cfg, tech.catalog, tech.stack
        start = default_route(cfg, catalog, stack)

        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(debounce_ms)
        self._timer.timeout.connect(self._start_solve)

        # Cell
        self.vth_combo = QComboBox()
        self.vth_combo.addItems(catalog.vths())
        self.vth_combo.setCurrentText(start.vth)
        self.family_buttons: dict[str, QRadioButton] = {}
        self._family_group = QButtonGroup(self)
        cell_row = QHBoxLayout()
        cell_row.addWidget(QLabel("Cell   Vth"))
        cell_row.addWidget(self.vth_combo)
        cell_row.addWidget(QLabel("Family"))
        for family in sorted({f for v in catalog.vths() for f in catalog.families(v)}):
            button = QRadioButton(family)
            self.family_buttons[family] = button
            self._family_group.addButton(button)
            cell_row.addWidget(button)
        self.family_buttons[start.family].setChecked(True)
        self.drive_slider = ChoiceSlider("Drive", [])
        cell_row.addWidget(self.drive_slider, 1)

        # Length
        self.length_edit = QLineEdit(f"{start.length_um:g}")
        validator = QDoubleValidator(1e-9, 1e12, 6)
        validator.setNotation(QDoubleValidator.Notation.StandardNotation)
        self.length_edit.setValidator(validator)
        length_row = QHBoxLayout()
        length_row.addWidget(QLabel("Length"))
        length_row.addWidget(self.length_edit)
        length_row.addWidget(QLabel("um"))
        length_row.addStretch(1)

        # Max transition; real bounds are set from the cell below.
        low, high = self._tran_bounds(start.vth, start.family, start.drive)
        self.tran_slider = FloatSlider("Max tran", "ns",
                                       Range(cfg.default_max_tran_ns, low, high), 3)

        # Layer
        self.layer_slider = ChoiceSlider("Layer", stack.names())
        self.layer_slider.setValue(start.layer)
        self.plane_combo = QComboBox()
        self.over_combo = QComboBox()
        layer_row = QHBoxLayout()
        layer_row.addWidget(self.layer_slider, 1)
        layer_row.addWidget(QLabel("Plane"))
        layer_row.addWidget(self.plane_combo)
        layer_row.addWidget(QLabel("Over"))
        layer_row.addWidget(self.over_combo)

        self.width_slider = FloatSlider("Width", "x min", cfg.width_factor, 2)
        self.spacing_slider = FloatSlider("Spacing", "x min", cfg.spacing_factor, 2)
        self.cap_slider = FloatSlider("Cap mult", "", cfg.cap_multiplier, 2)
        self.supply_slider = FloatSlider("Supply R", "ohm", cfg.supply_pin_ohms, 1)

        # Via cuts and end load
        self.cut_buttons: dict[int, QRadioButton] = {}
        self._cut_group = QButtonGroup(self)
        cuts_row = QHBoxLayout()
        cuts_row.addWidget(QLabel("Via cuts"))
        for cuts in cfg.via_cut_choices:
            button = QRadioButton(str(cuts))
            self.cut_buttons[cuts] = button
            self._cut_group.addButton(button)
            cuts_row.addWidget(button)
        self.cut_buttons[start.via_cuts].setChecked(True)
        self.end_load_check = QCheckBox(
            f"End load ({cfg.end_load_family}_{cfg.end_load_drive})")
        self.end_load_check.setChecked(start.end_load)
        cuts_row.addWidget(self.end_load_check)
        cuts_row.addStretch(1)

        # Results
        self.result_label = QLabel("")
        self.figure = Figure(figsize=(6, 2.5), tight_layout=True)
        self.canvas = FigureCanvasQTAgg(self.figure)
        self.status_label = QLabel("")
        self.status_label.setOpenExternalLinks(True)

        central = QWidget()
        column = QVBoxLayout(central)
        for row in (cell_row, length_row):
            column.addLayout(row)
        column.addWidget(self.tran_slider)
        column.addLayout(layer_row)
        for slider in (self.width_slider, self.spacing_slider, self.cap_slider,
                       self.supply_slider):
            column.addWidget(slider)
        column.addLayout(cuts_row)
        column.addWidget(self.result_label)
        column.addWidget(self.canvas, 1)
        column.addWidget(self.status_label)
        self.setCentralWidget(central)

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

        self._building = False
        self._schedule()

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
        cell = self.tech.catalog.get(vth, family, drive)
        scale = self.tech.th.time_unit_s * 1e9
        return min(cell.min_slew_rise_in, cell.min_slew_fall_in) * scale, cell.max_slew * scale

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
        if self.last_result is not None and not self._stale:
            self._stale = True
            self.result_label.setText(self._result_base + " (stale)")
        self._timer.start()

    def _start_solve(self) -> None:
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
        if result.status == "met":
            self.last_result = result
            self._show_result(result)
        elif result.status == "cannot_meet":
            self._set_status(
                f"cannot meet: best {result.best_n} stages, "
                f"worst {result.best_worst_tran_s * 1e9:.4g} ns")
        else:
            text = html.escape(f"error: {result.error}")
            if result.error_logs:
                uri = Path(result.error_logs[0]).as_uri()
                text += f' (<a href="{uri}">log</a>)'
            self._set_status(text, rich=True)

    def _show_result(self, result: SolveResult) -> None:
        probe = result.probe
        self._result_base = (
            f"{result.n_stages} stages · {probe.stage_length_um:.4g} um each · "
            f"delay rise {probe.delay_rise_s * 1e9:.4g} ns / "
            f"fall {probe.delay_fall_s * 1e9:.4g} ns · "
            f"worst transition {probe.worst_tran_s() * 1e9:.4g} ns")
        self._stale = False
        self.result_label.setText(self._result_base)
        self._set_status(
            f"done: {result.simulated} simulated, {result.cached} cached, "
            f"{result.seconds:.1f} s")
        self._draw_chart(result)

    def _draw_chart(self, result: SolveResult) -> None:
        probe = result.probe
        worst = [max(r, f) * 1e9 for r, f in zip(probe.tran_rise_s, probe.tran_fall_s)]
        self.figure.clear()
        ax = self.figure.add_subplot()
        ax.bar(range(1, len(worst) + 1), worst)
        ax.axhline(result.max_tran_s * 1e9, color="red", linestyle="--", label="limit")
        ax.set_xlabel("stage")
        ax.set_ylabel("worst transition (ns)")
        ax.legend(loc="upper right")
        self.canvas.draw_idle()

    def closeEvent(self, event: QCloseEvent) -> None:
        self._timer.stop()
        for worker in list(self._workers):
            worker.token.cancel()
        for worker in list(self._workers):
            worker.wait()
        super().closeEvent(event)
