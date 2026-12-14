"""A non-modal window showing the rebuilt top-level decks of a solved probe."""

from pathlib import Path

from PyQt6.QtCore import Qt
from PyQt6.QtGui import QFontDatabase
from PyQt6.QtWidgets import (
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from longhaul.gui import format as gui_format
from longhaul.model import RouteInputs
from longhaul.probe import ProbeDecks
from longhaul.solve import SolveResult

STOP_TIME_NOTE = (
    "The stop time is the first-attempt estimate; if this probe needed a longer "
    "stop time on a retry, a hand run of this deck can miss a measurement.")


def _ask_path(parent: QWidget | None, default: str) -> str:
    path, _selected = QFileDialog.getSaveFileName(
        parent, "Save netlist", default, "SPICE decks (*.sp);;All files (*)")
    return path


class NetlistWindow(QWidget):
    """The rebuilt deck(s) of one probe, one read-only tab per edge."""

    def __init__(self, result: SolveResult, route: RouteInputs, built: ProbeDecks,
                 parent: QWidget | None = None) -> None:
        super().__init__(parent, Qt.WindowType.Window)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        probe = result.probe
        assert probe is not None  # View netlist is only enabled for a met result
        self._result = result
        self._route = route
        self._built = built
        self._edges = list(built.decks)
        self.setWindowTitle(
            f"Netlist: {route.layer} {route.family}_{route.drive}, "
            f"{gui_format.format_si(route.length_um, 'um')}, N={probe.n_stages}")

        self.tabs = QTabWidget()
        fixed = QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont)
        for edge, deck in built.decks.items():
            editor = QPlainTextEdit()
            editor.setReadOnly(True)
            editor.setFont(fixed)
            editor.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
            editor.setPlainText(deck.text)
            self.tabs.addTab(editor, edge)
        self.tabs.currentChanged.connect(self._update_info)

        self.info_label = QLabel("")
        # The identity is the plugin's opaque string (a whole version banner for
        # ngspice): the line names the simulator and the tooltip holds the rest.
        self.info_label.setToolTip(built.simulator)
        self.note_label = QLabel("")
        self.note_label.setWordWrap(True)
        self._base_note = STOP_TIME_NOTE
        if built.key != probe.key:
            self._base_note += (
                f"\nThe technology has changed since this solve: this is the deck "
                f"it would simulate now (probe {built.key[:12]}, solved "
                f"{probe.key[:12]}).")
        self._set_note()

        self.save_button = QPushButton("Save As...")
        self.close_button = QPushButton("Close")
        self.save_button.clicked.connect(self._save_as)
        self.close_button.clicked.connect(self.close)
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        buttons.addWidget(self.save_button)
        buttons.addWidget(self.close_button)

        layout = QVBoxLayout(self)
        layout.addWidget(self.tabs, 1)
        layout.addWidget(self.info_label)
        layout.addWidget(self.note_label)
        layout.addLayout(buttons)
        self._update_info()
        self.resize(900, 640)

    def _visible_edge(self) -> str:
        return self._edges[self.tabs.currentIndex()]

    def _update_info(self, *_args) -> None:
        edge = self._visible_edge()
        self.info_label.setText(
            f"{self._built.simulator_name} · {edge} · probe {self._built.key[:12]}")

    def _set_note(self, error: str | None = None) -> None:
        self.note_label.setText(self._base_note if error is None
                                else f"{self._base_note}\n{error}")

    def text(self, edge: str) -> str:
        """The exact deck text of `edge`'s tab."""
        return self._built.decks[edge].text

    def save_to(self, path: Path) -> None:
        """Write the visible tab's deck to `path`, byte for byte."""
        try:
            with open(path, "w", encoding="utf-8", newline="") as handle:
                handle.write(self.text(self._visible_edge()))
        except OSError as exc:
            self._set_note(str(exc))
            return
        self._set_note()

    def _save_as(self) -> None:
        edge = self._visible_edge()
        probe = self._result.probe
        assert probe is not None
        route = self._route
        default = (f"{route.layer}_{route.family}{route.drive}_"
                   f"L{route.length_um:g}_N{probe.n_stages}_{edge}.sp")
        path = _ask_path(self, default)
        if not path:
            return
        self.save_to(Path(path))
