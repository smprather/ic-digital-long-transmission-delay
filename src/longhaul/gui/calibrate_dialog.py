"""The pi-calibration dialog: one modeless window, run as a CALIBRATE job.

Steps arrive from the calibration worker as it measures them and fill the
table live. The measured answer can be applied to every tab's future
solves, or copied as a config line.
"""

import html
import inspect
import math
import time
import uuid
from collections.abc import Callable
from pathlib import Path

from PyQt6.QtCore import Qt, QThread, QTimer, pyqtSignal
from PyQt6.QtWidgets import (
    QDialog,
    QDoubleSpinBox,
    QFileDialog,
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
from longhaul.config_update import read_raw_mesh, update_mesh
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
from longhaul.gui.log_viewer import bind_log_links
from longhaul.gui.session import format_log_link, study_log_dir
from longhaul.logging_setup import log_tail, logger, study_log_context
from longhaul.model import RouteInputs
from longhaul.tech import Tech


class CalibrateWorker(QThread):
    """Runs one calibration. Every exception is captured, never raised."""

    step = pyqtSignal(object, int)  # a PiStep and its drive
    status_changed = pyqtSignal(str)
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
                kwargs: dict = {
                    "target_pct": target_pct,
                    "golden_um": golden_um,
                    "cancel": self.job.token,
                    "progress": self._progress,
                }
                try:
                    params = inspect.signature(self._calibrate_fn).parameters
                    if ("on_status" in params
                            or any(p.kind is inspect.Parameter.VAR_KEYWORD
                                   for p in params.values())):
                        kwargs["on_status"] = self._status
                except (TypeError, ValueError):
                    pass
                self.result = self._calibrate_fn(tech, route, limit, **kwargs)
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

    def _status(self, message: str) -> None:
        self.status_changed.emit(message)


class CalibrateDialog(QDialog):
    """The modeless calibration window; the window reuses one instance."""

    apply_requested = pyqtSignal(float)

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
        self._smallest = min(tech.catalog.cells.values(), key=lambda c: c.width_um)
        self._started_at: float | None = None
        self._status_message = ""
        self._elapsed_timer = QTimer(self)
        self._elapsed_timer.setInterval(1000)
        self._elapsed_timer.timeout.connect(self._refresh_running_status)

        layout = QVBoxLayout(self)
        self.summary_label = QLabel("")
        self.summary_label.setWordWrap(True)
        layout.addWidget(self.summary_label)

        form = QFormLayout()
        self.current_pi_label = QLabel("")
        self.current_pi_label.setWordWrap(True)
        form.addRow("Current mesh", self.current_pi_label)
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
        self.golden_spin.valueChanged.connect(self._refresh_golden_hint)
        form.addRow("Golden π length", self.golden_spin)
        self.golden_hint = QLabel("")
        self.golden_hint.setWordWrap(True)
        form.addRow("", self.golden_hint)
        layout.addLayout(form)

        self.table = QTableWidget(0, 5, self)
        self.table.setHorizontalHeaderLabels(
            ["Drive", "π count", "Delay err %", "Tran err %", "Pass"])
        count_header = self.table.horizontalHeaderItem(1)
        if count_header is not None:
            count_header.setToolTip("Number of π segments per span (measured)")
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
        bind_log_links(self.log_label, self)
        self.log_label.setWordWrap(True)
        self.log_label.setVisible(False)
        layout.addWidget(self.log_label)

        buttons = QHBoxLayout()
        self.start_button = QPushButton("Run calibration")
        self.start_button.clicked.connect(self._start)
        self.cancel_button = QPushButton("Cancel")
        self.cancel_button.setEnabled(False)
        self.cancel_button.clicked.connect(self._cancel)
        self.apply_button = QPushButton("Apply to this session")
        self.apply_button.setEnabled(False)
        self.apply_button.setToolTip(
            'Use the calibrated path.mesh in memory for this GUI session '
            "without modifying config.toml"
        )
        self.apply_button.clicked.connect(self._apply)
        self.write_button = QPushButton("Write to config…")
        self.write_button.setEnabled(False)
        self.write_button.setToolTip(
            "Choose a .toml config file (current config pre-selected) and write "
            "[path].mesh"
        )
        self.write_button.clicked.connect(self._write_config)
        close_button = QPushButton("Close")
        close_button.clicked.connect(self.close)
        buttons.addWidget(self.start_button)
        buttons.addWidget(self.cancel_button)
        buttons.addWidget(self.apply_button)
        buttons.addWidget(self.write_button)
        buttons.addWidget(close_button)
        layout.addLayout(buttons)
        self.refresh_route()

    @staticmethod
    def _mesh_text(value: str | float) -> str:
        return "auto" if isinstance(value, str) else f"{value:g} um"

    def _refresh_current_pi(self) -> None:
        cfg = self._tech.cfg
        session_val = cfg.mesh
        text = f"{self._mesh_text(session_val)} (this session)"
        cfg_path = getattr(cfg, "path", None)
        if cfg_path is not None and Path(cfg_path).is_file():
            disk_val = read_raw_mesh(Path(cfg_path))
            if disk_val is not None and disk_val != session_val:
                text += f" · {Path(cfg_path).name}: {self._mesh_text(disk_val)}"
        self.current_pi_label.setText(text)

    def _refresh_golden_hint(self) -> None:
        hint = (f"smallest cell: {self._smallest.name} "
                f"({self._smallest.width_um:g} µm)")
        try:
            length_um = self._route_supplier().length_um
            golden_um = self.golden_spin.value()
            if length_um > 0 and golden_um > 0:
                count = max(1, math.ceil(length_um / golden_um - 1e-9))
                hint += f" · golden uses {count:,} π segments/route"
        except RouteError:
            pass
        self.golden_hint.setText(hint)

    def refresh_route(self) -> None:
        """Redraw the read-only route summary and current π/span."""
        try:
            route = self._route_supplier()
            text = (f"{gui_format.format_si(route.length_um, 'um')} route · "
                    f"{route.layer} · {route.family}_{route.drive} · "
                    f"Max transition {self._max_tran_supplier():g} ns")
        except RouteError as e:
            text = gui_error_text(str(e))
        self.summary_label.setText(text)
        self._refresh_current_pi()
        self._refresh_golden_hint()

    def _on_worker_status(self, message: str) -> None:
        if self._worker is None or (self._job is not None and self._job.token.cancelled):
            return
        self._status_message = message
        self._refresh_running_status()

    def _refresh_running_status(self) -> None:
        if self._started_at is None:
            return
        elapsed = max(0, int(time.monotonic() - self._started_at))
        mins, secs = divmod(elapsed, 60)
        msg = self._status_message or "Running calibration…"
        self.answer_label.setText(f"{msg} ({mins}:{secs:02d} elapsed)")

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
        self._result = None
        self.apply_button.setEnabled(False)
        self.write_button.setEnabled(False)
        golden_um = self.golden_spin.value()
        golden_count = (max(1, math.ceil(route.length_um / golden_um - 1e-9))
                        if golden_um > 0 else 1)
        self._started_at = time.monotonic()
        self._status_message = (
            f"Running fine golden reference (drive {route.drive}, "
            f"{golden_count:,} π segments/route)…")
        self._refresh_running_status()
        self._elapsed_timer.start()
        worker = CalibrateWorker(self._calibrate_fn, self._tech, route, max_tran_ns,
                                 self.target_spin.value(), golden_um,
                                 job, self)
        job.worker = worker
        worker.step.connect(self._add_row)
        worker.status_changed.connect(self._on_worker_status)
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
            self._status_message = "Cancelling calibration…"
            self._refresh_running_status()

    def _on_done(self) -> None:
        worker, job = self._worker, self._job
        if worker is None or job is None:
            return
        worker.wait()
        worker.deleteLater()
        self._elapsed_timer.stop()
        self._started_at = None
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
            self.write_button.setEnabled(True)

    def _apply(self) -> None:
        if self._result is not None:
            self.apply_requested.emit(float(self._result.mesh_um))
            self._refresh_current_pi()

    def _ask_write_config(self) -> str:
        chosen, _filter = QFileDialog.getOpenFileName(
            self,
            "Write mesh to config",
            str(self._tech.cfg.path),
            "TOML configs (*.toml)",
        )
        return chosen

    def _write_config(self) -> None:
        if self._result is None:
            return
        chosen = self._ask_write_config()
        if not chosen:
            return
        dest = Path(chosen)
        try:
            update_mesh(dest, self._result.mesh_um)
        except (ConfigError, OSError, ValueError) as exc:
            self.answer_label.setText(f"error: {exc}")
            return
        active = getattr(self._tech.cfg, "path", None)
        if active is not None and dest.resolve() == Path(active).resolve():
            self.apply_requested.emit(float(self._result.mesh_um))
        self._refresh_current_pi()
        self.answer_label.setText(
            f"Answer: {self._result.config_line()} · wrote to {dest.name}")


__all__ = ["CalibrateDialog", "CalibrateWorker"]
