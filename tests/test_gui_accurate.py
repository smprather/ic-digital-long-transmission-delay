"""The Accurate solve button, window and job mode, with a fake accurate_fn."""

import json
import threading
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest
from helpers import FakeWireRCBackend, canned_result, fake_solve, keep_alive
from PyQt6.QtCore import Qt
from PyQt6.QtGui import QGuiApplication

from longhaul.accurate import AccurateComparison
from longhaul.errors import Cancelled
from longhaul.gui.jobs import ACCURATE, SOLVE
from longhaul.gui.main_window import ACCURATE_ALREADY_TIP, ACCURATE_TIP, MainWindow


@pytest.fixture
def gui_tech(pdk):
    return SimpleNamespace(cfg=replace(pdk.cfg, reduce_algorithm="ideal-cell"),
                           catalog=pdk.catalog, stack=pdk.stack, pvt=pdk.pvt, th=pdk.th,
                           workers=2, wire_rc_backend=FakeWireRCBackend())


def canned_comparison(route, max_tran_ns, *, accurate_n=5):
    current = canned_result(route, max_tran_ns, n_stages=5)
    accurate = canned_result(route, max_tran_ns, n_stages=accurate_n)
    accurate = replace(accurate, probe=replace(
        accurate.probe, delay_rise_s=current.probe.delay_rise_s * 1.1))
    same_n = None
    if accurate_n != 5:
        same_n = replace(current, probe=replace(
            current.probe, delay_rise_s=current.probe.delay_rise_s * 1.05))
    return AccurateComparison(current, accurate, same_n,
                              {"algorithm": "ideal-cell", "mesh": "auto",
                               "min_mesh_pieces": 0},
                              {"algorithm": "none", "mesh": "auto",
                               "min_mesh_pieces": 10})


def instant_accurate(accurate_n=5):
    def fake(tech, route, max_tran_ns, *, cancel=None, progress=None, sigma=None):
        if progress is not None:
            progress("accurate: probing")
        return canned_comparison(route, max_tran_ns, accurate_n=accurate_n)

    return fake


def blocking_accurate(release, started):
    def fake(tech, route, max_tran_ns, *, cancel=None, progress=None, sigma=None):
        started.set()
        while not release.is_set():
            if cancel is not None and cancel.cancelled:
                raise Cancelled("cancelled")
            time.sleep(0.01)
        return canned_comparison(route, max_tran_ns)

    return fake


def make_window(qtbot, tech, accurate_fn=None, solve_fn=fake_solve):
    w = MainWindow(tech, solve_fn=solve_fn, debounce_ms=0,
                   accurate_fn=accurate_fn or instant_accurate())
    qtbot.addWidget(keep_alive(w))
    return w


def _texts(table, row):
    return [table.item(row, c).text() if table.item(row, c) is not None else ""
            for c in range(table.columnCount())]


def _row_of(table, label):
    for row in range(table.rowCount()):
        item = table.item(row, 0)
        if item is not None and item.text().strip() == label:
            return row
    raise AssertionError(f"no row {label!r}")


def test_accurate_button_opens_window_with_columns_and_deltas(qtbot, gui_tech):
    w = make_window(qtbot, gui_tech)
    assert w.accurate_button.text() == "Accurate solve"
    assert w.accurate_button.toolTip() == ACCURATE_TIP
    qtbot.mouseClick(w.accurate_button, Qt.MouseButton.LeftButton)
    window = w._accurate_window
    assert window is not None and not window.isModal()
    qtbot.waitUntil(lambda: window.comparison is not None)
    assert window.settings_label.text() == (
        "Current: ideal-cell, mesh auto · Accurate: none, mesh auto "
        "(>= 10 pieces/stage)")
    table = window.table
    assert table.columnCount() == 1 + 2 + 2
    assert _texts(table, 0)[:4] == ["Metric", "Current", "Accurate", "Δ"]
    assert _texts(table, 1)[3:] == ["abs", "rel"]
    assert table.columnSpan(0, 3) == 2
    rise = _texts(table, _row_of(table, "Rise delay"))
    assert rise[4] == "+10.0%"
    assert table.item(_row_of(table, "Rise delay"), 0).font().bold()
    assert "Done in" in window.status_label.text()
    assert w.jobs.job(ACCURATE) is None  # slot released
    assert window.windowTitle().startswith("Accurate solve: ")


def test_a_different_n_adds_the_same_n_column_and_pair(qtbot, gui_tech):
    w = make_window(qtbot, gui_tech, accurate_fn=instant_accurate(accurate_n=6))
    w.start_accurate_solve()
    window = w._accurate_window
    qtbot.waitUntil(lambda: window.comparison is not None)
    table = window.table
    assert table.columnCount() == 1 + 3 + 4
    assert _texts(table, 0)[3] == "Accurate @ N=5"
    assert _texts(table, 0)[6] == "Δ @ N=5"
    assert _texts(table, 1)[4:] == ["abs", "rel", "abs", "rel"]


def test_accurate_solve_survives_auto_update_solve(qtbot, gui_tech):
    release, started = threading.Event(), threading.Event()
    w = make_window(qtbot, gui_tech, accurate_fn=blocking_accurate(release, started))
    w.start_accurate_solve()
    assert started.wait(5)
    job = w.jobs.job(ACCURATE)
    assert job is not None
    assert not w.accurate_button.isEnabled()
    w._run_now()  # an interactive solve beside it
    qtbot.waitUntil(lambda: w.jobs.job(SOLVE) is None)
    assert w.jobs.job(ACCURATE) is job and not job.token.cancelled
    release.set()
    window = w._accurate_window
    qtbot.waitUntil(lambda: window.comparison is not None)
    assert w.accurate_button.isEnabled()


def test_accurate_cancel_frees_the_slot(qtbot, gui_tech):
    release, started = threading.Event(), threading.Event()
    w = make_window(qtbot, gui_tech, accurate_fn=blocking_accurate(release, started))
    w.start_accurate_solve()
    assert started.wait(5)
    window = w._accurate_window
    assert window.cancel_button.text() == "Cancel"
    assert window.cancel_button.isEnabled()
    qtbot.mouseClick(window.cancel_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: window.status_label.text() == "Cancelled")
    assert w.jobs.job(ACCURATE) is None
    assert window.comparison is None


def test_accurate_button_disabled_when_already_accurate(qtbot, gui_tech):
    gui_tech.cfg = replace(gui_tech.cfg, reduce_algorithm="none", accurate_mesh=True)
    w = make_window(qtbot, gui_tech)
    w._render()
    assert not w.accurate_button.isEnabled()
    assert w.accurate_button.toolTip() == ACCURATE_ALREADY_TIP


def test_accurate_copy_json_round_trips(qtbot, gui_tech):
    w = make_window(qtbot, gui_tech)
    w.start_accurate_solve()
    window = w._accurate_window
    qtbot.waitUntil(lambda: window.comparison is not None)
    clipboard = QGuiApplication.clipboard()
    assert clipboard is not None
    qtbot.mouseClick(window.copy_json_button, Qt.MouseButton.LeftButton)
    doc = json.loads(clipboard.text())
    assert doc["settings"]["accurate"] == {
        "algorithm": "none", "mesh": "auto", "min_mesh_pieces": 10}
    assert any(row["name"] == "delay_rise_s" for row in doc["rows"])
    qtbot.mouseClick(window.copy_text_button, Qt.MouseButton.LeftButton)
    assert clipboard.text().startswith("Current: ideal-cell")
