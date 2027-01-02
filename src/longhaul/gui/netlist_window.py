"""SPICE netlist viewer widget (embedded Solve tab) and pop-out window."""

from pathlib import Path

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QApplication,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QStackedWidget,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from longhaul.gui import format as gui_format
from longhaul.gui.editor import editor_tooltip, open_temp_in_editor
from longhaul.gui.netlist_highlight import (
    SpiceSyntaxHighlighter,
    TokenizeFn,
    dialect_for_simulator,
)
from longhaul.gui.theme import mono_font
from longhaul.model import RouteInputs
from longhaul.probe import ProbeDecks
from longhaul.solve import SolveResult

STOP_TIME_NOTE = (
    "The stop time is the cycle deck's fixed stop window (quiet settle "
    "plus two half-periods).")


def _ask_path(parent: QWidget | None, default: str) -> str:
    path, _selected = QFileDialog.getSaveFileName(
        parent, "Save netlist", default, "SPICE decks (*.sp);;All files (*)")
    return path


class NetlistView(QWidget):
    """Reusable read-only SPICE deck viewer, one tab per edge, with highlighting."""

    def __init__(self, parent: QWidget | None = None, *,
                 tokenizer: TokenizeFn | None = None,
                 on_pop_out=None) -> None:
        super().__init__(parent)
        self._tokenizer = tokenizer
        self._result: SolveResult | None = None
        self._route: RouteInputs | None = None
        self._built: ProbeDecks | None = None
        self._edges: list[str] = []
        self._highlighters: list[SpiceSyntaxHighlighter] = []
        self._base_note = ""

        self._stack = QStackedWidget()
        self.empty_label = QLabel("Run a solve to view the SPICE netlist.")
        self.empty_label.setProperty("role", "muted")
        self.empty_label.setWordWrap(True)
        self.empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._stack.addWidget(self.empty_label)

        self.tabs = QTabWidget()
        self.tabs.currentChanged.connect(self._update_info)
        self._stack.addWidget(self.tabs)
        self._stack.setCurrentWidget(self.empty_label)

        self.info_label = QLabel("")
        self.note_label = QLabel("")
        self.note_label.setWordWrap(True)

        self.copy_button = QPushButton("Copy")
        self.copy_button.setEnabled(False)
        self.copy_button.clicked.connect(self._copy)
        self.open_editor_button = QPushButton("Open in editor")
        self.open_editor_button.setEnabled(False)
        self.open_editor_button.setToolTip(
            editor_tooltip("a temporary copy of this netlist"))
        self.open_editor_button.clicked.connect(self._open_in_editor)
        self.save_button = QPushButton("Save as…")
        self.save_button.setEnabled(False)
        self.save_button.clicked.connect(self._save_as)
        self.pop_out_button: QPushButton | None = None
        if callable(on_pop_out):
            self.pop_out_button = QPushButton("Pop out")
            self.pop_out_button.setEnabled(False)
            self.pop_out_button.setToolTip("Open this netlist in a separate window")
            self.pop_out_button.clicked.connect(on_pop_out)

        self.button_row = QHBoxLayout()
        self.button_row.addStretch(1)
        if self.pop_out_button is not None:
            self.button_row.addWidget(self.pop_out_button)
        self.button_row.addWidget(self.copy_button)
        self.button_row.addWidget(self.open_editor_button)
        self.button_row.addWidget(self.save_button)

        layout = QVBoxLayout(self)
        layout.addWidget(self._stack, 1)
        layout.addWidget(self.info_label)
        layout.addWidget(self.note_label)
        layout.addLayout(self.button_row)

    def set_empty(self, message: str) -> None:
        """Show a placeholder message with no deck loaded."""
        self._result = None
        self._route = None
        self._built = None
        self._edges = []
        self._highlighters.clear()
        self.tabs.blockSignals(True)
        self.tabs.clear()
        self.tabs.blockSignals(False)
        self.empty_label.setText(message)
        self._stack.setCurrentWidget(self.empty_label)
        self.info_label.setText("")
        self.info_label.setToolTip("")
        self._base_note = ""
        self.note_label.setText("")
        self.copy_button.setEnabled(False)
        self.open_editor_button.setEnabled(False)
        self.save_button.setEnabled(False)
        if self.pop_out_button is not None:
            self.pop_out_button.setEnabled(False)

    def set_probe(self, result: SolveResult, route: RouteInputs,
                  built: ProbeDecks) -> None:
        """Populate the viewer with the rebuilt deck(s) of a solved probe."""
        probe = result.probe
        assert probe is not None
        self._result = result
        self._route = route
        self._built = built
        self._edges = list(built.decks)
        self._highlighters.clear()

        fixed = mono_font(self.font().pointSizeF())
        self.tabs.blockSignals(True)
        self.tabs.clear()
        for edge, deck in built.decks.items():
            editor = QPlainTextEdit()
            editor.setReadOnly(True)
            editor.setFont(fixed)
            editor.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
            doc = editor.document()
            assert doc is not None
            highlighter = SpiceSyntaxHighlighter(doc)
            editor.setPlainText(deck.text)
            highlighter.set_source(
                deck.text,
                dialect=dialect_for_simulator(built.simulator_name),
                tokenizer=self._tokenizer,
            )
            self._highlighters.append(highlighter)
            self.tabs.addTab(editor, edge)
        tab_bar = self.tabs.tabBar()
        if tab_bar is not None:
            tab_bar.setVisible(len(self._edges) > 1)
        self.tabs.setDocumentMode(len(self._edges) <= 1)
        self.tabs.blockSignals(False)
        self._stack.setCurrentWidget(self.tabs)

        # The identity is the plugin's opaque string (a whole version banner for
        # ngspice): the line names the simulator and the tooltip holds the rest.
        self.info_label.setToolTip(built.simulator)
        self._base_note = STOP_TIME_NOTE
        if built.key != probe.key:
            self._base_note += (
                f"\nThe technology has changed since this solve: this is the deck "
                f"it would simulate now (probe {built.key[:12]}, solved "
                f"{probe.key[:12]}).")
        self._set_note()
        self.copy_button.setEnabled(bool(self._edges))
        self.open_editor_button.setEnabled(bool(self._edges))
        self.save_button.setEnabled(bool(self._edges))
        if self.pop_out_button is not None:
            self.pop_out_button.setEnabled(bool(self._edges))
        self._update_info()

    def refresh_theme(self) -> None:
        """Re-apply theme syntax colours on every open editor tab."""
        for hl in self._highlighters:
            hl.refresh_theme()

    def _visible_edge(self) -> str:
        return self._edges[self.tabs.currentIndex()]

    def _update_info(self, *_args) -> None:
        if not self._edges or self._built is None:
            return
        edge = self._visible_edge()
        self.info_label.setText(
            f"{self._built.simulator_name} \u00b7 {edge} \u00b7 probe {self._built.key[:12]}")

    def _set_note(self, error: str | None = None) -> None:
        self.note_label.setText(self._base_note if error is None
                                else f"{self._base_note}\n{error}")

    def text(self, edge: str) -> str:
        """The exact deck text of `edge`'s tab."""
        assert self._built is not None
        return self._built.decks[edge].text

    def _copy(self) -> None:
        if not self._edges or self._built is None:
            return
        clipboard = QApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(self.text(self._visible_edge()))

    def save_to(self, path: Path) -> None:
        """Write the visible tab's deck to `path`, byte for byte."""
        if not self._edges or self._built is None:
            return
        try:
            with open(path, "w", encoding="utf-8", newline="") as handle:
                handle.write(self.text(self._visible_edge()))
        except OSError as exc:
            self._set_note(str(exc))
            return
        self._set_note()

    def _default_filename(self) -> str:
        edge = self._visible_edge()
        assert self._result is not None and self._route is not None
        probe = self._result.probe
        assert probe is not None
        route = self._route
        return (f"{route.layer}_{route.family}{route.drive}_"
                f"L{route.length_um:g}_N{probe.n_stages}_{edge}.sp")

    def _open_in_editor(self) -> None:
        if not self._edges or self._built is None or self._result is None or self._route is None:
            return
        ok, error, _path = open_temp_in_editor(
            self.text(self._visible_edge()), self._default_filename())
        if not ok:
            self._set_note(error)
        else:
            self._set_note()

    def _save_as(self, dialog_parent: QWidget | None = None) -> None:
        if not self._edges or self._built is None or self._result is None or self._route is None:
            return
        path = _ask_path(dialog_parent or self, self._default_filename())
        if not path:
            return
        self.save_to(Path(path))


class NetlistWindow(QWidget):
    """A non-modal pop-out window wrapping `NetlistView`."""

    def __init__(self, result: SolveResult, route: RouteInputs, built: ProbeDecks,
                 parent: QWidget | None = None, *,
                 tokenizer: TokenizeFn | None = None) -> None:
        super().__init__(parent, Qt.WindowType.Window)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        probe = result.probe
        assert probe is not None  # View netlist is only enabled for a met result
        self._route = route
        self._n_stages = probe.n_stages
        self.refresh_units()

        self.view = NetlistView(self, tokenizer=tokenizer)
        self.view.set_probe(result, route, built)
        self.tabs = self.view.tabs
        self.info_label = self.view.info_label
        self.note_label = self.view.note_label
        self.copy_button = self.view.copy_button
        self.open_editor_button = self.view.open_editor_button
        self.save_button = self.view.save_button
        # Re-route Save As dialog parent to this window so callers mocking
        # `_ask_path` see the NetlistWindow as parent.
        self.save_button.clicked.disconnect()
        self.save_button.clicked.connect(lambda: self.view._save_as(self))

        self.close_button = QPushButton("Close")
        self.close_button.clicked.connect(self.close)
        self.view.button_row.addWidget(self.close_button)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.view, 1)
        self.resize(900, 640)

    def refresh_units(self) -> None:
        """Update the window title to reflect the active display length unit."""
        self.setWindowTitle(
            f"Netlist: {self._route.layer} {self._route.family}_{self._route.drive}, "
            f"{gui_format.format_route_length(self._route.length_um)}, N={self._n_stages}")

    def text(self, edge: str) -> str:
        """The exact deck text of `edge`'s tab."""
        return self.view.text(edge)

    def save_to(self, path: Path) -> None:
        """Write the visible tab's deck to `path`, byte for byte."""
        self.view.save_to(path)
