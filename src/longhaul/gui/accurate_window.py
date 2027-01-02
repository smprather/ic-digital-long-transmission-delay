"""The Accurate solve window: one modeless window, run as an ACCURATE job.

It opens when the run starts, shows progress with its own Cancel, then fills
a table with every result metric for the current settings, the accurate
settings (unreduced cell netlists, at least 10 mesh pieces per stage) and, when the
stage counts differ, the current count simulated accurately, each compared
with the current answer by a signed absolute and relative difference.
"""

import html
import json
import time
import uuid
from collections.abc import Callable
from pathlib import Path

from PyQt6.QtCore import Qt, QThread, QTimer, pyqtSignal
from PyQt6.QtGui import QFont, QGuiApplication
from PyQt6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from longhaul.accurate import AccurateComparison, accurate_solve, settings_line
from longhaul.errors import (
    Cancelled,
    ConfigError,
    PlanError,
    RouteError,
    SimulationFailed,
)
from longhaul.gui.jobs import ACCURATE, Job, JobCoordinator
from longhaul.gui.labels import error_text as gui_error_text
from longhaul.gui.log_viewer import bind_log_links
from longhaul.gui.session import format_log_link, study_log_dir
from longhaul.gui.widgets import set_running_indicator
from longhaul.logging_setup import log_tail, logger, study_log_context
from longhaul.model import RouteInputs, validate_route
from longhaul.tech import Tech

HEADER_ROWS = 2
RIGHT = Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
CENTER = Qt.AlignmentFlag.AlignCenter


class AccurateWorker(QThread):
    """Runs one accurate comparison. Every exception is captured, never raised."""

    progress = pyqtSignal(str)
    done = pyqtSignal()

    def __init__(self, accurate_fn, tech, route: RouteInputs, max_tran_ns: float,
                 sigma: float | None, job: Job, parent=None) -> None:
        super().__init__(parent)
        self.job = job
        self._accurate_fn = accurate_fn
        self._args = (tech, route, max_tran_ns, sigma)
        self.log_path: Path = (
            study_log_dir(tech) / f"accurate-{job.id}-{uuid.uuid4().hex[:6]}.log")
        self.result: AccurateComparison | None = None
        self.error: str | None = None
        self.was_cancelled = False

    def run(self) -> None:
        with study_log_context(self.log_path):
            log_it = logger("gui.accurate")
            tech, route, limit, sigma = self._args
            log_it.verbose("accurate solve start")
            try:
                tech = self.job.technology(tech)
                self.result = self._accurate_fn(tech, route, limit, cancel=self.job.token,
                                                progress=self.progress.emit, sigma=sigma)
                log_it.verbose("accurate solve done")
            except Cancelled:
                self.was_cancelled = True
                log_it.info("accurate solve cancelled")
            except Exception as e:
                log_it.info("accurate solve failed: %s", e, exc_info=True)
                known = isinstance(e, (ConfigError, RouteError, PlanError, SimulationFailed))
                self.error = str(e) if known else f"{type(e).__name__}: {e}"
            finally:
                self.done.emit()


def route_title(route: RouteInputs) -> str:
    return (f"Accurate solve: {route.layer} {route.family}_{route.drive} "
            f"{route.length_um:g} um")


class AccurateWindow(QDialog):
    """The modeless comparison window; the main window reuses one instance."""

    def __init__(self, parent, *, tech_supplier: Callable[[], Tech], jobs: JobCoordinator,
                 accurate_fn=accurate_solve) -> None:
        super().__init__(parent)
        self.setObjectName("accurateWindow")
        self.setModal(False)
        self.setWindowTitle("Accurate solve")
        self._tech_supplier = tech_supplier
        self._jobs = jobs
        self._accurate_fn = accurate_fn
        self._worker: AccurateWorker | None = None
        self._job: Job | None = None
        self.comparison: AccurateComparison | None = None
        self._started_at: float | None = None
        self._message = ""
        self._elapsed_timer = QTimer(self)
        self._elapsed_timer.setInterval(1000)
        self._elapsed_timer.timeout.connect(self._refresh_running_status)

        layout = QVBoxLayout(self)
        self.settings_label = QLabel("")
        self.settings_label.setWordWrap(True)
        layout.addWidget(self.settings_label)
        self.table = QTableWidget(0, 0, self)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        for header in (self.table.horizontalHeader(), self.table.verticalHeader()):
            assert header is not None
            header.hide()
        vertical = self.table.verticalHeader()
        assert vertical is not None
        # Dense, spreadsheet-like rows, as in the Results panel.
        vertical.setDefaultSectionSize(self.table.fontMetrics().height() + 8)
        layout.addWidget(self.table, 1)
        self.status_label = QLabel("")
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)
        self.log_label = QLabel("")
        bind_log_links(self.log_label, self)
        self.log_label.setWordWrap(True)
        self.log_label.setVisible(False)
        layout.addWidget(self.log_label)

        buttons = QHBoxLayout()
        self.cancel_button = QPushButton("Cancel")
        self.cancel_button.setEnabled(False)
        self.cancel_button.clicked.connect(self._cancel)
        self.copy_text_button = QPushButton("Copy text")
        self.copy_text_button.setEnabled(False)
        self.copy_text_button.clicked.connect(self._copy_text)
        self.copy_json_button = QPushButton("Copy JSON")
        self.copy_json_button.setEnabled(False)
        self.copy_json_button.clicked.connect(self._copy_json)
        self.close_button = QPushButton("Close")
        self.close_button.clicked.connect(self.close)
        for button in (self.cancel_button, self.copy_text_button, self.copy_json_button):
            buttons.addWidget(button)
        buttons.addStretch(1)
        buttons.addWidget(self.close_button)
        layout.addLayout(buttons)
        self.resize(960, 720)

    @property
    def running(self) -> bool:
        return self._worker is not None

    def start(self, route: RouteInputs, max_tran_ns: float, sigma: float | None) -> bool:
        """Start a comparison for these inputs; False (with the reason shown) if it cannot."""
        self.show()
        self.raise_()
        if self._worker is not None:
            self.status_label.setText("An accurate solve is already running.")
            return False
        tech = self._tech_supplier()
        try:
            validate_route(tech.cfg, tech.catalog, tech.stack, route,
                           wire_rc_backend=getattr(tech, "wire_rc_backend", None))
        except RouteError as e:
            self.status_label.setText(gui_error_text(str(e)))
            return False
        job = self._jobs.acquire(ACCURATE)
        if job is None:
            self.status_label.setText("An accurate solve is already running.")
            return False
        self.setWindowTitle(route_title(route))
        self.comparison = None
        self.table.clear()
        self.table.setRowCount(0)
        self.table.setColumnCount(0)
        self.settings_label.setText("")
        self.copy_text_button.setEnabled(False)
        self.copy_json_button.setEnabled(False)
        self.log_label.setVisible(False)
        worker = AccurateWorker(self._accurate_fn, tech, route, max_tran_ns, sigma, job, self)
        job.worker = worker
        worker.progress.connect(self._on_progress)
        worker.done.connect(self._on_done)
        self._worker, self._job = worker, job
        self._message = "Solving with the current and the accurate settings…"
        self._started_at = time.monotonic()
        self._last_status_at = 0.0
        self._refresh_running_status()
        self._elapsed_timer.start()
        self.cancel_button.setEnabled(True)
        worker.start()
        return True

    def _on_progress(self, message: str) -> None:
        job = self._job
        if job is None or job.token.cancelled:
            return
        self._message = message
        now = time.monotonic()
        if self._last_status_at > 0.0 and (now - self._last_status_at) < 1.0:
            return
        self._jobs.report(job.id, message)
        self._refresh_running_status()

    def _refresh_running_status(self) -> None:
        if self._started_at is None:
            return
        now = time.monotonic()
        self._last_status_at = now
        mins, secs = divmod(max(0, int(now - self._started_at)), 60)
        set_running_indicator(self.status_label, True)
        text = f"{self._message} ({mins}:{secs:02d} elapsed)"
        if self.status_label.text() != text:
            self.status_label.setText(text)
        if self._job is not None and not self._job.token.cancelled:
            self._jobs.report(self._job.id, self._message)

    def _cancel(self) -> None:
        if self._job is not None:
            self._jobs.cancel(self._job.id)
            self.cancel_button.setEnabled(False)
            self._message = "Cancelling…"
            self._refresh_running_status()

    def _on_done(self) -> None:
        worker, job = self._worker, self._job
        if worker is None or job is None:
            return
        worker.wait()
        worker.deleteLater()
        self._elapsed_timer.stop()
        elapsed = time.monotonic() - (self._started_at or time.monotonic())
        self._started_at = None
        job.finish()  # every finished worker closes its client, owner or not
        if self._jobs.owns(job.id):
            self._jobs.release(job.id)
        self._worker = self._job = None
        self.cancel_button.setEnabled(False)
        set_running_indicator(self.status_label, False)
        if worker.was_cancelled or job.token.cancelled:
            self.status_label.setText("Cancelled")
        elif worker.error is not None:
            self.status_label.setText(f"error: {worker.error}")
            tail = log_tail(worker.log_path, 20)
            if tail:
                self.log_label.setText(
                    f"{format_log_link(worker.log_path)}<pre>{html.escape(tail)}</pre>")
                self.log_label.setVisible(True)
        elif worker.result is not None:
            self.show_comparison(worker.result)
            mins, secs = divmod(int(elapsed), 60)
            self.status_label.setText(
                f"Done in {mins}:{secs:02d}. Bold rows changed by more than 1%.")

    def show_comparison(self, comparison: AccurateComparison) -> None:
        """Fill the table: two header rows (titles, then abs/rel), group rows, metrics."""
        self.comparison = comparison
        self.settings_label.setText(settings_line(comparison))
        titles = [title for title, _ in comparison.columns()]
        pairs = comparison.pairs()
        n_values = len(titles)
        n_cols = 1 + n_values + 2 * len(pairs)
        rows = comparison.rows()
        table = self.table
        table.clear()
        table.setColumnCount(n_cols)
        table.setRowCount(HEADER_ROWS + len(rows))
        bold = QFont(table.font())
        bold.setBold(True)

        def put(row: int, col: int, text: str, align=RIGHT, strong=False, tip=None) -> None:
            item = QTableWidgetItem(text)
            item.setTextAlignment(align)
            if strong:
                item.setFont(bold)
            if tip:
                item.setToolTip(tip)
            table.setItem(row, col, item)

        left = Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
        put(0, 0, "Metric", left, True)
        table.setSpan(0, 0, HEADER_ROWS, 1)
        for i, title in enumerate(titles):
            put(0, 1 + i, title, CENTER, True)
            table.setSpan(0, 1 + i, HEADER_ROWS, 1)
        for k, (_, title, _) in enumerate(pairs):
            col = 1 + n_values + 2 * k
            put(0, col, title, CENTER, True)
            table.setSpan(0, col, 1, 2)
            put(1, col, "abs", CENTER, True, "accurate − current")
            put(1, col + 1, "rel", CENTER, True, "(accurate − current) / |current|")
        for r, row in enumerate(rows, start=HEADER_ROWS):
            if not row.name:
                put(r, 0, row.label, left, True)
                table.setSpan(r, 0, 1, n_cols)
                continue
            put(r, 0, ("    " if row.group else "") + row.label, left, row.bold)
            for i, cell in enumerate(row.cells):
                put(r, 1 + i, cell, RIGHT, row.bold)
            for k, delta in enumerate(row.deltas):
                col = 1 + n_values + 2 * k
                put(r, col, "" if delta is None else delta.abs_text, RIGHT, row.bold)
                put(r, col + 1, "" if delta is None else delta.rel_text, RIGHT, row.bold)
        header = table.horizontalHeader()
        assert header is not None
        header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        # The metric names take the spare width, so the table fills the window.
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header.setStretchLastSection(False)
        self.copy_text_button.setEnabled(True)
        self.copy_json_button.setEnabled(True)

    def _copy_text(self) -> None:
        if self.comparison is not None:
            _set_clipboard(self.comparison.text())

    def _copy_json(self) -> None:
        if self.comparison is not None:
            _set_clipboard(json.dumps(self.comparison.to_json(), indent=2, sort_keys=True))


def _set_clipboard(text: str) -> None:
    clipboard = QGuiApplication.clipboard()
    if clipboard is not None:
        clipboard.setText(text)


__all__ = ["AccurateWindow", "AccurateWorker"]
