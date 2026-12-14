"""The Solve tab's View netlist button and window."""

import threading
from dataclasses import replace

from helpers import canned, fake_tech, keep_alive
from PyQt6.QtWidgets import QPlainTextEdit

from longhaul.errors import ConfigError
from longhaul.gui.main_window import MainWindow
from longhaul.gui.netlist_window import NetlistWindow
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
    assert w.netlist_button.text() == "View netlist"
    assert not w.netlist_button.isEnabled()  # before any solve

    w.run_button.click()
    qtbot.waitUntil(lambda: w.solve_state == "met", timeout=5000)
    assert w.netlist_button.isEnabled()

    state["block"] = True
    w.run_button.click()
    qtbot.waitUntil(started.is_set, timeout=5000)
    assert w.solve_state == "running" and not w.netlist_button.isEnabled()
    state["block"] = False
    release.set()
    qtbot.waitUntil(lambda: w.solve_state == "met", timeout=5000)
    assert w.netlist_button.isEnabled()

    for status in ("cannot_meet", "failed", "cancelled", "budget"):
        state["status"] = status
        w.run_button.click()
        qtbot.waitUntil(lambda expected=status: w.solve_state == expected, timeout=5000)
        assert not w.netlist_button.isEnabled(), status

    path = tmp_path / "load.toml"
    path.write_text("[solve]\nlength_um = 2000.0\n")
    state["status"] = "met"
    w.load_from(path)
    qtbot.waitUntil(lambda: w.solve_state == "met", timeout=5000)
    assert w.netlist_button.isEnabled()
    state["status"] = "failed"
    w.load_from(path)
    qtbot.waitUntil(lambda: w.solve_state == "failed", timeout=5000)
    assert not w.netlist_button.isEnabled()


def test_the_window_shows_the_rebuilt_decks(qtbot, pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)
    records = {}
    w = _window(qtbot, tech, _met_solver(records))
    result, request = _solve(w, qtbot)
    assert w.netlist_button.isEnabled()
    w.netlist_button.click()
    assert len(w.netlist_windows) == 1
    window = w.netlist_windows[0]
    assert isinstance(window, NetlistWindow)
    built = records["built"]
    route = request.route
    assert window.windowTitle() == (
        f"Netlist: {route.layer} {route.family}_{route.drive}, "
        f"{route.length_um:g} um, N={result.probe.n_stages}")
    assert window.tabs.count() == 2
    assert [window.tabs.tabText(i) for i in range(2)] == ["rise", "fall"]
    assert window.text("rise") == built.decks["rise"].text
    assert window.text("fall") == built.decks["fall"].text
    assert window.info_label.text() == (
        f"{built.simulator_name} · rise · probe {built.key[:12]}")
    window.tabs.setCurrentIndex(1)
    assert window.info_label.text() == (
        f"{built.simulator_name} · fall · probe {built.key[:12]}")
    editor = window.tabs.currentWidget()
    assert isinstance(editor, QPlainTextEdit)
    assert editor.isReadOnly()
    assert editor.lineWrapMode() == QPlainTextEdit.LineWrapMode.NoWrap
    assert built.decks["fall"].text.startswith(editor.toPlainText())
    assert "first-attempt estimate" in window.note_label.text()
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
    w.netlist_button.click()
    window = w.netlist_windows[0]
    built = records["built"]
    end_load = probe_decks(tech, request.route, result.probe.n_stages,
                           end_kind="end_load", max_tran_ns=request.max_tran_ns)
    assert built.key != end_load.key
    restorer = end_spec(tech.cfg, tech.catalog, request.route, "restorer").cell
    assert restorer is not None
    for edge in ("rise", "fall"):
        assert window.text(edge) == built.decks[edge].text
        assert "XR " in window.text(edge)
        assert restorer.name in window.text(edge)
    window.close()


def test_an_active_route_shows_one_cycle_tab(qtbot, pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)
    records = {}
    w = _window(qtbot, tech, _met_solver(records))
    w.side_check.setChecked(True)
    result, request = _solve(w, qtbot)
    assert request.route.sides.active is True
    w.netlist_button.click()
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
    w.netlist_button.click()
    window = w.netlist_windows[0]
    assert "2000 um" in window.windowTitle()
    calls = []
    out = tmp_path / "saved.sp"

    def ask(parent, default):
        calls.append((parent, default))
        return str(out)

    monkeypatch.setattr("longhaul.gui.netlist_window._ask_path", ask)
    window.tabs.setCurrentIndex(1)  # fall
    window.save_button.click()
    assert calls == [(window, "Metal4_buf4_L2000_N3_fall.sp")]
    assert out.read_bytes() == window.text("fall").encode("utf-8")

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
    w.netlist_button.click()
    window = w.netlist_windows[0]
    assert f"{solved_length:g} um" in window.windowTitle()
    assert window.text("rise") == records["built"].decks["rise"].text
    window.close()


def test_a_changed_technology_shows_the_key_warning(qtbot, pdk, tmp_path, monkeypatch):
    tech = fake_tech(pdk, tmp_path)
    records = {}
    w = _window(qtbot, tech, _met_solver(records))
    result, request = _solve(w, qtbot)
    old_key = result.probe.key
    tech.cfg = replace(tech.cfg, pi_per_span=4)
    expected = probe_decks(tech, request.route, result.probe.n_stages,
                           end_kind=result.probe.end_kind,
                           max_tran_ns=request.max_tran_ns)
    assert expected.key != old_key
    w.netlist_button.click()
    window = w.netlist_windows[0]
    note = window.note_label.text()
    assert "first-attempt estimate" in note
    assert (f"The technology has changed since this solve: this is the deck it "
            f"would simulate now (probe {expected.key[:12]}, solved {old_key[:12]})."
            in note)
    assert window.text("rise") == expected.decks["rise"].text
    assert expected.key[:12] in window.info_label.text()

    existing = len(w.netlist_windows)

    def boom(*args, **kwargs):
        raise ConfigError("stale inputs")

    monkeypatch.setattr("longhaul.gui.main_window.probe_decks", boom)
    w.netlist_button.click()
    assert len(w.netlist_windows) == existing
    assert "cannot rebuild the netlist: stale inputs" in w.status_label.text()
    window.close()


def test_two_windows_stay_open_and_the_main_window_stays_usable(
        qtbot, pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)
    w = _window(qtbot, tech, _met_solver())
    _solve(w, qtbot)
    w.netlist_button.click()
    w.netlist_button.click()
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
