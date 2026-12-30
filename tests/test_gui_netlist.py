"""The Solve tab's View netlist button and window."""

import threading
from dataclasses import replace

from helpers import canned, fake_tech, keep_alive
from PyQt6.QtGui import QFontInfo
from PyQt6.QtWidgets import QPlainTextEdit

from longhaul.errors import ConfigError
from longhaul.gui.main_window import MainWindow
from longhaul.gui.netlist_window import NetlistWindow
from longhaul.gui.theme import MONO_FONTS
from longhaul.probe import probe_decks


def _met_solver(records=None, *, n_stages=3, end_kind="end_load", status="met",
                **changes):
    def solve_fn(tech, route, max_tran_ns, cancel=None, progress=None):
        base = canned(route, max_tran_ns, status)
        if status != "met":
            return base
        built = probe_decks(tech, route, n_stages, end_kind=end_kind,
                            max_tran_ns=max_tran_ns)
        probe = replace(base.probe, key=built.key, n_stages=n_stages,
                        end_kind=end_kind)
        result = replace(base, probe=probe, n_stages=n_stages, **changes)
        if records is not None:
            records.update(built=built, route=route, max_tran_ns=max_tran_ns)
        return result

    return solve_fn


def _window(qtbot, tech, solve_fn):
    w = MainWindow(tech, solve_fn=solve_fn, debounce_ms=600000)
    qtbot.addWidget(keep_alive(w))
    return w


def _solve(w, qtbot):
    w.run_button.click()
    qtbot.waitUntil(lambda: w.solve_state == "met", timeout=5000)
    return w.accepted_result, w.accepted_request


def test_view_netlist_is_enabled_only_for_a_met_solve(qtbot, pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)
    state = {"status": "met", "block": False}
    started, release = threading.Event(), threading.Event()

    def solve_fn(tech_, route, max_tran_ns, cancel=None, progress=None):
        if state["block"]:
            started.set()
            release.wait(5)
        return canned(route, max_tran_ns, state["status"])

    w = _window(qtbot, tech, solve_fn)
    assert w.netlist_view.pop_out_button.text() == "Pop out"
    assert not w.netlist_view.pop_out_button.isEnabled()  # before any solve

    w.run_button.click()
    qtbot.waitUntil(lambda: w.solve_state == "met", timeout=5000)
    assert w.netlist_view.pop_out_button.isEnabled()

    state["block"] = True
    w.run_button.click()
    qtbot.waitUntil(started.is_set, timeout=5000)
    assert w.solve_state == "running" and not w.netlist_view.pop_out_button.isEnabled()
    state["block"] = False
    release.set()
    qtbot.waitUntil(lambda: w.solve_state == "met", timeout=5000)
    assert w.netlist_view.pop_out_button.isEnabled()

    for status in ("cannot_meet", "failed", "cancelled"):
        state["status"] = status
        w.run_button.click()
        qtbot.waitUntil(lambda expected=status: w.solve_state == expected, timeout=5000)
        assert not w.netlist_view.pop_out_button.isEnabled(), status

    path = tmp_path / "load.toml"
    path.write_text("[solve]\nlength_um = 2000.0\n")
    state["status"] = "met"
    w.load_from(path)
    qtbot.waitUntil(lambda: w.solve_state == "met", timeout=5000)
    assert w.netlist_view.pop_out_button.isEnabled()
    state["status"] = "failed"
    w.load_from(path)
    qtbot.waitUntil(lambda: w.solve_state == "failed", timeout=5000)
    assert not w.netlist_view.pop_out_button.isEnabled()


def test_the_window_shows_the_rebuilt_cycle_deck(qtbot, pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)
    records = {}
    w = _window(qtbot, tech, _met_solver(records))
    result, request = _solve(w, qtbot)
    assert w.netlist_view.pop_out_button.isEnabled()
    w.netlist_view.pop_out_button.click()
    assert len(w.netlist_windows) == 1
    window = w.netlist_windows[0]
    assert isinstance(window, NetlistWindow)
    built = records["built"]
    route = request.route
    assert window.windowTitle() == (
        f"Netlist: {route.layer} {route.family}_{route.drive}, "
        f"{route.length_um:g} µm, N={result.probe.n_stages}")
    assert window.tabs.count() == 1
    assert window.tabs.tabText(0) == "cycle"
    assert window.text("cycle") == built.decks["cycle"].text
    assert window.info_label.text() == (
        f"{built.simulator_name} · cycle · probe {built.key[:12]}")
    editor = window.tabs.currentWidget()
    assert isinstance(editor, QPlainTextEdit)
    assert editor.isReadOnly()
    assert editor.lineWrapMode() == QPlainTextEdit.LineWrapMode.NoWrap
    assert editor.font().families() == list(MONO_FONTS)
    assert QFontInfo(editor.font()).family() == "Noto Sans Mono"
    assert built.decks["cycle"].text.startswith(editor.toPlainText())
    assert "fixed stop window" in window.note_label.text()
    assert "technology has changed" not in window.note_label.text()
    window.close()


def test_a_restorer_solve_shows_the_restorer_deck(qtbot, pdk, tmp_path):
    from longhaul.model import end_spec

    tech = fake_tech(pdk, tmp_path)
    records = {}
    w = _window(qtbot, tech, _met_solver(records, end_kind="restorer",
                                         polarity_fix="restorer"))
    result, request = _solve(w, qtbot)
    assert result.polarity_fix == "restorer"
    assert result.probe.end_kind == "restorer"
    w.netlist_view.pop_out_button.click()
    window = w.netlist_windows[0]
    built = records["built"]
    end_load = probe_decks(tech, request.route, result.probe.n_stages,
                           end_kind="end_load", max_tran_ns=request.max_tran_ns)
    assert built.key != end_load.key
    restorer = end_spec(tech.cfg, tech.catalog, request.route, "restorer").cell
    assert restorer is not None
    assert window.text("cycle") == built.decks["cycle"].text
    assert "XR " in window.text("cycle")
    assert restorer.name in window.text("cycle")
    window.close()


def test_every_route_shows_one_cycle_tab(qtbot, pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)
    records = {}
    w = _window(qtbot, tech, _met_solver(records))
    result, _request = _solve(w, qtbot)
    w.netlist_view.pop_out_button.click()
    window = w.netlist_windows[0]
    built = records["built"]
    assert list(built.decks) == ["cycle"]
    assert built.key == result.probe.key
    assert window.tabs.count() == 1
    assert window.tabs.tabText(0) == "cycle"
    assert window.text("cycle") == built.decks["cycle"].text
    assert window.info_label.text() == (
        f"{built.simulator_name} · cycle · probe {built.key[:12]}")
    window.close()


def test_save_as_writes_the_visible_deck_exactly(qtbot, pdk, tmp_path, monkeypatch):
    tech = fake_tech(pdk, tmp_path)
    records = {}
    w = _window(qtbot, tech, _met_solver(records))
    w.length_edit.setText("2000")
    _, request = _solve(w, qtbot)
    assert request.route.length_um == 2000.0
    w.netlist_view.pop_out_button.click()
    window = w.netlist_windows[0]
    assert "2000 µm" in window.windowTitle()
    calls = []
    out = tmp_path / "saved.sp"

    def ask(parent, default):
        calls.append((parent, default))
        return str(out)

    monkeypatch.setattr("longhaul.gui.netlist_window._ask_path", ask)
    window.save_button.click()
    assert calls == [(window, "Metal4_buf4_L2000_N3_cycle.sp")]
    assert out.read_bytes() == window.text("cycle").encode("utf-8")

    bad = tmp_path / "missing-dir" / "x.sp"
    monkeypatch.setattr(
        "longhaul.gui.netlist_window._ask_path", lambda parent, default: str(bad))
    window.save_button.click()
    assert str(bad) in window.note_label.text() or "No such file" in window.note_label.text()
    assert window.isVisible()
    window.close()


def test_the_window_shows_the_solved_design_after_the_controls_change(
        qtbot, pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)
    records = {}
    w = _window(qtbot, tech, _met_solver(records))
    _, request = _solve(w, qtbot)
    solved_length = request.route.length_um
    assert solved_length == 5000.0
    w.length_edit.blockSignals(True)
    w.length_edit.setText("2000")
    w.length_edit.blockSignals(False)
    assert w.route().length_um == 2000.0
    w.netlist_view.pop_out_button.click()
    window = w.netlist_windows[0]
    assert f"{solved_length:g} µm" in window.windowTitle()
    assert window.text("cycle") == records["built"].decks["cycle"].text
    window.close()


def test_a_changed_technology_shows_the_key_warning(qtbot, pdk, tmp_path, monkeypatch):
    tech = fake_tech(pdk, tmp_path)
    records = {}
    w = _window(qtbot, tech, _met_solver(records))
    result, request = _solve(w, qtbot)
    old_key = result.probe.key
    tech.cfg = replace(tech.cfg, mesh=250.0)
    expected = probe_decks(tech, request.route, result.probe.n_stages,
                           end_kind=result.probe.end_kind,
                           max_tran_ns=request.max_tran_ns)
    assert expected.key != old_key
    w.netlist_view.pop_out_button.click()
    window = w.netlist_windows[0]
    note = window.note_label.text()
    assert "fixed stop window" in note
    assert (f"The technology has changed since this solve: this is the deck it "
            f"would simulate now (probe {expected.key[:12]}, solved {old_key[:12]})."
            in note)
    assert window.text("cycle") == expected.decks["cycle"].text
    assert expected.key[:12] in window.info_label.text()

    existing = len(w.netlist_windows)

    def boom(*args, **kwargs):
        raise ConfigError("stale inputs")

    monkeypatch.setattr("longhaul.gui.main_window.probe_decks", boom)
    w.netlist_view.pop_out_button.click()
    assert len(w.netlist_windows) == existing
    assert "cannot rebuild the netlist: stale inputs" in w.status_label.text()
    window.close()


def test_two_windows_stay_open_and_the_main_window_stays_usable(
        qtbot, pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)
    w = _window(qtbot, tech, _met_solver())
    _solve(w, qtbot)
    w.netlist_view.pop_out_button.click()
    w.netlist_view.pop_out_button.click()
    assert len(w.netlist_windows) == 2
    first, second = w.netlist_windows
    assert first is not second and first.isVisible() and second.isVisible()
    assert not first.isModal() and not second.isModal()
    assert w.isEnabled()
    w.main_tabs.setCurrentIndex(1)
    assert w.main_tabs.currentIndex() == 1

    first.close_button.click()
    qtbot.waitUntil(lambda: first not in w.netlist_windows, timeout=2000)
    assert w.netlist_windows == [second]
    assert second.isVisible()

    w.close()
    assert not second.isVisible()


def test_solve_tabs_include_waveforms_and_embedded_spice_netlist(qtbot, pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)
    records = {}
    w = _window(qtbot, tech, _met_solver(records))
    assert [w.tabs.tabText(i) for i in range(w.tabs.count())] == [
        "Results", "Waveforms", "SPICE Netlist"]

    # Before any solve, switching to SPICE Netlist shows the empty placeholder.
    w.tabs.setCurrentWidget(w.netlist_view)
    assert not w.netlist_view.save_button.isEnabled()
    assert not w.netlist_view.copy_button.isEnabled()
    assert "Run a solve" in w.netlist_view.empty_label.text()

    # Once solved while visible, the embedded tab populates with the rebuilt deck.
    _solve(w, qtbot)
    built = records["built"]
    assert w.netlist_view.save_button.isEnabled()
    assert w.netlist_view.copy_button.isEnabled()
    assert w.netlist_view.text("cycle") == built.decks["cycle"].text
    assert built.key[:12] in w.netlist_view.info_label.text()
    tab_bar = w.netlist_view.tabs.tabBar()
    assert tab_bar is not None and tab_bar.isHidden()


def test_spice_syntax_highlighter_maps_all_nine_semantic_roles_with_aa_contrast(qapp):
    from PyQt6.QtGui import QColor, QTextDocument

    from longhaul.gui.netlist_highlight import (
        DARK_SYNTAX_PALETTE,
        LIGHT_SYNTAX_PALETTE,
        TOKEN_ROLES,
        SpiceSyntaxHighlighter,
        TokenSpan,
        spans_from_line_tokens,
    )
    from longhaul.gui.theme import THEMES, contrast_ratio

    assert TOKEN_ROLES == (
        "variable", "type", "function", "keyword", "property",
        "string", "number", "comment", "operator",
    )
    for name in ("longhaul", "racing"):
        theme = THEMES[name]
        for role in TOKEN_ROLES:
            colour = DARK_SYNTAX_PALETTE.color_for(role)
            assert colour is not None
            assert contrast_ratio(colour, theme.base) >= 4.5, (name, role, colour)
    for role in TOKEN_ROLES:
        colour = LIGHT_SYNTAX_PALETTE.color_for(role)
        assert colour is not None
        assert contrast_ratio(colour, "#ffffff") >= 4.5, (role, colour)

    sample = '* hdr\n.include "m.sp"\nX1 in out buf_4 w=1u\n'
    spans = [
        TokenSpan(0, 5, "comment"),
        TokenSpan(6, 8, "keyword"),
        TokenSpan(15, 6, "string"),
        TokenSpan(22, 2, "function"),
        TokenSpan(25, 2, "variable"),
        TokenSpan(32, 5, "type"),
        TokenSpan(38, 1, "property"),
        TokenSpan(39, 1, "operator"),
        TokenSpan(40, 2, "number"),
    ]
    doc = QTextDocument(sample)
    hl = SpiceSyntaxHighlighter(doc, theme=THEMES["longhaul"])
    hl.set_tokens(sample, spans)

    block0 = doc.findBlockByNumber(0)
    fmt0 = block0.layout().formats()
    assert any(r.format.foreground().color() == QColor(DARK_SYNTAX_PALETTE.comment)
               and r.format.fontItalic() for r in fmt0)
    block2 = doc.findBlockByNumber(2)
    colours2 = {r.format.foreground().color().name() for r in block2.layout().formats()}
    for role in ("function", "variable", "type", "property", "operator", "number"):
        assert DARK_SYNTAX_PALETTE.color_for(role).lower() in colours2

    # 1-based line/col helper converts cleanly too.
    converted = spans_from_line_tokens(sample, [(2, 1, 8, "keyword"), (3, 1, 2, "function")])
    assert converted == [TokenSpan(6, 8, "keyword"), TokenSpan(22, 2, "function")]


def test_tokenize_spice_netlist_consumes_oeft_highlight_tokens(monkeypatch):
    from types import SimpleNamespace

    import spice_tools

    from longhaul.gui.netlist_highlight import (
        TokenSpan,
        dialect_for_simulator,
        tokenize_spice_netlist,
    )

    assert dialect_for_simulator("ngspice") == "ngspice"
    assert dialect_for_simulator("Spectre") == "spectre"
    assert dialect_for_simulator("custom") == "auto"

    seen = []

    def fake_highlight(text, *, dialect="auto"):
        seen.append((text, dialect))
        return [
            SimpleNamespace(start=0, end=5, kind="comment"),
            SimpleNamespace(start=6, end=14, kind="keyword"),
            SimpleNamespace(start=15, end=15, kind="operator"),  # empty ignored
            SimpleNamespace(start=16, end=20, kind="unknown_kind"),  # unmapped ignored
        ]

    monkeypatch.setattr(spice_tools, "highlight_tokens", fake_highlight, raising=False)
    spans = tokenize_spice_netlist('* hdr\n.include "m.sp"', dialect="ngspice")
    assert seen == [('* hdr\n.include "m.sp"', "ngspice")]
    assert spans == [TokenSpan(0, 5, "comment"), TokenSpan(6, 8, "keyword")]


def test_live_oeft_highlight_tokens_colors_built_netlist_tab(qtbot, pdk, tmp_path):
    from longhaul.gui.netlist_highlight import TOKEN_ROLES, tokenize_spice_netlist

    tech = fake_tech(pdk, tmp_path)
    records = {}
    w = _window(qtbot, tech, _met_solver(records))
    w.tabs.setCurrentWidget(w.netlist_view)
    _solve(w, qtbot)

    deck_text = records["built"].decks["cycle"].text
    spans = tokenize_spice_netlist(deck_text, dialect="ngspice")
    roles = {s.role for s in spans}
    assert spans, "expected live spice_tools.highlight_tokens() spans"
    assert roles.issubset(set(TOKEN_ROLES))
    assert {"comment", "keyword", "function", "number"}.issubset(roles)

    editor = w.netlist_view.tabs.currentWidget()
    assert isinstance(editor, QPlainTextEdit)
    doc = editor.document()
    assert doc is not None
    formatted_blocks = sum(
        1 for i in range(doc.blockCount()) if doc.findBlockByNumber(i).layout().formats()
    )
    assert formatted_blocks > 10

    spectre_spans = tokenize_spice_netlist(
        "// spectre\nsimulator lang=spectre\nX1 (in out) buf_4 m=2\n",
        dialect="spectre",
    )
    assert {"comment", "keyword", "type", "number"}.issubset({s.role for s in spectre_spans})

    # Embedded NetlistView also provides a Pop out button and refreshes on theme switch.
    assert w.netlist_view.pop_out_button is not None
    assert w.netlist_view.pop_out_button.isEnabled()
    w.netlist_view.pop_out_button.click()
    assert len(w.netlist_windows) == 1
    popout = w.netlist_windows[0]

    calls = []
    orig_view = w.netlist_view.refresh_theme
    orig_pop = popout.view.refresh_theme
    w.netlist_view.refresh_theme = lambda: (calls.append("tab"), orig_view())
    popout.view.refresh_theme = lambda: (calls.append("popout"), orig_pop())
    w._on_theme_action("racing")
    assert calls == ["tab", "popout"]
    w._on_theme_action("longhaul")
    popout.close()
