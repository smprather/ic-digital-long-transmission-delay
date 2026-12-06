"""The Optimize tab: knobs, weights, the run and Apply best."""

from dataclasses import replace

import pytest
from helpers import fake_tech, keep_alive
from test_gui import make_fake

from longhaul.gui.main_window import MainWindow
from longhaul.optimize import CandidateRow, OptimizeResult
from longhaul.optimize_spec import KnobRange


@pytest.fixture
def win(qtbot, pdk, tmp_path):
    w = MainWindow(fake_tech(pdk, tmp_path), solve_fn=make_fake, debounce_ms=0,
                   optimize_search_fn=fake_search)
    qtbot.addWidget(keep_alive(w))
    return w


def a_row(route, delay=2e-9, energy=2e-12, area=100.0):
    return CandidateRow(route=route, status="met", n_stages=3, delay_worst_s=delay,
                        worst_tran_s=1e-10, energy_cycle_j=energy, area_um2=area, wave=1)


def fake_search(schedule, problem, *, cancel=None, progress=None, solve_fn=None,
                on_wave=None, refs=None):
    base = problem.base_route(schedule.tech.cfg, schedule.tech.catalog, schedule.tech.stack)
    rows = [a_row(base), a_row(replace(base, layer="Metal3"), delay=1.5e-9)]
    if refs is not None:
        refs.update({"delay": 2e-9})
    if on_wave is not None:
        on_wave(rows)
    return OptimizeResult(rows=rows, best=rows[1], refs={"delay": 2e-9}, waves=1,
                          simulated=2, cached=0, stopped="converged")


def test_the_window_has_three_tabs(win):
    assert [win.main_tabs.tabText(i) for i in range(3)] == ["Solve", "Sweep", "Optimize"]


def test_opening_the_optimize_tab_locks_the_main_controls(win):
    win.length_edit.setText("3000")
    win.main_tabs.setCurrentIndex(2)
    tab = win.optimize_tab
    assert not tab._free("length_um")
    assert tab.table.item(tab._rows["length_um"], 2).text() == "3000"
    assert tab.table.item(tab._rows["ground_plane"], 2).text() == "one_below"
    assert tab.table.item(tab._rows["over_layer"], 2).text() == "top"


def test_freeing_a_knob_fills_a_sensible_grid(win):
    tab = win.optimize_tab
    tab._set_free("width_factor", True)
    tab._on_item_changed(tab.table.item(tab._rows["width_factor"], 1))
    assert tab.table.item(tab._rows["width_factor"], 2).text() == "1:10:0.5"
    tab._set_free("layer", True)
    tab._on_item_changed(tab.table.item(tab._rows["layer"], 1))
    assert tab.table.item(tab._rows["layer"], 2).text() == "all"


def test_the_problem_round_trips_through_the_controls(win):
    tab = win.optimize_tab
    tab.copy_from_main()
    tab._set_free("layer", True)
    tab._set_cell("layer", "all")
    tab._set_free("drive", True)
    tab._set_cell("drive", "1, 4, 16")
    tab._set_free("width_factor", True)
    tab._set_cell("width_factor", "1:3:0.5")
    problem = tab.problem()
    assert problem.free["layer"] == "all"
    assert problem.free["drive"] == (1, 4, 16)
    assert problem.free["width_factor"] == KnobRange(1.0, 3.0, 0.5)
    assert problem.max_tran_ns == win.max_tran_ns()


def test_max_tran_can_go_free_with_the_solve_tabs_range(win):
    tab = win.optimize_tab
    item = tab.table.item(tab._rows["max_tran_ns"], 1)
    assert item.flags() & item.flags().ItemIsUserCheckable
    tab.copy_from_main()
    tab._set_free("max_tran_ns", True)
    tab._on_item_changed(tab.table.item(tab._rows["max_tran_ns"], 1))
    low, high = win.tran_bounds()
    assert tab.table.item(tab._rows["max_tran_ns"], 2).text() == (
        f"{low:g}:{high:g}:{tab.tech.cfg.max_tran_step_ns:g}")
    problem = tab.problem()
    assert problem.limit_is_free and problem.max_tran_ns == low


def test_a_run_fills_the_table_and_marks_pareto_rows(win, qtbot):
    tab = win.optimize_tab
    win.main_tabs.setCurrentIndex(2)
    tab.run_button.click()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    assert tab.results.rowCount() == 2
    assert "best: Metal3" in tab.summary_label.text()
    bold = [tab.results.item(r, 0).font().bold() for r in range(tab.results.rowCount())]
    assert any(bold)
    assert tab.apply_button.isEnabled()


def test_apply_best_sets_the_solve_tab(win, qtbot):
    tab = win.optimize_tab
    win.main_tabs.setCurrentIndex(2)
    tab.run_button.click()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    tab.apply_button.click()
    assert win.main_tabs.currentIndex() == 0
    assert win.route().layer == "Metal3"


def test_a_bad_problem_shows_a_reason_and_runs_nothing(win):
    tab = win.optimize_tab
    tab.copy_from_main()
    tab._set_cell("max_tran_ns", "0.5")
    tab._set_free("width_factor", True)
    tab._set_cell("width_factor", "nonsense")
    tab.run_button.click()
    assert not tab.running
    assert "error:" in tab.status_label.text()


def test_cancel_stops_the_run(win, qtbot):
    tab = win.optimize_tab
    win.main_tabs.setCurrentIndex(2)
    tab.run_button.click()
    tab.cancel_button.click()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
