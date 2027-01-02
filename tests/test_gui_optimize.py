"""The Optimize tab: knobs, weights, the run and Solve best."""

import re
import threading
import time
from dataclasses import replace

import pytest
from conftest import REFERENCE_CONFIG
from helpers import (
    canned_result,
    fake_tech,
    keep_alive,
    plot_area_point,
    plot_click,
    plot_double_click,
    plot_drag,
    plot_hover,
    plot_key,
    plot_leave,
    plot_wheel,
    settle_layout,
)
from PyQt6.QtCore import QItemSelectionModel, QPoint, Qt, QTimer
from PyQt6.QtWidgets import QApplication, QLabel, QLineEdit
from test_gui import _cycle_wave_text, make_fake
from test_gui_sweep import configure

from longhaul.errors import PlanError
from longhaul.gui.jobs import Job
from longhaul.gui.main_window import MainWindow
from longhaul.gui.optimize_tab import hover_card
from longhaul.gui.scatter import (
    DOT_MAX_PX,
    DOT_MIN_PX,
    DOT_PX,
    SYMBOL_SHAPES,
    CategoryKey,
    HeatKey,
    Scene,
    SymbolKey,
)
from longhaul.optimize import CandidateRow, LiveWeights, OptimizeResult
from longhaul.optimize import apply as apply_knob
from longhaul.optimize_spec import KnobRange

SHIPPED_PROBLEM = REFERENCE_CONFIG.parent / "delay-example.optimize.toml"


@pytest.fixture
def win(qtbot, pdk, tmp_path):
    w = MainWindow(fake_tech(pdk, tmp_path), solve_fn=make_fake, debounce_ms=0,
                   optimize_search_fn=fake_search)
    qtbot.addWidget(keep_alive(w))
    return w


def _emit(rows, on_row):
    """Send a fake wave's rows through the streaming observer."""
    if on_row is not None:
        for row in rows:
            on_row(row)


def _column(tab, header):
    for c in range(tab.results.columnCount()):
        if tab.results.horizontalHeaderItem(c).text() == header:
            return c
    raise AssertionError(f"no {header!r} column: " + ", ".join(
        tab.results.horizontalHeaderItem(c).text()
        for c in range(tab.results.columnCount())))


def a_row(route, delay=2e-9, energy=2e-12, area=100.0, max_tran_ns=0.5, n_stages=3):
    return CandidateRow(route=route, status="met", n_stages=n_stages, delay_worst_s=delay,
                        delay_base_s=delay, delay_late_s=delay, window_s=0.0,
                        worst_tran_s=1e-10, energy_cycle_j=energy, area_um2=area, wave=1,
                        max_tran_ns=max_tran_ns)


def fake_search(schedule, problem, *, cancel=None, progress=None, solve_fn=None,
                on_wave=None, on_row=None, refs=None):
    tech = schedule.tech
    base = problem.base_route(tech.cfg, tech.catalog, tech.stack)
    moved = apply_knob(problem, tech.stack, base, layer="Metal3")
    rows = [a_row(base, max_tran_ns=problem.max_tran_ns),
            a_row(moved, delay=1.5e-9, max_tran_ns=problem.max_tran_ns)]
    if refs is not None:
        refs.update({"delay": 2e-9})
    _emit(rows, on_row)
    return OptimizeResult(rows=rows, best=rows[1], refs={"delay": 2e-9}, waves=1,
                          simulated=2, cached=0, stopped="converged")


def test_the_window_has_three_tabs(win):
    assert [win.main_tabs.tabText(i) for i in range(3)] == ["Solve", "Sweep", "Optimize"]


def test_opening_the_optimize_tab_locks_the_main_controls(win):
    win.length_edit.setText("3000")
    win.main_tabs.setCurrentIndex(2)
    tab = win.optimize_tab
    # The anchored knobs have no Locked/Search row.
    assert "length_um" not in tab.knobs and "via_cuts" not in tab.knobs
    assert "below_layer" not in tab.knobs and "end_load" not in tab.knobs
    assert "below_density" not in tab.knobs and "above_density" not in tab.knobs
    # Spacing and shielding are searchable knobs now, each with Locked/Search.
    for knob in ("layer", "drive", "width_factor", "max_tran_ns",
                 "spacing_factor", "shielded"):
        assert [tab.knobs[knob].mode.itemText(i)
                for i in range(tab.knobs[knob].mode.count())] == ["Locked", "Search"]


def test_freeing_a_knob_fills_a_sensible_grid(win):
    tab = win.optimize_tab
    tab._set_free("width_factor", True)
    width = tab.knobs["width_factor"]
    assert (width.lo.text(), width.hi.text(), width.step.text()) == ("1", "10", "0.5")
    tab._set_free("layer", True)
    assert tab.knobs["layer"].spec_text() == "all"  # every choice ticked


def test_a_free_layer_with_a_concrete_plane_shows_an_inline_error_and_disables_run(win):
    win.main_tabs.setCurrentIndex(2)
    tab = win.optimize_tab
    tab.knobs["layer"].set_mode("Search")
    text = tab.status_label.text()
    assert text.startswith("error: Routing layer is free but Metal below is fixed to Metal3")
    assert "dropped" in text and "lock the layer" in text
    assert not tab.run_button.isEnabled()

    tab.below_combo.setCurrentIndex(tab.below_combo.findData("one_below"))
    assert "Metal above is fixed to TopMetal1" in tab.status_label.text()
    assert not tab.run_button.isEnabled()
    tab.above_combo.setCurrentIndex(tab.above_combo.findData("one_above"))
    assert tab.status_label.text() == ""
    assert tab.run_button.isEnabled()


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
    tab.copy_from_main()
    tab._set_free("max_tran_ns", True)
    low, high = win.tran_bounds()
    assert tab.knobs["max_tran_ns"].spec_text() == (
        f"{low:g}:{high:g}:{tab.tech.cfg.max_tran_step_ns:g}")
    problem = tab.problem()
    # The reference limit follows the loader's rule: the loosest value in the grid.
    assert problem.limit_is_free and problem.max_tran_ns == high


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


@pytest.mark.parametrize("energy_weight,header,delays", [
    ("0", "Late variation delay (ns)", [1.0, 2.0]),
    ("1", "Objective", [2.0, 1.0]),
])
def test_new_results_start_sorted_by_the_run_objective(
        win, qtbot, energy_weight, header, delays):
    def search(schedule, problem, *, refs, on_row=None, **kwargs):
        tech = schedule.tech
        base = problem.base_route(tech.cfg, tech.catalog, tech.stack)
        slower = a_row(base, delay=2e-9, energy=1e-12, n_stages=1)
        faster = a_row(replace(base, drive=2), delay=1e-9, energy=6e-12, n_stages=5)
        rows = [slower, faster]
        refs.update({"delay": 2e-9, "energy": 1e-12})
        _emit(rows, on_row)
        return OptimizeResult(rows=rows, best=None, refs=refs, waves=1,
                              simulated=2, cached=0, stopped="converged")

    win.main_tabs.setCurrentIndex(2)
    tab = win.optimize_tab
    tab.search_fn = search
    tab.weight_energy.setText(energy_weight)
    tab.results.sortItems(_column(tab, "Stages"), Qt.SortOrder.DescendingOrder)
    tab.run_button.click()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    assert tab.results.rowCount() == 2
    indicator = tab.results.horizontalHeader()
    assert indicator.sortIndicatorSection() == _column(tab, header)
    assert indicator.sortIndicatorOrder() == Qt.SortOrder.AscendingOrder
    delay_column = _column(tab, "Base delay (ns)")
    assert [float(tab.results.item(r, delay_column).text()) for r in range(2)] == delays

    area_column = _column(tab, "Area (µm²)")
    tab.results.sortItems(area_column, Qt.SortOrder.DescendingOrder)
    tab.filter_combo.setCurrentText("All")
    assert indicator.sortIndicatorSection() == area_column
    assert indicator.sortIndicatorOrder() == Qt.SortOrder.DescendingOrder


def test_apply_best_sets_the_solve_tab(win, qtbot):
    tab = win.optimize_tab
    win.main_tabs.setCurrentIndex(2)
    tab.below_combo.setCurrentText("one_below")
    tab.above_combo.setCurrentText("one_above")
    tab.run_button.click()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    tab.apply_button.click()
    assert win.main_tabs.currentIndex() == 0
    assert win.route().layer == "Metal3"


def test_solve_best_presents_the_cached_result_without_resolving(qtbot, pdk, tmp_path):
    # The candidate was solved during the run, so Solve best is a cache hit: it
    # presents that very result (controls, N-sigma and waveform included) and
    # must not launch another solve.
    calls = []

    def counting_solve(tech, route, limit, cancel=None, progress=None, **_kw):
        calls.append(route)
        return canned_result(route, limit)

    wave_dir = tmp_path / "probe"
    wave_dir.mkdir()
    (wave_dir / "cycle_wave.dat").write_text(_cycle_wave_text())

    def search(schedule, problem, *, cancel=None, progress=None, solve_fn=None,
               on_wave=None, on_row=None, refs=None):
        tech = schedule.tech
        base = problem.base_route(tech.cfg, tech.catalog, tech.stack)
        result = canned_result(base, problem.max_tran_ns)
        result = replace(result, sigma_multiplier=4.5,
                         probe=replace(result.probe, run_dir=wave_dir))
        row = replace(a_row(base, max_tran_ns=problem.max_tran_ns), result=result)
        if refs is not None:
            refs.update({"delay": 2e-9})
        _emit([row], on_row)
        return OptimizeResult(rows=[row], best=row, refs={"delay": 2e-9}, waves=1,
                              simulated=1, cached=0, stopped="converged")

    w = MainWindow(fake_tech(pdk, tmp_path), solve_fn=counting_solve, debounce_ms=0,
                   optimize_search_fn=search)
    qtbot.addWidget(keep_alive(w))
    qtbot.waitUntil(lambda: w.last_result is not None, timeout=5000)
    calls.clear()

    tab = w.optimize_tab
    w.main_tabs.setCurrentIndex(2)
    tab.run_button.click()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    assert tab.apply_button.text() == "Solve best"
    tab.apply_button.click()

    assert w.main_tabs.currentIndex() == 0
    assert calls == []  # no fresh solve: the run's result is presented as-is
    assert w.last_result is not None and w.last_result.probe is not None
    assert w.last_result.probe.run_dir == wave_dir
    assert w.sigma() == 4.5
    texts = [t.get_text() for t in w.wave_axes.texts]
    assert "no waveform recorded" not in texts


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
    win.cancel_button.click()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)


def test_the_scatter_colours_by_stage_count_on_a_scale(win, qtbot):
    tab = win.optimize_tab
    win.main_tabs.setCurrentIndex(2)
    tab.run_button.click()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    key = tab.plot.scene.colour_key
    stages = [v.n_stages for v in tab.plotted()]
    # Stage count has an order, so it is a scale rather than unrelated hues.
    assert isinstance(key, HeatKey) and key.title == "Stages"
    assert (key.low, key.high) == (min(stages), max(stages))
    assert tab.plot.key.texts()[0] == "Stages"

def _shown_plot(tab, qtbot):
    """Show the tab's window so the plot is laid out, and return the scatter."""
    window = tab.window()
    window.resize(1400, 900)
    with qtbot.waitExposed(window):
        window.show()
    settle_layout(tab.plot)
    return tab.plot


def flat(view_range):
    """((x0, x1), (y0, y1)) as one tuple, for pytest.approx."""
    return tuple(value for pair in view_range for value in pair)


def test_the_scatter_axes_start_at_zero(qtbot, pdk, tmp_path):
    tab = a_window(qtbot, pdk, tmp_path, interleaved_search)
    (x0, _x1), (y0, _y1) = tab.plot.view_range()
    # Every point is positive, so a data-hugging fit would leave a margin below it.
    assert x0 == 0
    assert y0 == 0


def test_a_scatter_dot_area_follows_the_total_area_metric(qtbot, pdk, tmp_path):
    def search(schedule, problem, *, cancel=None, progress=None, solve_fn=None,
               on_wave=None, on_row=None, refs=None):
        tech = schedule.tech
        base = problem.base_route(tech.cfg, tech.catalog, tech.stack)
        rows = [a_row(replace(base, length_um=1000.0), area=100.0),
                a_row(replace(base, length_um=2000.0), area=400.0)]
        if refs is not None:
            refs.update({"delay": 2e-9})
        _emit(rows, on_row)
        return OptimizeResult(rows=rows, best=rows[0], refs={"delay": 2e-9}, waves=1,
                              simulated=2, cached=0, stopped="converged")

    tab = a_window(qtbot, pdk, tmp_path, search)
    tab.size_combo.setCurrentIndex(tab.size_combo.findData("Area (µm²)"))
    scene = tab.plot.scene
    by_area = sorted(zip((v.area_um2 for v in scene.items), scene.sizes, strict=True))
    # Four times the area metric, four times the dot's area.
    assert (by_area[1][1] / by_area[0][1]) ** 2 == pytest.approx(4.0)


def test_refresh_updates_the_scatter_at_once(qtbot, pdk, tmp_path):
    tab = _plot_window(qtbot, pdk, tmp_path)
    tab.plot.set_scene(Scene())
    tab._refresh()
    # No event-loop turn: the plot already holds the rebuilt points.
    assert len(tab.plot.scene.items) == 2
    assert len(tab.plot._dots.data) == 2


def test_size_by_nothing_draws_every_dot_the_same_size(qtbot, pdk, tmp_path):
    tab = _plot_window(qtbot, pdk, tmp_path)
    assert tab.size_combo.currentData() == "Nothing"
    assert set(tab.plot.scene.sizes) == {DOT_PX}
    assert tab.plot.scene.size_key is None


def test_size_by_offers_only_physical_magnitudes(qtbot, pdk, tmp_path):
    tab = _plot_window(qtbot, pdk, tmp_path, free=("drive", "width_factor"))
    items = [tab.size_combo.itemData(i) for i in range(tab.size_combo.count())]
    assert items == ["Nothing", "Area (µm²)", "Cell area / mm (µm²/mm)",
                     "Route area / mm (µm²/mm)", "Energy (pJ)",
                     "Late variation delay (ns)", "Base delay (ns)",
                     "Window (ps)", "Worst transition (ps)", "IR drop (%)",
                     "Drive", "Width (× min)"]
    assert tab.size_combo.currentData() == "Nothing"


def test_size_by_energy_scales_the_dots_by_energy(qtbot, pdk, tmp_path):
    def search(schedule, problem, *, cancel=None, progress=None, solve_fn=None,
               on_wave=None, on_row=None, refs=None):
        tech = schedule.tech
        base = problem.base_route(tech.cfg, tech.catalog, tech.stack)
        rows = [a_row(replace(base, length_um=1000.0), energy=1e-12, area=100.0),
                a_row(replace(base, length_um=2000.0), energy=4e-12, area=100.0)]
        if refs is not None:
            refs.update({"delay": 2e-9})
        _emit(rows, on_row)
        return OptimizeResult(rows=rows, best=rows[0], refs={"delay": 2e-9}, waves=1,
                              simulated=2, cached=0, stopped="converged")

    tab = a_window(qtbot, pdk, tmp_path, search)
    tab.size_combo.setCurrentIndex(tab.size_combo.findData("Energy (pJ)"))
    scene = tab.plot.scene
    by_energy = sorted(zip((v.energy_cycle_j for v in scene.items), scene.sizes, strict=True))
    assert (by_energy[1][1] / by_energy[0][1]) ** 2 == pytest.approx(4.0)
    assert scene.size_key.title == "Energy (pJ)"


def test_filtering_out_selection_disables_apply_selected(qtbot, pdk, tmp_path):
    def search(schedule, problem, *, cancel=None, progress=None, solve_fn=None,
               on_wave=None, on_row=None, refs=None):
        tech = schedule.tech
        base = problem.base_route(tech.cfg, tech.catalog, tech.stack)
        feasible = a_row(replace(base, length_um=1000.0), delay=2e-9)
        failed = CandidateRow(route=replace(base, drive=1, length_um=2000.0),
                              status="cannot_meet", max_tran_ns=problem.max_tran_ns,
                              n_stages=None, reason="no stage count met the limit", wave=1)
        rows = [feasible, failed]
        if refs is not None:
            refs.update({"delay": 2e-9})
        _emit(rows, on_row)
        return OptimizeResult(rows=rows, best=feasible, refs={"delay": 2e-9}, waves=1,
                              simulated=2, cached=0, stopped="converged")

    w = MainWindow(fake_tech(pdk, tmp_path), solve_fn=make_fake, debounce_ms=0,
                   optimize_search_fn=search)
    qtbot.addWidget(keep_alive(w))
    w.main_tabs.setCurrentIndex(2)
    tab = w.optimize_tab
    tab.run_button.click()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    tab.filter_combo.setCurrentText("All")
    failed_row = next(row for row in range(tab.results.rowCount())
                      if tab.results.item(row, 0).data(
                          Qt.ItemDataRole.UserRole).row.status != "met")
    tab.results.setCurrentCell(failed_row, 0)
    assert tab.selected_candidate() is not None
    assert tab.apply_selected_button.isEnabled()

    tab.filter_combo.setCurrentText("Feasible")
    assert tab.results.rowCount() == 1
    assert tab.selected_candidate() is None
    assert tab.plot.selected_point() is None
    assert not tab.apply_selected_button.isEnabled()

    # A visible row still applies its own exact identity.
    tab.results.setCurrentCell(0, 0)
    chosen = tab.results.item(0, 0).data(Qt.ItemDataRole.UserRole)
    tab.apply_selected_button.click()
    assert w.route() == chosen.route
    assert w.max_tran_ns() == chosen.max_tran_ns


def test_dot_sizes_share_one_scale_in_every_colour_mode(qtbot, pdk, tmp_path):
    tab = _plot_window(qtbot, pdk, tmp_path)  # Metal1 50 um2, Metal3 150 um2
    tab.size_combo.setCurrentIndex(tab.size_combo.findData("Area (µm²)"))
    tab.color_combo.setCurrentText("Routing layer")

    def sizes():
        scene = tab.plot.scene
        return {v.area_um2: size for v, size in zip(scene.items, scene.sizes, strict=True)}

    by_layer = sizes()
    assert isinstance(tab.plot.scene.colour_key, CategoryKey)
    assert by_layer[150.0] == pytest.approx(DOT_MAX_PX)
    assert (by_layer[150.0] / by_layer[50.0]) ** 2 == pytest.approx(3.0)
    # A heat colouring keeps the same whole-plot size scale.
    tab.color_combo.setCurrentText("Energy (pJ)")
    assert isinstance(tab.plot.scene.colour_key, HeatKey)
    assert sizes() == pytest.approx(by_layer)


def test_changing_numeric_axis_refits_in_new_units(qtbot, pdk, tmp_path):
    def search(schedule, problem, *, cancel=None, progress=None, solve_fn=None,
               on_wave=None, on_row=None, refs=None):
        tech = schedule.tech
        base = problem.base_route(tech.cfg, tech.catalog, tech.stack)
        rows = [a_row(replace(base, length_um=1000.0), delay=1e-9, area=100.0),
                a_row(replace(base, length_um=2000.0), delay=4e-9, area=400.0)]
        if refs is not None:
            refs.update({"delay": 2e-9})
        _emit(rows, on_row)
        return OptimizeResult(rows=rows, best=rows[0], refs={"delay": 2e-9}, waves=1,
                              simulated=2, cached=0, stopped="converged")

    tab = a_window(qtbot, pdk, tmp_path, search)
    tab.plot.set_view((1500.0, 3000.0), (0.0, 10.0))
    tab.x_combo.setCurrentIndex(tab.x_combo.findData("Area (µm²)"))
    (x0, x1), _ = tab.plot.view_range()
    assert x0 <= 100.0 <= x1
    assert x0 <= 400.0 <= x1

    # A colour-only change and a streaming redraw keep a valid zoom.
    tab.plot.set_view((0.0, 1000.0), (0.0, 10.0))
    tab.color_combo.setCurrentText("Area (µm²)")
    assert tab.plot.view_range()[0] == pytest.approx((0.0, 1000.0))
    tab._draw(tab.views)
    assert tab.plot.view_range()[0] == pytest.approx((0.0, 1000.0))


def test_the_key_sits_beside_the_plot_not_over_it(qtbot, pdk, tmp_path):
    tab = a_window(qtbot, pdk, tmp_path, interleaved_search)
    view = _shown_plot(tab, qtbot)
    assert view.key.isVisible()
    assert view.key.geometry().left() >= view.plot.geometry().right()


def test_the_legend_dots_are_one_size_whatever_size_encodes(qtbot, pdk, tmp_path):
    from longhaul.gui.scatter import _Swatch

    tab = _plot_window(qtbot, pdk, tmp_path)
    tab.color_combo.setCurrentText("Routing layer")
    tab.size_combo.setCurrentIndex(tab.size_combo.findData("Area (µm²)"))
    colours = {colour for _label, colour in tab.plot.scene.colour_key.entries}
    legend = [w for w in tab.plot.key.findChildren(_Swatch)
              if w.kind == "dot" and w.colour in colours]
    assert len(legend) == 2
    assert {w.diameter for w in legend} == {DOT_PX}


def test_a_numeric_legend_sorts_by_value_not_by_text(qtbot, pdk, tmp_path):
    def search(schedule, problem, *, cancel=None, progress=None, solve_fn=None,
               on_wave=None, on_row=None, refs=None):
        tech = schedule.tech
        base = problem.base_route(tech.cfg, tech.catalog, tech.stack)
        rows = [a_row(replace(base, drive=d, length_um=1000.0 + d)) for d in (16, 2, 4)]
        if refs is not None:
            refs.update({"delay": 2e-9})
        _emit(rows, on_row)
        return OptimizeResult(rows=rows, best=rows[0], refs={"delay": 2e-9}, waves=1,
                              simulated=3, cached=0, stopped="converged")

    tab = _window_with(qtbot, pdk, tmp_path, search, free=("drive",))
    tab.color_combo.setCurrentText("Drive")
    key = tab.plot.scene.colour_key
    assert isinstance(key, CategoryKey)
    assert [label for label, _colour in key.entries] == ["2", "4", "16"]


def test_the_scatter_zooms_about_the_pointer_and_fits_back(qtbot, pdk, tmp_path):
    tab = a_window(qtbot, pdk, tmp_path, interleaved_search)
    view = _shown_plot(tab, qtbot)
    fitted = view.view_range()
    at = plot_area_point(view, 0.7, 0.3)
    anchor = view.vb.mapSceneToView(at)
    plot_wheel(view, at)
    (x0, x1), (y0, y1) = view.view_range()
    assert (x1 - x0) < 0.95 * (fitted[0][1] - fitted[0][0])
    # The data under the pointer keeps its place in the view.
    assert (anchor.x() - x0) / (x1 - x0) == pytest.approx(0.7, abs=0.02)
    assert (y1 - anchor.y()) / (y1 - y0) == pytest.approx(0.3, abs=0.02)
    # A wave's redraw keeps the zoom...
    tab._refresh()
    assert flat(view.view_range()) == pytest.approx((x0, x1, y0, y1))
    # ...and a double-click fits it back.
    plot_double_click(view, plot_area_point(view, 0.05, 0.95))
    assert flat(view.view_range()) == pytest.approx(flat(fitted))


def test_the_scatter_pans_with_a_drag_and_f_fits(qtbot, pdk, tmp_path):
    tab = a_window(qtbot, pdk, tmp_path, interleaved_search)
    view = _shown_plot(tab, qtbot)
    fitted = view.view_range()
    for button in (Qt.MouseButton.MiddleButton, Qt.MouseButton.LeftButton):
        # Left and down: the data follows the pointer, so the view moves right and up.
        plot_drag(view, plot_area_point(view, 0.5, 0.5), plot_area_point(view, 0.4, 0.6),
                  button)
        (x0, x1), (y0, y1) = view.view_range()
        assert x0 > fitted[0][0] and y0 > fitted[1][0]
        # Both axes keep their width: a pan, not a zoom.
        assert (x1 - x0) == pytest.approx(fitted[0][1] - fitted[0][0])
        assert (y1 - y0) == pytest.approx(fitted[1][1] - fitted[1][0])
        plot_key(view, Qt.Key.Key_F, "f")
        assert flat(view.view_range()) == pytest.approx(flat(fitted))


def test_a_right_drag_draws_a_zoom_box(qtbot, pdk, tmp_path):
    tab = a_window(qtbot, pdk, tmp_path, interleaved_search)
    view = _shown_plot(tab, qtbot)
    fitted = view.view_range()
    drawn = []
    plot_drag(view, plot_area_point(view, 0.2, 0.3), plot_area_point(view, 0.8, 0.8),
              Qt.MouseButton.RightButton,
              check=lambda: drawn.append(view.vb.rbScaleBox.isVisible()))
    assert drawn == [True]
    assert not view.vb.rbScaleBox.isVisible()
    (x0, x1), (y0, y1) = view.view_range()
    assert (x1 - x0) == pytest.approx(0.6 * (fitted[0][1] - fitted[0][0]), rel=0.05)
    assert (y1 - y0) == pytest.approx(0.5 * (fitted[1][1] - fitted[1][0]), rel=0.05)
    assert x0 >= 0 and y0 >= 0


def test_hover_text_goes_away_when_the_mouse_leaves_the_dot(qtbot, pdk, tmp_path):
    tab = a_window(qtbot, pdk, tmp_path, interleaved_search)
    view = _shown_plot(tab, qtbot)
    dot = view.scene_position(0)
    plot_hover(view, dot)
    assert view.card.isVisible(), "hovering a dot must show it"
    assert "Late variation delay" in view.card.text()
    plot_hover(view, plot_area_point(view, 0.98, 0.02))
    assert not view.card.isVisible(), "the hover card must go when the mouse leaves"
    # Leaving the plot entirely sends no move over it, only a Qt Leave.
    plot_hover(view, dot)
    assert view.card.isVisible()
    plot_leave(view)
    assert not view.card.isVisible(), "leaving the plot must hide the hover card"


def test_hovering_never_moves_the_table_or_the_plot(qtbot, pdk, tmp_path):
    tab = a_window(qtbot, pdk, tmp_path, interleaved_search)
    view = _shown_plot(tab, qtbot)
    before = (tab.results.geometry(), view.geometry(), view.plot.geometry())
    plot_hover(view, view.scene_position(0))
    qtbot.wait(1)
    assert view.card.isVisible()
    # The card floats: the layout under it is exactly where it was.
    assert (tab.results.geometry(), view.geometry(), view.plot.geometry()) == before


def test_hover_sticks_to_a_dot_until_the_pointer_really_leaves(qtbot, pdk, tmp_path):
    tab = a_window(qtbot, pdk, tmp_path, interleaved_search)
    view = _shown_plot(tab, qtbot)
    first, second = view.scene_position(0), view.scene_position(1)
    plot_hover(view, first)
    shown = view.hovered_item()
    assert shown is not None
    first.setX(first.x() + 3)  # jitter at the dot's edge must not flash the card out
    plot_hover(view, first)
    assert view.hovered_item() is shown
    plot_hover(view, second)
    assert view.hovered_item() is not shown, "hovering another dot must take over"
    assert view.card.isVisible()
    plot_hover(view, plot_area_point(view, 0.98, 0.02))
    assert not view.card.isVisible()


def test_hover_text_lists_every_live_parameter(win):
    from longhaul.gui.optimize_tab import hover_card
    from longhaul.optimize import scored_view

    tab = win.optimize_tab
    win.main_tabs.setCurrentIndex(2)
    tab.copy_from_main()
    tab._set_free("layer", True)
    tab._set_cell("layer", "all")
    problem = tab.problem()
    view = scored_view(problem, [a_row(tab._route())], {"delay": 2e-9})[0]
    card = hover_card(view, problem, True, ("Late variation delay", "Energy"))
    text = card.text()
    for field in ("Late variation delay", "Base delay", "Window", "Early sigma", "Late sigma",
                  "Energy", "Area", "Stages", "Max transition", "Width", "Spacing",
                  "Below / above", "Vth", "Supply R", "Length", "Objective"):
        assert field in text, f"{field} missing from hover text"
    # The plotted pair leads the card.
    assert [label for label, _value in card.plotted] == ["Late variation delay", "Energy"]
    # A searched knob sits with the measurements; a locked one says so.
    assert "Routing layer" in dict(card.details)
    assert dict(card.locked)["Width"] == "1.0 × min"
    assert "Max transition" in dict(card.locked)
    assert "Width 1.0 × min (locked)" in text
    assert "\u2605 best" in card.tags
    assert "Locked:" in card.html()


def test_hover_text_never_shows_an_unavailable_score_as_a_zero(win):
    from longhaul.gui.optimize_tab import hover_card
    from longhaul.optimize import scored_view

    tab = win.optimize_tab
    win.main_tabs.setCurrentIndex(2)
    problem = tab.problem()
    view = scored_view(problem, [a_row(tab._route())], {})[0]
    assert view.score is None
    assert "Objective n/a" in hover_card(view, problem, False).text()


def test_sorting_by_delay_orders_numerically(win, qtbot):
    from PyQt6.QtCore import Qt

    tab = win.optimize_tab
    win.main_tabs.setCurrentIndex(2)
    tab.run_button.click()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    delay_column = _column(tab, "Base delay (ns)")
    tab.results.sortItems(delay_column, Qt.SortOrder.AscendingOrder)
    values = [float(tab.results.item(r, delay_column).text())
              for r in range(tab.results.rowCount())]
    assert values == sorted(values), "Delay must sort by value, not by text"


def test_apply_uses_the_row_after_sorting(win, qtbot):
    from PyQt6.QtCore import Qt

    tab = win.optimize_tab
    win.main_tabs.setCurrentIndex(2)
    tab.run_button.click()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    tab.results.sortItems(_column(tab, "Base delay (ns)"), Qt.SortOrder.DescendingOrder)
    slowest = tab.results.item(0, 0).data(Qt.ItemDataRole.UserRole)
    tab._apply_row(0, 0)
    assert win.route().layer == slowest.route.layer


# --- Task 2: one active job shared by every mode -------------------------------


def test_optimize_and_sweep_run_at_once(qtbot, pdk, tmp_path):
    started, release = threading.Event(), threading.Event()
    sweep_started, sweep_release = threading.Event(), threading.Event()

    def search(schedule, problem, *, cancel=None, progress=None, solve_fn=None,
               on_wave=None, on_row=None, refs=None):
        started.set()
        release.wait(5)
        return OptimizeResult(rows=[], best=None, refs={}, waves=0, simulated=0,
                              cached=0, stopped="converged")

    def sweep_solve(tech, route, max_tran_ns, cancel=None, progress=None, sweep_id=None):
        sweep_started.set()
        sweep_release.wait(5)
        return canned_result(route, max_tran_ns)

    w = MainWindow(fake_tech(pdk, tmp_path), solve_fn=make_fake, debounce_ms=0,
                   sweep_solve_fn=sweep_solve, optimize_search_fn=search)
    qtbot.addWidget(keep_alive(w))
    w.main_tabs.setCurrentIndex(2)
    w.optimize_tab.run_button.click()
    qtbot.waitUntil(started.is_set, timeout=5000)

    # A sweep now starts beside the still-running optimizer.
    w.main_tabs.setCurrentIndex(1)
    configure(w.sweep_tab)
    w.sweep_tab.run_button.click()
    qtbot.waitUntil(sweep_started.is_set, timeout=5000)
    assert w.sweep_tab.running and w.optimize_tab.running
    assert w.jobs.job("optimize") is not None and w.jobs.job("sweep") is not None
    assert [job.mode for job in w.jobs.jobs()] == ["sweep", "optimize"]

    release.set()
    qtbot.waitUntil(lambda: not w.optimize_tab.running, timeout=5000)
    assert w.jobs.job("optimize") is None
    assert w.sweep_tab.running
    sweep_release.set()
    qtbot.waitUntil(lambda: not w.sweep_tab.running, timeout=5000)
    qtbot.waitUntil(lambda: not w.jobs.busy, timeout=5000)


def test_a_solve_runs_and_finishes_during_an_optimize(qtbot, pdk, tmp_path):
    release = threading.Event()
    main_calls = []

    def search(schedule, problem, *, cancel=None, progress=None, solve_fn=None,
               on_wave=None, on_row=None, refs=None):
        release.wait(5)
        return fake_search(schedule, problem, cancel=cancel, progress=progress,
                           solve_fn=solve_fn, on_wave=on_wave, on_row=on_row, refs=refs)

    w = MainWindow(fake_tech(pdk, tmp_path), solve_fn=make_fake(main_calls),
                   debounce_ms=0, optimize_search_fn=search)
    qtbot.addWidget(keep_alive(w))
    qtbot.waitUntil(lambda: len(main_calls) == 1 and w.solve_state == "met",
                    timeout=5000)
    w.main_tabs.setCurrentIndex(2)
    w.optimize_tab.run_button.click()
    qtbot.waitUntil(lambda: w.optimize_tab.running, timeout=5000)

    w.length_edit.setText("4321")
    qtbot.waitUntil(lambda: len(main_calls) == 2 and w.solve_state == "met",
                    timeout=5000)
    assert main_calls[-1].length_um == 4321.0
    assert w.optimize_tab.running and w.jobs.job("optimize") is not None

    release.set()
    qtbot.waitUntil(lambda: not w.optimize_tab.running, timeout=5000)


def test_stop_kills_an_in_flight_simulation(qtbot, pdk, tmp_path):
    from longhaul.errors import Cancelled
    from longhaul.optimize import search as real_search

    started = threading.Event()
    cancelled = threading.Event()

    def gated(tech, route, limit, cancel=None, **kwargs):
        started.set()
        deadline = time.monotonic() + 5
        while not (cancel is not None and cancel.cancelled) \
                and time.monotonic() < deadline:
            time.sleep(0.01)
        if cancel is not None and cancel.cancelled:
            cancelled.set()
            raise Cancelled("stopped")
        return canned_result(route, limit)

    def search(schedule, problem, **kwargs):
        return real_search(schedule, problem, solve_fn=gated, **kwargs)

    w = MainWindow(fake_tech(pdk, tmp_path), solve_fn=make_fake, debounce_ms=0,
                   optimize_search_fn=search)
    qtbot.addWidget(keep_alive(w))
    w.main_tabs.setCurrentIndex(2)
    tab = w.optimize_tab
    tab.run_button.click()
    assert started.wait(5)
    assert w.cancel_button.text() == "Stop optimization"
    w.cancel_button.click()
    assert cancelled.wait(2), "the in-flight simulation did not see its cancel token set"
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    assert tab.status_label.text().startswith("stopped")


def test_a_cancelled_optimization_keeps_its_completed_rows(qtbot, pdk, tmp_path):
    started, release = threading.Event(), threading.Event()

    def search(schedule, problem, *, cancel=None, progress=None, solve_fn=None,
               on_wave=None, on_row=None, refs=None):
        tech = schedule.tech
        base = problem.base_route(tech.cfg, tech.catalog, tech.stack)
        moved = apply_knob(problem, tech.stack, base, layer="Metal3")
        rows = [a_row(base, max_tran_ns=problem.max_tran_ns),
                a_row(moved, delay=1.5e-9, max_tran_ns=problem.max_tran_ns)]
        _emit(rows, on_row)
        started.set()
        while not (cancel is not None and cancel.cancelled):
            threading.Event().wait(0.01)
        release.wait(5)
        return OptimizeResult(rows=rows, best=rows[1], refs={"delay": 2e-9}, waves=1,
                              simulated=2, cached=0, stopped="cancelled")

    w = MainWindow(fake_tech(pdk, tmp_path), solve_fn=make_fake, debounce_ms=0,
                   optimize_search_fn=search)
    qtbot.addWidget(keep_alive(w))
    w.main_tabs.setCurrentIndex(2)
    tab = w.optimize_tab
    tab.run_button.click()
    qtbot.waitUntil(started.is_set, timeout=5000)
    qtbot.waitUntil(lambda: tab.results.rowCount() == 2, timeout=5000)
    w.cancel_button.click()
    release.set()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    # Stop is its own outcome, and the rows that finished stay on screen.
    assert tab.status_label.text().startswith("stopped:")
    assert "2 points kept" in tab.status_label.text()
    assert len(tab.rows) == 2 and tab.results.rowCount() == 2


# --- Task 3: load and apply complete routes without losing precision ----------


def test_loading_problem_preserves_locked_geometry_and_search_settings(win, tmp_path):
    from longhaul.optimize_spec import check_problem, dump_problem, load_problem

    win.length_edit.setText("3000")
    tab = win.optimize_tab
    problem = load_problem(SHIPPED_PROBLEM)
    tab.set_problem(problem)
    out = tab.problem()
    # The study keeps the geometry it was saved with, not the Solve tab's 3 mm.
    assert out.locked["length_um"] == 5000.0
    expected_fixed = {**problem.fixed, "predriver": "sg13cmos5l_buf_4"}
    assert out.fixed == expected_fixed
    assert (out.fixed["below_scale"], out.fixed["above_scale"]) == (1.0, 1.0)
    assert out.fixed["vdd_boost_pct"] == 0.0
    assert out.locked["max_tran_ns"] == problem.max_tran_ns == 0.4
    assert out.weights == problem.weights
    assert out.seed_max == problem.seed_max
    assert out.jobs == problem.jobs == 12
    assert out.max_minutes == problem.max_minutes
    assert out.name == problem.name
    assert out.free == problem.free
    check_problem(out, win.tech)
    # Saving the study and reading it back keeps every one of those values.
    saved = tmp_path / "saved.toml"
    saved.write_text(dump_problem(out))
    again = load_problem(saved)
    assert again.locked == out.locked and again.free == out.free
    assert again.max_tran_ns == out.max_tran_ns and again.seed_max == out.seed_max

    # A free limit list and a free limit range survive, and the reference limit
    # follows the rule the file loader uses: the loosest value in the grid.
    unlocked = {k: v for k, v in problem.locked.items() if k != "max_tran_ns"}
    listed = replace(problem, locked=unlocked,
                     free={**problem.free, "max_tran_ns": (0.3, 0.5, 1.0)})
    tab.set_problem(listed)
    out = tab.problem()
    assert out.limit_is_free and out.free["max_tran_ns"] == (0.3, 0.5, 1.0)
    assert out.max_tran_ns == 1.0
    ranged = replace(listed, free={**listed.free,
                                   "max_tran_ns": KnobRange(0.2, 0.8, 0.2)})
    tab.set_problem(ranged)
    out = tab.problem()
    assert out.free["max_tran_ns"] == KnobRange(0.2, 0.8, 0.2)
    assert out.max_tran_ns == 0.8
    # A later Solve edit cannot reach the loaded snapshot.
    win.length_edit.setText("1234")
    assert tab.problem().locked["length_um"] == 5000.0


def test_a_loaded_problem_keeps_its_sides(win):
    from longhaul.optimize_spec import load_problem
    from longhaul.sides import SideRoutes

    tab = win.optimize_tab
    sides = SideRoutes(period_ns=9.0, mode="same")
    tab.set_problem(replace(load_problem(SHIPPED_PROBLEM), sides=sides))
    assert tab.problem().sides == sides


def test_the_tab_has_inline_side_routes(win):
    tab = win.optimize_tab
    assert tab.side_routes.plan_view is None
    assert tab.side_routes.settings().mode == "opposite"
    assert tab.side_routes.settings().left.mode == "opposite"
    assert tab.side_routes.settings().right.mode == "opposite"


def test_side_routes_sit_in_the_same_layer_section(win):
    # As in the Solve tab: a fixed input under its own section.
    from longhaul.gui.widgets import SectionHeading

    tab = win.optimize_tab
    layout = tab.fixed_content.layout()
    headings = [(i, layout.itemAt(i).widget().text())
                for i in range(layout.count())
                if isinstance(layout.itemAt(i).widget(), SectionHeading)]
    assert [text for _i, text in headings] == [
        "Inputs", "Geometry", "Neighbor Routes", "Below", "Above", "Pre-driver & Load",
        "Supply", "Decoupling Cap"]
    index = next(i for i, text in headings if text == "Neighbor Routes")
    assert layout.itemAt(index + 1).widget() is tab.side_routes


def test_the_fixed_line_shows_the_side_routes_state(win):
    # Fixed Parameters starts collapsed, so the line above it carries the state.
    from longhaul.optimize_spec import load_problem
    from longhaul.sides import SideRoutes

    win.main_tabs.setCurrentIndex(2)  # the first open imports the Solve tab
    tab = win.optimize_tab
    assert "side routes opposite" in tab.base_label.text()
    assert "side routes same" not in tab.base_label.text()
    combo = tab.side_routes.mode_combo
    combo.setCurrentIndex(combo.findData("same"))
    assert "side routes same" in tab.base_label.text()
    tab.set_problem(replace(load_problem(SHIPPED_PROBLEM), sides=SideRoutes()))
    assert "side routes opposite" in tab.base_label.text()


def test_spec_carries_the_entered_settings(win):
    from longhaul.sides import SideRoutes

    tab = win.optimize_tab
    win.main_tabs.setCurrentIndex(2)
    combo = tab.side_routes.mode_combo
    combo.setCurrentIndex(combo.findData("same"))
    tab.side_routes.phase_spin.setValue(45.0)

    # The entered values land in the problem: side routes are always simulated.
    assert tab.problem().sides == SideRoutes(mode="same", phase_deg=45.0)


def test_loading_a_study_sets_the_editor(win):
    from longhaul.optimize_spec import load_problem
    from longhaul.sides import SideRoutes

    tab = win.optimize_tab
    sides = SideRoutes(period_ns=9.0, mode="same", phase_deg=45.0, stagger=0.1)
    tab.set_problem(replace(load_problem(SHIPPED_PROBLEM), sides=sides))

    assert tab.side_routes.settings() == sides
    assert tab.side_routes.period_spin.value() == 9.0


def test_import_copies_the_solve_settings(win):
    tab = win.optimize_tab
    combo = win.side_routes.mode_combo
    combo.setCurrentIndex(combo.findData("same"))

    tab.copy_from_main()

    assert tab.side_settings() == win.side_settings()


def test_edits_after_import_stay_in_their_tab(win):
    tab = win.optimize_tab
    combo = win.side_routes.mode_combo["left"]
    combo.setCurrentIndex(combo.findData("same"))
    main_before = win.side_settings()
    tab.copy_from_main()
    assert tab.side_settings() == main_before

    tab_combo = tab.side_routes.mode_combo["left"]
    tab_combo.setCurrentIndex(tab_combo.findData("opposite"))
    assert tab.side_settings().left.mode == "opposite"
    assert win.side_settings() == main_before

    combo.setCurrentIndex(combo.findData("shield"))
    assert tab.side_settings().left.mode == "opposite"


def test_a_side_edit_is_a_draft_edit(win):
    from longhaul.optimize_spec import load_problem
    from longhaul.sides import SideRoutes

    tab = win.optimize_tab
    tab.set_problem(load_problem(SHIPPED_PROBLEM))
    assert tab.problem().sides == SideRoutes()

    tab.side_routes.period_spin.setValue(9.0)
    assert tab.problem().sides.period_ns == 9.0


def test_study_file_round_trip_through_the_tab(win, tmp_path):
    from longhaul.optimize_spec import dump_problem, load_problem

    tab = win.optimize_tab
    win.main_tabs.setCurrentIndex(2)
    combo = tab.side_routes.mode_combo
    combo.setCurrentIndex(combo.findData("same"))
    tab.side_routes.phase_spin.setValue(45.0)
    saved = tab.problem().sides
    path = tmp_path / "optimize.toml"
    path.write_text(dump_problem(tab.problem()))

    combo.setCurrentIndex(combo.findData("opposite"))
    tab.set_problem(load_problem(path))
    assert tab.problem().sides == saved


def test_use_solve_route_replaces_the_base_snapshot(win):
    from longhaul.optimize_spec import load_problem

    tab = win.optimize_tab
    tab.set_problem(load_problem(SHIPPED_PROBLEM))
    assert tab.problem().locked["length_um"] == 5000.0
    assert "Import Solve tab parameters" == tab.copy_button.text()
    win.length_edit.setText("3000")
    tab.copy_from_main()
    out = tab.problem()
    assert out.locked["length_um"] == 3000.0
    # The replacement is visible: the base line says where the geometry came from.
    assert "Solve" in tab.base_label.text() and "3000" in tab.base_label.text()


def test_use_solve_route_preserves_concrete_reference_layers(win):
    win.layer_slider.setValue("Metal2")
    win.above_check.setChecked(False)
    route = win.route()
    assert route.below_layer == "Metal1" and route.above_layer == "none"
    tab = win.optimize_tab
    tab.copy_button.click()
    problem = tab.problem()
    assert problem.locked["below_layer"] == route.below_layer == "Metal1"
    assert problem.locked["above_layer"] == route.above_layer == "none"


def test_import_solve_shadow_sets_searched_knobs_without_locking_them(win):
    tab = win.optimize_tab
    win.main_tabs.setCurrentIndex(2)

    # Start with different pre-import locked values, then switch them to Search.
    tab.knobs["drive"].set_locked(2)
    tab.knobs["width_factor"].set_locked(1.0)
    tab.knobs["shielded"].set_locked(False)
    tab.knobs["max_tran_ns"].set_locked(0.3)
    for knob in ("drive", "width_factor", "shielded", "max_tran_ns"):
        tab._set_free(knob, True)
    tab.knobs["drive"].set_spec([1, 4, 8])
    tab.knobs["width_factor"].set_spec((1.0, 2.0))
    pre_drive_ticks = tab.knobs["drive"].ticked()

    # Change Solve tab parameters and import them.
    win.drive_slider.setValue("16")
    win.width_slider.setValue(3.0)
    win.side_routes.set_settings(win.side_settings(), shielded=True)
    win.tran_slider.setValue(0.6)
    tab.copy_button.click()

    # Imported knobs remain in Search mode with their search specs untouched.
    for knob in ("drive", "width_factor", "shielded", "max_tran_ns"):
        assert tab.knobs[knob].free(), f"{knob} should stay in Search mode"
    assert tab.knobs["drive"].ticked() == pre_drive_ticks
    assert tab.problem().free["drive"] == (1, 4, 8)

    # Switching them back to Locked reveals the imported Solve values.
    for knob in ("drive", "width_factor", "shielded", "max_tran_ns"):
        tab._set_free(knob, False)
    problem = tab.problem()
    assert problem.locked["drive"] == 16
    drive_choices = tab.knobs["drive"].choices
    shown_checked = [drive_choices.item(i).data(Qt.ItemDataRole.UserRole)
                     for i in range(drive_choices.count())
                     if drive_choices.item(i).checkState() == Qt.CheckState.Checked]
    assert shown_checked == [16]
    assert problem.locked["width_factor"] == pytest.approx(3.0)
    assert problem.locked["shielded"] is True
    assert problem.max_tran_ns == pytest.approx(0.6)
    # Toggling drive back to Search restores its remembered ticks.
    tab._set_free("drive", True)
    assert tab.problem().free["drive"] == (1, 4, 8)


def test_fixed_geometry_is_settable_but_not_searchable(win):
    tab = win.optimize_tab
    win.main_tabs.setCurrentIndex(2)
    # Anchored fields have no Locked/Search knob: they are always locked.
    assert "length_um" not in tab.knobs and "below_layer" not in tab.knobs
    assert "below_density" not in tab.knobs and "above_density" not in tab.knobs
    tab.length_edit.setText("4200")
    tab.length_edit.editingFinished.emit()
    tab.below_combo.setCurrentText("one_below")
    tab.above_combo.setCurrentText("one_above")
    tab.below_density_slider.setValue(0.6)
    tab.above_density_slider.setValue(0.4)
    problem = tab.problem()
    assert problem.locked["length_um"] == 4200.0
    assert problem.locked["below_layer"] == "one_below"
    assert problem.locked["above_layer"] == "one_above"
    assert problem.locked["below_density"] == pytest.approx(0.6)
    assert problem.locked["above_density"] == pytest.approx(0.4)
    assert not {"length_um", "below_layer", "above_layer",
                "below_density", "above_density"} & set(problem.free)
    # A length that does not parse changes nothing.
    tab.length_edit.setText("nonsense")
    tab.length_edit.editingFinished.emit()
    assert tab.problem().locked["length_um"] == 4200.0


def test_explicit_one_above_lock_round_trips_through_the_gui(win, tmp_path):
    from dataclasses import replace as dataclass_replace

    from longhaul.optimize_spec import dump_problem, load_problem

    original = load_problem(SHIPPED_PROBLEM)
    problem = dataclass_replace(
        original, locked={**original.locked, "above_layer": "one_above",
                          "below_density": 0.5, "above_density": 0.7})
    tab = win.optimize_tab
    tab.set_problem(problem)
    assert tab.above_combo.currentText() == "One above"
    assert tab.below_density_slider.value() == pytest.approx(0.5)
    assert tab.above_density_slider.value() == pytest.approx(0.7)
    out = tab.problem()
    assert out.locked["above_layer"] == "one_above"
    assert out.locked["below_density"] == pytest.approx(0.5)
    assert out.locked["above_density"] == pytest.approx(0.7)
    saved = tmp_path / "opt.toml"
    saved.write_text(dump_problem(out))
    loaded = load_problem(saved)
    assert loaded.locked["above_layer"] == "one_above"
    assert loaded.locked["below_density"] == pytest.approx(0.5)
    assert loaded.locked["above_density"] == pytest.approx(0.7)


@pytest.mark.parametrize("bad_length", ["oops", "0", "-1"])
def test_invalid_optimizer_length_blocks_run_and_save(
        qtbot, pdk, tmp_path, monkeypatch, bad_length):
    from longhaul.gui import optimize_tab as optimize_tab_module
    from longhaul.optimize_spec import load_problem

    starts = []

    def counting_search(schedule, problem, *, cancel=None, progress=None,
                        solve_fn=None, on_wave=None, on_row=None, refs=None):
        starts.append(problem)
        return fake_search(schedule, problem, cancel=cancel, progress=progress,
                           solve_fn=solve_fn, on_wave=on_wave, on_row=on_row, refs=refs)

    w = MainWindow(fake_tech(pdk, tmp_path), solve_fn=make_fake, debounce_ms=0,
                   optimize_search_fn=counting_search)
    qtbot.addWidget(keep_alive(w))
    qtbot.waitUntil(lambda: not w.jobs.busy, timeout=5000)
    tab = w.optimize_tab
    tab.set_problem(load_problem(SHIPPED_PROBLEM))
    tab.length_edit.setText(bad_length)
    tab.length_edit.editingFinished.emit()
    assert "Length" in tab.status_label.text()
    assert tab.problem().locked["length_um"] == 5000.0

    tab.run_button.click()
    assert starts == [] and "Length" in tab.status_label.text()

    target = tmp_path / "saved.toml"
    monkeypatch.setattr(optimize_tab_module.QFileDialog, "getSaveFileName",
                        lambda *a, **k: (str(target), "Optimizer files (*.toml)"))
    tab.save_button.click()
    assert not target.exists() and "Length" in tab.status_label.text()

    # A valid edit is committed by Run, and the same exact value is saved.
    tab.length_edit.setText("3001.25")
    tab.run_button.click()
    qtbot.waitUntil(lambda: len(starts) == 1, timeout=5000)
    assert starts[0].locked["length_um"] == 3001.25
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    tab.save_button.click()
    assert target.exists()
    assert load_problem(target).locked["length_um"] == 3001.25


def test_loaded_search_mode_round_trips_through_the_tab(win):
    from longhaul.optimize_spec import load_problem

    problem = replace(load_problem(SHIPPED_PROBLEM), search="batch")
    tab = win.optimize_tab
    tab.set_problem(problem)
    assert tab.search.currentData() == "batch"
    assert tab.problem().search == "batch"
    tab.search.setCurrentIndex(tab.search.findData("pattern"))
    assert tab.problem().search == "pattern"
    assert tab.search.isVisibleTo(tab)


def test_loaded_explore_fraction_round_trips_through_the_tab(win):
    from longhaul.optimize_spec import load_problem

    problem = replace(load_problem(SHIPPED_PROBLEM), explore_fraction=0.25)
    tab = win.optimize_tab
    tab.set_problem(problem)
    assert tab.explore_fraction.text() == "0.25"
    assert tab.problem().explore_fraction == 0.25
    assert tab.explore_fraction.isVisibleTo(tab)
    assert "0.1" in tab.explore_fraction.toolTip()
    assert "Pattern search ignores it" in tab.explore_fraction.toolTip()
    assert "pattern" in tab.search.toolTip()
    tab.explore_fraction.setText("0")
    assert tab.problem().explore_fraction == 0.0
    tab.explore_fraction.setText("1.5")
    with pytest.raises(PlanError, match="explore_fraction"):
        tab.problem()


def test_loaded_max_minutes_round_trips_exactly(win):
    from longhaul.optimize_spec import load_problem

    problem = replace(load_problem(SHIPPED_PROBLEM), max_minutes=7.25)
    tab = win.optimize_tab
    tab.set_problem(problem)
    assert tab.problem().max_minutes == 7.25
    tab.max_minutes.setText("")
    assert tab.problem().max_minutes is None
    tab.max_minutes.setText("0")
    with pytest.raises(PlanError, match="max_minutes"):
        tab.problem()
    tab.max_minutes.setText("3.5")
    assert tab.problem().max_minutes == 3.5


def test_loaded_positive_integers_are_not_clamped(win):
    from longhaul.optimize_spec import load_problem

    problem = replace(load_problem(SHIPPED_PROBLEM),
                      jobs=1025, max_minutes=65.0)
    tab = win.optimize_tab
    tab.set_problem(problem)
    out = tab.problem()
    assert out.jobs == 1025
    assert out.max_minutes == 65.0


def test_a_new_run_clears_the_previous_scatter_before_the_first_wave(win, qtbot,
                                                                    monkeypatch):
    tab = win.optimize_tab
    win.main_tabs.setCurrentIndex(2)
    tab.run_button.click()
    qtbot.waitUntil(lambda: not tab.running)
    assert tab.plotted()

    release = threading.Event()

    def search(schedule, problem, **kwargs):
        release.wait(3)
        return fake_search(schedule, problem, **kwargs)

    monkeypatch.setattr(tab, "search_fn", search)
    try:
        tab.run_button.click()
        assert tab.running
        assert tab.results.rowCount() == 0
        assert not tab.plotted()
        assert not tab.plot.scene.items
    finally:
        release.set()
        qtbot.waitUntil(lambda: not tab.running)


def test_optimize_uses_the_fresh_job_technology(win, qtbot, monkeypatch):
    tab = win.optimize_tab
    win.main_tabs.setCurrentIndex(2)
    fresh = fake_tech(win.tech, win.tech.cache_dir)
    monkeypatch.setattr(Job, "technology", lambda job, tech: fresh, raising=False)
    seen = []

    def search(schedule, problem, **kwargs):
        seen.append(schedule.tech)
        return fake_search(schedule, problem, **kwargs)

    monkeypatch.setattr(tab, "search_fn", search)
    tab.run_button.click()
    qtbot.waitUntil(lambda: not tab.running)
    assert len(seen) == 1 and seen[0] is fresh


def test_apply_preserves_the_candidate_route_and_limit(qtbot, pdk, tmp_path):
    import math

    calls = []
    w = MainWindow(fake_tech(pdk, tmp_path), solve_fn=make_fake(calls), debounce_ms=0,
                   optimize_search_fn=fake_search)
    qtbot.addWidget(keep_alive(w))
    qtbot.waitUntil(lambda: not w.jobs.busy, timeout=5000)
    tab = w.optimize_tab
    candidate = replace(w.route(), width_factor=math.nextafter(1.0, 1.5), length_um=3000.1234)
    limit = 10.0
    w.auto_update_check.setChecked(False)
    row = CandidateRow(route=candidate, status="met", max_tran_ns=limit, n_stages=3,
                       delay_worst_s=2e-9, energy_cycle_j=2e-12, area_um2=100.0, wave=1)
    before = len(calls)
    tab._apply(row)
    assert w.main_tabs.currentIndex() == 0
    # Nothing is snapped: an off-grid width, a long decimal length and an
    # off-grid limit come back exactly as the candidate carried them.
    assert w.route() == candidate
    assert w.max_tran_ns() == limit
    qtbot.waitUntil(lambda: len(calls) > before, timeout=5000)
    assert calls[-1] == candidate
    assert w.submitted_request.route == candidate
    assert w.submitted_request.max_tran_ns == limit


def test_an_unusable_candidate_is_refused_before_the_route_changes(qtbot, pdk, tmp_path):
    from longhaul.errors import RouteError

    w = MainWindow(fake_tech(pdk, tmp_path), solve_fn=make_fake(), debounce_ms=0,
                   optimize_search_fn=fake_search)
    qtbot.addWidget(keep_alive(w))
    qtbot.waitUntil(lambda: not w.jobs.busy, timeout=5000)
    before = w.route()
    with pytest.raises(RouteError, match="layer"):
        w.show_route(replace(before, layer="NotALayer"), 0.5)
    assert w.route() == before
    with pytest.raises(RouteError, match="Max transition"):
        w.show_route(before, -1.0)
    assert w.route() == before and w.max_tran_ns() == 0.5
    # A wide wire needs two cuts: the locked one-cut candidate is refused before
    # any control moves, and the two-cut counterpart round-trips exactly.
    wide = replace(before, width_factor=10.0, via_cuts=1)
    with pytest.raises(RouteError, match="via_cuts"):
        w.show_route(wide, 0.5)
    assert w.route() == before
    two_cuts = replace(wide, via_cuts=2)
    w.show_route(two_cuts, 0.5)
    assert w.route() == two_cuts and w.route().via_cuts == 2


# --- Task 7: the table, the scatter and the exports describe the same view -----


def a_window(qtbot, pdk, tmp_path, search):
    w = MainWindow(fake_tech(pdk, tmp_path), solve_fn=make_fake, debounce_ms=0,
                   optimize_search_fn=search)
    qtbot.addWidget(keep_alive(w))
    w.main_tabs.setCurrentIndex(2)
    tab = w.optimize_tab
    tab.run_button.click()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    return tab


def interleaved_search(schedule, problem, *, cancel=None, progress=None, solve_fn=None,
                       on_wave=None, on_row=None, refs=None):
    """Four candidates whose stage counts interleave, so a contiguous slice of the
    plotted points would name the wrong candidate."""
    tech = schedule.tech
    base = problem.base_route(tech.cfg, tech.catalog, tech.stack)
    rows = [
        a_row(replace(base, length_um=1000.0), delay=1.0e-9, energy=1.0e-12, n_stages=3),
        a_row(replace(base, length_um=2000.0), delay=2.0e-9, energy=2.0e-12, n_stages=12),
        a_row(replace(base, length_um=3000.0), delay=1.5e-9, energy=1.5e-12, n_stages=3),
        a_row(replace(base, length_um=4000.0), delay=2.5e-9, energy=3.0e-12, n_stages=12),
    ]
    if refs is not None:
        refs.update({"delay": 2e-9})
    _emit(rows, on_row)
    return OptimizeResult(rows=rows, best=rows[0], refs={"delay": 2e-9}, waves=1,
                          simulated=4, cached=0, stopped="converged")


def test_the_result_cells_show_numbers_and_sort_numerically(qtbot, pdk, tmp_path):
    from PyQt6.QtCore import Qt

    def search(schedule, problem, *, cancel=None, progress=None, solve_fn=None,
               on_wave=None, on_row=None, refs=None):
        tech = schedule.tech
        base = problem.base_route(tech.cfg, tech.catalog, tech.stack)
        rows = [a_row(replace(base, drive=16, length_um=1000.0), delay=1e-9, energy=1e-12,
                      n_stages=12),
                a_row(replace(base, drive=2, length_um=2000.0), delay=2e-9, energy=2e-12,
                      n_stages=3)]
        if refs is not None:
            refs.update({"delay": 2e-9})
        _emit(rows, on_row)
        return OptimizeResult(rows=rows, best=rows[0], refs={"delay": 2e-9}, waves=1,
                              simulated=2, cached=0, stopped="converged")

    w = MainWindow(fake_tech(pdk, tmp_path), solve_fn=make_fake, debounce_ms=0,
                   optimize_search_fn=search)
    qtbot.addWidget(keep_alive(w))
    w.main_tabs.setCurrentIndex(2)
    tab = w.optimize_tab
    tab._set_free("drive", True)
    tab.run_button.click()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    assert tab.results.rowCount() == 2
    drive_column = _column(tab, "Drive")
    stages_column = _column(tab, "Stages")
    drives = [tab.results.item(r, drive_column).text() for r in range(2)]
    stages = [tab.results.item(r, stages_column).text() for r in range(2)]
    assert all(d.strip().isdigit() for d in drives), f"Drive cells are {drives!r}"
    assert all(s.strip().isdigit() for s in stages), f"Stage cells are {stages!r}"
    tab.results.sortItems(drive_column, Qt.SortOrder.AscendingOrder)
    assert [int(tab.results.item(r, drive_column).text()) for r in range(2)] == [2, 16]
    tab.results.sortItems(stages_column, Qt.SortOrder.AscendingOrder)
    assert [int(tab.results.item(r, stages_column).text()) for r in range(2)] == [3, 12]
    # Every cell still carries the candidate it displays, whatever the sort.
    for r in range(2):
        shown = tab.results.item(r, stages_column)
        assert shown.data(Qt.ItemDataRole.UserRole).n_stages == int(shown.text())


def test_the_table_ranks_candidates_by_score_best_first(qtbot, pdk, tmp_path):
    tab = a_window(qtbot, pdk, tmp_path, interleaved_search)
    assert tab.results.horizontalHeaderItem(0).text() == "Rank"
    ranks = {}
    for r in range(tab.results.rowCount()):
        item = tab.results.item(r, 0)
        if item.text():
            ranks[item.data(Qt.ItemDataRole.UserRole).identity] = int(item.text())
    assert ranks[tab.result.best.identity] == 1
    assert sorted(ranks.values()) == list(range(1, len(ranks) + 1))


def test_every_dot_is_bound_to_its_own_candidate(qtbot, pdk, tmp_path):
    tab = a_window(qtbot, pdk, tmp_path, interleaved_search)
    scene = tab.plot.scene
    assert len(scene.items) == len(scene.keys) == len(scene.xs) == len(scene.ys) == 4
    for view, key, x, y in zip(scene.items, scene.keys, scene.xs, scene.ys, strict=True):
        # Hover, click and selection resolve to the exact candidate that was plotted.
        assert key == view.identity
        assert x == pytest.approx(view.delay_late_s * 1e9)
        assert y == pytest.approx(view.energy_cycle_j * 1e12)
    assert len(set(scene.keys)) == 4
    # The best mark is bound to exactly the winner.
    assert scene.items[scene.best].identity == tab.result.best.identity


def test_the_scatter_uses_pj_for_the_energy_axis(qtbot, pdk, tmp_path):
    tab = a_window(qtbot, pdk, tmp_path, interleaved_search)
    scene = tab.plot.scene
    assert "pJ" in scene.y_label
    assert "(ns)" in scene.x_label
    assert 1.0 in [pytest.approx(y) for y in scene.ys], "1e-12 J must plot at 1 pJ"


# --- Task 12: the Optimize tab from setup through applying a result ------------


def test_run_and_cancel_stay_visible_at_a_short_window(win, qtbot):
    win.resize(1000, 650)
    win.show()
    win.main_tabs.setCurrentIndex(2)
    tab = win.optimize_tab
    qtbot.waitUntil(lambda: tab.run_button.isVisible(), timeout=2000)
    # Run and the status line are pinned outside the scrolling settings, and
    # Cancel is the window footer, so a short window cannot hide them.
    for widget in (tab.run_button, tab.progress_label):
        assert widget.isVisibleTo(tab)
        top_left = widget.mapTo(tab, QPoint(0, 0))
        bottom_right = top_left + QPoint(widget.width(), widget.height())
        assert tab.rect().contains(top_left), f"{widget.text()} starts off-screen"
        assert (bottom_right.x() <= tab.width()
                and bottom_right.y() <= tab.height()), f"{widget.text()} ends off-screen"
    assert not tab.settings_scroll.isAncestorOf(tab.run_button)
    assert not win.main_tabs.isAncestorOf(win.cancel_button)


def test_delay_is_the_default_weight_and_every_term_is_visible(win):
    win.main_tabs.setCurrentIndex(2)
    tab = win.optimize_tab
    assert tab.problem().weights == {
        "delay": 1.0, "window": 0.0, "energy": 0.0, "area": 0.0,
        "um_per_bit": 0.0, "worst_tran": 0.0,
        "ir_drop": 0.0, "tracks_per_bit": 0.0,
    }
    # Only the default active criterion starts visible; picking others shows them.
    assert tab.weight_delay._name_label.isVisibleTo(tab)
    assert tab.weight_delay.track.isVisibleTo(tab)
    for metric, slider in tab.weight_sliders.items():
        if metric != "delay":
            assert not slider._name_label.isVisibleTo(tab)
    tab.weight_delay.setText("0")
    tab.weight_energy.setText("0.75")
    tab.weight_um_per_bit.setText("0.5")
    tab.weight_worst_tran.setText("0.25")
    assert tab.problem().weights == {
        "delay": 0.0, "window": 0.0, "energy": 0.75, "area": 0.0,
        "um_per_bit": 0.5, "worst_tran": 0.25,
        "ir_drop": 0.0, "tracks_per_bit": 0.0,
    }
    # Every search setting is visible; there is no tuning drawer.
    for widget in (tab.jobs, tab.max_minutes):
        assert widget.isVisibleTo(tab)
    assert not hasattr(tab, "tuning_button") and not hasattr(tab, "search_box")


def test_every_knob_offers_locked_search_and_list_range_editors(win):
    win.main_tabs.setCurrentIndex(2)
    tab = win.optimize_tab
    width = tab.knobs["width_factor"]
    assert [width.mode.itemText(i) for i in range(width.mode.count())] == \
        ["Locked", "Search"]
    width.set_mode("Search")
    assert [width.kind.itemText(i) for i in range(width.kind.count())] == \
        ["Range", "List"]
    assert not width.range_box.isHidden() and width.values.isHidden()
    width.lo.setText("1")
    width.hi.setText("3")
    width.step.setText("0.5")
    assert tab.problem().free["width_factor"] == KnobRange(1.0, 3.0, 0.5)
    width.set_kind("List")
    assert width.range_box.isHidden() is True and width.values.isHidden() is False
    width.values.setText("1.25, 2.5")
    assert tab.problem().free["width_factor"] == (1.25, 2.5)
    # A categorical knob has a box of choices instead, and every tick is "all".
    layer = tab.knobs["layer"]
    layer.set_mode("Search")
    assert layer.kind.isHidden() and layer.values.isHidden()
    assert not layer.choices.isHidden()
    assert tab.problem().free["layer"] == "all"


def test_apply_selected_uses_the_sorted_selected_row(win, qtbot):
    tab = win.optimize_tab
    win.main_tabs.setCurrentIndex(2)
    tab.run_button.click()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    tab.results.sortItems(_column(tab, "Base delay (ns)"), Qt.SortOrder.DescendingOrder)
    tab.results.setCurrentCell(0, 0)
    chosen = tab.results.item(0, 0).data(Qt.ItemDataRole.UserRole)
    tab.apply_selected_button.click()
    assert win.main_tabs.currentIndex() == 0
    assert win.route() == chosen.route
    assert win.max_tran_ns() == chosen.max_tran_ns


def test_apply_selected_uses_the_current_selected_row(win, qtbot):
    tab = win.optimize_tab
    win.main_tabs.setCurrentIndex(2)
    tab.below_combo.setCurrentText("one_below")
    tab.above_combo.setCurrentText("one_above")
    tab.run_button.click()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    tab.results.setCurrentCell(0, 0)
    tab.results.setCurrentCell(1, 0, QItemSelectionModel.SelectionFlag.Select)
    chosen = tab.results.item(1, 0).data(Qt.ItemDataRole.UserRole)
    assert tab.selected_candidate().identity == chosen.identity
    tab.apply_selected_button.click()
    assert win.route() == chosen.route
    assert win.max_tran_ns() == chosen.max_tran_ns


def test_plot_choices_keep_the_selected_candidate_ring(win, qtbot):
    tab = win.optimize_tab
    win.main_tabs.setCurrentIndex(2)
    tab.run_button.click()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    tab.results.setCurrentCell(0, 0)
    chosen = tab.results.item(0, 0).data(Qt.ItemDataRole.UserRole)
    tab.color_combo.setCurrentIndex(tab.color_combo.findData("Area (µm²)"))
    assert tab.plot.selected_point() is not None
    tab.x_combo.setCurrentIndex(tab.x_combo.findData("Area (µm²)"))
    x, y = tab.plot.selected_point()
    assert x == chosen.area_um2
    assert y == pytest.approx(chosen.energy_cycle_j * 1e12)


def test_objective_plot_keeps_feasible_rows_while_scores_are_pending(qtbot, pdk, tmp_path):
    release = threading.Event()

    def delayed_reference(schedule, problem, *, on_row, refs, **kwargs):
        tech = schedule.tech
        base = problem.base_route(tech.cfg, tech.catalog, tech.stack)
        row = a_row(base)
        on_row(row)
        release.wait(5)
        refs["delay"] = 2e-9
        return OptimizeResult([row], row, refs, 1, 0, 0, "converged")

    w = MainWindow(fake_tech(pdk, tmp_path), solve_fn=make_fake, debounce_ms=0,
                   optimize_search_fn=delayed_reference)
    qtbot.addWidget(keep_alive(w))
    w.main_tabs.setCurrentIndex(2)
    tab = w.optimize_tab
    tab.color_combo.setCurrentIndex(tab.color_combo.findData("Objective"))
    tab.run_button.click()
    try:
        qtbot.waitUntil(lambda: tab.results.rowCount() == 1, timeout=5000)
        assert tab.running and tab.views[0].score is None
        assert tab.views[0] in tab.plotted()
        # The dot is drawn, but no scale explains a colour nobody has yet.
        assert tab.plot.scene.colour_key is None
    finally:
        release.set()

    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    assert tab.views[0].score == 1.0
    assert isinstance(tab.plot.scene.colour_key, HeatKey)


def test_failed_rows_expose_their_reason_under_a_filter(qtbot, pdk, tmp_path):
    def search(schedule, problem, *, cancel=None, progress=None, solve_fn=None,
               on_wave=None, on_row=None, refs=None):
        tech = schedule.tech
        base = problem.base_route(tech.cfg, tech.catalog, tech.stack)
        good = a_row(replace(base, length_um=1000.0), delay=2e-9, energy=2e-12)
        failed = CandidateRow(route=replace(base, length_um=3000.0),
                              status="cannot_meet", max_tran_ns=problem.max_tran_ns,
                              n_stages=None, reason="no stage count met the limit",
                              wave=1)
        rows = [good, failed]
        if refs is not None:
            refs.update({"delay": 2e-9})
        _emit(rows, on_row)
        return OptimizeResult(rows=rows, best=good, refs={"delay": 2e-9}, waves=1,
                              simulated=2, cached=0, stopped="converged")

    w = MainWindow(fake_tech(pdk, tmp_path), solve_fn=make_fake, debounce_ms=0,
                   optimize_search_fn=search)
    qtbot.addWidget(keep_alive(w))
    w.main_tabs.setCurrentIndex(2)
    tab = w.optimize_tab
    tab.run_button.click()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    labels = [tab.filter_combo.itemText(i) for i in range(tab.filter_combo.count())]
    assert labels == ["Feasible", "Failed", "All"]
    assert tab.results.rowCount() == 1
    # Feasible cells carry full-text tooltips so narrowed columns remain readable.
    feasible_item = tab.results.item(0, 0)
    assert feasible_item is not None
    assert feasible_item.text() in feasible_item.toolTip()
    tab.filter_combo.setCurrentText("Failed")
    assert tab.results.rowCount() == 1
    failed_item = tab.results.item(0, 0)
    assert failed_item is not None
    assert failed_item.text() in failed_item.toolTip()
    assert "no stage count met" in failed_item.toolTip()
    tab.filter_combo.setCurrentText("All")
    assert tab.results.rowCount() == 2


def test_a_new_wave_keeps_the_selected_candidate(qtbot, pdk, tmp_path):
    first_wave, release = threading.Event(), threading.Event()

    def search(schedule, problem, *, cancel=None, progress=None, solve_fn=None,
               on_wave=None, on_row=None, refs=None):
        tech = schedule.tech
        base = problem.base_route(tech.cfg, tech.catalog, tech.stack)
        rows1 = [a_row(replace(base, length_um=1000.0), delay=1.0e-9),
                 a_row(replace(base, length_um=2000.0), delay=3.0e-9)]
        rows2 = [a_row(replace(base, length_um=3000.0), delay=1.5e-9),
                 a_row(replace(base, length_um=4000.0), delay=2.5e-9)]
        if refs is not None:
            refs.update({"delay": 2e-9})
        _emit(rows1, on_row)
        first_wave.set()
        release.wait(5)
        _emit(rows2, on_row)
        return OptimizeResult(rows=rows1 + rows2, best=rows2[0], refs={"delay": 2e-9},
                              waves=2, simulated=4, cached=0, stopped="converged")

    w = MainWindow(fake_tech(pdk, tmp_path), solve_fn=make_fake, debounce_ms=0,
                   optimize_search_fn=search)
    qtbot.addWidget(keep_alive(w))
    w.main_tabs.setCurrentIndex(2)
    tab = w.optimize_tab
    tab.run_button.click()
    qtbot.waitUntil(lambda: tab.results.rowCount() == 2, timeout=5000)
    tab.results.setCurrentCell(1, 0)
    selected = tab.selected_candidate()
    assert selected is not None
    release.set()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    assert tab.results.rowCount() == 4
    # The newer batch may re-sort the table, but it never moves the user's
    # selection to another design.
    assert tab.selected_candidate().identity == selected.identity


def test_waves_are_coalesced_and_the_ui_stays_responsive(qtbot, pdk, tmp_path, monkeypatch):
    release = threading.Event()
    total = 200

    def search(schedule, problem, *, cancel=None, progress=None, solve_fn=None,
               on_wave=None, on_row=None, refs=None):
        tech = schedule.tech
        base = problem.base_route(tech.cfg, tech.catalog, tech.stack)
        rows = []
        for wave in range(40):
            batch = [a_row(replace(base, length_um=1000.0 + wave * 10 + i),
                           delay=1.0e-9 + wave * 1e-12, energy=1.0e-12 + i * 1e-15)
                     for i in range(5)]
            rows.extend(batch)
            if refs is not None:
                refs.update({"delay": 2e-9})
            _emit(batch, on_row)
        release.wait(5)
        return OptimizeResult(rows=rows, best=rows[0], refs={"delay": 2e-9}, waves=40,
                              simulated=total, cached=0, stopped="converged")

    w = MainWindow(fake_tech(pdk, tmp_path), solve_fn=make_fake, debounce_ms=0,
                   optimize_search_fn=search)
    qtbot.addWidget(keep_alive(w))
    w.main_tabs.setCurrentIndex(2)
    tab = w.optimize_tab
    fills = []
    original = tab._fill_table

    def counting(views):
        fills.append(len(views))
        original(views)

    monkeypatch.setattr(tab, "_fill_table", counting)
    ticks = []
    timer = QTimer()
    timer.setInterval(1)
    timer.timeout.connect(lambda: ticks.append(1))
    timer.start()
    started = time.monotonic()
    tab.run_button.click()
    qtbot.waitUntil(lambda: tab.results.rowCount() == total, timeout=10000)
    elapsed = time.monotonic() - started
    assert ticks, "the event loop never handled anything while waves arrived"
    # Forty waves must not mean forty table rebuilds and forty redraws.
    assert 1 <= len(fills) <= 8, f"{len(fills)} fills for 40 waves"
    assert elapsed < 10, f"a 200-candidate view took {elapsed:.1f}s to update"
    release.set()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    assert tab.results.rowCount() == total
    assert len(fills) <= 10
    timer.stop()


def test_editing_the_draft_keeps_the_accepted_run(win, qtbot):
    tab = win.optimize_tab
    win.main_tabs.setCurrentIndex(2)
    tab.run_button.click()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    accepted = tab.run_problem
    views = list(tab.views)
    summary = tab.summary_label.text()
    tab.weight_delay.setText("0")
    tab.weight_energy.setText("0.75")
    tab.knobs["width_factor"].set_mode("Search")
    # The shown result still belongs to the run that produced it.
    assert tab.run_problem is accepted
    assert tab.views == views
    assert tab.summary_label.text() == summary
    assert tab.problem().weights["energy"] == 0.75


def test_the_best_summary_shows_units_without_a_base_delta(win, qtbot):
    tab = win.optimize_tab
    win.main_tabs.setCurrentIndex(2)
    tab.run_button.click()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    text = tab.summary_label.text()
    assert "Late variation delay" in text and "ps" in text
    assert "Window" in text
    assert "Energy" in text and "Area" in text
    assert "vs base" not in text and "%" not in text


def test_selecting_a_row_highlights_that_candidate_on_the_plot(win, qtbot):
    tab = win.optimize_tab
    win.main_tabs.setCurrentIndex(2)
    tab.run_button.click()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    tab.results.setCurrentCell(0, 0)
    chosen = tab.selected_candidate()
    x, y = tab.plot.selected_point()
    assert x == pytest.approx(chosen.delay_worst_s * 1e9)
    assert y == pytest.approx(chosen.energy_cycle_j * 1e12)
    tab.results.setCurrentCell(1, 0)
    other = tab.selected_candidate()
    assert other.identity != chosen.identity
    x, y = tab.plot.selected_point()
    assert x == pytest.approx(other.delay_worst_s * 1e9)
    assert y == pytest.approx(other.energy_cycle_j * 1e12)


def _plot_window(qtbot, pdk, tmp_path, free=()):
    """A window whose run frees layer, so the table offers a categorical column."""
    def search(schedule, problem, *, cancel=None, progress=None, solve_fn=None,
               on_wave=None, on_row=None, refs=None):
        tech = schedule.tech
        base = problem.base_route(tech.cfg, tech.catalog, tech.stack)
        rows = [a_row(apply_knob(problem, tech.stack, base, layer="Metal1"),
                      delay=1e-9, energy=2e-12, area=50.0, n_stages=3),
                a_row(apply_knob(problem, tech.stack, base, layer="Metal3"),
                      delay=3e-9, energy=4e-12, area=150.0, n_stages=6)]
        if refs is not None:
            refs.update({"delay": 2e-9})
        _emit(rows, on_row)
        return OptimizeResult(rows=rows, best=rows[0], refs={"delay": 2e-9}, waves=1,
                              simulated=2, cached=0, stopped="converged")

    w = MainWindow(fake_tech(pdk, tmp_path), solve_fn=make_fake, debounce_ms=0,
                   optimize_search_fn=search)
    qtbot.addWidget(keep_alive(w))
    w.main_tabs.setCurrentIndex(2)
    tab = w.optimize_tab
    tab.below_combo.setCurrentText("one_below")
    tab.above_combo.setCurrentText("one_above")
    tab._set_free("layer", True)
    for knob in free:
        tab._set_free(knob, True)
    tab.run_button.click()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    return tab


def test_the_axes_offer_every_numeric_table_column(qtbot, pdk, tmp_path):
    tab = _plot_window(qtbot, pdk, tmp_path)
    options = {tab.x_combo.itemText(i) for i in range(tab.x_combo.count())}
    assert {"Stages", "Base delay (ns)", "Late variation delay (ns)", "Window (ps)", "Early sigma (ps)",
            "Late sigma (ps)", "Delay / length (ps/mm)", "Energy (pJ)", "Area (µm²)", "Objective",
            "Routing layer"} <= options

    tab.x_combo.setCurrentText("Delay / length (ps/mm)")
    tab.y_combo.setCurrentText("Area (µm²)")
    scene = tab.plot.scene
    assert scene.x_label == "Delay / length (ps/mm)"
    assert scene.y_label == "Area (µm²)"
    view = tab.views[0]
    assert view.delay_late_s / view.route.length_um * 1e15 in [
        pytest.approx(x) for x in scene.xs]


def test_categorical_axes_layer_and_vth_ordering_and_reverse(qtbot, pdk, tmp_path):
    tab = _plot_window(qtbot, pdk, tmp_path)
    # Routing layer on X: ordered strictly by tech LEF stack order, disables log_x, no front.
    tab.x_combo.setCurrentText("Routing layer")
    tab.y_combo.setCurrentText("Energy (pJ)")
    scene = tab.plot.scene
    assert scene.x_categories
    lef_order = list(tab.tech.stack.names())
    assert list(scene.x_categories) == [lyr for lyr in lef_order if lyr in scene.x_categories]
    assert not tab.log_x.isEnabled()
    assert tab.log_y.isEnabled()
    assert scene.front == ()
    assert tab.plot.fitted_range()[0] == (-0.5, max(0.5, len(scene.x_categories) - 0.5))

    # Reverse X and Y invert the ViewBox and persist in optimize.toml + GUI state.
    assert not tab.plot.vb.xInverted()
    assert not tab.plot.vb.yInverted()
    tab.reverse_x.setChecked(True)
    tab.reverse_y.setChecked(True)
    assert tab.plot.vb.xInverted()
    assert tab.plot.vb.yInverted()

    saved = tmp_path / "rev.optimize.toml"
    tab.save_to(saved)
    text = saved.read_text()
    assert "reverse_x = true" in text and "reverse_y = true" in text

    state = tab.capture_state()
    assert state["ui"]["plot"]["reverse_x"] is True
    assert state["ui"]["plot"]["reverse_y"] is True

    tab.reverse_x.setChecked(False)
    tab.reverse_y.setChecked(False)
    tab.load_from(saved)
    assert tab.reverse_x.isChecked() and tab.reverse_y.isChecked()
    assert tab.plot.vb.xInverted() and tab.plot.vb.yInverted()


def test_colour_by_a_category_gives_a_legend(qtbot, pdk, tmp_path):
    tab = _plot_window(qtbot, pdk, tmp_path)
    assert "Routing layer" in [tab.color_combo.itemText(i) for i in range(tab.color_combo.count())]
    tab.color_combo.setCurrentText("Routing layer")
    key = tab.plot.scene.colour_key
    assert isinstance(key, CategoryKey) and key.title == "Routing layer"
    assert sorted(label for label, _colour in key.entries) == ["Metal1", "Metal3"]
    assert tab.plot.key.texts()[:3] == ["Routing layer", "Metal1", "Metal3"]


def test_colour_by_a_float_gives_a_heat_scale(qtbot, pdk, tmp_path):
    tab = _plot_window(qtbot, pdk, tmp_path)
    tab.color_combo.setCurrentText("Energy (pJ)")
    key = tab.plot.scene.colour_key
    # A colour bar, not a categorical legend.
    assert isinstance(key, HeatKey) and key.title == "Energy (pJ)"
    assert (key.low, key.high) == pytest.approx((2.0, 4.0))
    assert tab.plot.key.texts()[0] == "Energy (pJ)"


def test_a_finished_run_shows_its_final_points(qtbot, pdk, tmp_path):
    def search(schedule, problem, *, cancel=None, progress=None, solve_fn=None,
               on_wave=None, on_row=None, refs=None):
        tech = schedule.tech
        base = problem.base_route(tech.cfg, tech.catalog, tech.stack)
        row = a_row(base)
        if refs is not None:
            refs.update({"delay": 2e-9})
        _emit([row], on_row)
        return OptimizeResult(rows=[row], best=row, refs={"delay": 2e-9}, waves=1,
                              simulated=1, cached=0, stopped="converged")

    tab = a_window(qtbot, pdk, tmp_path, search)
    assert len(tab.plot.scene.items) == 1
    assert len(tab.plot._dots.data) == 1
    assert tab.plot.scene.best == 0


def test_fit_leaves_five_percent_headroom_above_and_right(qtbot, pdk, tmp_path):
    tab = _plot_window(qtbot, pdk, tmp_path)  # delays 1 and 3 ns, areas 50 and 150
    (x0, x1), (y0, _y1) = tab.plot.view_range()
    assert x0 == 0 and y0 == 0
    # Data max 3 ns -> fitted axis 3.15 ns; a 4.0 max would become 4.2.
    assert x1 == pytest.approx(3.15, rel=0.01)


# --- executor policy at the GUI entry points -----------------------------------


def test_a_gui_optimize_run_inherits_the_study_executor(qtbot, pdk, tmp_path):
    from longhaul.config import LsfSettings
    from longhaul.pilot import PilotExecutor
    from longhaul.optimize import search as real_search
    from longhaul.optimize_spec import load_problem

    tech = fake_tech(pdk, tmp_path)
    tech.cfg = replace(tech.cfg, execution_lsf=LsfSettings(
        enabled=True, queue="example-batch", project=None,
        max_jobs=2, memory_mb=64,
        timeout_s=10.0))
    seen = []

    def fake_solve(tech_, route, limit, cancel=None, batch=None, ledger=None,
                   executor=None, progress=None):
        seen.append(executor)
        return canned_result(route, limit)

    def wrapped(schedule, problem, **kwargs):
        # The tab's own search path, with simulation faked: selection is real.
        return real_search(schedule, problem, solve_fn=fake_solve, **kwargs)

    w = MainWindow(tech, solve_fn=make_fake, debounce_ms=0,
                   optimize_search_fn=wrapped)
    qtbot.addWidget(keep_alive(w))
    qtbot.waitUntil(lambda: not w.jobs.busy, timeout=5000)
    tab = w.optimize_tab
    tab.set_problem(replace(load_problem(SHIPPED_PROBLEM), jobs=2))
    tab.run_button.click()
    qtbot.waitUntil(lambda: not tab.running, timeout=10000)
    assert seen and all(isinstance(executor, PilotExecutor) for executor in seen)


def test_an_optimize_run_forwards_the_sigma_override(qtbot, pdk, tmp_path):
    seen = []

    def search(schedule, problem, *, cancel=None, progress=None, solve_fn=None,
               on_wave=None, on_row=None, refs=None, sigma=None):
        seen.append(sigma)
        return OptimizeResult(rows=[], best=None, refs={}, waves=0, simulated=0,
                              cached=0, stopped="converged")

    w = MainWindow(fake_tech(pdk, tmp_path), solve_fn=make_fake, debounce_ms=0,
                   optimize_search_fn=search)
    qtbot.addWidget(keep_alive(w))
    w.main_tabs.setCurrentIndex(2)
    w.optimize_tab.sigma_slider.setValue(1.0)
    w.optimize_tab.run_button.click()
    qtbot.waitUntil(lambda: not w.optimize_tab.running, timeout=5000)
    assert seen == [1.0]


def test_sigma_is_not_an_optimizer_knob(win):
    win.main_tabs.setCurrentIndex(2)
    assert "sigma" not in win.optimize_tab.knobs


def test_hover_base_delay_and_delay_per_mm_match_their_definitions(win):
    from longhaul.gui.optimize_tab import _delay_per_mm, hover_card
    from longhaul.optimize import CandidateRow, scored_view

    win.optimize_tab.copy_from_main()
    problem = win.optimize_tab.problem()
    # Fall has lower nominal (900 ps) than rise (1000 ps), but is late-critical (1020 ps).
    row = CandidateRow(
        route=replace(win.route(), length_um=2000.0), status="met", n_stages=3,
        max_tran_ns=0.5, delay_worst_s=1.0e-9, delay_base_s=0.9e-9,
        delay_late_s=1.02e-9, window_s=0.15e-9, sigma_early_s=0.01e-9,
        sigma_late_s=0.04e-9, energy_cycle_j=1e-12, area_um2=50.0)
    view = scored_view(problem, [row], {"delay": 1.02e-9})[0]
    text = hover_card(view, problem, True).text()
    assert "Base delay 900 ps" in text
    assert "Late variation delay 1.02 ns" in text
    assert "Delay / length 510.0 ps/mm" in text
    assert _delay_per_mm(view) == pytest.approx(1.02e-9 / 2000.0 * 1e15)


def test_every_fixed_parameter_is_editable_in_one_place(win):
    win.main_tabs.setCurrentIndex(2)
    tab = win.optimize_tab
    assert tab.fixed_content.isVisibleTo(tab)
    tab.knobs["spacing_factor"].set_locked(2.0)
    tab.via_slider.setValue("2")
    tab.supply_slider.setValue(10.0)
    tab.below_scale_slider.setValue(1.5)
    tab.above_scale_slider.setValue(1.5)
    tab.sigma_slider.setValue(1.5)
    tab.predriver_combo.setCurrentText("sg13cmos5l_inv_2")
    problem = tab.problem()
    assert problem.locked["spacing_factor"] == 2.0
    assert problem.locked["via_cuts"] == 2
    assert problem.locked["supply_pin_ohms"] == 10.0
    assert problem.locked["below_scale"] == 1.5
    assert problem.locked["above_scale"] == 1.5
    assert problem.sigma == 1.5
    assert problem.locked["predriver"] == "sg13cmos5l_inv_2"
    # Import remains the explicit way to replace the whole snapshot.
    tab.knobs["spacing_factor"].set_locked(1.0)
    tab.copy_from_main()
    assert tab.problem().locked["spacing_factor"] == win.route().spacing_factor


# --- the scatter: selection both ways, the filter, the front, log axes ----------


def _window_with(qtbot, pdk, tmp_path, search, free=()):
    """A window whose run, with `free` knobs searched, returns `search`'s rows."""
    w = MainWindow(fake_tech(pdk, tmp_path), solve_fn=make_fake, debounce_ms=0,
                   optimize_search_fn=search)
    qtbot.addWidget(keep_alive(w))
    w.main_tabs.setCurrentIndex(2)
    tab = w.optimize_tab
    for knob in free:
        tab._set_free(knob, True)
    tab.run_button.click()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    return tab


def test_clicking_a_dot_selects_its_row(qtbot, pdk, tmp_path):
    tab = a_window(qtbot, pdk, tmp_path, interleaved_search)
    view = _shown_plot(tab, qtbot)
    for index in (2, 0):
        plot_click(view, view.scene_position(index))
        chosen = view.scene.items[index]
        assert tab.selected_candidate().identity == chosen.identity
        # ...and the ring marks the dot that was clicked.
        assert view.selected_point() == (view.scene.xs[index], view.scene.ys[index])
    assert tab.apply_selected_button.isEnabled()


def test_the_plot_follows_the_show_filter(qtbot, pdk, tmp_path):
    def search(schedule, problem, *, cancel=None, progress=None, solve_fn=None,
               on_wave=None, on_row=None, refs=None):
        tech = schedule.tech
        base = problem.base_route(tech.cfg, tech.catalog, tech.stack)
        rows = [a_row(replace(base, length_um=1000.0)),
                CandidateRow(route=replace(base, length_um=2000.0), status="cannot_meet",
                             max_tran_ns=problem.max_tran_ns, reason="no stage count met",
                             wave=1)]
        if refs is not None:
            refs.update({"delay": 2e-9})
        _emit(rows, on_row)
        return OptimizeResult(rows=rows, best=rows[0], refs={"delay": 2e-9}, waves=1,
                              simulated=2, cached=0, stopped="converged")

    tab = a_window(qtbot, pdk, tmp_path, search)
    assert len(tab.plot.scene.items) == 1
    tab.filter_combo.setCurrentText("Failed")
    # Every dot has a row to select, so a filter that hides the rows hides the dots.
    assert tab.plot.scene.items == ()
    assert tab.plot.scene.message == "no feasible candidate under this Show filter"
    tab.filter_combo.setCurrentText("All")
    assert len(tab.plot.scene.items) == 1


def test_two_measurement_axes_draw_their_front_and_a_count_does_not(qtbot, pdk, tmp_path):
    tab = a_window(qtbot, pdk, tmp_path, interleaved_search)
    scene = tab.plot.scene  # late delay vs energy: (1000, 1) and (1500, 1.5) ...
    front = [(scene.xs[i], scene.ys[i]) for i in scene.front]
    assert front == [(pytest.approx(1.0), pytest.approx(1.0))]
    assert "front of these two axes" in tab.plot.key.texts()
    tab.x_combo.setCurrentText("Stages")  # a count is not something to minimize
    assert tab.plot.scene.front == ()
    assert "front of these two axes" not in tab.plot.key.texts()


def test_a_log_axis_leaves_out_values_at_or_below_zero(qtbot, pdk, tmp_path):
    def search(schedule, problem, *, cancel=None, progress=None, solve_fn=None,
               on_wave=None, on_row=None, refs=None):
        tech = schedule.tech
        base = problem.base_route(tech.cfg, tech.catalog, tech.stack)
        rows = [replace(a_row(replace(base, length_um=1000.0 + i)), window_s=w)
                for i, w in enumerate((0.0, 1e-11, 1e-10))]
        if refs is not None:
            refs.update({"delay": 2e-9})
        _emit(rows, on_row)
        return OptimizeResult(rows=rows, best=rows[0], refs={"delay": 2e-9}, waves=1,
                              simulated=3, cached=0, stopped="converged")

    tab = a_window(qtbot, pdk, tmp_path, search)
    tab.x_combo.setCurrentText("Window (ps)")
    assert len(tab.plot.scene.items) == 3
    tab.log_x.setChecked(True)
    scene = tab.plot.scene
    assert scene.log_x and len(scene.items) == 2 and scene.hidden == 1
    assert any("not on the log axis" in text for text in tab.plot.key.texts())
    tab.log_x.setChecked(False)
    assert len(tab.plot.scene.items) == 3 and tab.plot.scene.hidden == 0


def test_size_by_a_missing_value_draws_the_smallest_dot(qtbot, pdk, tmp_path):
    def search(schedule, problem, *, cancel=None, progress=None, solve_fn=None,
               on_wave=None, on_row=None, refs=None):
        tech = schedule.tech
        base = problem.base_route(tech.cfg, tech.catalog, tech.stack)
        rows = [replace(a_row(replace(base, length_um=1000.0)), window_s=None),
                replace(a_row(replace(base, length_um=2000.0)), window_s=2e-10)]
        if refs is not None:
            refs.update({"delay": 2e-9})
        _emit(rows, on_row)
        return OptimizeResult(rows=rows, best=rows[0], refs={"delay": 2e-9}, waves=1,
                              simulated=2, cached=0, stopped="converged")

    tab = a_window(qtbot, pdk, tmp_path, search)
    tab.size_combo.setCurrentIndex(tab.size_combo.findData("Window (ps)"))
    scene = tab.plot.scene
    sizes = {v.window_s: size for v, size in zip(scene.items, scene.sizes, strict=True)}
    assert sizes == {None: DOT_MIN_PX, 2e-10: pytest.approx(DOT_MAX_PX)}


def test_a_numeric_colour_with_more_values_than_the_palette_becomes_a_scale():
    from longhaul.gui.optimize_tab import _colour_points, _Column
    from longhaul.gui.theme import PLOT_STYLE

    drive = _Column("Drive", lambda v: str(v), plot=lambda v: v)
    few = list(range(len(PLOT_STYLE.series)))
    many = list(range(len(PLOT_STYLE.series) + 1))
    assert isinstance(_colour_points(drive, few)[1], CategoryKey)
    assert isinstance(_colour_points(drive, many)[1], HeatKey)


def test_the_results_table_fills_a_large_run_quickly(qtbot, pdk, tmp_path):
    from PyQt6.QtWidgets import QHeaderView

    def search(schedule, problem, *, cancel=None, progress=None, solve_fn=None,
               on_wave=None, on_row=None, refs=None):
        tech = schedule.tech
        base = problem.base_route(tech.cfg, tech.catalog, tech.stack)
        rows = [a_row(replace(base, length_um=1000.0 + i), delay=(1 + i / 300) * 1e-9)
                for i in range(300)]
        if refs is not None:
            refs.update({"delay": 2e-9})
        _emit(rows, on_row)
        return OptimizeResult(rows=rows, best=rows[0], refs={"delay": 2e-9}, waves=1,
                              simulated=300, cached=0, stopped="converged")

    tab = a_window(qtbot, pdk, tmp_path, search)
    header = tab.results.horizontalHeader()
    # Resize-to-contents re-measured every row on every inserted cell: seconds per fill.
    assert header.sectionResizeMode(0) == QHeaderView.ResizeMode.Interactive
    started = time.monotonic()
    tab._fill_table(tab.views)
    assert time.monotonic() - started < 2.0
    assert tab.results.rowCount() == 300


def _ticked(row):
    """The values a list knob's choice box has ticked, in the box's order."""
    return [row.choices.item(i).data(Qt.ItemDataRole.UserRole)
            for i in range(row.choices.count())
            if row.choices.item(i).checkState() == Qt.CheckState.Checked]


def _tick(row, values):
    for i in range(row.choices.count()):
        item = row.choices.item(i)
        item.setCheckState(Qt.CheckState.Checked
                           if item.data(Qt.ItemDataRole.UserRole) in values
                           else Qt.CheckState.Unchecked)


@pytest.mark.parametrize("knob", ["vth", "family", "drive", "layer"])
def test_searching_a_list_knob_ticks_every_choice_the_first_time(win, knob):
    from longhaul.optimize_spec import knob_choices

    win.optimize_tab.copy_from_main()
    row = win.optimize_tab.knobs[knob]
    row.set_mode("Search")
    choices = knob_choices(win.optimize_tab.tech, knob)
    assert not row.choices.isHidden() and row.values.isHidden() and row.kind.isHidden()
    assert _ticked(row) == list(choices) and len(choices) >= 1
    assert win.optimize_tab.problem().free[knob] == "all"


def test_a_float_knob_has_no_choice_box(win):
    row = win.optimize_tab.knobs["width_factor"]
    row.set_mode("Search")
    assert row.choices.isHidden() and not row.range_box.isHidden()


def test_a_list_knob_keeps_its_ticks_through_locked_and_back(win):
    tab = win.optimize_tab
    tab.copy_from_main()
    drive = tab.knobs["drive"]
    drive.set_mode("Search")
    _tick(drive, {2, 4, 8})
    drive.set_mode("Locked")
    assert "drive" not in tab.problem().free
    drive.set_mode("Search")
    assert _ticked(drive) == [2, 4, 8]
    assert tab.problem().free["drive"] == (2, 4, 8)


def test_the_drive_knob_prototypes_a_padlock_toggle_and_locked_dropdown(win, qtbot):
    # Drive only, for now: a padlock toggle replaces the Locked/Search dropdown,
    # and the locked value is chosen from its drive values, greyed out while
    # the knob is unlocked (searching).
    from PyQt6.QtWidgets import QComboBox

    tab = win.optimize_tab
    with qtbot.waitExposed(win):
        win.show()
    win.main_tabs.setCurrentIndex(2)
    tab.copy_from_main()
    drive = tab.knobs["drive"]
    assert drive.lock_toggle is not None and drive.lock_toggle.isVisible()
    assert drive.mode.isHidden()
    assert isinstance(drive.locked, QComboBox)
    choices = [drive.locked.itemData(i) for i in range(drive.locked.count())]
    assert choices and drive.locked.currentData() in choices

    assert not drive.free()
    # Locked: the tick list stays put (no layout jump), just greyed out.
    assert drive.locked.isEnabled()
    assert drive.choices.isVisible() and not drive.choices.isEnabled()
    # The toggle is a square button left of the knob name, padlock filling it.
    name_label = next(label for label in drive.findChildren(QLabel)
                      if label.text() == "Drive")
    assert drive.lock_toggle.width() == drive.lock_toggle.height()
    assert drive.lock_toggle.x() < name_label.x()
    locked_image = drive.lock_toggle.icon().pixmap(32).toImage()
    drive.lock_toggle.click()
    assert drive.free()
    assert drive.locked.isHidden() and drive.searching.isVisible()
    assert drive.choices.isVisible()
    # Unlocking swaps the padlock image for the open one.
    assert drive.lock_toggle.icon().pixmap(32).toImage() != locked_image
    # The shackle's top must read against a dark button: light pixels up there.
    from longhaul.gui.optimize_tab import _padlock_icon

    for open_ in (False, True):
        top = _padlock_icon(open_).pixmap(48).toImage().pixelColor(24, 8)
        assert (top.red() + top.green() + top.blue()) / 3 > 160, (open_, top.getRgb())
    # Only the shackle changes with state; the body stays the same teal.
    body = {open_: _padlock_icon(open_).pixmap(48).toImage().pixelColor(17, 38)
            for open_ in (False, True)}
    assert body[False].getRgb() == body[True].getRgb(), body
    drive.lock_toggle.click()
    assert not drive.free()
    assert drive.locked.isEnabled()
    assert drive.choices.isVisible() and not drive.choices.isEnabled()

    drive.set_mode("Search")
    assert not drive.lock_toggle.isChecked()
    drive.set_locked(choices[-1])
    assert drive.lock_toggle.isChecked()
    assert tab.problem().locked["drive"] == choices[-1]

    # The padlock design is rolled out to every searchable knob: enumerated
    # knobs pick their locked value from a dropdown, numeric ones keep the
    # typed entry, greyed out (not hidden) while searching.
    from PyQt6.QtWidgets import QLineEdit

    for row in tab.knobs.values():
        assert row.lock_toggle is not None
        assert row.mode.isHidden()
    layer = tab.knobs["layer"]
    assert isinstance(layer.locked, QComboBox)
    assert layer.locked.currentData() in [layer.locked.itemData(i)
                                          for i in range(layer.locked.count())]
    width = tab.knobs["width_factor"]
    assert isinstance(width.locked, QLineEdit)
    width.set_locked(1.5)
    assert width.locked.isEnabled() and width.locked.isVisible()
    # Numeric search editors likewise stay visible-but-greyed while locked.
    assert width.range_box.isVisible() and not width.lo.isEnabled()
    width.set_mode("Search")
    assert width.lo.isEnabled()
    assert width.locked.isHidden() and width.searching.text() == "searching"
    assert tab.problem().free["width_factor"] is not None


def test_every_knob_is_separated_from_the_one_above(win, qtbot):
    # Each knob's tick list / editors run into the next row; every knob gets
    # air above it, not just Drive.
    from longhaul.optimize_spec import KNOBS

    with qtbot.waitExposed(win):
        win.show()
    win.main_tabs.setCurrentIndex(2)
    tab = win.optimize_tab
    rows = [tab.knobs[name] for name in KNOBS]
    qtbot.waitUntil(lambda: rows[1].y() > rows[0].y() + rows[0].height())
    for above, below in zip(rows, rows[1:]):
        assert below.y() - (above.y() + above.height()) >= 8, below.knob


def test_an_empty_run_label_takes_no_space_above_show(win, qtbot):
    # The freed space above the Show row must actually be freed: a run label
    # with nothing to say holds no line.
    with qtbot.waitExposed(win):
        win.show()
    win.main_tabs.setCurrentIndex(2)
    assert not win.optimize_tab.run_label.isVisible()


def test_the_width_unit_sits_beside_the_name_in_grey(win, qtbot):
    with qtbot.waitExposed(win):
        win.show()
    win.main_tabs.setCurrentIndex(2)
    row = win.optimize_tab.knobs["width_factor"]
    qtbot.waitUntil(lambda: row.locked.x() > 0)
    units = [label for label in row.findChildren(QLabel) if label.text() == "× min"]
    assert len(units) == 1  # factored out of the editors: one copy only
    name = next(label for label in row.findChildren(QLabel) if label.text() == "Width")
    assert name.x() < units[0].x() < row.locked.x()


def test_a_list_knob_with_nothing_ticked_is_refused(win):
    tab = win.optimize_tab
    tab.copy_from_main()
    layer = tab.knobs["layer"]
    layer.set_mode("Search")
    _tick(layer, set())
    with pytest.raises(PlanError, match="free.layer"):
        tab.problem()


def test_a_loaded_list_shows_as_ticks_and_saves_unchanged(win):
    tab = win.optimize_tab
    tab.copy_from_main()
    tab.knobs["drive"].set_mode("Search")
    loaded = replace(tab.problem(), free={"drive": (16, 1)})
    tab.set_problem(loaded)
    drive = tab.knobs["drive"]
    assert drive.free() and _ticked(drive) == [1, 16]
    assert tab.problem().free["drive"] == (16, 1)  # the file's own order
    drive.set_mode("Locked")
    drive.set_mode("Search")
    assert _ticked(drive) == [1, 16]
    _tick(drive, {1, 2, 16})
    assert tab.problem().free["drive"] == (1, 2, 16)


def test_loaded_search_grid_survives_first_show(win, qtbot):
    tab = win.optimize_tab
    tab.copy_from_main()
    original = tab.problem()
    free = {**original.free, "drive": (1, 4), "width_factor": KnobRange(2.0, 3.0, 0.5)}
    locked = {key: value for key, value in original.locked.items() if key not in free}
    chosen = replace(original, free=free, locked=locked)
    tab.set_problem(chosen)
    win.main_tabs.setCurrentWidget(tab)
    with qtbot.waitExposed(win):
        win.show()
    assert tab.problem().free == chosen.free


def test_a_list_knob_a_file_locked_still_starts_fully_ticked(win):
    tab = win.optimize_tab
    tab.copy_from_main()
    tab.set_problem(replace(tab.problem(), free={}))
    family = tab.knobs["family"]
    assert not family.free()
    family.set_mode("Search")
    assert tab.problem().free["family"] == "all"


# --- Phase 1: coalesced mailbox, adaptive pacing, immediate cancel ------------


def _burst_window(qtbot, pdk, tmp_path, captured, started, release):
    """A window whose search emits two rows, then blocks until released."""

    def search(schedule, problem, *, cancel=None, progress=None, solve_fn=None,
               on_wave=None, on_row=None, refs=None):
        tech = schedule.tech
        base = problem.base_route(tech.cfg, tech.catalog, tech.stack)
        moved = apply_knob(problem, tech.stack, base, layer="Metal3")
        rows = [a_row(base, max_tran_ns=problem.max_tran_ns),
                a_row(moved, delay=1.5e-9, max_tran_ns=problem.max_tran_ns)]
        captured["row"] = rows[0]
        _emit(rows, on_row)
        started.set()
        release.wait(5)
        stopped = "cancelled" if (cancel is not None and cancel.cancelled) else "converged"
        return OptimizeResult(rows=rows, best=rows[1], refs={"delay": 2e-9}, waves=1,
                              simulated=2, cached=0, stopped=stopped)

    w = MainWindow(fake_tech(pdk, tmp_path), solve_fn=make_fake, debounce_ms=0,
                   optimize_search_fn=search)
    qtbot.addWidget(keep_alive(w))
    w.main_tabs.setCurrentIndex(2)
    w.optimize_tab.run_button.click()
    qtbot.waitUntil(started.is_set, timeout=5000)
    qtbot.waitUntil(lambda: w.optimize_tab.results.rowCount() == 2, timeout=5000)
    return w


def test_worker_coalesces_a_burst_of_rows_into_one_updated(qtbot, pdk, tmp_path):
    captured, started, release = {}, threading.Event(), threading.Event()
    w = _burst_window(qtbot, pdk, tmp_path, captured, started, release)
    tab = w.optimize_tab
    worker = tab.worker
    assert worker is not None
    emissions = []
    worker.updated.connect(lambda: emissions.append(1))
    burst_row = replace(captured["row"], wave=3, simulated=1)
    for _ in range(50):
        worker.on_row(burst_row)
    qtbot.waitUntil(lambda: len(tab.rows) == 52, timeout=5000)
    # One producer notification for the whole burst: the row signal no longer
    # fires per row, and the tab drains them all in one batch.
    assert emissions == [1]
    assert tab._max_wave == 3
    assert tab._simulated_total == 50
    release.set()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    assert len(tab.rows) == 52


def test_a_slow_refresh_backs_off_the_refresh_pacing(qtbot, pdk, tmp_path):
    from longhaul.gui.optimize_tab import MAX_REFRESH_MS, REFRESH_MS

    captured, started, release = {}, threading.Event(), threading.Event()
    w = _burst_window(qtbot, pdk, tmp_path, captured, started, release)
    tab = w.optimize_tab
    worker = tab.worker
    assert worker is not None
    assert REFRESH_MS >= 120 and MAX_REFRESH_MS == 2000
    tab._last_refresh_ms = 400.0  # pretend the last rebuild took 400 ms
    worker.on_row(captured["row"])
    qtbot.waitUntil(lambda: len(tab.rows) == 3, timeout=5000)
    assert tab._refresh_timer.isActive()
    assert tab._refresh_timer.interval() == min(MAX_REFRESH_MS, max(REFRESH_MS, 1600))
    release.set()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)


def test_live_refresh_does_not_resize_columns(qtbot, pdk, tmp_path, monkeypatch):
    captured, started, release = {}, threading.Event(), threading.Event()
    w = _burst_window(qtbot, pdk, tmp_path, captured, started, release)
    tab = w.optimize_tab
    worker = tab.worker
    assert worker is not None
    resizes = []
    monkeypatch.setattr(type(tab.results), "resizeColumnsToContents",
                        lambda _self: resizes.append(1))
    worker.on_row(captured["row"])
    qtbot.waitUntil(lambda: tab.results.rowCount() == 3, timeout=5000)
    assert resizes == [], "a live refresh tick resized the columns"
    release.set()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    assert resizes, "the finished run should fit the columns once"


def test_cancel_gives_immediate_feedback(qtbot, pdk, tmp_path):
    captured, started, release = {}, threading.Event(), threading.Event()
    w = _burst_window(qtbot, pdk, tmp_path, captured, started, release)
    tab = w.optimize_tab
    w.cancel_button.click()
    # Feedback is synchronous with the click, while the worker still drains.
    assert tab.status_label.text().startswith("stopping")
    assert not tab._refresh_timer.isActive()
    assert not w.cancel_button.isEnabled()
    assert w.cancel_button.text() == "Stopping…"
    assert w.activity_text == "optimize stopping…"
    # Later progress from the dying worker must not overwrite any of that.
    job = w.jobs.job("optimize")
    assert job is not None
    assert w.jobs.report(job.id, "wave 9 · 99 candidates") is False
    worker = tab.worker
    assert worker is not None
    worker.on_progress("wave 9")
    qtbot.wait(100)
    assert tab.status_label.text().startswith("stopping")
    assert w.activity_text == "optimize stopping…"
    release.set()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    assert w.cancel_button.text() == "Cancel" and not w.cancel_button.isEnabled()
    assert tab.status_label.text().startswith("stopped:")
    assert "2 points kept" in tab.status_label.text()
    assert len(tab.rows) == 2 and tab.results.rowCount() == 2


def test_cancelling_from_the_main_button_updates_the_tab(qtbot, pdk, tmp_path):
    captured, started, release = {}, threading.Event(), threading.Event()
    w = _burst_window(qtbot, pdk, tmp_path, captured, started, release)
    tab = w.optimize_tab
    w.cancel_button.click()
    # The tab owned by the stopped job hears about it too, synchronously.
    assert tab.status_label.text().startswith("stopping")
    assert not tab._refresh_timer.isActive()
    release.set()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    assert w.cancel_button.text() == "Cancel" and not w.cancel_button.isEnabled()


def test_a_progress_only_tick_does_not_schedule_a_rebuild(qtbot, pdk, tmp_path):
    captured, started, release = {}, threading.Event(), threading.Event()
    w = _burst_window(qtbot, pdk, tmp_path, captured, started, release)
    tab = w.optimize_tab
    worker = tab.worker
    assert worker is not None
    before = tab.status_label.text()
    worker.on_progress("queueing on the farm")
    qtbot.wait(100)
    # Forwarded wave/progress strings stay in the log; the running summary
    # does not change to that text and no table rebuild is scheduled.
    assert tab.status_label.text() == before
    assert "queueing on the farm" not in tab.status_label.text()
    assert not tab._refresh_timer.isActive()
    release.set()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)


def test_running_status_footer_and_finished_summary_report_points_rates_and_slots(
        qtbot, pdk, tmp_path):
    clock = [0.0]
    stage1, resume_finish, stage2 = (threading.Event(), threading.Event(),
                                     threading.Event())
    finish = threading.Event()

    def search(schedule, problem, *, cancel=None, progress=None, solve_fn=None,
               on_wave=None, on_row=None, refs=None, on_flight=None,
               on_simulations=None):
        tech = schedule.tech
        base = problem.base_route(tech.cfg, tech.catalog, tech.stack)
        cached = replace(a_row(base, max_tran_ns=problem.max_tran_ns),
                         simulated=0, cached=3)
        fresh1 = replace(a_row(base, delay=1.9e-9, max_tran_ns=problem.max_tran_ns),
                         simulated=2, cached=0)
        fresh2 = replace(a_row(base, delay=1.5e-9, max_tran_ns=problem.max_tran_ns),
                         simulated=1, cached=0)
        if refs is not None:
            refs.update({"delay": 2e-9})
        if on_flight is not None:
            on_flight(4)
        if on_simulations is not None:
            on_simulations(22)
        if on_row is not None:
            on_row(cached)
            on_row(fresh1)
        stage1.set()
        assert resume_finish.wait(5)
        if on_flight is not None:
            on_flight(2)
        if on_simulations is not None:
            on_simulations(10)
        if on_row is not None:
            on_row(fresh2)
        if on_flight is not None:
            on_flight(2)
        if on_simulations is not None:
            on_simulations(10)
        stage2.set()
        assert finish.wait(5)
        return OptimizeResult(
            rows=[cached, fresh1, fresh2], best=fresh2, refs={"delay": 2e-9},
            waves=3, simulated=3, cached=3, stopped="exhausted",
            elapsed_s=0.0, slot_seconds=64.0, capacity_seconds=100.0)

    tech = fake_tech(pdk, tmp_path)
    tech.workers = 24
    w = MainWindow(tech, solve_fn=make_fake, debounce_ms=0,
                   optimize_search_fn=search, optimize_clock=lambda: clock[0])
    qtbot.addWidget(keep_alive(w))
    w.main_tabs.setCurrentIndex(2)
    tab = w.optimize_tab
    tab.run_button.click()
    assert stage1.wait(5)
    qtbot.waitUntil(lambda: tab.results.rowCount() == 2, timeout=5000)
    qtbot.waitUntil(
        lambda: tab.status_label.text() == (
            "running: 2 points solved (1 cached) · 4 points in flight · "
            "22/24 simulations · 0.0 s/point"),
        timeout=5000)
    job = w.jobs.job("optimize")
    assert job is not None and job.progress == "2 points · 22/24 simulations"

    clock[0] = 30.0
    resume_finish.set()
    assert stage2.wait(5)
    qtbot.waitUntil(lambda: tab.results.rowCount() == 3, timeout=5000)
    qtbot.waitUntil(
        lambda: tab.status_label.text() == (
            "running: 3 points solved (1 cached) · 2 points in flight · "
            "10/24 simulations · 15.0 s/point"),
        timeout=5000)
    assert job.progress == "3 points · 10/24 simulations"

    # A 1 s tick with no new completion makes the stalled rate climb.
    clock[0] = 40.0
    tab._tick_timer.timeout.emit()
    qtbot.waitUntil(
        lambda: tab.status_label.text() == (
            "running: 3 points solved (1 cached) · 2 points in flight · "
            "10/24 simulations · 20.0 s/point"),
        timeout=5000)

    finish.set()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    assert tab.status_label.text() == (
        "done: nothing left to try · 3 points solved (1 cached) · 20.0 s/point · "
        "64% of simulation slots busy")


def test_finished_summary_omits_rate_without_fresh_points(qtbot, pdk, tmp_path):
    def search(schedule, problem, *, on_row=None, refs=None, **kwargs):
        tech = schedule.tech
        base = problem.base_route(tech.cfg, tech.catalog, tech.stack)
        row = replace(a_row(base, max_tran_ns=problem.max_tran_ns),
                      simulated=0, cached=2)
        if refs is not None:
            refs.update({"delay": 2e-9})
        if on_row is not None:
            on_row(row)
        return OptimizeResult(rows=[row], best=row, refs={"delay": 2e-9}, waves=1,
                              simulated=0, cached=2, stopped="exhausted",
                              elapsed_s=10.0)

    w = MainWindow(fake_tech(pdk, tmp_path), solve_fn=make_fake, debounce_ms=0,
                   optimize_search_fn=search, optimize_clock=lambda: 1.0)
    qtbot.addWidget(keep_alive(w))
    w.main_tabs.setCurrentIndex(2)
    w.optimize_tab.run_button.click()
    qtbot.waitUntil(lambda: not w.optimize_tab.running, timeout=5000)
    assert w.optimize_tab.status_label.text() == (
        "done: nothing left to try · 1 point solved (1 cached)")


# -- Phase 3: cell reuse and the live sorting policy ----------------------------


def test_refilling_the_table_reuses_existing_cells(win, qtbot):
    from longhaul.optimize import scored_view

    tab = win.optimize_tab
    win.main_tabs.setCurrentIndex(2)
    tab.run_button.click()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    before = {(r, c): tab.results.item(r, c)
              for r in range(tab.results.rowCount())
              for c in range(tab.results.columnCount())}
    assert before
    # A refill with freshly scored view objects (as every live tick makes)
    # reuses the same cell items and points their data at the new views.
    fresh = scored_view(tab._problem, tab.rows, tab._refs)
    fresh_ids = {id(v) for v in fresh}
    tab._fill_table(fresh)
    after = {(r, c): tab.results.item(r, c)
             for r in range(tab.results.rowCount())
             for c in range(tab.results.columnCount())}
    assert after.keys() == before.keys()
    assert all(after[key] is before[key] for key in before), \
        "a refill recreated cell items instead of reusing them"
    assert all(id(after[(r, 0)].data(Qt.ItemDataRole.UserRole)) in fresh_ids
               for r in range(tab.results.rowCount()))


def test_live_sorting_stays_off_and_header_clicks_resort(qtbot, pdk, tmp_path):
    from PyQt6.QtTest import QTest

    captured, started, release = {}, threading.Event(), threading.Event()
    w = _burst_window(qtbot, pdk, tmp_path, captured, started, release)
    tab = w.optimize_tab
    window = tab.window()
    with qtbot.waitExposed(window):
        window.show()
    # While the search runs, Qt sorting is off: rows arrive pre-sorted.
    assert not tab.results.isSortingEnabled()
    delay_column = _column(tab, "Base delay (ns)")
    header = tab.results.horizontalHeader()

    def click(section):
        x = header.sectionViewportPosition(section) + header.sectionSize(section) // 2
        y = header.viewport().height() // 2
        QTest.mouseClick(header.viewport(), Qt.MouseButton.LeftButton, pos=QPoint(x, y))

    click(delay_column)
    assert header.sortIndicatorSection() == delay_column
    assert header.sortIndicatorOrder() == Qt.SortOrder.AscendingOrder
    assert float(tab.results.item(0, delay_column).text()) == pytest.approx(1.5)
    click(delay_column)
    assert header.sortIndicatorOrder() == Qt.SortOrder.DescendingOrder
    assert float(tab.results.item(0, delay_column).text()) == pytest.approx(2.0)
    # A programmatic sectionClicked (no Qt toggle behind it) toggles too.
    header.sectionClicked.emit(delay_column)
    assert header.sortIndicatorOrder() == Qt.SortOrder.AscendingOrder
    assert float(tab.results.item(0, delay_column).text()) == pytest.approx(1.5)
    click(delay_column)
    assert header.sortIndicatorOrder() == Qt.SortOrder.DescendingOrder
    release.set()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    # When the run finishes, Qt sorting is live again.
    assert tab.results.isSortingEnabled()
    assert header.sortIndicatorSection() == delay_column
    assert header.sortIndicatorOrder() == Qt.SortOrder.DescendingOrder


def _aborted_search(schedule, problem, *, cancel=None, progress=None, solve_fn=None,
                    on_wave=None, on_row=None, refs=None):
    tech = schedule.tech
    base = problem.base_route(tech.cfg, tech.catalog, tech.stack)
    met = a_row(base, max_tran_ns=problem.max_tran_ns)
    failed = CandidateRow(route=base, status="failed",
                          max_tran_ns=problem.max_tran_ns, wave=2,
                          reason="probe boom")
    rows = [met, failed]
    if refs is not None:
        refs.update({"delay": 2e-9})
    _emit(rows, on_row)
    return OptimizeResult(rows=rows, best=met, refs={"delay": 2e-9}, waves=2,
                          simulated=2, cached=0, stopped="aborted",
                          aborted_by=failed)


def test_an_aborted_run_shows_the_reason(qtbot, pdk, tmp_path):
    w = MainWindow(fake_tech(pdk, tmp_path), solve_fn=make_fake, debounce_ms=0,
                   optimize_search_fn=_aborted_search)
    qtbot.addWidget(keep_alive(w))
    tab = w.optimize_tab
    w.main_tabs.setCurrentIndex(2)
    tab.run_button.click()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    text = tab.status_label.text()
    assert text.startswith("aborted")
    assert "probe boom" in text
    assert tab.run_label.text().endswith("aborted")


# --- column filters -----------------------------------------------------------

FILTER_ROWS = [
    {"route": {"layer": "Metal1"}, "delay": 1.0e-9, "energy": 1.0e-12, "area": 50.0,
     "n_stages": 2},
    {"route": {"layer": "Metal2"}, "delay": 2.0e-9, "energy": 2.0e-12, "area": 100.0,
     "n_stages": 3},
    {"route": {"layer": "Metal3"}, "delay": 1.5e-9, "energy": 4.0e-12, "area": 80.0,
     "n_stages": 4},
    {"route": {"layer": "Metal4"}, "delay": 3.0e-9, "energy": 3.0e-12, "area": 150.0,
     "n_stages": 5},
]


def _rows_from_specs(schedule, problem, specs):
    tech = schedule.tech
    base = problem.base_route(tech.cfg, tech.catalog, tech.stack)
    rows = []
    for spec in specs:
        route = apply_knob(problem, tech.stack, base, **spec.get("route", {}))
        kwargs = {key: value for key, value in spec.items() if key != "route"}
        rows.append(a_row(route, max_tran_ns=problem.max_tran_ns, **kwargs))
    return rows


def _filter_window(qtbot, pdk, tmp_path, specs, *, best_index=0, free=("layer",)):
    refs_out = {"delay": 2e-9, "window": 0.0, "energy": 2e-12, "area": 100.0}

    def search(schedule, problem, *, cancel=None, progress=None, solve_fn=None,
               on_wave=None, on_row=None, refs=None):
        rows = _rows_from_specs(schedule, problem, specs)
        if refs is not None:
            refs.update(refs_out)
        _emit(rows, on_row)
        return OptimizeResult(rows=rows, best=rows[best_index], refs=dict(refs_out),
                              waves=1, simulated=len(rows), cached=0,
                              stopped="converged")

    w = MainWindow(fake_tech(pdk, tmp_path), solve_fn=make_fake, debounce_ms=0,
                   optimize_search_fn=search)
    qtbot.addWidget(keep_alive(w))
    w.main_tabs.setCurrentIndex(2)
    tab = w.optimize_tab
    tab.below_combo.setCurrentText("one_below")
    tab.above_combo.setCurrentText("one_above")
    for knob in free:
        tab._set_free(knob, True)
    tab.run_button.click()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    return w, tab


def _visible(tab):
    return [tab.results.item(r, 0).data(Qt.ItemDataRole.UserRole)
            for r in range(tab.results.rowCount())]


def _ranks(tab):
    out = {}
    for r in range(tab.results.rowCount()):
        item = tab.results.item(r, 0)
        if item.text():
            out[item.data(Qt.ItemDataRole.UserRole).identity] = int(item.text())
    return out


def test_a_column_filter_hides_rows_and_reranks(qtbot, pdk, tmp_path):
    from longhaul.gui.table_filter import Excluded

    _, tab = _filter_window(qtbot, pdk, tmp_path, FILTER_ROWS)
    assert tab.results.rowCount() == 4
    tab.set_column_filter("Routing layer", Excluded(frozenset({"Metal1", "Metal2"})))
    assert tab.results.rowCount() == 2
    visible = _visible(tab)
    assert {view.route.layer for view in visible} == {"Metal3", "Metal4"}
    ranks = _ranks(tab)
    assert sorted(ranks.values()) == [1, 2]
    best = next(view for view in visible if view.route.layer == "Metal3")
    assert ranks[best.identity] == 1


def test_a_design_joins_the_front_when_its_dominator_is_filtered_out(qtbot, pdk,
                                                                     tmp_path):
    from longhaul.gui.table_filter import Excluded

    rows = [
        {"route": {"layer": "Metal3"}, "delay": 1.0e-9, "energy": 1.0e-12,
         "area": 50.0, "n_stages": 2},
        {"route": {"layer": "Metal4"}, "delay": 2.0e-9, "energy": 2.0e-12,
         "area": 100.0, "n_stages": 3},
    ]
    _, tab = _filter_window(qtbot, pdk, tmp_path, rows)
    dominator, dominated = (view.identity for view in _visible(tab))

    def bold(identity):
        for r in range(tab.results.rowCount()):
            item = tab.results.item(r, 0)
            if item.data(Qt.ItemDataRole.UserRole).identity == identity:
                return item.font().bold()
        raise AssertionError("row not shown")

    assert bold(dominator) and not bold(dominated)
    tab.set_column_filter("Routing layer", Excluded(frozenset({"Metal3"})))
    assert [view.identity for view in _visible(tab)] == [dominated]
    assert bold(dominated)


def test_scores_do_not_change_under_a_filter(qtbot, pdk, tmp_path):
    from longhaul.gui.table_filter import Range

    _, tab = _filter_window(qtbot, pdk, tmp_path, FILTER_ROWS)
    before = {view.identity: view.score for view in tab.all_views}
    refs = dict(tab._refs)
    tab.set_column_filter("Energy (pJ)", Range(lo=1.0, hi=3.0))
    assert tab.views
    for view in tab.views:
        assert view.score == before[view.identity]
    assert tab._refs == refs == tab.result.refs


def test_the_scatter_draws_only_matching_rows(qtbot, pdk, tmp_path):
    from longhaul.gui.scatter import HeatKey, front_indices
    from longhaul.gui.table_filter import Excluded

    _, tab = _filter_window(qtbot, pdk, tmp_path, FILTER_ROWS)
    assert (tab.plot.scene.colour_key.low, tab.plot.scene.colour_key.high) == (2, 5)
    tab.set_column_filter("Routing layer", Excluded(frozenset({"Metal1", "Metal2"})))
    plotted = tab.plotted()
    assert {view.route.layer for view in plotted} == {"Metal3", "Metal4"}
    scene = tab.plot.scene
    assert [view.identity for view in scene.items] == [view.identity for view in plotted]
    assert scene.front == front_indices(scene.xs, scene.ys)
    assert isinstance(scene.colour_key, HeatKey)
    assert (scene.colour_key.low, scene.colour_key.high) == (4, 5)


def test_the_star_and_solve_best_follow_the_pool_best(qtbot, pdk, tmp_path):
    from longhaul.gui.table_filter import Excluded

    w, tab = _filter_window(qtbot, pdk, tmp_path, FILTER_ROWS)
    assert tab.apply_button.text() == "Solve best"
    tab.set_column_filter("Routing layer", Excluded(frozenset({"Metal1"})))
    best = tab.shown_best
    assert best is not None and best.route.layer == "Metal3"
    scene = tab.plot.scene
    assert scene.best is not None
    assert scene.items[scene.best].identity == best.identity
    text = tab.summary_label.text()
    assert text.startswith("best of 3 matching the filters: Metal3 ")
    assert "the run's winner, Metal1 buf_4 w=1, is filtered out" in text
    assert tab.apply_button.text() == "Solve best shown"
    assert tab.apply_button.isEnabled()
    tab.apply_button.click()
    assert w.main_tabs.currentIndex() == 0
    assert w.route() == best.row.route
    assert w.max_tran_ns() == best.row.max_tran_ns


def test_remove_filters_is_grey_without_filters_and_restores_everything(
        qtbot, pdk, tmp_path):
    from longhaul.gui.table_filter import Excluded, Range

    _, tab = _filter_window(qtbot, pdk, tmp_path, FILTER_ROWS)
    button = tab.remove_filters_button
    assert button.text() == "Remove filters" and not button.isEnabled()
    tab.filter_combo.setCurrentText("All")

    def snapshot():
        rows = [tuple(tab.results.item(r, c).text()
                      for c in range(tab.results.columnCount()))
                for r in range(tab.results.rowCount())]
        bold = [tab.results.item(r, 0).font().bold()
                for r in range(tab.results.rowCount())]
        return rows, bold, _ranks(tab), [v.identity for v in tab.plotted()]

    before = snapshot()
    summary = tab.summary_label.text()
    tab.set_column_filter("Routing layer", Excluded(frozenset({"Metal1"})))
    tab.set_column_filter("Energy (pJ)", Range(lo=0.0, hi=3.0))
    assert button.isEnabled()
    button.click()
    assert tab.column_filters() == {}
    assert not button.isEnabled()
    assert tab.filter_combo.currentText() == "All"
    assert snapshot() == before
    assert tab.summary_label.text() == summary
    assert tab.apply_button.text() == "Solve best"


def test_the_status_line_counts_rows_and_names_filters(qtbot, pdk, tmp_path):
    from longhaul.gui.table_filter import Excluded, Range

    note = "bold = Pareto front over late variation delay (eligible designs)"
    _, tab = _filter_window(qtbot, pdk, tmp_path, FILTER_ROWS)
    assert tab.filter_status.text() == f"4 candidates · {note}"
    tab.set_column_filter("Routing layer", Excluded(frozenset({"Metal1", "Metal2"})))
    assert tab.filter_status.text() == (
        f"showing 2 of 4 · 1 filter (Routing layer) · {note}")
    tab.set_column_filter("Energy (pJ)", Range(lo=0.0, hi=3.5))
    assert tab.filter_status.text() == (
        f"showing 1 of 4 · 2 filters (Routing layer, Energy (pJ)) · {note}")


def test_filters_survive_a_live_refresh_and_new_values_show(qtbot, pdk, tmp_path):
    from longhaul.gui.table_filter import Excluded

    first_shown, second_shown, release = (threading.Event(), threading.Event(),
                                           threading.Event())

    def search(schedule, problem, *, cancel=None, progress=None, solve_fn=None,
               on_wave=None, on_row=None, refs=None):
        tech = schedule.tech
        base = problem.base_route(tech.cfg, tech.catalog, tech.stack)
        rows1 = [a_row(apply_knob(problem, tech.stack, base, layer="Metal1"),
                       delay=1.0e-9),
                 a_row(apply_knob(problem, tech.stack, base, layer="Metal2"),
                       delay=2.0e-9)]
        rows2 = [a_row(apply_knob(problem, tech.stack, base, layer="Metal2",
                                  length_um=2000.0), delay=2.5e-9),
                 a_row(apply_knob(problem, tech.stack, base, layer="Metal4"),
                       delay=1.5e-9)]
        if refs is not None:
            refs.update({"delay": 2e-9})
        _emit(rows1, on_row)
        first_shown.set()
        release.wait(5)
        _emit(rows2, on_row)
        second_shown.set()
        release.wait(5)
        rows = rows1 + rows2
        return OptimizeResult(rows=rows, best=rows1[0], refs={"delay": 2e-9}, waves=2,
                              simulated=4, cached=0, stopped="converged")

    w = MainWindow(fake_tech(pdk, tmp_path), solve_fn=make_fake, debounce_ms=0,
                   optimize_search_fn=search)
    qtbot.addWidget(keep_alive(w))
    w.main_tabs.setCurrentIndex(2)
    tab = w.optimize_tab
    tab.below_combo.setCurrentText("one_below")
    tab.above_combo.setCurrentText("one_above")
    tab._set_free("layer", True)
    tab.run_button.click()
    qtbot.waitUntil(lambda: tab.results.rowCount() == 2, timeout=5000)
    tab.set_column_filter("Routing layer", Excluded(frozenset({"Metal2"})))
    assert tab.results.rowCount() == 1
    release.set()
    qtbot.waitUntil(lambda: second_shown.is_set(), timeout=5000)
    # Live refresh while the worker still runs: the new Metal4 value passes.
    qtbot.waitUntil(lambda: tab.results.rowCount() == 2, timeout=5000)
    assert tab.column_filters() == {"Routing layer": Excluded(frozenset({"Metal2"}))}
    release.set()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    assert tab.column_filters() == {"Routing layer": Excluded(frozenset({"Metal2"}))}
    assert {view.route.layer for view in _visible(tab)} == {"Metal1", "Metal4"}
    assert tab.filter_status.text() == (
        "showing 2 of 4 · 1 filter (Routing layer) · bold = Pareto front over "
        "late variation delay (eligible designs)")


def test_filters_on_vanished_columns_are_dropped(qtbot, pdk, tmp_path):
    from longhaul.gui.table_filter import Excluded

    _, tab = _filter_window(qtbot, pdk, tmp_path, FILTER_ROWS, free=("layer", "drive"))
    layer_filter = Excluded(frozenset({"Metal1"}))
    tab.set_column_filter("Routing layer", layer_filter)
    tab.set_column_filter("Drive", Excluded(frozenset({"1"})))
    assert set(tab.column_filters()) == {"Routing layer", "Drive"}
    problem = tab.problem()
    new_problem = replace(problem, free={"layer": problem.free["layer"]},
                          locked={**problem.locked, "drive": 4})
    tab.set_problem(new_problem)
    assert tab.column_filters() == {"Routing layer": layer_filter}
    # A new run with the layer locked as well drops the last filter.
    tab._set_free("layer", False)
    tab.run_button.click()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    assert tab.column_filters() == {}


def test_a_hidden_selection_is_cleared(qtbot, pdk, tmp_path):
    from longhaul.gui.table_filter import Excluded

    _, tab = _filter_window(qtbot, pdk, tmp_path, FILTER_ROWS)
    row = next(r for r in range(tab.results.rowCount())
               if tab.results.item(r, 0).data(
                   Qt.ItemDataRole.UserRole).route.layer == "Metal1")
    tab.results.setCurrentCell(row, 0)
    assert tab.selected_candidate() is not None
    assert tab.apply_selected_button.isEnabled()
    assert tab.plot.selected_point() is not None
    tab.set_column_filter("Routing layer", Excluded(frozenset({"Metal1"})))
    assert tab.selected_candidate() is None
    assert not tab.apply_selected_button.isEnabled()
    assert tab.plot.selected_point() is None


def test_show_failed_lists_failures_without_changing_the_best(qtbot, pdk, tmp_path):
    def search(schedule, problem, *, cancel=None, progress=None, solve_fn=None,
               on_wave=None, on_row=None, refs=None):
        tech = schedule.tech
        base = problem.base_route(tech.cfg, tech.catalog, tech.stack)
        good = a_row(apply_knob(problem, tech.stack, base, layer="Metal3"), delay=2.0e-9)
        failed = CandidateRow(route=apply_knob(problem, tech.stack, base, layer="Metal4"),
                              status="cannot_meet",
                              max_tran_ns=problem.max_tran_ns, n_stages=None,
                              reason="no stage count met the limit", wave=1)
        rows = [good, failed]
        if refs is not None:
            refs.update({"delay": 2e-9})
        _emit(rows, on_row)
        return OptimizeResult(rows=rows, best=good, refs={"delay": 2e-9}, waves=1,
                              simulated=2, cached=0, stopped="converged")

    w = MainWindow(fake_tech(pdk, tmp_path), solve_fn=make_fake, debounce_ms=0,
                   optimize_search_fn=search)
    qtbot.addWidget(keep_alive(w))
    w.main_tabs.setCurrentIndex(2)
    tab = w.optimize_tab
    tab.below_combo.setCurrentText("one_below")
    tab.above_combo.setCurrentText("one_above")
    tab._set_free("layer", True)
    tab.run_button.click()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    best = tab.shown_best
    assert best is not None and best.route.layer == "Metal3"
    summary = tab.summary_label.text()
    assert summary.startswith("best: Metal3 ")
    assert tab.results.rowCount() == 1
    tab.filter_combo.setCurrentText("Failed")
    assert tab.results.rowCount() == 1
    item = tab.results.item(0, 0)
    assert item is not None and "no stage count met" in item.toolTip()
    assert best.identity is not None
    assert tab.shown_best is not None and tab.shown_best.identity == best.identity
    assert tab.summary_label.text() == summary
    assert tab.apply_button.isEnabled() and tab.apply_button.text() == "Solve best"
    tab.filter_combo.setCurrentText("All")
    assert tab.results.rowCount() == 2
    assert tab.shown_best is not None and tab.shown_best.identity == best.identity


# --- column-filter controls (funnels and popups) ------------------------------


def _show_tab(qtbot, w):
    with qtbot.waitExposed(w):
        w.show()
    settle_layout(w.optimize_tab.plot)


def _click_funnel(qtbot, tab, header_text):
    header = tab.results.horizontalHeader()
    viewport = header.viewport()
    assert viewport is not None
    section = _column(tab, header_text)
    rect = header.funnel_rect(section)
    qtbot.mouseClick(viewport, Qt.MouseButton.LeftButton, pos=rect.center())
    qtbot.wait(1)


def test_a_funnel_click_opens_a_popup_and_does_not_sort(qtbot, pdk, tmp_path):
    from longhaul.gui.filter_popup import DiscretePopup, FilterHeader

    w, tab = _filter_window(qtbot, pdk, tmp_path, FILTER_ROWS)
    _show_tab(qtbot, w)
    header = tab.results.horizontalHeader()
    assert isinstance(header, FilterHeader)
    before = (header.sortIndicatorSection(), header.sortIndicatorOrder())
    _click_funnel(qtbot, tab, "Routing layer")
    popup = tab.filter_popup
    assert isinstance(popup, DiscretePopup) and popup.isVisible()
    assert [item.text() for item in popup.items()] == [
        "Metal1 (1)", "Metal2 (1)", "Metal3 (1)", "Metal4 (1)"]
    assert (header.sortIndicatorSection(), header.sortIndicatorOrder()) == before
    popup.close()


def test_a_header_click_outside_the_funnel_still_sorts(qtbot, pdk, tmp_path):
    captured, started, release = {}, threading.Event(), threading.Event()
    w = _burst_window(qtbot, pdk, tmp_path, captured, started, release)
    tab = w.optimize_tab
    with qtbot.waitExposed(w):
        w.show()
    header = tab.results.horizontalHeader()
    delay_column = _column(tab, "Base delay (ns)")

    viewport = header.viewport()
    assert viewport is not None

    def click_outside(section):
        pos = QPoint(header.sectionViewportPosition(section) + 4,
                     viewport.height() // 2)
        assert not header.funnel_rect(section).contains(pos)
        qtbot.mouseClick(viewport, Qt.MouseButton.LeftButton, pos=pos)

    assert not tab.results.isSortingEnabled()
    click_outside(delay_column)
    assert header.sortIndicatorSection() == delay_column
    assert header.sortIndicatorOrder() == Qt.SortOrder.AscendingOrder
    assert float(tab.results.item(0, delay_column).text()) == pytest.approx(1.5)
    assert tab.filter_popup is None

    release.set()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    assert tab.results.isSortingEnabled()
    click_outside(delay_column)
    assert header.sortIndicatorSection() == delay_column
    assert header.sortIndicatorOrder() == Qt.SortOrder.DescendingOrder
    assert float(tab.results.item(0, delay_column).text()) == pytest.approx(2.0)


def test_the_discrete_popup_applies_the_unchecked_values(qtbot, pdk, tmp_path):
    from longhaul.gui.filter_popup import DiscretePopup
    from longhaul.gui.table_filter import Excluded

    w, tab = _filter_window(qtbot, pdk, tmp_path, FILTER_ROWS)
    _show_tab(qtbot, w)
    _click_funnel(qtbot, tab, "Routing layer")
    popup = tab.filter_popup
    assert isinstance(popup, DiscretePopup)
    metal1 = next(item for item in popup.items()
                  if item.data(Qt.ItemDataRole.UserRole) == "Metal1")
    metal1.setCheckState(Qt.CheckState.Unchecked)
    popup.apply_button.click()
    assert tab.column_filters() == {"Routing layer": Excluded(frozenset({"Metal1"}))}
    assert {view.route.layer for view in _visible(tab)} == {"Metal2", "Metal3", "Metal4"}

    _click_funnel(qtbot, tab, "Routing layer")
    popup = tab.filter_popup
    states = {item.data(Qt.ItemDataRole.UserRole): item.checkState()
              for item in popup.items()}
    assert states["Metal1"] == Qt.CheckState.Unchecked
    assert states["Metal2"] == Qt.CheckState.Checked
    popup.invert_button.click()
    assert {item.data(Qt.ItemDataRole.UserRole): item.checkState()
            for item in popup.items()}["Metal1"] == Qt.CheckState.Checked
    popup.all_button.click()
    popup.apply_button.click()  # nothing unchecked emits None, clearing the filter
    assert tab.column_filters() == {}

    _click_funnel(qtbot, tab, "Routing layer")
    popup = tab.filter_popup
    metal2 = next(item for item in popup.items()
                  if item.data(Qt.ItemDataRole.UserRole) == "Metal2")
    metal2.setCheckState(Qt.CheckState.Unchecked)
    popup.apply_button.click()
    assert tab.column_filters() == {"Routing layer": Excluded(frozenset({"Metal2"}))}
    _click_funnel(qtbot, tab, "Routing layer")
    tab.filter_popup.clear_button.click()
    assert tab.column_filters() == {}


def test_the_range_popup_parses_locale_numbers_and_rejects_bad_text(
        qtbot, pdk, tmp_path):
    from PyQt6.QtCore import QLocale

    from longhaul.gui.filter_popup import RangePopup
    from longhaul.gui.table_filter import Range

    w, tab = _filter_window(qtbot, pdk, tmp_path, FILTER_ROWS)
    _show_tab(qtbot, w)
    _click_funnel(qtbot, tab, "Energy (pJ)")
    popup = tab.filter_popup
    assert isinstance(popup, RangePopup)
    assert "shown: 1.0 .. 4.0 pJ" in popup.shown_label.text()
    original = QLocale()
    QLocale.setDefault(QLocale(QLocale.Language.German, QLocale.Country.Germany))
    try:
        popup.min_edit.setText("1,5")
        popup.max_edit.setText("3,5")
        popup.apply_button.click()
        assert tab.column_filters() == {"Energy (pJ)": Range(lo=1.5, hi=3.5)}
        assert {view.route.layer for view in _visible(tab)} == {"Metal2", "Metal4"}

        _click_funnel(qtbot, tab, "Energy (pJ)")
        popup = tab.filter_popup
        popup.min_edit.setText("not a number")
        popup.apply_button.click()
        assert popup.isVisible()
        assert popup.error_label.text()
        assert tab.column_filters() == {"Energy (pJ)": Range(lo=1.5, hi=3.5)}

        popup.min_edit.setText("2,0")
        popup.max_edit.setText("")
        popup.keep_missing.setChecked(True)
        popup.apply_button.click()
        assert tab.column_filters() == {
            "Energy (pJ)": Range(lo=2.0, hi=None, keep_missing=True)}
    finally:
        QLocale.setDefault(original)


def test_an_active_column_shows_a_solid_funnel(qtbot, pdk, tmp_path):
    from longhaul.gui.filter_popup import FilterHeader
    from longhaul.gui.table_filter import Excluded, Range

    _, tab = _filter_window(qtbot, pdk, tmp_path, FILTER_ROWS)
    header = tab.results.horizontalHeader()
    assert isinstance(header, FilterHeader)
    assert header.filterable_sections() == set(range(1, tab.results.columnCount()))
    assert 0 not in header.filterable_sections()
    assert header.active_sections() == set()
    layer_column = _column(tab, "Routing layer")
    energy_column = _column(tab, "Energy (pJ)")
    tab.set_column_filter("Routing layer", Excluded(frozenset({"Metal1"})))
    assert header.active_sections() == {layer_column}
    tab.set_column_filter("Energy (pJ)", Range(lo=1.0))
    assert header.active_sections() == {layer_column, energy_column}
    tab.remove_filters()
    assert header.active_sections() == set()


def test_a_funnel_clears_the_label_and_the_sort_arrow(qtbot, pdk, tmp_path):
    from longhaul.gui.filter_popup import FilterHeader

    w, tab = _filter_window(qtbot, pdk, tmp_path, FILTER_ROWS, free=("layer", "drive"))
    _show_tab(qtbot, w)
    header = tab.results.horizontalHeader()
    assert isinstance(header, FilterHeader)
    metrics = header.fontMetrics()
    assert header.filterable_sections() == set(range(1, header.count()))
    for section in range(1, header.count()):
        left = header.sectionViewportPosition(section)
        funnel = header.funnel_rect(section)
        label = tab.results.horizontalHeaderItem(section).text()
        assert funnel.left() >= left + metrics.horizontalAdvance(label), label
        assert funnel.right() < left + header.sectionSize(section), label
        arrow = header.arrow_rect(section)
        if arrow.isValid() and arrow.left() > left + header.sectionSize(section) // 2:
            assert not funnel.intersects(arrow), label


def _write_problem(path):
    path.write_text(SHIPPED_PROBLEM.read_text())
    return path


def test_save_is_gray_until_a_file_is_loaded_then_overwrites_it(
        win, tmp_path, monkeypatch):
    from longhaul.gui import optimize_tab as optimize_tab_module
    from longhaul.optimize_spec import load_problem

    tab = win.optimize_tab
    win.main_tabs.setCurrentIndex(2)
    assert not tab.save_now_button.isEnabled()
    assert tab.save_now_button.text() == "Save"
    assert tab.save_button.text() == "Save as…"
    assert tab.load_button.text() == "Load…"
    assert tab.save_now_button.toolTip() == "Load a file or use Save as first"
    path = _write_problem(tmp_path / "opt.toml")
    monkeypatch.setattr(optimize_tab_module.QFileDialog, "getOpenFileName",
                        staticmethod(lambda *a, **k: (str(path), "")))
    tab.load_button.click()
    assert tab.current_path == path.resolve()
    assert tab.save_now_button.isEnabled()
    assert tab.save_now_button.toolTip() == f"Save to {path.resolve()}"
    monkeypatch.setattr(optimize_tab_module.QFileDialog, "getSaveFileName",
                        staticmethod(lambda *a, **k: pytest.fail("Save opened a dialog")))
    tab.length_edit.setText("3210")
    tab.save_now_button.click()
    assert load_problem(path).locked["length_um"] == 3210.0
    assert tab.status_label.text() == f"Saved {path.resolve()}"


def test_save_as_moves_the_current_file(win, tmp_path, monkeypatch):
    from longhaul.gui import optimize_tab as optimize_tab_module
    from longhaul.optimize_spec import load_problem

    tab = win.optimize_tab
    win.main_tabs.setCurrentIndex(2)
    old = _write_problem(tmp_path / "old.toml")
    old_jobs = load_problem(old).jobs
    new = tmp_path / "new.toml"
    monkeypatch.setattr(optimize_tab_module.QFileDialog, "getOpenFileName",
                        staticmethod(lambda *a, **k: (str(old), "")))
    tab.load_button.click()
    tab.jobs.setText("77")
    monkeypatch.setattr(optimize_tab_module.QFileDialog, "getSaveFileName",
                        staticmethod(lambda *a, **k: (str(new), "")))
    tab.save_button.click()
    assert tab.current_path == new.resolve()
    assert load_problem(old).jobs == old_jobs
    assert load_problem(new).jobs == 77
    tab.jobs.setText("88")
    monkeypatch.setattr(optimize_tab_module.QFileDialog, "getSaveFileName",
                        staticmethod(lambda *a, **k: pytest.fail("Save opened a dialog")))
    tab.save_now_button.click()
    assert load_problem(new).jobs == 88
    assert load_problem(old).jobs == old_jobs
    assert tab.status_label.text() == f"Saved {new.resolve()}"


def test_a_failed_load_keeps_the_current_file(win, tmp_path, monkeypatch):
    from longhaul.gui import optimize_tab as optimize_tab_module

    tab = win.optimize_tab
    win.main_tabs.setCurrentIndex(2)
    good = _write_problem(tmp_path / "good.toml")
    bad = tmp_path / "bad.toml"
    bad.write_text("not = [toml")
    monkeypatch.setattr(optimize_tab_module.QFileDialog, "getOpenFileName",
                        staticmethod(lambda *a, **k: (str(good), "")))
    tab.load_button.click()
    assert tab.current_path == good.resolve()
    monkeypatch.setattr(optimize_tab_module.QFileDialog, "getOpenFileName",
                        staticmethod(lambda *a, **k: (str(bad), "")))
    tab.load_button.click()
    assert tab.current_path == good.resolve()
    assert tab.status_label.text().startswith("error:")


def test_optimize_file_buttons_stay_visible_when_settings_scroll(win, qtbot):
    win.resize(1000, 500)
    win.show()
    win.main_tabs.setCurrentIndex(2)
    tab = win.optimize_tab
    qtbot.waitUntil(lambda: tab.save_now_button.isVisible(), timeout=2000)
    content = tab.settings_scroll.widget()
    for button in (tab.save_now_button, tab.save_button, tab.load_button):
        assert not content.isAncestorOf(button)
    bar = tab.settings_scroll.verticalScrollBar()
    assert bar.maximum() > 0
    bar.setValue(bar.maximum())
    qtbot.wait(20)
    for button in (tab.save_now_button, tab.save_button, tab.load_button):
        assert button.isVisibleTo(tab)
        top_left = button.mapTo(tab, QPoint(0, 0))
        bottom_right = top_left + QPoint(button.width(), button.height())
        assert tab.rect().contains(top_left)
        assert bottom_right.x() <= tab.width() and bottom_right.y() <= tab.height()


def test_an_exclusion_hidden_by_another_filter_survives_its_popup(qtbot, pdk, tmp_path):
    from longhaul.gui.filter_popup import DiscretePopup
    from longhaul.gui.table_filter import Excluded

    w, tab = _filter_window(qtbot, pdk, tmp_path, FILTER_ROWS)
    _show_tab(qtbot, w)
    tab.set_column_filter("Routing layer", Excluded(frozenset({"Metal1"})))
    tab.set_column_filter("Stages", Excluded(frozenset({"2"})))  # Metal1's only row
    _click_funnel(qtbot, tab, "Routing layer")
    popup = tab.filter_popup
    assert isinstance(popup, DiscretePopup)
    assert "Metal1 (0)" in [item.text() for item in popup.items()]
    popup.apply_button.click()
    assert tab.column_filters()["Routing layer"] == Excluded(frozenset({"Metal1"}))


def test_vdd_boost_is_a_locked_fixed_parameter_with_a_voltage_readout(win):
    from longhaul.model import applied_vdd

    tab = win.optimize_tab
    lib = tab.tech.pvt.voltage
    win.main_tabs.setCurrentIndex(2)
    assert tab.vdd_boost_slider.value() == 0.0
    assert tab.vdd_boost_voltage_label.text() == f"{lib:.4g} V"

    tab.vdd_boost_slider.setValue(6.0)
    problem = tab.problem()
    assert problem.locked["vdd_boost_pct"] == 6.0
    assert "vdd_boost_pct" not in problem.free
    text = tab.vdd_boost_voltage_label.text()
    assert f"{applied_vdd(lib, 6.0):.4g} V" in text
    assert "above" in text
    assert "extrapolat" not in text.lower()
    assert "VDD boost" in tab.base_label.text() or "+6" in tab.base_label.text()

    tab.copy_from_main()
    win.vdd_boost_slider.setValue(3.0)
    tab.copy_from_main()
    assert tab.problem().locked["vdd_boost_pct"] == 3.0
    assert tab.vdd_boost_slider.value() == 3.0


def test_apply_buttons_are_live_during_optimization(qtbot, pdk, tmp_path):
    from longhaul.gui.table_filter import Excluded

    first_batch = threading.Event()
    second_batch = threading.Event()
    finish = threading.Event()
    emitted: list[CandidateRow] = []

    def gated_search(schedule, problem, *, cancel=None, progress=None, solve_fn=None,
                     on_wave=None, on_row=None, refs=None):
        tech = schedule.tech
        base = problem.base_route(tech.cfg, tech.catalog, tech.stack)
        infeasible = CandidateRow(
            route=apply_knob(problem, tech.stack, base, layer="Metal1"),
            status="cannot_meet", n_stages=None, delay_worst_s=None,
            delay_base_s=None, delay_late_s=None, window_s=None,
            worst_tran_s=None, energy_cycle_j=None, area_um2=None,
            wave=1, max_tran_ns=problem.max_tran_ns,
            reason="cannot meet transition",
        )
        on_row(infeasible)
        emitted.append(infeasible)
        first_batch.set()
        assert second_batch.wait(5), "test never released second batch"

        good_slow = a_row(apply_knob(problem, tech.stack, base, layer="Metal2"),
                          delay=3.0e-9, energy=2.0e-12, area=60.0,
                          max_tran_ns=problem.max_tran_ns)
        good_fast = a_row(apply_knob(problem, tech.stack, base, layer="Metal3"),
                          delay=1.5e-9, energy=1.0e-12, area=40.0,
                          max_tran_ns=problem.max_tran_ns)
        if refs is not None:
            refs.update({"delay": 3.0e-9, "energy": 2.0e-12, "area": 60.0})
        on_row(good_slow)
        on_row(good_fast)
        emitted.extend([good_slow, good_fast])
        assert finish.wait(5), "test never released finish"
        return OptimizeResult(
            rows=list(emitted), best=good_fast,
            refs={"delay": 3.0e-9, "energy": 2.0e-12, "area": 60.0},
            waves=2, simulated=3, cached=0, stopped="converged",
        )

    w = MainWindow(fake_tech(pdk, tmp_path), solve_fn=make_fake(), debounce_ms=0,
                   optimize_search_fn=gated_search)
    qtbot.addWidget(keep_alive(w))
    tab = w.optimize_tab
    w.main_tabs.setCurrentIndex(2)
    tab._set_free("layer", True)
    tab.below_combo.setCurrentText("one_below")
    tab.above_combo.setCurrentText("one_above")
    tab.filter_combo.setCurrentText("All")
    tab.run()

    try:
        # After only an infeasible row, Solve best stays disabled while running.
        assert first_batch.wait(5)
        qtbot.waitUntil(lambda: len(tab.all_views) == 1, timeout=3000)
        assert tab.running
        assert not tab.apply_button.isEnabled()

        # Once feasible candidates arrive, Solve best goes live mid-run.
        second_batch.set()
        qtbot.waitUntil(lambda: len(tab.all_views) == 3, timeout=3000)
        assert tab.running
        assert tab.apply_button.isEnabled()
        assert tab.shown_best is not None
        assert tab.shown_best.route.layer == "Metal3"

        # Applying best mid-run pushes it to the Solve tab while Optimize keeps running.
        tab.apply_button.click()
        assert w.main_tabs.currentIndex() == 0
        assert w.route().layer == "Metal3"
        assert tab.running

        # Selecting another row mid-run enables Solve selected and solves it too.
        w.main_tabs.setCurrentIndex(2)
        metal2_row = next(
            r for r in range(tab.results.rowCount())
            if tab.results.item(r, 0).data(Qt.ItemDataRole.UserRole).route.layer == "Metal2"
        )
        tab.results.setCurrentCell(metal2_row, 0)
        assert tab.apply_selected_button.isEnabled()
        # Selecting a cell highlights the entire row across every column.
        assert all(
            tab.results.item(metal2_row, c).isSelected()
            for c in range(tab.results.columnCount())
        )
        assert not any(
            tab.results.item(r, 0).isSelected()
            for r in range(tab.results.rowCount()) if r != metal2_row
        )
        tab.apply_selected_button.click()
        assert w.main_tabs.currentIndex() == 0
        assert w.route().layer == "Metal2"
        assert tab.running

        # Filtering out all feasible designs mid-run disables Solve best, clearing re-enables it.
        w.main_tabs.setCurrentIndex(2)
        tab.set_column_filter("Routing layer", Excluded(frozenset({"Metal2", "Metal3"})))
        assert not tab.apply_button.isEnabled()
        tab.remove_filters()
        assert tab.apply_button.isEnabled()
    finally:
        second_batch.set()
        finish.set()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    assert tab.apply_button.isEnabled()


def test_optimize_table_column_order_and_frozen_rank(qtbot, pdk, tmp_path):
    w = MainWindow(fake_tech(pdk, tmp_path), solve_fn=make_fake, debounce_ms=0,
                   optimize_search_fn=fake_search)
    qtbot.addWidget(keep_alive(w))
    tab = w.optimize_tab
    w.main_tabs.setCurrentIndex(2)
    initial_headers = [tab.results.horizontalHeaderItem(c).text()
                       for c in range(tab.results.columnCount())]
    assert initial_headers[0] == "Rank"
    assert [h.split(" (", 1)[0] for h in initial_headers] == [
        "Rank", "Stages", "Late variation delay", "IR drop", "Energy",
        "Area", "Signal pitch", "Tracks / bit", "Cell area / mm", "Route area / mm",
        "Objective", "Window", "Base delay", "Delay / length",
        "Early sigma", "Late sigma", "Worst transition",
    ]

    tab.below_combo.setCurrentText("one_below")
    tab.above_combo.setCurrentText("one_above")
    for knob in ("family", "drive", "layer", "width_factor", "max_tran_ns", "vth"):
        tab._set_free(knob, True)
    tab.run()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)

    headers = [tab.results.horizontalHeaderItem(c).text()
               for c in range(tab.results.columnCount())]
    assert [h.split(" (", 1)[0] for h in headers] == [
        "Rank", "Family", "Drive", "Routing layer", "Width",
        "Stages", "Late variation delay", "IR drop", "Energy", "Area",
        "Signal pitch", "Tracks / bit", "Cell area / mm", "Route area / mm",
        "Objective", "Window", "Base delay", "Delay / length",
        "Early sigma", "Late sigma", "Worst transition", "Max transition", "Vth",
    ]

    window = tab.window()
    window.resize(450, 700)
    with qtbot.waitExposed(window):
        window.show()
    QApplication.processEvents()

    overlay = tab._rank_overlay
    qtbot.waitUntil(lambda: overlay.isVisible() and overlay.x() == tab.results.frameWidth(),
                    timeout=3000)
    assert not overlay.isColumnHidden(0)
    for c in range(1, tab.results.columnCount()):
        assert overlay.isColumnHidden(c)
    assert overlay.x() == tab.results.frameWidth()
    assert overlay.width() >= tab.results.columnWidth(0)

    # Scrolling the table horizontally leaves the Rank overlay pinned on the left.
    bar = tab.results.horizontalScrollBar()
    assert bar.maximum() > 0
    bar.setValue(bar.maximum())
    QApplication.processEvents()
    assert overlay.isVisible()
    assert overlay.x() == tab.results.frameWidth()

    # Clicking the frozen Rank header sorts the table on column 0 and keeps the indicator synced.
    overlay.horizontalHeader().sectionClicked.emit(0)
    assert tab.results.horizontalHeader().sortIndicatorSection() == 0
    assert overlay.horizontalHeader().isSortIndicatorShown()
    assert (overlay.horizontalHeader().sortIndicatorOrder()
            == tab.results.horizontalHeader().sortIndicatorOrder())


def test_ir_drop_in_table_scatter_menus_and_hover_card(qtbot, pdk, tmp_path):
    def search(schedule, problem, *, cancel=None, progress=None, solve_fn=None,
               on_wave=None, on_row=None, refs=None):
        tech = schedule.tech
        base = problem.base_route(tech.cfg, tech.catalog, tech.stack)
        moved = apply_knob(problem, tech.stack, base, layer="Metal3")
        rows = [
            replace(a_row(base, delay=1.2e-9, energy=2.0e-12, max_tran_ns=problem.max_tran_ns),
                    ir_drop_pct=5.0),
            replace(a_row(moved, delay=2.0e-9, energy=1.0e-12, max_tran_ns=problem.max_tran_ns),
                    ir_drop_pct=1.25),
        ]
        if refs is not None:
            refs.update({"delay": 2e-9})
        _emit(rows, on_row)
        return OptimizeResult(rows=rows, best=rows[1], refs={"delay": 2e-9}, waves=1,
                              simulated=2, cached=0, stopped="converged")

    tab = a_window(qtbot, pdk, tmp_path, search)
    ir_col = _column(tab, "IR drop (%)")
    shown = {tab.results.item(r, ir_col).text() for r in range(tab.results.rowCount())}
    assert shown == {"5.00", "1.25"}

    for combo in (tab.x_combo, tab.y_combo, tab.color_combo, tab.size_combo):
        assert combo.findData("IR drop (%)") >= 0
    assert tab.symbol_combo.findData("IR drop (%)") == -1

    tab.x_combo.setCurrentIndex(tab.x_combo.findData("IR drop (%)"))
    tab.y_combo.setCurrentIndex(tab.y_combo.findData("Late variation delay (ns)"))
    assert sorted(tab.plot.scene.xs) == pytest.approx([1.25, 5.0])
    # Neither dominates both delay (1.2 vs 2.0) and IR drop (5.0% vs 1.25%), so both sit on front.
    assert len(tab.plot.scene.front) == 2

    tab.color_combo.setCurrentIndex(tab.color_combo.findData("IR drop (%)"))
    assert isinstance(tab.plot.scene.colour_key, HeatKey)
    assert tab.plot.scene.colour_key.title == "IR drop (%)"

    tab.size_combo.setCurrentIndex(tab.size_combo.findData("IR drop (%)"))
    assert tab.plot.scene.size_key is not None
    assert tab.plot.scene.size_key.title == "IR drop (%)"

    card = hover_card(tab.plotted()[0], tab._problem, is_best=False, plotted=("IR drop",))
    card_text = card.html()
    assert "IR drop" in card_text and ("1.25 %" in card_text or "5.00 %" in card_text)


def test_symbol_combo_categories_overflow_labels_and_state_round_trip(qtbot, pdk, tmp_path):
    stages = (1, 2, 3, 4, 5, 6, 7)

    def search(schedule, problem, *, cancel=None, progress=None, solve_fn=None,
               on_wave=None, on_row=None, refs=None):
        tech = schedule.tech
        base = problem.base_route(tech.cfg, tech.catalog, tech.stack)
        rows = [
            a_row(replace(base, length_um=1000.0 + 100.0 * i),
                  n_stages=s, delay=1e-9 + 1e-10 * i, energy=1e-12 + 1e-13 * i)
            for i, s in enumerate(stages)
        ]
        if refs is not None:
            refs.update({"delay": 2e-9})
        _emit(rows, on_row)
        return OptimizeResult(rows=rows, best=rows[0], refs={"delay": 2e-9}, waves=1,
                              simulated=len(rows), cached=0, stopped="converged")

    w = MainWindow(fake_tech(pdk, tmp_path), solve_fn=make_fake, debounce_ms=0,
                   optimize_search_fn=search)
    qtbot.addWidget(keep_alive(w))
    tab = w.optimize_tab
    w.main_tabs.setCurrentIndex(2)
    tab.below_combo.setCurrentText("one_below")
    tab.above_combo.setCurrentText("one_above")
    tab._set_free("drive", True)
    tab._set_free("layer", True)
    tab.run()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)

    # Labels dropped "by" while keeping ":"
    label_texts = {lbl.text() for lbl in tab.findChildren(QLabel)}
    assert {"X:", "Y:", "Color:", "Size:", "Symbol:"} <= label_texts
    assert not any(t in label_texts for t in ("Color by:", "Size by:", "Symbol by:"))

    sym_items = [tab.symbol_combo.itemData(i) for i in range(tab.symbol_combo.count())]
    assert sym_items[0] == "Nothing"
    assert {"Stages", "Drive", "Routing layer"} <= set(sym_items)
    for continuous in ("Area (µm²)", "Energy (pJ)", "IR drop (%)", "Objective"):
        assert continuous not in sym_items

    tab.symbol_combo.setCurrentIndex(tab.symbol_combo.findData("Stages"))
    scene = tab.plot.scene
    assert isinstance(scene.symbol_key, SymbolKey)
    assert scene.symbol_key.title == "Stages"
    assert set(scene.symbols) == set(SYMBOL_SHAPES)
    assert "star" not in scene.symbols
    assert any("other (2 more)" in text for text in tab.plot.key.texts())

    saved = tab.capture_state()
    assert saved["ui"]["plot"]["symbol"] == "Stages"

    w2 = MainWindow(fake_tech(pdk, tmp_path), solve_fn=make_fake, debounce_ms=0,
                    optimize_search_fn=search)
    qtbot.addWidget(keep_alive(w2))
    w2.optimize_tab.restore_state(saved)
    assert w2.optimize_tab.symbol_combo.currentData() == "Stages"
    w2.close()
    w.close()


def test_a_locked_row_ticks_only_its_value_and_a_searched_row_says_so(win, qtbot):
    tab = win.optimize_tab
    with qtbot.waitExposed(win):
        win.show()
    win.main_tabs.setCurrentIndex(2)
    tab.copy_from_main()
    drive = tab.knobs["drive"]

    def checked():
        items = (drive.choices.item(i) for i in range(drive.choices.count()))
        return [item.data(Qt.ItemDataRole.UserRole) for item in items
                if item.checkState() == Qt.CheckState.Checked]

    count = drive.choices.count()
    assert checked() == [drive.locked.currentData()]
    assert drive.locked.isVisible() and drive.searching.isHidden()
    drive.lock_toggle.click()
    assert drive.locked.isHidden() and drive.searching.isVisible()
    assert drive.searching.text() == f"searching {count} of {count}"
    assert len(checked()) == count

    drive.choices.item(0).setCheckState(Qt.CheckState.Unchecked)
    kept = checked()
    assert drive.searching.text() == f"searching {count - 1} of {count}"
    drive.lock_toggle.click()
    drive.locked.setCurrentIndex(0)  # the value just unticked from the search
    assert checked() == [drive.locked.itemData(0)]
    drive.lock_toggle.click()
    assert checked() == kept
    assert tab.problem().free["drive"] == tuple(kept)

    shielded = tab.knobs["shielded"]
    shielded.lock_toggle.click()
    assert shielded.locked.isHidden()
    assert shielded.searching.text() == "searching true and false"


def test_shielded_knob_controls_neighbor_panel_enablement(win, qtbot):
    from longhaul.optimize_spec import load_problem

    tab = win.optimize_tab
    win.main_tabs.setCurrentIndex(2)
    problem = load_problem(SHIPPED_PROBLEM)
    tab.set_problem(problem)
    with qtbot.waitExposed(win):
        win.show()
    row = tab.knobs["shielded"]
    assert row.free_box.isHidden()
    assert row.lock_toggle.isVisible() and row.lock_toggle.isChecked()
    assert row.locked.isVisible() and row.locked.isEnabled()
    assert [row.locked.itemData(i) for i in range(row.locked.count())] == [False, True]
    assert tab.problem().locked["shielded"] is False
    assert tab.side_routes.mode_combo.isEnabled()
    row.locked.setCurrentIndex(row.locked.findData(True))
    assert tab.problem().locked["shielded"] is True
    assert tab.side_routes.shielded_check.isChecked()
    assert not tab.side_routes.mode_combo.isEnabled()
    assert tab.side_routes.mode_combo.isVisibleTo(tab.side_routes)
    assert not tab.side_routes.timing_combo.isEnabled()
    # Shielded free -> editable, because shielded=false points use the settings.
    row.lock_toggle.click()
    assert row.free_box.isHidden() and row.locked.isHidden() and row.searching.isVisible()
    unlocked = tab.problem()
    assert "shielded" not in unlocked.locked
    assert unlocked.free["shielded"] == "all"
    assert unlocked.grid(tab.tech, "shielded").values == (False, True)
    assert tab.side_routes.mode_combo.isEnabled()
    assert tab.side_routes.phase_spin.isEnabled()
    row.lock_toggle.click()
    assert row.locked.isEnabled() and tab.problem().locked["shielded"] is True
    assert not tab.side_routes.mode_combo.isEnabled()
    row.locked.setCurrentIndex(row.locked.findData(False))
    assert tab.side_routes.mode_combo.isEnabled()


@pytest.mark.parametrize("values, locked", [((False,), False), ((True,), True),
                                            ((True, False), None), ("all", None)])
def test_loading_an_explicit_shielded_grid_preserves_its_choices(win, tmp_path, values, locked):
    from longhaul.optimize_spec import load_problem

    tab = win.optimize_tab
    problem = load_problem(SHIPPED_PROBLEM)
    locks = {name: value for name, value in problem.locked.items() if name != "shielded"}
    tab.set_problem(replace(problem, locked=locks, free={**problem.free, "shielded": values}))
    path = tmp_path / "saved.optimize.toml"
    tab.save_to(path)
    saved = load_problem(path)
    row = tab.knobs["shielded"]
    if locked is None:
        assert saved.free["shielded"] == values
        row.set_locked(False)
    else:
        assert saved.locked["shielded"] is locked
        assert "shielded" not in saved.free
        row.set_mode("Search")

    tab.load_from(path)
    assert row.lock_toggle.isChecked() is (locked is not None)
    assert row.locked.isEnabled() is (locked is not None)
    assert tab.side_routes.mode_combo.isEnabled() is (locked is not True)
    if locked is not None:
        assert row.locked.currentData() is locked
    else:
        assert tab.problem().free["shielded"] == values


def test_spacing_knob_uses_its_default_grid(win):
    tab = win.optimize_tab
    win.main_tabs.setCurrentIndex(2)
    tab._set_free("spacing_factor", True)
    rng = tab.tech.cfg.spacing_factor
    assert tab.knobs["spacing_factor"].spec_text() == (
        f"{rng.min:g}:{rng.max:g}:{rng.step:g}")
    assert tab.problem().free["spacing_factor"] == KnobRange(
        rng.min, rng.max, rng.step)
    tab._set_cell("spacing_factor", "1, 2")
    assert tab.problem().free["spacing_factor"] == (1.0, 2.0)


# -- live objective weights and the 0..1 weighted-objective sliders -------------

def test_weight_sliders_fixed_range_shares_and_all_zero(win):
    from longhaul.gui.widgets import FloatSlider

    win.main_tabs.setCurrentIndex(2)
    tab = win.optimize_tab
    for slider in tab.weight_sliders.values():
        assert isinstance(slider, FloatSlider)
        assert slider.minimum() == 0.0
        assert slider.maximum() == 1.0
        assert slider._max_box is None
    assert not tab.weighted_box.findChildren(QLineEdit, "max")
    assert not [label for label in tab.weighted_box.findChildren(QLabel)
                if label.text() == "Max"]
    # Programmatic values are bounded to 0..1.
    tab.weight_delay.setValue(0.5)
    tab.weight_energy.setValue(1.5)
    assert tab.weight_energy.value() == 1.0
    assert tab.weight_energy.maximum() == 1.0
    assert tab.weight_energy._readout.text() == "1.00"
    assert tab.weight_share_labels["delay"].text() == "33.3%"
    assert tab.weight_share_labels["energy"].text() == "66.7%"
    tab.weight_area.setValue(-0.5)
    assert tab.weight_area.value() == 0.0
    # Dragging the track updates the entry box, and the entry box updates the track.
    tab.weight_delay._slider.setValue(25)
    assert tab.weight_delay.value() == 0.25
    assert tab.weight_delay._readout.text().startswith("0.25")
    assert tab.weight_share_labels["delay"].text() == "20.0%"
    assert tab.weight_share_labels["energy"].text() == "80.0%"
    tab.weight_delay._readout.setText("0.5")
    tab.weight_delay._readout.editingFinished.emit()
    assert tab.weight_delay.value() == 0.5
    assert tab.weight_delay._slider.value() == 50
    assert tab.weight_share_labels["delay"].text() == "33.3%"
    assert tab.weight_share_labels["energy"].text() == "66.7%"
    assert tab.weight_share_labels["area"].text() == "0.0%"
    assert tab.weight_delay_share.text() == "33.3%"
    # The editable current value rejects values above 1 and keeps the old value.
    tab.weight_energy._readout.setText("0.25")
    tab.weight_energy._readout.editingFinished.emit()
    assert tab.weight_energy.value() == 0.25
    assert tab.weight_share_labels["delay"].text() == "66.7%"
    assert tab.weight_share_labels["energy"].text() == "33.3%"
    tab.weight_energy._readout.setText("1.01")
    tab.weight_energy._readout.editingFinished.emit()
    assert tab.weight_energy.value() == 0.25
    assert tab.weight_energy.maximum() == 1.0
    assert tab.weight_energy._readout.text() == "0.25"
    assert tab.weight_share_labels["delay"].text() == "66.7%"
    assert tab.weight_share_labels["energy"].text() == "33.3%"
    tab.weight_energy._readout.setText("1e308")
    tab.weight_energy._readout.editingFinished.emit()
    assert tab.weight_energy.value() == 0.25
    assert tab.weight_energy._readout.text() == "0.25"
    # All zero: shares show no effective split; running keeps the existing error.
    for slider in tab.weight_sliders.values():
        slider.setValue(0.0)
    assert all(label.text() == "—"
               for label in tab.weight_share_labels.values())
    tab.run_button.click()
    assert "objective" in tab.status_label.text().lower()
    assert not tab.running


def test_loading_legacy_weights_normalizes_objective_and_schedule(win, tmp_path):
    from longhaul.optimize_spec import WeightChange, dump_problem, load_problem

    tab = win.optimize_tab
    base = load_problem(SHIPPED_PROBLEM)
    schedule = (
        WeightChange(2, {"delay": 0.0, "window": 0.0, "energy": 3.0,
                         "area": 1.0, "um_per_bit": 0.0, "worst_tran": 0.0}),
        WeightChange(4, {"delay": 0.0, "window": 0.0, "energy": 0.25,
                         "area": 0.5, "um_per_bit": 0.0, "worst_tran": 0.0}),
    )
    legacy = replace(
        base,
        weights={"delay": 2.0, "window": 0.0, "energy": 4.0,
                 "area": 1.0, "um_per_bit": 0.0, "worst_tran": 0.0},
        weight_changes=schedule,
    )
    study_path = tmp_path / "legacy.optimize.toml"
    study_path.write_text(dump_problem(legacy))
    tab.load_from(study_path)
    draft = tab.problem()
    assert draft.weights == pytest.approx({
        "delay": 0.5, "window": 0.0, "energy": 1.0,
        "area": 0.25, "um_per_bit": 0.0, "worst_tran": 0.0,
        "ir_drop": 0.0, "tracks_per_bit": 0.0})
    assert tab.weight_delay.value() == 0.5
    assert tab.weight_energy.value() == 1.0
    assert tab.weight_energy.maximum() == 1.0
    assert tab.weight_area.value() == 0.25
    assert tab.weight_share_labels["delay"].text() == "28.6%"
    assert tab.weight_share_labels["energy"].text() == "57.1%"
    assert tab.weight_share_labels["area"].text() == "14.3%"
    assert [change.after_points for change in draft.weight_changes] == [2, 4]
    assert draft.weight_changes[0].weights == pytest.approx({
        "delay": 0.0, "window": 0.0, "energy": 1.0,
        "area": 1.0 / 3.0, "um_per_bit": 0.0, "worst_tran": 0.0,
        "ir_drop": 0.0, "tracks_per_bit": 0.0})
    assert draft.weight_changes[1].weights == {
        **schedule[1].weights, "ir_drop": 0.0, "tracks_per_bit": 0.0}

    saved_path = tmp_path / "saved.optimize.toml"
    tab.save_to(saved_path)
    saved = load_problem(saved_path)
    assert saved.weights == draft.weights
    assert saved.weight_changes == draft.weight_changes


def test_weight_slider_layout_keeps_labels_and_tracks_aligned(win, qtbot):
    tab = win.optimize_tab
    for metric in list(tab.weight_sliders):
        tab.set_criterion_active(metric, True)
    win.main_tabs.setCurrentWidget(tab)
    with qtbot.waitExposed(win):
        win.show()

    delay_label = tab.weight_delay._name_label
    assert delay_label.wordWrap()
    full_height = delay_label.heightForWidth(delay_label.width())
    assert full_height > delay_label.fontMetrics().height()
    assert delay_label.height() >= full_height

    def assert_aligned_tracks():
        spans = {(slider._slider.mapTo(tab, QPoint()).x(), slider._slider.width())
                 for slider in tab.weight_sliders.values()}
        assert len(spans) == 1, spans
        assert spans.pop()[1] > 0

    assert_aligned_tracks()
    before = tab.weight_delay._readout.width()
    tab.weight_delay.setValue(0.123456, preserve_exact=True)
    assert tab.weight_delay._readout.width() > before
    QApplication.processEvents()
    assert_aligned_tracks()


def _live_gui_window(qtbot, pdk, tmp_path, search_fn):
    w = MainWindow(fake_tech(pdk, tmp_path), solve_fn=make_fake,
                   debounce_ms=0, optimize_search_fn=search_fn)
    qtbot.addWidget(keep_alive(w))
    return w


def test_apply_weights_reflows_immediately_and_records_only_on_launch(
        qtbot, pdk, tmp_path):
    import threading

    from longhaul.optimize import CandidateRow
    from longhaul.optimize_spec import load_problem

    started = threading.Event()
    release = threading.Event()
    state: dict = {}

    def fake(schedule, problem, *, live_weights: LiveWeights | None = None,
             on_row=None, refs=None,
             cancel=None, progress=None, **kwargs):
        assert live_weights is not None
        tech = schedule.tech
        base = problem.base_route(tech.cfg, tech.catalog, tech.stack)
        left = base
        right = replace(base, layer="Metal3")
        a = CandidateRow(route=left, status="met", max_tran_ns=problem.max_tran_ns,
                         delay_late_s=1e-9, energy_cycle_j=6e-12, n_stages=3)
        b = CandidateRow(route=right, status="met", max_tran_ns=problem.max_tran_ns,
                         delay_late_s=3e-9, energy_cycle_j=1e-12, n_stages=5)
        if refs is not None:
            refs.update({"delay": 2e-9, "energy": 1e-12})
        state["live"] = live_weights
        state["rows"] = (a, b)
        # Two solves are launched under the initial weights.
        live_weights.note_launch()
        live_weights.note_launch()
        if on_row is not None:
            on_row(a)
            on_row(b)
        started.set()
        assert release.wait(10)
        state["cancelled_seen"] = cancel.cancelled if cancel is not None else False
        # The first launch under the pending weights records the change.
        live_weights.note_launch()
        weights = live_weights.weights()
        best = a if weights["delay"] > 0 else b
        return OptimizeResult(
            rows=[a, b], best=best, refs=dict(refs or {}), waves=1,
            simulated=2, cached=0, stopped="exhausted",
            weights=weights, weight_changes=live_weights.changes)

    w = _live_gui_window(qtbot, pdk, tmp_path, fake)
    tab = w.optimize_tab
    w.main_tabs.setCurrentIndex(2)
    now = [1000.0]
    tab._clock = lambda: now[0]
    tab.set_problem(load_problem(SHIPPED_PROBLEM))
    tab.run_button.click()
    qtbot.waitUntil(started.is_set, timeout=5000)
    qtbot.waitUntil(lambda: tab.shown_best is not None, timeout=5000)
    # The initial weights rank the delay-optimal row first.
    first_best = tab.shown_best.identity
    tab.weight_delay.setValue(0.0)
    tab.weight_energy.setValue(0.75)
    assert tab.weight_apply_button.isEnabled()
    assert tab.weight_energy.maximum() == 1.0
    # Editing alone changes shares, not scoring, the running search or the table.
    scoring_problem = tab._scoring_problem()
    assert scoring_problem is not None
    assert scoring_problem.weights["delay"] == 1.0
    assert tab._run_weights["delay"] == 1.0
    assert tab._live_weights.weights()["delay"] == 1.0
    assert tab.shown_best.identity == first_best
    assert tab._weight_changes == []
    # Apply reflows scores immediately and sends the weights to the search.
    tab.weight_apply_button.click()
    scoring_problem = tab._scoring_problem()
    assert scoring_problem is not None
    assert scoring_problem.weights["energy"] == 0.75
    assert tab._run_weights["delay"] == 0.0
    assert tab._live_weights.weights()["energy"] == 0.75
    assert not tab.weight_apply_button.isEnabled()
    assert tab.shown_best.row.route.layer == "Metal3"
    assert tab._weight_changes == []  # not yet launched under them
    release.set()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    assert state["cancelled_seen"] is False  # in-flight point was not cancelled
    assert len(tab._weight_changes) == 1
    assert tab._weight_changes[0].after_points == 2
    assert tab.result.best.route.layer == "Metal3"
    assert "weights changed at point 2" in tab.status_label.text()
    assert tab.weight_apply_button.isEnabled() is False


def _two_rows(schedule, problem):
    """A delay-optimal row and an energy-optimal one on Metal3."""
    tech = schedule.tech
    base = problem.base_route(tech.cfg, tech.catalog, tech.stack)
    fast = CandidateRow(route=base, status="met", max_tran_ns=problem.max_tran_ns,
                        delay_late_s=1e-9, energy_cycle_j=6e-12, n_stages=3)
    frugal = CandidateRow(route=replace(base, layer="Metal3"), status="met",
                          max_tran_ns=problem.max_tran_ns, delay_late_s=3e-9,
                          energy_cycle_j=1e-12, n_stages=5)
    return fast, frugal


def _run_shipped_problem(qtbot, pdk, tmp_path, search):
    from longhaul.optimize_spec import load_problem

    w = _live_gui_window(qtbot, pdk, tmp_path, search)
    tab = w.optimize_tab
    w.main_tabs.setCurrentIndex(2)
    tab.set_problem(load_problem(SHIPPED_PROBLEM))
    tab.run_button.click()
    return tab


def test_apply_weights_reranks_a_finished_run(qtbot, pdk, tmp_path):
    def search(schedule, problem, *, on_row=None, refs=None, **_kwargs):
        rows = _two_rows(schedule, problem)
        if refs is not None:
            refs.update({"delay": 2e-9, "energy": 1e-12})
        _emit(rows, on_row)
        return OptimizeResult(rows=list(rows), best=rows[0], refs=dict(refs or {}),
                              waves=1, simulated=2, cached=0, stopped="exhausted",
                              weights=dict(problem.weights))

    tab = _run_shipped_problem(qtbot, pdk, tmp_path, search)
    qtbot.waitUntil(lambda: tab.result is not None and not tab.running, timeout=5000)
    ran = tab.status_label.text()
    assert tab.shown_best.row.route.layer != "Metal3"
    assert not tab.weight_apply_button.isEnabled()  # nothing edited yet

    before = dict(tab._run_weights)
    tab.weight_delay.setValue(0.0)
    tab.weight_energy.setValue(0.75)
    assert tab.weight_apply_button.isEnabled()
    tab.weight_apply_button.click()

    assert tab.shown_best.row.route.layer == "Metal3"
    assert tab.status_label.text() == f"{ran} · ranked with the new weights"
    assert tab.summary_label.text().startswith("best: Metal3")
    assert tab.results.item(0, _column(tab, "Stages")).text() == "5"
    assert not tab.weight_apply_button.isEnabled()
    assert tab._weight_changes == []  # the run's own history is untouched

    # A resumed session shows the same ranking and says so too.
    resumed = _live_gui_window(qtbot, pdk, tmp_path, search).optimize_tab
    resumed.restore_state(tab.capture_state())
    assert resumed.shown_best.row.route.layer == "Metal3"
    assert resumed.status_label.text().endswith(" · ranked with the new weights")
    assert not resumed.weight_apply_button.isEnabled()

    # The run's own weights bring back the run's own answer and status line.
    for metric, slider in tab.weight_sliders.items():
        slider.setValue(before.get(metric, 0.0))
    tab.weight_apply_button.click()
    assert tab.shown_best.row.route.layer != "Metal3"
    assert tab.status_label.text() == ran


def test_apply_weights_reranks_a_stopped_run(qtbot, pdk, tmp_path):
    from longhaul.errors import Cancelled

    def search(schedule, problem, *, on_row=None, refs=None, cancel=None, **_kwargs):
        rows = _two_rows(schedule, problem)
        if refs is not None:
            refs.update({"delay": 2e-9, "energy": 1e-12})
        _emit(rows, on_row)
        assert cancel is not None and cancel.wait(10)
        raise Cancelled("stopped")

    tab = _run_shipped_problem(qtbot, pdk, tmp_path, search)
    qtbot.waitUntil(lambda: tab.shown_best is not None, timeout=5000)
    tab.cancel()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    assert tab.result is None
    tab.weight_delay.setValue(0.0)
    tab.weight_energy.setValue(0.75)
    assert tab.weight_apply_button.isEnabled()
    tab.weight_apply_button.click()
    assert tab.shown_best.row.route.layer == "Metal3"


def test_weights_notice_shows_for_ten_seconds_and_log_has_info(
        qtbot, pdk, tmp_path, caplog):
    import logging
    import threading

    from longhaul.optimize import OptimizeResult
    from longhaul.optimize_spec import load_problem

    started = threading.Event()
    record_now = threading.Event()
    release = threading.Event()

    def fake(schedule, problem, *, live_weights: LiveWeights | None = None,
             on_row=None, refs=None,
             cancel=None, progress=None, **kwargs):
        assert live_weights is not None
        tech = schedule.tech
        base = problem.base_route(tech.cfg, tech.catalog, tech.stack)
        row = CandidateRow(route=base, status="met",
                           max_tran_ns=problem.max_tran_ns,
                           delay_late_s=1e-9, energy_cycle_j=1e-12, n_stages=3)
        if refs is not None:
            refs.update({"delay": 1e-9, "energy": 1e-12})
        live_weights.note_launch()
        if on_row is not None:
            on_row(row)
        started.set()
        assert record_now.wait(10)
        live_weights.note_launch()
        assert release.wait(10)
        weights = live_weights.weights()
        return OptimizeResult(rows=[row], best=row, refs=dict(refs or {}),
                              waves=1, simulated=1, cached=0,
                              stopped="exhausted", weights=weights,
                              weight_changes=live_weights.changes)

    w = _live_gui_window(qtbot, pdk, tmp_path, fake)
    tab = w.optimize_tab
    w.main_tabs.setCurrentIndex(2)
    now = [100.0]
    tab._clock = lambda: now[0]
    tab.set_problem(load_problem(SHIPPED_PROBLEM))
    caplog.set_level(logging.INFO, logger="optimize")
    tab.run_button.click()
    qtbot.waitUntil(started.is_set, timeout=5000)
    tab.weight_energy.setValue(1.0)
    tab.weight_apply_button.click()
    record_now.set()
    qtbot.waitUntil(lambda: len(tab._weight_changes) == 1, timeout=5000)
    qtbot.waitUntil(
        lambda: tab.status_label.text() == "weights changed at point 1", timeout=5000)
    assert any("weights changed at point 1" in rec.getMessage()
               for rec in caplog.records)
    # Ten seconds later the notice expires and the running summary returns.
    now[0] += 11.0
    tab._on_rate_tick()
    assert tab.status_label.text().startswith("running:")
    release.set()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    assert tab._weight_changes[0].after_points == 1


def test_two_applies_before_next_launch_record_only_the_second(
        qtbot, pdk, tmp_path):
    import threading

    from longhaul.optimize import OptimizeResult
    from longhaul.optimize_spec import load_problem

    started = threading.Event()
    launch = threading.Event()
    release = threading.Event()

    def fake(schedule, problem, *, live_weights: LiveWeights | None = None,
             on_row=None, refs=None,
             cancel=None, progress=None, **kwargs):
        assert live_weights is not None
        tech = schedule.tech
        base = problem.base_route(tech.cfg, tech.catalog, tech.stack)
        row = CandidateRow(route=base, status="met",
                           max_tran_ns=problem.max_tran_ns,
                           delay_late_s=1e-9, energy_cycle_j=1e-12, n_stages=3)
        if refs is not None:
            refs.update({"delay": 1e-9, "energy": 1e-12})
        live_weights.note_launch()
        if on_row is not None:
            on_row(row)
        started.set()
        assert launch.wait(10)
        live_weights.note_launch()
        assert release.wait(10)
        weights = live_weights.weights()
        return OptimizeResult(rows=[row], best=row, refs=dict(refs or {}),
                              waves=1, simulated=1, cached=0,
                              stopped="exhausted", weights=weights,
                              weight_changes=live_weights.changes)

    w = _live_gui_window(qtbot, pdk, tmp_path, fake)
    tab = w.optimize_tab
    w.main_tabs.setCurrentIndex(2)
    now = [10.0]
    tab._clock = lambda: now[0]
    tab.set_problem(load_problem(SHIPPED_PROBLEM))
    tab.run_button.click()
    qtbot.waitUntil(started.is_set, timeout=5000)
    tab.weight_delay.setValue(0.0)
    tab.weight_energy.setValue(0.5)
    tab.weight_apply_button.click()
    tab.weight_energy.setValue(0.8)
    tab.weight_apply_button.click()
    assert len(tab._live_weights.changes) == 0
    launch.set()
    qtbot.waitUntil(lambda: len(tab._weight_changes) == 1, timeout=5000)
    assert tab._weight_changes[0].weights["energy"] == 0.8
    assert tab._weight_changes[0].after_points == 1
    release.set()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    assert len(tab.result.weight_changes) == 1
    assert tab.result.weight_changes[0].weights["energy"] == 0.8


def test_apply_then_cancel_before_any_launch_records_nothing(
        qtbot, pdk, tmp_path):
    import threading

    from longhaul.optimize import OptimizeResult
    from longhaul.optimize_spec import load_problem

    started = threading.Event()
    release = threading.Event()

    def fake(schedule, problem, *, live_weights: LiveWeights | None = None,
             on_row=None, refs=None,
             cancel=None, progress=None, **kwargs):
        assert live_weights is not None
        tech = schedule.tech
        base = problem.base_route(tech.cfg, tech.catalog, tech.stack)
        row = CandidateRow(route=base, status="met",
                           max_tran_ns=problem.max_tran_ns,
                           delay_late_s=1e-9, energy_cycle_j=1e-12, n_stages=3)
        if refs is not None:
            refs.update({"delay": 1e-9, "energy": 1e-12})
        started.set()
        assert release.wait(10)
        return OptimizeResult(rows=[row], best=row, refs=dict(refs or {}),
                              waves=1, simulated=0, cached=1, stopped="cancelled",
                              weights=live_weights.weights(),
                              weight_changes=live_weights.changes)

    w = _live_gui_window(qtbot, pdk, tmp_path, fake)
    tab = w.optimize_tab
    w.main_tabs.setCurrentIndex(2)
    tab.set_problem(load_problem(SHIPPED_PROBLEM))
    tab.run_button.click()
    qtbot.waitUntil(started.is_set, timeout=5000)
    tab.weight_delay.setValue(0.0)
    tab.weight_energy.setValue(1.0)
    tab.weight_apply_button.click()
    release.set()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    assert tab._weight_changes == []
    assert tab.result.weight_changes == ()


def test_resume_replays_recorded_weight_changes(qtbot, pdk, tmp_path):
    from longhaul.gui.main_window import MainWindow
    from longhaul.optimize import OptimizeResult
    from longhaul.optimize_spec import WeightChange, load_problem

    changes = [WeightChange(
        1, {"delay": 0.0, "window": 0.0, "energy": 1.0, "area": 0.0,
            "um_per_bit": 0.0, "worst_tran": 0.0,
            "ir_drop": 0.0, "tracks_per_bit": 0.0})]

    def fake(schedule, problem, *, live_weights: LiveWeights | None = None,
             on_row=None, refs=None,
             cancel=None, progress=None, **kwargs):
        assert live_weights is not None
        tech = schedule.tech
        base = problem.base_route(tech.cfg, tech.catalog, tech.stack)
        moved = replace(base, layer="Metal3")
        a = CandidateRow(route=base, status="met", max_tran_ns=problem.max_tran_ns,
                         delay_late_s=1e-9, energy_cycle_j=6e-12, n_stages=3)
        b = CandidateRow(route=moved, status="met", max_tran_ns=problem.max_tran_ns,
                         delay_late_s=3e-9, energy_cycle_j=1e-12, n_stages=5)
        if refs is not None:
            refs.update({"delay": 2e-9, "energy": 1e-12})
        if live_weights is not None:
            live_weights.note_launch()
            live_weights.apply(changes[0].weights)
            live_weights.note_launch()
            weights = live_weights.weights()
            recorded = live_weights.changes
        else:
            weights = changes[0].weights
            recorded = tuple(changes)
        if on_row is not None:
            on_row(a)
            on_row(b)
        return OptimizeResult(rows=[a, b], best=b, refs=dict(refs or {}),
                              waves=1, simulated=2, cached=0,
                              stopped="exhausted", weights=weights,
                              weight_changes=recorded)

    w = _live_gui_window(qtbot, pdk, tmp_path, fake)
    tab = w.optimize_tab
    w.main_tabs.setCurrentIndex(2)
    tab.set_problem(load_problem(SHIPPED_PROBLEM))
    tab.run_button.click()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    assert len(tab._weight_changes) == 1
    # The run's optimize.toml carries the recorded change table.
    path = tmp_path / "saved.toml"
    tab.save_to(path)
    text = path.read_text()
    assert "[[optimize.weight_changes]]" in text and "after_points = 1" in text
    snapshot = tab.capture_state()
    assert "[[optimize.weight_changes]]" in snapshot["run"]["problem_toml"]
    # Restore into a fresh window: recorded changes replay to the final weights
    # and the table/best are scored with them.
    w2 = MainWindow(fake_tech(pdk, tmp_path), solve_fn=make_fake, debounce_ms=0,
                    optimize_search_fn=fake)
    qtbot.addWidget(keep_alive(w2))
    w2.optimize_tab.restore_state(snapshot)
    restored = w2.optimize_tab
    assert restored._weight_changes == changes
    restored_problem = restored._scoring_problem()
    assert restored_problem is not None
    assert restored_problem.weights == changes[0].weights
    assert restored.shown_best is not None
    assert restored.shown_best.row.route.layer == "Metal3"
    assert restored.result is not None
    assert "weights changed at point 1" in restored._finished_summary_text(
        restored.result, 1.0)


def test_saving_a_loaded_study_keeps_its_objective_not_the_previous_runs_weights(
        qtbot, pdk, tmp_path):
    """A previous run's live weight history belongs only to that run."""
    from longhaul.optimize import OptimizeResult
    from longhaul.optimize_spec import WeightChange, load_problem

    changed = {"delay": 0.0, "window": 0.0, "energy": 1.0, "area": 0.0,
               "um_per_bit": 0.0, "worst_tran": 0.0,
               "ir_drop": 0.0, "tracks_per_bit": 0.0}

    def fake(schedule, problem, *, live_weights: LiveWeights | None = None,
             on_row=None, refs=None, **kwargs):
        tech = schedule.tech
        base = problem.base_route(tech.cfg, tech.catalog, tech.stack)
        row = CandidateRow(route=base, status="met", max_tran_ns=problem.max_tran_ns,
                           delay_late_s=1e-9, energy_cycle_j=1e-12, n_stages=3)
        if refs is not None:
            refs.update({"delay": 1e-9, "energy": 1e-12})
        if live_weights is not None:
            live_weights.note_launch()
            live_weights.apply(changed)
            live_weights.note_launch()
        if on_row is not None:
            on_row(row)
        return OptimizeResult(rows=[row], best=row, refs=dict(refs or {}), waves=1,
                              simulated=1, cached=0, stopped="exhausted",
                              weights=dict(changed),
                              weight_changes=(WeightChange(1, dict(changed)),))

    w = MainWindow(fake_tech(pdk, tmp_path), solve_fn=make_fake(),
                   debounce_ms=0, optimize_search_fn=fake)
    qtbot.addWidget(keep_alive(w))
    tab = w.optimize_tab
    w.main_tabs.setCurrentIndex(2)
    tab.set_problem(load_problem(SHIPPED_PROBLEM))
    tab.run_button.click()
    qtbot.waitUntil(lambda: not tab.running and tab.result is not None, timeout=5000)
    assert len(tab._weight_changes) == 1

    # The run's own file records its initial objective and the live change.
    run_file = tmp_path / "run.optimize.toml"
    tab.save_to(run_file)
    saved_run = load_problem(run_file)
    assert saved_run.weights["delay"] == 1.0
    assert saved_run.final_weights == changed

    # Editing anything else in the study after the run makes it a new study: it
    # keeps the weights on the sliders and none of the old run's schedule.
    tab.knobs["spacing_factor"].set_locked(2.0)
    edited_knob_file = tmp_path / "edited-knob.optimize.toml"
    tab.save_to(edited_knob_file)
    saved_knob = load_problem(edited_knob_file)
    assert saved_knob.weights == tab.problem().weights
    assert saved_knob.weight_changes == ()
    # Putting the study back the way it ran restores the run's history.
    tab.knobs["spacing_factor"].set_locked(1.0)
    tab.save_to(run_file)
    assert load_problem(run_file).final_weights == changed

    # The new objective must remain in force when the saved draft runs.
    tab.weight_delay.setValue(0.5)
    edited_file = tmp_path / "edited.optimize.toml"
    tab.save_to(edited_file)
    saved_edited = load_problem(edited_file)
    assert saved_edited.weights["delay"] == 0.5
    assert saved_edited.final_weights == saved_edited.weights
    assert saved_edited.weight_changes == ()

    # A different study loaded into the tab keeps its own objective, scaled
    # into the slider range, and has no reason to inherit the previous run's
    # recorded change.
    text = SHIPPED_PROBLEM.read_text().replace(
        'name = "delay-example"', 'name = "other"')
    text = re.sub(r"^delay\s*=\s*[0-9.]+", "delay = 7.0", text, count=1,
                  flags=re.MULTILINE)
    other_path = tmp_path / "other.optimize.toml"
    other_path.write_text(text)
    other = load_problem(other_path)
    assert other.weights["delay"] == 7.0 and not other.weight_changes
    normalized_other = {metric: weight / 7.0 for metric, weight in other.weights.items()}
    tab.load_from(other_path)
    assert tab.problem().weights == normalized_other

    other_file = tmp_path / "saved-other.optimize.toml"
    tab.save_to(other_file)
    saved_other = load_problem(other_file)
    assert saved_other.name == "other"
    assert saved_other.weights == normalized_other
    assert saved_other.weight_changes == ()
    assert saved_other.final_weights == normalized_other
    # The displayed run's history is still intact for capture/resume.
    assert len(tab._weight_changes) == 1

    # A snapshot from before history_owned existed must not apply this run's
    # changes to the loaded study when restored and saved.
    snapshot = w.capture_state()["optimize"]
    assert snapshot["run"]["history_owned"] is False
    del snapshot["run"]["history_owned"]
    w2 = MainWindow(fake_tech(pdk, tmp_path), solve_fn=make_fake(),
                    debounce_ms=0, optimize_search_fn=fake)
    qtbot.addWidget(keep_alive(w2))
    w2.optimize_tab.restore_state(snapshot)
    restored = w2.optimize_tab
    assert restored._weight_history_owned is False
    old_file = tmp_path / "old-snapshot.optimize.toml"
    restored.save_to(old_file)
    saved_old = load_problem(old_file)
    assert saved_old.weights == normalized_other
    assert saved_old.weight_changes == ()
    w2.close()
    w.close()


def test_save_and_load_preserves_table_and_graph_view_configuration(qtbot, pdk, tmp_path):
    from longhaul.config import OPTIMIZE_COLUMN_IDS
    from longhaul.gui.table_filter import Excluded
    from longhaul.gui.table_filter import Range as FilterRange
    from longhaul.optimize_spec import load_problem

    w1 = MainWindow(fake_tech(pdk, tmp_path), solve_fn=make_fake(), debounce_ms=0)
    qtbot.addWidget(keep_alive(w1))
    tab1 = w1.optimize_tab
    base = load_problem(SHIPPED_PROBLEM)
    locked = {k: v for k, v in base.locked.items() if k not in ("layer", "family")}
    free = {**base.free, "layer": "all", "family": "all"}
    tab1.set_problem(replace(base, locked=locked, free=free))

    # Configure table: Show filter, column order & hidden columns, sort, and column filters.
    tab1.filter_combo.setCurrentText("Feasible")
    custom_order = [
        "energy_cycle_j", "delay_late_s",
        *(k for k in OPTIMIZE_COLUMN_IDS if k not in ("energy_cycle_j", "delay_late_s")),
    ]
    tab1._store_column_layout(
        custom_order,
        ["sigma_early_s", "sigma_late_s"],
    )
    tab1._on_sort_indicator(
        next(i + 1 for i, c in enumerate(tab1._specs()) if c.key == "energy_cycle_j"),
        Qt.SortOrder.DescendingOrder,
    )
    tab1.set_column_filter("Routing layer", Excluded(frozenset({"Metal1"})))
    tab1.set_column_filter("Energy (pJ)", FilterRange(lo=0.25, hi=8.0, keep_missing=True))

    # Configure graph: X, Y, Color, Size, Symbol, log X, log Y.
    tab1.x_combo.setCurrentIndex(tab1.x_combo.findData("Area (µm²)"))
    tab1.y_combo.setCurrentIndex(tab1.y_combo.findData("Energy (pJ)"))
    tab1.color_combo.setCurrentIndex(tab1.color_combo.findData("Routing layer"))
    tab1.size_combo.setCurrentIndex(tab1.size_combo.findData("Area (µm²)"))
    tab1.symbol_combo.setCurrentIndex(tab1.symbol_combo.findData("Family"))
    tab1.log_x.setChecked(True)
    tab1.log_y.setChecked(False)

    saved_path = tmp_path / "with-view.optimize.toml"
    tab1.save_to(saved_path)

    parsed = load_problem(saved_path)
    assert parsed.view is not None
    assert parsed.view.table.show == "Feasible"
    assert parsed.view.table.sort_column == "energy_cycle_j"
    assert parsed.view.table.sort_order == "desc"
    assert parsed.view.table.column_order is not None
    assert parsed.view.table.column_order[:2] == ("energy_cycle_j", "delay_late_s")
    assert set(parsed.view.table.hidden_columns or ()) >= {"sigma_early_s", "sigma_late_s"}
    assert "Routing layer" in parsed.view.table.filters
    assert "Energy (pJ)" in parsed.view.table.filters
    assert parsed.view.graph.x == "Area (µm²)"
    assert parsed.view.graph.y == "Energy (pJ)"
    assert parsed.view.graph.color == "Routing layer"
    assert parsed.view.graph.size == "Area (µm²)"
    assert parsed.view.graph.symbol == "Family"
    assert parsed.view.graph.log_x is True
    assert parsed.view.graph.log_y is False

    # Load into a brand-new MainWindow and verify both table and graph view restore.
    w2 = MainWindow(fake_tech(pdk, tmp_path), solve_fn=make_fake(), debounce_ms=0)
    qtbot.addWidget(keep_alive(w2))
    tab2 = w2.optimize_tab
    tab2.load_from(saved_path)

    assert tab2.filter_combo.currentText() == "Feasible"
    assert tab2._user_sorted is True
    assert tab2._sort_order == Qt.SortOrder.DescendingOrder
    assert tab2._specs()[tab2._sort_section - 1].key == "energy_cycle_j"
    assert tab2.column_filters() == {
        "Routing layer": Excluded(frozenset({"Metal1"})),
        "Energy (pJ)": FilterRange(lo=0.25, hi=8.0, keep_missing=True),
    }
    assert tab2.tech.cfg.optimize_column_order[:2] == ("energy_cycle_j", "delay_late_s")
    assert {"sigma_early_s", "sigma_late_s"} <= set(tab2.tech.cfg.optimize_hidden_columns)
    assert tab2.x_combo.currentData() == "Area (µm²)"
    assert tab2.y_combo.currentData() == "Energy (pJ)"
    assert tab2.color_combo.currentData() == "Routing layer"
    assert tab2.size_combo.currentData() == "Area (µm²)"
    assert tab2.symbol_combo.currentData() == "Family"
    assert tab2.log_x.isChecked() is True
    assert tab2.log_y.isChecked() is False

    # Sidebar shows resolved end-load cell name, table exposes route/cell area/mm,
    # and time-column filters remap cleanly across ns <-> ps unit switches.
    assert tab2.end_load_label.text() == "sg13cmos5l_buf_4"
    spec_keys = {c.key for c in tab2._specs()}
    assert {"cell_area_per_mm_um2", "route_area_per_mm_um2"} <= spec_keys
    tab2._column_filters["Late variation delay (ns)"] = FilterRange(lo=0.5, hi=2.0)
    assert tab2._prune_filters({"Late variation delay (ps)", "Energy (pJ)"}) is True
    assert "Late variation delay (ns)" not in tab2._column_filters
    assert tab2._column_filters["Late variation delay (ps)"] == FilterRange(lo=500.0, hi=2000.0)

    w2.close()
    w1.close()


def test_worst_tran_scores_measured_slew_not_max_tran_knob(pdk):
    from helpers import route as make_route
    from longhaul.optimize import CandidateRow, objective, references
    from longhaul.optimize_spec import Problem

    r = make_route(pdk)
    problem = Problem(
        name="tran-test", locked={"length_um": r.length_um},
        free={"max_tran_ns": (0.35, 0.45, 0.55)},
        weights={"delay": 0.0, "window": 0.0, "energy": 0.0,
                 "area": 0.0, "um_per_bit": 0.0, "worst_tran": 1.0},
        max_tran_ns=0.45,
    )
    # Same integer stage count (N=4) at two tighter/looser max_tran_ns limits
    # yields the exact same physical circuit and measured worst_tran_s: equal score.
    n4_tight = CandidateRow(route=r, status="met", max_tran_ns=0.35, n_stages=4,
                            delay_late_s=2e-9, worst_tran_s=0.31e-9,
                            energy_cycle_j=2e-12, area_um2=100.0)
    n4_loose = CandidateRow(route=r, status="met", max_tran_ns=0.45, n_stages=4,
                            delay_late_s=2e-9, worst_tran_s=0.31e-9,
                            energy_cycle_j=2e-12, area_um2=100.0)
    n3_slower = CandidateRow(route=r, status="met", max_tran_ns=0.55, n_stages=3,
                             delay_late_s=2e-9, worst_tran_s=0.48e-9,
                             energy_cycle_j=1.5e-12, area_um2=75.0)
    refs = references(problem, n4_loose)
    assert refs == {"worst_tran": pytest.approx(0.31e-9)}
    assert objective(problem, n4_tight, refs) == pytest.approx(1.0)
    assert objective(problem, n4_loose, refs) == pytest.approx(1.0)
    assert objective(problem, n3_slower, refs) == pytest.approx(0.48 / 0.31)


def test_optimize_sidebar_splits_weights_and_config_with_vertical_splitter(win):
    from PyQt6.QtWidgets import QSplitter

    win.main_tabs.setCurrentIndex(2)
    tab = win.optimize_tab
    assert isinstance(tab.config_split, QSplitter)
    assert tab.config_split.orientation() == Qt.Orientation.Vertical
    assert tab.config_split.count() == 2
    assert not tab.config_split.childrenCollapsible()
    top = tab.config_split.widget(0)
    bottom = tab.config_split.widget(1)
    assert top is tab.weights_scroll
    assert tab.weights_scroll.isAncestorOf(tab.weighted_box)
    assert tab.weights_scroll.isAncestorOf(tab.weight_worst_tran.track)
    assert tab.weights_scroll.isAncestorOf(tab.weight_worst_tran._name_label)
    assert bottom.isAncestorOf(tab.copy_button)
    assert bottom.isAncestorOf(tab.settings_scroll)
    assert not tab.settings_scroll.isAncestorOf(tab.copy_button)
    assert not tab.settings_scroll.isAncestorOf(tab.weighted_box)
    assert not tab.config_split.isAncestorOf(tab.run_button)
    assert not tab.config_split.isAncestorOf(tab.weight_apply_button)


def test_criteria_picker_adds_removes_guards_last_and_updates_pareto_caption(win):
    from longhaul.optimize import CandidateRow

    win.main_tabs.setCurrentIndex(2)
    tab = win.optimize_tab
    tab.show()

    # Fresh Optimize tab starts with only Late variation delay active.
    assert tab._active_criteria == {"delay"}
    assert tab.weight_delay._name_label.isVisibleTo(tab)
    assert not tab.weight_ir_drop._name_label.isVisibleTo(tab)
    assert not tab.weight_tracks_per_bit._name_label.isVisibleTo(tab)
    assert not tab.weight_remove_buttons["delay"].isEnabled()
    tab._sync_criteria_menu()
    assert tab.criteria_actions["delay"].isChecked()
    assert not tab.criteria_actions["delay"].isEnabled()

    # Adding IR drop and Tracks / bit starts them at 0.5 and reveals their rows.
    tab.set_criterion_active("ir_drop", True)
    tab.set_criterion_active("tracks_per_bit", True)
    assert tab.weight_ir_drop.value() == pytest.approx(0.5)
    assert tab.weight_tracks_per_bit.value() == pytest.approx(0.5)
    assert tab.weight_ir_drop._name_label.isVisibleTo(tab)
    assert tab.weight_tracks_per_bit._name_label.isVisibleTo(tab)
    assert tab.weight_remove_buttons["delay"].isEnabled()

    # Dragging an active slider to 0.0 keeps it visible until Apply criteria.
    tab.weight_tracks_per_bit.setValue(0.0)
    assert "tracks_per_bit" in tab._active_criteria
    assert tab.weight_tracks_per_bit._name_label.isVisibleTo(tab)

    # Removing via × immediately hides the row and zeros its weight.
    tab.weight_remove_buttons["ir_drop"].click()
    assert "ir_drop" not in tab._active_criteria
    assert not tab.weight_ir_drop._name_label.isVisibleTo(tab)
    assert tab.weight_ir_drop.value() == 0.0

    # Refuses removing the last active criterion.
    tab.set_criterion_active("tracks_per_bit", False)
    tab.set_criterion_active("delay", False)
    assert tab._active_criteria == {"delay"}
    assert tab.weight_delay._name_label.isVisibleTo(tab)

    # Apply criteria drops a zeroed row and updates the dynamic Pareto caption.
    tab.set_criterion_active("ir_drop", True)
    tab.weight_tracks_per_bit.setValue(0.0)
    tab._active_criteria.add("tracks_per_bit")
    tab._sync_criteria_visibility()
    route = tab.problem().base_route(tab.tech.cfg, tab.tech.catalog, tab.tech.stack)
    tab._problem = tab.problem()
    tab._run_weights = {"delay": 1.0}
    tab._refs = {"delay": 1e-9, "ir_drop": 4.0, "tracks_per_bit": 2.0}
    tab.rows = [CandidateRow(
        route=route, status="met", max_tran_ns=tab._problem.max_tran_ns,
        delay_late_s=1e-9, energy_cycle_j=1e-12, area_um2=10.0,
        ir_drop_pct=4.0, tracks_per_bit=2)]
    tab.apply_weights()
    assert "tracks_per_bit" not in tab._active_criteria
    assert not tab.weight_tracks_per_bit._name_label.isVisibleTo(tab)
    assert "late variation delay and IR drop (%)" in tab.filter_status.text()

    # Re-enable tracks_per_bit and verify caption tracks active criteria.
    tab.set_criterion_active("tracks_per_bit", True)
    tab.apply_weights()
    assert "tracks/bit" in tab.filter_status.text()


def test_optimize_toml_saves_column_layout_only_as_override(qtbot, pdk, tmp_path):
    from longhaul.config import OPTIMIZE_COLUMN_IDS
    from longhaul.optimize_spec import load_problem

    tech = fake_tech(pdk, tmp_path)
    tech.cfg = replace(
        tech.cfg,
        optimize_column_order=tuple(OPTIMIZE_COLUMN_IDS),
        optimize_hidden_columns=("sigma_early_s",),
    )
    w = MainWindow(tech, solve_fn=make_fake(), debounce_ms=0)
    qtbot.addWidget(keep_alive(w))
    tab = w.optimize_tab
    base = load_problem(SHIPPED_PROBLEM)
    tab.set_problem(base)

    # Matching config.toml defaults: neither column_order nor hidden_columns is written.
    default_path = tmp_path / "default.optimize.toml"
    tab.save_to(default_path)
    default_parsed = load_problem(default_path)
    assert default_parsed.view is not None
    assert default_parsed.view.table.column_order is None
    assert default_parsed.view.table.hidden_columns is None

    # Diverging hidden columns only writes hidden_columns (not column_order).
    tab._store_column_layout(OPTIMIZE_COLUMN_IDS, ["sigma_early_s", "sigma_late_s"])
    hidden_path = tmp_path / "hidden-override.optimize.toml"
    tab.save_to(hidden_path)
    hidden_parsed = load_problem(hidden_path)
    assert hidden_parsed.view is not None
    assert hidden_parsed.view.table.column_order is None
    assert set(hidden_parsed.view.table.hidden_columns or ()) == {
        "sigma_early_s", "sigma_late_s"}

    # Loading a study without overrides restores the config.toml default layout.
    tab.load_from(default_path)
    assert tab.tech.cfg.optimize_hidden_columns == ("sigma_early_s",)

    # Loading the override study restores its override.
    tab.load_from(hidden_path)
    assert set(tab.tech.cfg.optimize_hidden_columns) == {
        "sigma_early_s", "sigma_late_s"}

    # Updating columns via the Config dialog (from_columns=False) updates the default.
    settings = tab._layout_settings(OPTIMIZE_COLUMN_IDS, ["sigma_early_s", "sigma_late_s"])
    w.apply_config_settings(settings, from_columns=False)
    updated_path = tmp_path / "after-config.optimize.toml"
    tab.save_to(updated_path)
    updated_parsed = load_problem(updated_path)
    assert updated_parsed.view is not None
    assert updated_parsed.view.table.column_order is None
    assert updated_parsed.view.table.hidden_columns is None


def test_equation_mode_prefill_validate_apply_and_round_trip(win, tmp_path):
    from longhaul.optimize import CandidateRow
    from longhaul.optimize_spec import load_problem

    win.main_tabs.setCurrentIndex(2)
    tab = win.optimize_tab
    tab.set_criterion_active("ir_drop", True)
    tab.weight_delay.setValue(1.0)
    tab.weight_ir_drop.setValue(0.5)

    # Switching to Equation prefills from active sliders and disables Criteria…
    tab.set_objective_mode("equation")
    assert tab.objective_mode() == "equation"
    assert not tab.criteria_button.isEnabled()
    assert tab.equation_edit.toPlainText().strip() == (
        "delay / delay_ref + 0.5 * (ir_drop / ir_drop_ref)"
    )
    assert "valid" in tab.equation_status.text()

    # Preserves both states when toggling back and forth.
    tab.equation_edit.setPlainText("delay / delay_ref + 2 * max(0, ir_drop - 3.0)**2")
    tab.set_objective_mode("weighted")
    assert tab.criteria_button.isEnabled()
    assert tab.weight_ir_drop.value() == pytest.approx(0.5)
    tab.set_objective_mode("equation")
    assert tab.equation_edit.toPlainText().strip() == (
        "delay / delay_ref + 2 * max(0, ir_drop - 3.0)**2"
    )

    # Invalid expression reports inline error and blocks saving problem().
    tab.equation_edit.setPlainText("42")
    assert "at least one candidate metric" in tab.equation_status.text()
    assert not tab.run_button.isEnabled()

    # Apply criteria re-ranks with the equation and updates Pareto caption.
    tab.equation_edit.setPlainText("delay / delay_ref + 2 * max(0, ir_drop - 3.0)**2")
    assert tab.run_button.isEnabled()
    route = tab.problem().base_route(tab.tech.cfg, tab.tech.catalog, tab.tech.stack)
    tab._problem = tab.problem()
    tab._run_weights = {"delay": 1.0}
    tab._run_expression = None
    tab._refs = {"delay": 1e-9}
    tab.rows = [
        CandidateRow(
            route=route, status="met", max_tran_ns=tab._problem.max_tran_ns,
            delay_late_s=0.8e-9, energy_cycle_j=1e-12, area_um2=10.0,
            ir_drop_pct=5.0,
        ),
        CandidateRow(
            route=replace(route, drive=1), status="met",
            max_tran_ns=tab._problem.max_tran_ns,
            delay_late_s=1.2e-9, energy_cycle_j=1e-12, area_um2=10.0,
            ir_drop_pct=2.0,
        ),
    ]
    tab._update_weight_apply_button()
    assert tab.weight_apply_button.isEnabled()
    tab.apply_weights()
    assert tab._run_expression == "delay / delay_ref + 2 * max(0, ir_drop - 3.0)**2"
    assert "late variation delay and IR drop (%)" in tab.filter_status.text()

    # Save & reload preserves Equation mode.
    saved = tmp_path / "eq.optimize.toml"
    tab.save_to(saved)
    loaded = load_problem(saved)
    assert loaded.expression == "delay / delay_ref + 2 * max(0, ir_drop - 3.0)**2"
    tab.set_objective_mode("weighted")
    tab.load_from(saved)
    assert tab.objective_mode() == "equation"
    assert tab.equation_edit.toPlainText().strip() == loaded.expression
