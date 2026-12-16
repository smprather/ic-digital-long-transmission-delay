"""The pi-calibration dialog: one modeless window, run as a CALIBRATE job.

Steps arrive from the calibration worker as it measures them and fill the
table live. The measured answer can be applied to every tab's future
solves, or copied as a config line.
"""

import html
import uuid
from collections.abc import Callable
from pathlib import Path

from PyQt6.QtCore import Qt, QThread, pyqtSignal
from PyQt6.QtGui import QGuiApplication
from PyQt6.QtWidgets import (
    QDialog,
    QDoubleSpinBox,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from longhaul.calibrate import (
    PiCalibration,
    PiStep,
    calibrate_pi,
    smallest_cell_width_um,
)
from longhaul.errors import (
    Cancelled,
    ConfigError,
    PlanError,
    RouteError,
    SimulationFailed,
)
from longhaul.gui import format as gui_format
from longhaul.gui.jobs import CALIBRATE, Job, JobCoordinator
from longhaul.gui.labels import error_text as gui_error_text
from longhaul.gui.session import format_log_link, study_log_dir
from longhaul.logging_setup import log_tail, logger, study_log_context
from longhaul.model import RouteInputs
from longhaul.tech import Tech


class CalibrateWorker(QThread):
    """Runs one calibration. Every exception is captured, never raised."""

    step = pyqtSignal(object, int)  # a PiStep and its drive
    done = pyqtSignal()

    def __init__(self, calibrate_fn, tech: Tech, route: RouteInputs,
                 max_tran_ns: float, target_pct: float, golden_um: float,
                 job: Job, parent=None) -> None:
        super().__init__(parent)
        self.job = job
        self._calibrate_fn = calibrate_fn
        self._args = (tech, route, max_tran_ns, target_pct, golden_um)
        self.log_path: Path = (
            study_log_dir(tech) / f"calibrate-{job.id}-{uuid.uuid4().hex[:6]}.log"
        )
        self.result: PiCalibration | None = None
        self.error: str | None = None
        self.was_cancelled = False

    def run(self) -> None:
        with study_log_context(self.log_path):
            log_it = logger("gui.calibrate")
            tech, route, limit, target_pct, golden_um = self._args
            log_it.verbose("calibrate start target_pct=%g golden_um=%g",
                           target_pct, golden_um)
            try:
                tech = self.job.technology(tech)
                self.result = self._calibrate_fn(
                    tech, route, limit, target_pct=target_pct, golden_um=golden_um,
                    cancel=self.job.token, progress=self._progress)
                log_it.verbose("calibrate done")
            except Cancelled:
                self.was_cancelled = True
                log_it.info("calibrate cancelled")
            except Exception as e:
                log_it.info("calibration failed: %s", e, exc_info=True)
                known = isinstance(e, (ConfigError, RouteError, PlanError, SimulationFailed))
                self.error = str(e) if known else f"{type(e).__name__}: {e}"
            finally:
                self.done.emit()

    def _progress(self, step: PiStep, drive: int) -> None:
        # Runs on the worker thread; emitting a signal is the only thing it does.
        self.step.emit(step, drive)


class CalibrateDialog(QDialog):
    """The modeless calibration window; the window reuses one instance."""

    apply_requested = pyqtSignal(int)

    def __init__(self, parent, *, tech: Tech, jobs: JobCoordinator,
                 calibrate_fn=calibrate_pi,
                 route_supplier: Callable[[], RouteInputs],
                 max_tran_supplier: Callable[[], float]) -> None:
        super().__init__(parent)
        self.setObjectName("calibrateDialog")
        self.setModal(False)
        self.setWindowTitle("Calibrate π segments")
        self._tech = tech
        self._jobs = jobs
        self._calibrate_fn = calibrate_fn
        self._route_supplier = route_supplier
        self._max_tran_supplier = max_tran_supplier
        self._worker: CalibrateWorker | None = None
        self._job: Job | None = None
        self._result: PiCalibration | None = None

        layout = QVBoxLayout(self)
        self.summary_label = QLabel("")
        self.summary_label.setWordWrap(True)
        layout.addWidget(self.summary_label)

        smallest = min(tech.catalog.cells.values(), key=lambda c: c.width_um)
        form = QFormLayout()
        self.target_spin = QDoubleSpinBox(self)
        self.target_spin.setRange(0.01, 100.0)
        self.target_spin.setDecimals(2)
        self.target_spin.setSuffix(" %")
        self.target_spin.setValue(1.0)
        form.addRow("Accuracy target", self.target_spin)
        self.golden_spin = QDoubleSpinBox(self)
        self.golden_spin.setRange(0.01, 1_000_000.0)
        self.golden_spin.setDecimals(3)
        self.golden_spin.setSuffix(" µm")
        self.golden_spin.setValue(smallest_cell_width_um(tech.catalog))
        form.addRow("Golden π length", self.golden_spin)
        self.golden_hint = QLabel(
            f"smallest cell: {smallest.name} ({smallest.width_um:g} µm)")
        form.addRow("", self.golden_hint)
        layout.addLayout(form)

        self.table = QTableWidget(0, 5, self)
        self.table.setHorizontalHeaderLabels(
            ["Drive", "π count", "Delay err %", "Tran err %", "Pass"])
        count_header = self.table.horizontalHeaderItem(1)
        if count_header is not None:
            count_header.setToolTip("Number of π segments per span (path.pi_per_span)")
        header = self.table.horizontalHeader()
        assert header is not None
        header.setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        vertical = self.table.verticalHeader()
        assert vertical is not None
        vertical.hide()
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        # A typical run is two drives of 4-6 steps each: show 12 rows unscrolled.
        rows_shown = 12
        self.table.setMinimumHeight(
            header.sizeHint().height()
            + rows_shown * vertical.defaultSectionSize()
            + 2 * self.table.frameWidth())
        layout.addWidget(self.table, 1)

        self.answer_label = QLabel("")
        self.answer_label.setWordWrap(True)
        layout.addWidget(self.answer_label)

        self.log_label = QLabel("")
        self.log_label.setOpenExternalLinks(True)
        self.log_label.setWordWrap(True)
        self.log_label.setVisible(False)
        layout.addWidget(self.log_label)

        buttons = QHBoxLayout()
        self.start_button = QPushButton("Run calibration")
        self.start_button.clicked.connect(self._start)
        self.cancel_button = QPushButton("Cancel")
        self.cancel_button.setEnabled(False)
        self.cancel_button.clicked.connect(self._cancel)
        self.apply_button = QPushButton("Apply to this window")
        self.apply_button.setEnabled(False)
        self.apply_button.clicked.connect(self._apply)
        self.copy_button = QPushButton("Copy config line")
        self.copy_button.setEnabled(False)
        self.copy_button.clicked.connect(self._copy)
        close_button = QPushButton("Close")
        close_button.clicked.connect(self.close)
        buttons.addWidget(self.start_button)
        buttons.addWidget(self.cancel_button)
        buttons.addWidget(self.apply_button)
        buttons.addWidget(self.copy_button)
        buttons.addWidget(close_button)
        layout.addLayout(buttons)
        self.refresh_route()

    def refresh_route(self) -> None:
        """Redraw the read-only route summary from the Solve tab's route."""
        try:
            route = self._route_supplier()
            text = (f"{gui_format.format_si(route.length_um, 'um')} route · "
                    f"{route.layer} · {route.family}_{route.drive} · "
                    f"Max transition {self._max_tran_supplier():g} ns")
        except RouteError as e:
            text = gui_error_text(str(e))
        self.summary_label.setText(text)

    def _start(self) -> None:
        if self._worker is not None:
            return
        try:
            route = self._route_supplier()
            max_tran_ns = self._max_tran_supplier()
        except RouteError as e:
            self.answer_label.setText(f"error: {e}")
            return
        job = self._jobs.acquire(CALIBRATE)
        if job is None:
            self.answer_label.setText("a calibration is already running")
            return
        self.refresh_route()
        self.table.setRowCount(0)
        self.answer_label.setText("")
        self._result = None
        self.apply_button.setEnabled(False)
        self.copy_button.setEnabled(False)
        worker = CalibrateWorker(self._calibrate_fn, self._tech, route, max_tran_ns,
                                 self.target_spin.value(), self.golden_spin.value(),
                                 job, self)
        job.worker = worker
        worker.step.connect(self._add_row)
        worker.done.connect(self._on_done)
        self._worker = worker
        self._job = job
        self.log_label.setToolTip("")
        self.log_label.setText(format_log_link(worker.log_path))
        self.log_label.setVisible(True)
        self.start_button.setEnabled(False)
        self.cancel_button.setEnabled(True)
        worker.start()

    def _add_row(self, step: PiStep, drive: int) -> None:
        row = self.table.rowCount()
        self.table.insertRow(row)
        values = [str(drive), str(step.m), f"{step.delay_err_pct:.3f}",
                  f"{step.tran_err_pct:.3f}", "yes" if step.passed else "no"]
        for column, value in enumerate(values):
            item = QTableWidgetItem(value)
            item.setToolTip(value)
            if column < 4:  # the numeric columns, Drive included
                item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            self.table.setItem(row, column, item)

    def _cancel(self) -> None:
        if self._job is not None:
            self._jobs.cancel(self._job.id)
            self.cancel_button.setEnabled(False)

    def _on_done(self) -> None:
        worker, job = self._worker, self._job
        if worker is None or job is None:
            return
        worker.wait()
        job.finish()  # every finished worker closes its client, owner or not
        owned = self._jobs.owns(job.id)
        if owned:
            self._jobs.release(job.id)
        self._worker = None
        self._job = None
        self.start_button.setEnabled(True)
        self.cancel_button.setEnabled(False)
        if worker.was_cancelled or job.token.cancelled:
            self.answer_label.setText("Cancelled")
        elif worker.error is not None:
            self.answer_label.setText(f"error: {worker.error}")
            tail = log_tail(worker.log_path, 20)
            self.log_label.setToolTip(tail)
            if tail:
                self.log_label.setText(
                    f"{format_log_link(worker.log_path)}<pre>{html.escape(tail)}</pre>"
                )
        elif worker.result is not None:
            self._result = worker.result
            self.answer_label.setText(f"Answer: {worker.result.config_line()}")
            self.apply_button.setEnabled(True)
            self.copy_button.setEnabled(True)

    def _apply(self) -> None:
        if self._result is not None:
            self.apply_requested.emit(self._result.answer)

    def _copy(self) -> None:
        if self._result is not None:
            clipboard = QGuiApplication.clipboard()
            assert clipboard is not None
            clipboard.setText(self._result.config_line())


__all__ = ["CalibrateDialog", "CalibrateWorker"]
