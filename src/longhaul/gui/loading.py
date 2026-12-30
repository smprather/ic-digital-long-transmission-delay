"""Loading-window chrome for a technology load: panel, window, Qt observer.

`LoadProgressPanel` shows the current phase, a byte-weighted bar for the
Liberty read (busy outside it), and a detail line (files done/total, bytes,
elapsed, files in flight — elaborated from events, elided to the panel
width). It is used centered in `LoadingWindow` at launch and as an overlay
on the main window during a reload. `QtLoadProgress` bridges the observer
interface (called from parse threads) to these widgets over queued signals.
"""

import time
from pathlib import Path

from PyQt6.QtCore import QObject, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QCloseEvent, QFontMetrics
from PyQt6.QtWidgets import (
    QLabel,
    QMainWindow,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from longhaul.gui.icon import app_icon
from longhaul.gui.widgets import set_running_indicator
from longhaul.load_progress import LibertyFile, LoadProgress, human_size


class LoadProgressPanel(QWidget):
    """Phase label, byte bar and detail line for one load."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.heading_label = QLabel("Loading…", self)
        self.phase_label = QLabel("", self)
        self.bar = QProgressBar(self)
        self.bar.setRange(0, 0)  # busy until the Liberty set is known
        self.detail = QLabel("", self)
        # Front and center: a heading that reads at a glance, a bar with some
        # body, and the detail line one step quieter than the phase.
        heading_font = self.heading_label.font()
        heading_font.setPointSizeF(heading_font.pointSizeF() * 1.6)
        heading_font.setBold(True)
        self.heading_label.setFont(heading_font)
        set_running_indicator(self.heading_label, True)
        self.bar.setMinimumHeight(22)
        self.detail.setEnabled(False)  # the theme's dimmed text
        layout = QVBoxLayout(self)
        layout.setSpacing(8)
        layout.addWidget(self.heading_label)
        layout.addWidget(self.phase_label)
        layout.addWidget(self.bar)
        layout.addWidget(self.detail)
        self.setFixedWidth(440)

        self._files: dict[Path, LibertyFile] = {}
        self._in_flight: dict[Path, None] = {}
        # Each in-flight file's fraction of its bytes parsed so far; a file
        # that never reports contributes nothing until it finishes.
        self._partial: dict[Path, float] = {}
        self._done_files = 0
        self._done_bytes = 0
        self._total_bytes = 0
        self._t0: float | None = None
        self._timer = QTimer(self)
        self._timer.setInterval(250)
        self._timer.timeout.connect(self._refresh_detail)

    def set_heading(self, text: str) -> None:
        self.heading_label.setText(text)

    # -- slots (from QtLoadProgress signals) -----------------------------------

    def on_phase(self, name: str) -> None:
        self._begin()
        self.phase_label.setText(name)
        if name != "Reading Liberty":
            self.bar.setRange(0, 0)
        self._refresh_detail()

    def on_liberty_started(self, files: list[LibertyFile]) -> None:
        self._begin()
        self._files = {f.path: f for f in files}
        self._in_flight = {}
        self._partial = {}
        self._total_bytes = sum(f.size for f in files)
        self._done_files = sum(1 for f in files if f.reused)
        self._done_bytes = sum(f.size for f in files if f.reused)
        self.bar.setRange(0, 100)
        self._refresh_detail()

    def on_file_started(self, path: Path) -> None:
        self._in_flight[path] = None
        self._refresh_detail()

    def on_file_progress(self, path: Path, done: int, total: int) -> None:
        if total > 0:
            self._partial[path] = min(1.0, done / total)
        self._refresh_detail()

    def on_file_done(self, path: Path) -> None:
        self._in_flight.pop(path, None)
        self._partial.pop(path, None)
        info = self._files.get(path)
        if info is not None:
            self._done_bytes += info.size
            self._done_files += 1
        self._refresh_detail()

    # -- internals --------------------------------------------------------------

    def _begin(self) -> None:
        if self._t0 is None:
            self._t0 = time.monotonic()
            self._timer.start()

    def _refresh_detail(self) -> None:
        if self._t0 is None:
            return
        elapsed = time.monotonic() - self._t0
        partial = sum(self._files[path].size * fraction
                      for path, fraction in self._partial.items()
                      if path in self._files)
        shown_bytes = min(self._done_bytes + int(partial), self._total_bytes)
        if self._files:
            self.bar.setValue(int(100 * shown_bytes / self._total_bytes)
                              if self._total_bytes else 100)
            noun = "file" if len(self._files) == 1 else "files"
            text = (f"{self._done_files}/{len(self._files)} {noun} · "
                    f"{human_size(shown_bytes)}/{human_size(self._total_bytes)}"
                    f" · {elapsed:.0f} s")
        else:
            text = f"{elapsed:.0f} s"
        if self._in_flight:
            names = ", ".join(p.name for p in self._in_flight)
            text += f" · {names}"
        width = max(1, max(self.detail.width(), self.width()) - 4)
        text = QFontMetrics(self.detail.font()).elidedText(
            text, Qt.TextElideMode.ElideMiddle, width)
        self.detail.setText(text)


class QtLoadProgress(QObject, LoadProgress):
    """The observer as Qt signals: events from parse threads queue to slots."""

    phase_changed = pyqtSignal(str)
    liberty_listed = pyqtSignal(list)
    file_begun = pyqtSignal(object)
    file_progressed = pyqtSignal(object, int, int)
    file_ended = pyqtSignal(object)

    def phase(self, name: str) -> None:
        self.phase_changed.emit(name)

    def liberty_started(self, files: list[LibertyFile]) -> None:
        self.liberty_listed.emit(list(files))

    def liberty_file_started(self, path: Path) -> None:
        self.file_begun.emit(path)

    def liberty_file_progress(self, path: Path, done: int, total: int) -> None:
        self.file_progressed.emit(path, done, total)

    def liberty_file_done(self, path: Path) -> None:
        self.file_ended.emit(path)


class LoadingWindow(QMainWindow):
    """The load panel centered with a Cancel button, at the main size.

    Closing the window asks for the same cancellation as the button.
    """

    cancel_requested = pyqtSignal()

    def __init__(self, title: str, panel: LoadProgressPanel | None = None) -> None:
        super().__init__()
        self.setWindowTitle(title)
        self.setWindowIcon(app_icon())
        self.resize(1700, 1300)
        self.panel = panel if panel is not None else LoadProgressPanel()
        self.cancel_button = QPushButton("Cancel", self)
        self.cancel_button.setFixedWidth(120)
        self.cancel_button.clicked.connect(self.cancel_requested)
        central = QWidget(self)
        layout = QVBoxLayout(central)
        layout.addStretch(1)
        layout.addWidget(self.panel, 0, Qt.AlignmentFlag.AlignHCenter)
        layout.addWidget(self.cancel_button, 0, Qt.AlignmentFlag.AlignHCenter)
        layout.addStretch(1)
        self.setCentralWidget(central)

    def close_finished(self) -> None:
        """Close once the load has ended, asking for no cancellation."""
        self._finished = True
        self.close()

    def closeEvent(self, a0: QCloseEvent | None) -> None:
        # A close while the load still runs is the user's Cancel. The window
        # stays until the load has unwound: it is the only top-level window,
        # so accepting the close would end the event loop with 0 before the
        # session can exit with 130. `close_finished` closes it for real.
        if not getattr(self, "_finished", False):
            self.cancel_requested.emit()
            self.panel.set_heading("Cancelling…")
            if a0 is not None:
                a0.ignore()
            return
        super().closeEvent(a0)
