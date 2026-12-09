"""The Optimize tab: knobs, weights, the run and Apply best."""

import threading
import time
from dataclasses import replace

import pytest
from conftest import REFERENCE_CONFIG
from helpers import canned_result, fake_tech, keep_alive
from PyQt6.QtCore import QItemSelectionModel, QPoint, Qt, QTimer
from test_gui import make_fake
from test_gui_sweep import configure

from longhaul.gui.jobs import Job
from longhaul.gui.main_window import MainWindow
from longhaul.optimize import CandidateRow, OptimizeResult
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
    # The anchored knobs have no Locked/Search row; spacing is always locked.
    assert "length_um" not in tab.knobs and "via_cuts" not in tab.knobs
    assert "ground_plane" not in tab.knobs and "end_load" not in tab.knobs
    assert "spacing_factor" not in tab.knobs
    # The searched knobs are all present, each with a Locked/Search field.
    for knob in ("layer", "drive", "width_factor", "max_tran_ns"):
        assert [tab.knobs[knob].mode.itemText(i)
                for i in range(tab.knobs[knob].mode.count())] == ["Locked", "Search"]


def test_freeing_a_knob_fills_a_sensible_grid(win):
    tab = win.optimize_tab
    tab._set_free("width_factor", True)
    width = tab.knobs["width_factor"]
    assert (width.lo.text(), width.hi.text(), width.step.text()) == ("1", "10", "0.5")
    tab._set_free("layer", True)
    assert tab.knobs["layer"].values.text() == "all"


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


@pytest.mark.parametrize("goal,energy_weight,header,delays", [
    ("Minimize delay", "0", "Late variation delay (ps)", [1000.0, 2000.0]),
    ("Weighted objective", "0", "Late variation delay (ps)", [1000.0, 2000.0]),
    ("Weighted objective", "1", "Objective", [2000.0, 1000.0]),
])
def test_new_results_start_sorted_by_the_run_objective(
        win, qtbot, goal, energy_weight, header, delays):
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
    tab.objective_combo.setCurrentText(goal)
    tab.weight_energy.setText(energy_weight)
    tab.results.sortItems(_column(tab, "Stages"), Qt.SortOrder.DescendingOrder)
    tab.run_button.click()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    assert tab.results.rowCount() == 2
    indicator = tab.results.horizontalHeader()
    assert indicator.sortIndicatorSection() == _column(tab, header)
    assert indicator.sortIndicatorOrder() == Qt.SortOrder.AscendingOrder
    delay_column = _column(tab, "Base delay (ps)")
    assert [float(tab.results.item(r, delay_column).text()) for r in range(2)] == delays

    area_column = _column(tab, "Area (um2)")
    tab.results.sortItems(area_column, Qt.SortOrder.DescendingOrder)
    tab.filter_combo.setCurrentText("All")
    assert indicator.sortIndicatorSection() == area_column
    assert indicator.sortIndicatorOrder() == Qt.SortOrder.DescendingOrder


def test_apply_best_sets_the_solve_tab(win, qtbot):
    tab = win.optimize_tab
    win.plane_combo.setCurrentText("Metal2")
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


def test_the_scatter_colours_by_stage_count_and_has_a_legend(win, qtbot):
    tab = win.optimize_tab
    win.main_tabs.setCurrentIndex(2)
    tab.run_button.click()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    ax = tab.figure.axes[0]
    labels = [t.get_text() for t in ax.get_legend().get_texts()]
    stages = sorted({r.n_stages for r in tab.rows if r.feasible})
    assert labels == [str(n) for n in stages]
    # One distinct colour per stage count, among the filled (non-ring) scatters.
    colours = set()
    for collection in ax.collections:
        faces = collection.get_facecolor()
        if len(faces) and faces[0][3] > 0 and len(collection.get_offsets()):
            colours.add(tuple(faces[0]))
    assert len(colours) >= len(stages)


def test_the_scatter_axes_start_at_zero(qtbot, pdk, tmp_path):
    tab = a_window(qtbot, pdk, tmp_path, interleaved_search)
    ax = tab.figure.axes[0]
    # Every point is positive, so autoscaling alone would leave a margin below it.
    assert ax.get_xlim()[0] == 0
    assert ax.get_ylim()[0] == 0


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
    groups = [(artist, views) for artist, views in tab.artist_candidates().items()
              if len(artist.get_facecolor()) and artist.get_facecolor()[0][3] > 0
              and len(views) == 2]
    assert groups, "no filled artist draws both candidates"
    artist, views = groups[0]
    by_area = sorted(zip((v.area_um2 for v in views), artist.get_sizes(), strict=True))
    # Four times the area metric, four times the marker area.
    assert by_area[1][1] / by_area[0][1] == pytest.approx(4.0)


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
    assert tab.selection_mark is None
    assert not tab.apply_selected_button.isEnabled()

    # A visible row still applies its own exact identity.
    tab.results.setCurrentCell(0, 0)
    chosen = tab.results.item(0, 0).data(Qt.ItemDataRole.UserRole)
    tab.apply_selected_button.click()
    assert w.route() == chosen.route
    assert w.max_tran_ns() == chosen.max_tran_ns


def test_categorical_plot_sizes_points_against_the_whole_plot(qtbot, pdk, tmp_path):
    from longhaul.gui.optimize_tab import DOT_MAX_PT2, RING_EXTRA_PT2

    def search(schedule, problem, *, cancel=None, progress=None, solve_fn=None,
               on_wave=None, on_row=None, refs=None):
        tech = schedule.tech
        base = problem.base_route(tech.cfg, tech.catalog, tech.stack)
        rows = [a_row(replace(base, length_um=1000.0), delay=1e-9, energy=2e-12,
                      area=100.0, n_stages=3),
                a_row(replace(base, length_um=2000.0), delay=4e-9, energy=1e-12,
                      area=400.0, n_stages=6)]
        if refs is not None:
            refs.update({"delay": 2e-9})
        _emit(rows, on_row)
        return OptimizeResult(rows=rows, best=rows[0], refs={"delay": 2e-9}, waves=1,
                              simulated=2, cached=0, stopped="converged")

    tab = a_window(qtbot, pdk, tmp_path, search)

    def filled_sizes():
        return {views[0].area_um2: artist.get_sizes()[0]
                for artist, views in tab.artist_candidates().items()
                if len(views) == 1 and len(artist.get_facecolor())
                and artist.get_facecolor()[0][3] > 0}

    # Different stage groups share one size scale: 400 um2 is the largest dot.
    assert filled_sizes()[100.0] == pytest.approx(40.0)
    assert filled_sizes()[400.0] == pytest.approx(DOT_MAX_PT2)
    ring_artist, ring_views = next(
        (artist, views) for artist, views in tab.artist_candidates().items()
        if len(views) == 2 and all(v.pareto for v in views)
        and artist.get_label() != "best" and artist.get_facecolor().shape == (0, 4))
    rings = dict(zip((v.area_um2 for v in ring_views),
                     ring_artist.get_sizes().tolist(), strict=True))
    assert rings[100.0] == pytest.approx(40.0 + RING_EXTRA_PT2)
    assert rings[400.0] == pytest.approx(DOT_MAX_PT2 + RING_EXTRA_PT2)

    # The numeric heat mode uses the same whole-plot scale.
    tab.color_combo.setCurrentIndex(tab.color_combo.findData("Area (um2)"))
    heat = [(artist, views) for artist, views in tab.artist_candidates().items()
            if len(views) == 2]
    assert heat
    artist, views = heat[0]
    sizes = sorted(zip((v.area_um2 for v in views), artist.get_sizes(), strict=True))
    assert [size for _area, size in sizes] == pytest.approx([40.0, DOT_MAX_PT2])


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
    tab._set_zoom((1500.0, 3000.0), (0.0, 10.0))
    tab.x_combo.setCurrentIndex(tab.x_combo.findData("Area (um2)"))
    xlim = tab.figure.axes[0].get_xlim()
    assert xlim[0] <= 100.0 <= xlim[1]
    assert xlim[0] <= 400.0 <= xlim[1]

    # A color-only change and a streaming redraw keep a valid zoom.
    tab._set_zoom((0.0, 1000.0), (0.0, 10.0))
    tab.color_combo.setCurrentText("Stages")
    assert tab.figure.axes[0].get_xlim() == pytest.approx((0.0, 1000.0))
    tab._draw(tab.views)
    assert tab.figure.axes[0].get_xlim() == pytest.approx((0.0, 1000.0))


def test_the_stages_legend_stays_in_the_upper_right_corner(qtbot, pdk, tmp_path):
    def search(schedule, problem, *, cancel=None, progress=None, solve_fn=None,
               on_wave=None, on_row=None, refs=None):
        tech = schedule.tech
        base = problem.base_route(tech.cfg, tech.catalog, tech.stack)
        rows = [a_row(replace(base, length_um=1000.0), delay=1e-9, energy=1e-12),
                a_row(replace(base, length_um=2000.0), delay=10e-9, energy=10e-12)]
        if refs is not None:
            refs.update({"delay": 2e-9})
        _emit(rows, on_row)
        return OptimizeResult(rows=rows, best=rows[0], refs={"delay": 2e-9}, waves=1,
                              simulated=2, cached=0, stopped="converged")

    tab = a_window(qtbot, pdk, tmp_path, search)
    ax = tab.figure.axes[0]
    tab.canvas.draw()
    legend = ax.get_legend()
    box = legend.get_window_extent().transformed(ax.transAxes.inverted())
    # Outside the axes on the right, so points never run under it.
    assert box.x0 >= 1.0 - 0.01
    # The title follows the theme's ink; legend titles ignore labelcolor.
    assert legend.get_title().get_color() == ax.xaxis.label.get_color()


def test_the_stages_legend_dots_are_all_one_size(qtbot, pdk, tmp_path):
    def search(schedule, problem, *, cancel=None, progress=None, solve_fn=None,
               on_wave=None, on_row=None, refs=None):
        tech = schedule.tech
        base = problem.base_route(tech.cfg, tech.catalog, tech.stack)
        rows = [a_row(replace(base, length_um=1000.0), area=50.0, n_stages=3),
                a_row(replace(base, length_um=2000.0), area=400.0, n_stages=3),
                a_row(replace(base, length_um=3000.0), area=100.0, n_stages=12)]
        if refs is not None:
            refs.update({"delay": 2e-9})
        _emit(rows, on_row)
        return OptimizeResult(rows=rows, best=rows[0], refs={"delay": 2e-9}, waves=1,
                              simulated=3, cached=0, stopped="converged")

    tab = a_window(qtbot, pdk, tmp_path, search)
    sizes = set()
    for handle in tab.figure.axes[0].get_legend().legend_handles:
        # A PathCollection handle carries marker areas; a Line2D proxy a markersize.
        if hasattr(handle, "get_sizes"):
            sizes.update(handle.get_sizes())
        else:
            sizes.add(handle.get_markersize())
    assert len(sizes) == 1, f"legend dots differ in size: {sorted(sizes)}"


def test_the_scatter_zooms_about_the_pointer_and_fits_back(qtbot, pdk, tmp_path):
    from matplotlib.backend_bases import MouseEvent

    tab = a_window(qtbot, pdk, tmp_path, interleaved_search)
    tab.canvas.draw()
    ax = tab.figure.axes[0]
    fitted = (ax.get_xlim(), ax.get_ylim())
    box = ax.get_window_extent()
    px, py = box.x0 + box.width * 0.7, box.y0 + box.height * 0.3
    anchor = ax.transData.inverted().transform((px, py))
    tab.canvas.callbacks.process(
        "scroll_event", MouseEvent("scroll_event", tab.canvas, px, py, button="up"))
    x0, x1 = ax.get_xlim()
    y0, y1 = ax.get_ylim()
    assert (x1 - x0) < 0.95 * (fitted[0][1] - fitted[0][0])
    # The data under the pointer keeps its place in the view.
    assert (anchor[0] - x0) / (x1 - x0) == pytest.approx(0.7, abs=0.02)
    assert (anchor[1] - y0) / (y1 - y0) == pytest.approx(0.3, abs=0.02)
    # A wave's redraw keeps the zoom...
    tab._refresh()
    ax = tab.figure.axes[0]
    assert ax.get_xlim() == pytest.approx((x0, x1))
    assert ax.get_ylim() == pytest.approx((y0, y1))
    # ...and a double-click fits it back.
    box = ax.get_window_extent()
    tab.canvas.callbacks.process(
        "button_press_event",
        MouseEvent("button_press_event", tab.canvas, box.x0 + 5, box.y0 + 5,
                   button=1, dblclick=True))
    assert ax.get_xlim() == pytest.approx(fitted[0])
    assert ax.get_ylim() == pytest.approx(fitted[1])


def test_the_scatter_pans_with_the_middle_button_and_f_fits(qtbot, pdk, tmp_path):
    from matplotlib.backend_bases import KeyEvent, MouseEvent

    tab = a_window(qtbot, pdk, tmp_path, interleaved_search)
    tab.canvas.draw()
    ax = tab.figure.axes[0]
    fitted = (ax.get_xlim(), ax.get_ylim())
    box = ax.get_window_extent()
    start = (box.x0 + box.width * 0.5, box.y0 + box.height * 0.5)
    end = (start[0] + 40, start[1] + 20)
    for name, point in (("button_press_event", start),
                        ("motion_notify_event", end),
                        ("button_release_event", end)):
        tab.canvas.callbacks.process(
            name, MouseEvent(name, tab.canvas, *point, button=2))
    # Both axes translate with the pointer and keep their width: a pan, not a zoom.
    x0, x1 = ax.get_xlim()
    y0, y1 = ax.get_ylim()
    assert x0 < fitted[0][0] and x1 < fitted[0][1]
    assert y0 < fitted[1][0] and y1 < fitted[1][1]
    assert (x1 - x0) == pytest.approx(fitted[0][1] - fitted[0][0])
    assert (y1 - y0) == pytest.approx(fitted[1][1] - fitted[1][0])
    tab.canvas.callbacks.process(
        "key_press_event", KeyEvent("key_press_event", tab.canvas, "f"))
    assert ax.get_xlim() == pytest.approx(fitted[0])
    assert ax.get_ylim() == pytest.approx(fitted[1])


def test_a_right_drag_draws_a_zoom_box(qtbot, pdk, tmp_path):
    from matplotlib.backend_bases import MouseEvent

    tab = a_window(qtbot, pdk, tmp_path, interleaved_search)
    tab.canvas.draw()
    ax = tab.figure.axes[0]
    fitted = (ax.get_xlim(), ax.get_ylim())
    box = ax.get_window_extent()
    start = (box.x0 + box.width * 0.2, box.y0 + box.height * 0.2)
    end = (box.x0 + box.width * 0.8, box.y0 + box.height * 0.7)
    tab.canvas.callbacks.process(
        "button_press_event", MouseEvent("button_press_event", tab.canvas, *start, button=3))
    tab.canvas.callbacks.process(
        "motion_notify_event", MouseEvent("motion_notify_event", tab.canvas, *end))
    assert tab._box_patch is not None
    tab.canvas.callbacks.process(
        "button_release_event", MouseEvent("button_release_event", tab.canvas, *end, button=3))
    assert tab._box_patch is None
    x0, x1 = ax.get_xlim()
    y0, y1 = ax.get_ylim()
    assert (x1 - x0) == pytest.approx(0.6 * (fitted[0][1] - fitted[0][0]), rel=0.05)
    assert (y1 - y0) == pytest.approx(0.5 * (fitted[1][1] - fitted[1][0]), rel=0.05)
    assert x0 >= 0 and y0 >= 0


def test_hover_text_goes_away_when_the_mouse_leaves_the_dot(qtbot, pdk, tmp_path):
    from matplotlib.backend_bases import MouseEvent

    tab = a_window(qtbot, pdk, tmp_path, interleaved_search)
    tab.canvas.draw()
    ax = tab.figure.axes[0]
    artist = next(a for a in tab.artist_candidates() if len(a.get_offsets()))
    x, y = artist.get_offsets()[0]
    px, py = ax.transData.transform((x, y))

    def move(x, y):
        event = MouseEvent("motion_notify_event", tab.canvas, x, y, button=None)
        tab.canvas.callbacks.process("motion_notify_event", event)
        tab.canvas.draw()

    move(px, py)
    assert tab._cursors.selections, "hovering a dot must select it"
    move(tab.canvas.width() - 5, tab.canvas.height() - 5)
    assert not tab._cursors.selections, "the hover text must go when the mouse leaves"
    # Leaving the canvas entirely sends no motion event, only a Qt Leave.
    from PyQt6.QtCore import QEvent

    move(px, py)
    assert tab._cursors.selections
    tab.canvas.leaveEvent(QEvent(QEvent.Type.Leave))
    assert not tab._cursors.selections, "leaving the canvas must hide the hover text"


def test_hover_text_lists_every_live_parameter(win):
    from longhaul.gui.optimize_tab import _hover_text
    from longhaul.optimize import scored_view

    tab = win.optimize_tab
    win.main_tabs.setCurrentIndex(2)
    tab.copy_from_main()
    tab._set_free("layer", True)
    tab._set_cell("layer", "all")
    problem = tab.problem()
    view = scored_view(problem, [a_row(tab._route())], {"delay": 2e-9})[0]
    text = _hover_text(view, problem, True)
    for field in ("Late variation delay", "Base delay", "Window", "Sigma early", "Sigma late",
                  "Energy", "Area", "Stages", "Limit", "Width", "Spacing",
                  "Plane", "Vth", "Cap mult", "Supply", "Length", "Objective"):
        assert field in text, f"{field} missing from hover text"
    # A locked knob says so, a free one does not.
    assert "Limit" in text and "(locked)" in text
    assert "Width 1 x min" in text


def test_hover_text_never_shows_an_unavailable_score_as_a_zero(win):
    from longhaul.gui.optimize_tab import _hover_text
    from longhaul.optimize import scored_view

    tab = win.optimize_tab
    win.main_tabs.setCurrentIndex(2)
    problem = tab.problem()
    view = scored_view(problem, [a_row(tab._route())], {})[0]
    assert view.score is None
    assert "Objective n/a" in _hover_text(view, problem, False)


def test_sorting_by_delay_orders_numerically(win, qtbot):
    from PyQt6.QtCore import Qt

    tab = win.optimize_tab
    win.main_tabs.setCurrentIndex(2)
    tab.run_button.click()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    delay_column = _column(tab, "Base delay (ps)")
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
    tab.results.sortItems(_column(tab, "Base delay (ps)"), Qt.SortOrder.DescendingOrder)
    slowest = tab.results.item(0, 0).data(Qt.ItemDataRole.UserRole)
    tab._apply_row(0, 0)
    assert win.route().layer == slowest.route.layer


# --- Task 2: one active job shared by every mode -------------------------------


def test_optimize_and_sweep_share_one_active_job(qtbot, pdk, tmp_path):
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

    # A second job cannot start while the optimizer owns the slot.
    w.main_tabs.setCurrentIndex(1)
    configure(w.sweep_tab)
    w.sweep_tab.run_button.click()
    assert not w.sweep_tab.running, "a sweep started while the optimizer was active"
    assert not sweep_started.is_set()
    # The optimizer's job still owns the busy state and the activity line.
    job_id = w.jobs.active_id
    assert job_id is not None and w.jobs.active.mode == "optimize"
    assert "optimize" in w.activity_text

    release.set()
    qtbot.waitUntil(lambda: not w.optimize_tab.running, timeout=5000)
    assert w.jobs.active is None or w.jobs.active.mode != "optimize"
    qtbot.waitUntil(lambda: not w.jobs.busy, timeout=5000)
    # With the slot free the same sweep starts, and then owns it.
    w.sweep_tab.run_button.click()
    qtbot.waitUntil(sweep_started.is_set, timeout=5000)
    assert w.jobs.active is not None and w.jobs.active.mode == "sweep"
    w.optimize_tab.run_button.click()
    assert not w.optimize_tab.running
    sweep_release.set()
    qtbot.waitUntil(lambda: not w.sweep_tab.running, timeout=5000)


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
    tab.cancel_button.click()
    release.set()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    # Cancel is its own outcome, and the rows that finished stay on screen.
    assert tab.status_label.text().startswith("cancelled:")
    assert "2 candidates kept" in tab.status_label.text()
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
    assert out.fixed == problem.fixed
    assert out.locked["max_tran_ns"] == problem.max_tran_ns == 0.4
    assert out.weights == problem.weights
    assert out.caps == problem.caps
    assert out.seed_max == problem.seed_max
    assert out.jobs == problem.jobs == 12
    assert out.budget_sims == problem.budget_sims
    assert out.tol == problem.tol
    assert out.restarts == problem.restarts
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
    win.plane_combo.setCurrentText("Metal1")
    win.over_combo.setCurrentText("none")
    route = win.route()
    tab = win.optimize_tab
    tab.copy_button.click()
    problem = tab.problem()
    assert problem.locked["ground_plane"] == route.ground_plane == "Metal1"
    assert problem.locked["over_layer"] == route.over_layer == "none"


def test_fixed_geometry_is_settable_but_not_searchable(win):
    tab = win.optimize_tab
    win.main_tabs.setCurrentIndex(2)
    # Anchored fields have no Locked/Search knob: they are always locked.
    assert "length_um" not in tab.knobs and "ground_plane" not in tab.knobs
    tab.length_edit.setText("4200")
    tab.length_edit.editingFinished.emit()
    tab.plane_combo.setCurrentText("one_below")
    tab.over_combo.setCurrentText("one_above")
    problem = tab.problem()
    assert problem.locked["length_um"] == 4200.0
    assert problem.locked["ground_plane"] == "one_below"
    assert problem.locked["over_layer"] == "one_above"
    assert not {"length_um", "ground_plane", "over_layer"} & set(problem.free)
    # A length that does not parse changes nothing.
    tab.length_edit.setText("nonsense")
    tab.length_edit.editingFinished.emit()
    assert tab.problem().locked["length_um"] == 4200.0


def test_explicit_top_over_lock_round_trips_through_the_gui(win, tmp_path):
    from dataclasses import replace as dataclass_replace

    from longhaul.optimize_spec import dump_problem, load_problem

    original = load_problem(SHIPPED_PROBLEM)
    problem = dataclass_replace(
        original, locked={**original.locked, "over_layer": "top"})
    tab = win.optimize_tab
    tab.set_problem(problem)
    assert tab.over_combo.currentText() == "top"
    out = tab.problem()
    assert out.locked["over_layer"] == "top"
    saved = tmp_path / "top.toml"
    saved.write_text(dump_problem(out))
    assert load_problem(saved).locked["over_layer"] == "top"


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
    assert "length_um" in tab.status_label.text()
    assert tab.problem().locked["length_um"] == 5000.0

    tab.run_button.click()
    assert starts == [] and "length_um" in tab.status_label.text()

    target = tmp_path / "saved.toml"
    monkeypatch.setattr(optimize_tab_module.QFileDialog, "getSaveFileName",
                        lambda *a, **k: (str(target), "Optimizer files (*.toml)"))
    tab.save_button.click()
    assert not target.exists() and "length_um" in tab.status_label.text()

    # A valid edit is committed by Run, and the same exact value is saved.
    tab.length_edit.setText("3001.25")
    tab.run_button.click()
    qtbot.waitUntil(lambda: len(starts) == 1, timeout=5000)
    assert starts[0].locked["length_um"] == 3001.25
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    tab.save_button.click()
    assert target.exists()
    assert load_problem(target).locked["length_um"] == 3001.25


def test_loaded_energy_cap_and_tolerance_round_trip_exactly(win):
    from longhaul.optimize_spec import load_problem

    original = load_problem(SHIPPED_PROBLEM)
    problem = replace(original, caps={**original.caps, "max_energy_j": 1.3e-12},
                      tol=0.0007)
    tab = win.optimize_tab
    tab.set_problem(problem)
    assert tab.problem().caps["max_energy_j"] == problem.caps["max_energy_j"]
    assert tab.problem().tol == problem.tol
    tab.cap_energy.setText("2")
    tab.tol.setText("1")
    assert tab.problem().caps["max_energy_j"] == 2e-12
    assert tab.problem().tol == 0.01


def test_loaded_positive_integers_are_not_clamped(win):
    from longhaul.optimize_spec import load_problem

    problem = replace(load_problem(SHIPPED_PROBLEM), budget_sims=10**10,
                      jobs=1025, restarts=65)
    tab = win.optimize_tab
    tab.set_problem(problem)
    out = tab.problem()
    assert out.budget_sims == 10**10
    assert out.jobs == 1025
    assert out.restarts == 65


def test_a_new_run_clears_the_previous_scatter_before_the_first_wave(win, qtbot,
                                                                    monkeypatch):
    tab = win.optimize_tab
    win.main_tabs.setCurrentIndex(2)
    tab.run_button.click()
    qtbot.waitUntil(lambda: not tab.running)
    assert tab.artist_candidates()

    release = threading.Event()

    def search(schedule, problem, **kwargs):
        release.wait(3)
        return fake_search(schedule, problem, **kwargs)

    monkeypatch.setattr(tab, "search_fn", search)
    try:
        tab.run_button.click()
        assert tab.running
        assert tab.results.rowCount() == 0
        assert not tab.artist_candidates()
        assert not tab.figure.axes[0].collections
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
    with pytest.raises(RouteError, match="max_tran_ns"):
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


def test_every_plot_artist_is_bound_to_its_own_candidates(qtbot, pdk, tmp_path):
    tab = a_window(qtbot, pdk, tmp_path, interleaved_search)
    bound = tab.artist_candidates()
    assert bound, "no plot artist carries its candidates"
    seen = set()
    for artist, views in bound.items():
        offsets = artist.get_offsets()
        assert len(offsets) == len(views)
        for index, ((x, y), view) in enumerate(zip(offsets, views, strict=True)):
            # Hover and selection resolve to the exact candidate that was plotted.
            assert tab.candidate_at(artist, index) is view
            assert x == pytest.approx(view.delay_worst_s * 1e12)
            assert y == pytest.approx(view.energy_cycle_j * 1e12)
            seen.add(view.identity)
    assert len(seen) == 4, "the grouped, ringed and best-point artists lost a candidate"
    groups = [{v.n_stages for v in views} for views in bound.values()]
    assert {3} in groups and {12} in groups
    # The best point is an artist of its own, bound to exactly the winner.
    best = tab.result.best
    assert any(len(views) == 1 and views[0].identity == best.identity
               for views in bound.values())


def test_the_scatter_uses_pj_for_the_energy_axis(qtbot, pdk, tmp_path):
    tab = a_window(qtbot, pdk, tmp_path, interleaved_search)
    ax = tab.figure.axes[0]
    assert "pJ" in ax.get_ylabel()
    assert "ps" in ax.get_xlabel()
    ys = [y for collection in ax.collections for _x, y in collection.get_offsets()]
    assert 1.0 in [pytest.approx(y) for y in ys], "1e-12 J must plot at 1 pJ"


def test_a_cap_rejected_candidate_is_kept_as_a_diagnostic(qtbot, pdk, tmp_path):
    def search(schedule, problem, *, cancel=None, progress=None, solve_fn=None,
               on_wave=None, on_row=None, refs=None):
        tech = schedule.tech
        base = problem.base_route(tech.cfg, tech.catalog, tech.stack)
        rows = [a_row(replace(base, length_um=1000.0), delay=1e-10, energy=4e-12),
                a_row(replace(base, length_um=2000.0), delay=2e-9, energy=2e-12)]
        if refs is not None:
            refs.update({"delay": 2e-9})
        _emit(rows, on_row)
        return OptimizeResult(rows=rows, best=rows[1], refs={"delay": 2e-9}, waves=1,
                              simulated=2, cached=0, stopped="converged")

    w = MainWindow(fake_tech(pdk, tmp_path), solve_fn=make_fake, debounce_ms=0,
                   optimize_search_fn=search)
    qtbot.addWidget(keep_alive(w))
    w.main_tabs.setCurrentIndex(2)
    tab = w.optimize_tab
    tab.cap_energy.setText("3")  # a 3 pJ cap, entered before the run
    tab.run_button.click()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    rejected = [v for v in tab.views if not v.feasible]
    assert len(rejected) == 1
    assert rejected[0].transition_met and "energy" in rejected[0].rejections[0]
    # The rejected candidate is off the front and off the table, but still available.
    assert not rejected[0].pareto and rejected[0].score is None
    assert tab.results.rowCount() == 1
    assert all(v.feasible for views in tab.artist_candidates().values() for v in views)


# --- Task 12: the Optimize tab from setup through applying a result ------------


def test_run_and_cancel_stay_visible_at_a_short_window(win, qtbot):
    win.resize(1000, 650)
    win.show()
    win.main_tabs.setCurrentIndex(2)
    tab = win.optimize_tab
    qtbot.waitUntil(lambda: tab.run_button.isVisible(), timeout=2000)
    # Run, Cancel and progress are pinned outside the scrolling settings, so a
    # short window cannot hide the action that starts or stops the study.
    for widget in (tab.run_button, tab.cancel_button, tab.progress_label):
        assert widget.isVisibleTo(tab)
        top_left = widget.mapTo(tab, QPoint(0, 0))
        bottom_right = top_left + QPoint(widget.width(), widget.height())
        assert tab.rect().contains(top_left), f"{widget.text()} starts off-screen"
        assert (bottom_right.x() <= tab.width()
                and bottom_right.y() <= tab.height()), f"{widget.text()} ends off-screen"
    assert not tab.settings_scroll.isAncestorOf(tab.run_button)


def test_minimize_delay_is_the_default_and_weighted_is_opt_in(win):
    win.main_tabs.setCurrentIndex(2)
    tab = win.optimize_tab
    assert tab.objective_combo.currentText() == "Minimize delay"
    assert tab.problem().weights == {"delay": 1.0, "window": 0.0, "energy": 0.0,
                                      "area": 0.0}
    # The weighted terms only take room when the user asks for them.
    assert not tab.weight_energy.isVisibleTo(tab)
    tab.objective_combo.setCurrentText("Weighted objective")
    assert tab.weight_energy.isVisibleTo(tab)
    tab.weight_delay.setText("0")
    tab.weight_energy.setText("2")
    assert tab.problem().weights == {"delay": 0.0, "window": 0.0, "energy": 2.0,
                                     "area": 0.0}
    # Every search setting is visible; there is no tuning drawer.
    for widget in (tab.jobs, tab.tol, tab.restarts):
        assert widget.isVisibleTo(tab)
    assert not hasattr(tab, "tuning_button") and not hasattr(tab, "search_box")


def test_optional_caps_are_visible_and_typed(win):
    win.main_tabs.setCurrentIndex(2)
    tab = win.optimize_tab
    for box in (tab.cap_energy, tab.cap_area):
        assert box.isVisibleTo(tab)
    tab.cap_energy.setText("3")
    tab.cap_area.setText("120")
    caps = tab.problem().caps
    assert caps["max_energy_j"] == pytest.approx(3e-12)
    assert caps["max_area_um2"] == 120.0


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
    # A categorical knob has only a typed list, and "all" stays "all".
    layer = tab.knobs["layer"]
    layer.set_mode("Search")
    layer.values.setText("all")
    assert tab.problem().free["layer"] == "all"


def test_apply_selected_uses_the_sorted_selected_row(win, qtbot):
    tab = win.optimize_tab
    win.main_tabs.setCurrentIndex(2)
    tab.run_button.click()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    tab.results.sortItems(_column(tab, "Base delay (ps)"), Qt.SortOrder.DescendingOrder)
    tab.results.setCurrentCell(0, 0)
    chosen = tab.results.item(0, 0).data(Qt.ItemDataRole.UserRole)
    tab.apply_selected_button.click()
    assert win.main_tabs.currentIndex() == 0
    assert win.route() == chosen.route
    assert win.max_tran_ns() == chosen.max_tran_ns


def test_apply_selected_uses_the_current_selected_row(win, qtbot):
    tab = win.optimize_tab
    win.plane_combo.setCurrentText("Metal2")
    win.main_tabs.setCurrentIndex(2)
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
    tab.color_combo.setCurrentIndex(tab.color_combo.findData("Area (um2)"))
    assert tab.selection_mark is not None
    tab.x_combo.setCurrentIndex(tab.x_combo.findData("Area (um2)"))
    assert tab.selection_mark is not None
    (x, y), = tab.selection_mark.get_offsets()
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
        assert any(tab.views[0] in group for group in tab.artist_candidates().values())
        assert len(tab.figure.axes) == 1
    finally:
        release.set()

    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    assert tab.views[0].score == 1.0
    assert len(tab.figure.axes) == 2


def test_capped_and_failed_rows_expose_their_reason_under_a_filter(qtbot, pdk, tmp_path):
    def search(schedule, problem, *, cancel=None, progress=None, solve_fn=None,
               on_wave=None, on_row=None, refs=None):
        tech = schedule.tech
        base = problem.base_route(tech.cfg, tech.catalog, tech.stack)
        feasible = a_row(replace(base, length_um=1000.0), delay=2e-9, energy=2e-12)
        capped = a_row(replace(base, length_um=2000.0), delay=1e-10, energy=4e-12)
        failed = CandidateRow(route=replace(base, length_um=3000.0),
                              status="cannot_meet", max_tran_ns=problem.max_tran_ns,
                              n_stages=None, reason="no stage count met the limit",
                              wave=1)
        rows = [feasible, capped, failed]
        if refs is not None:
            refs.update({"delay": 2e-9})
        _emit(rows, on_row)
        return OptimizeResult(rows=rows, best=feasible, refs={"delay": 2e-9}, waves=1,
                              simulated=3, cached=0, stopped="converged")

    w = MainWindow(fake_tech(pdk, tmp_path), solve_fn=make_fake, debounce_ms=0,
                   optimize_search_fn=search)
    qtbot.addWidget(keep_alive(w))
    w.main_tabs.setCurrentIndex(2)
    tab = w.optimize_tab
    tab.cap_energy.setText("3")
    tab.run_button.click()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    labels = [tab.filter_combo.itemText(i) for i in range(tab.filter_combo.count())]
    assert labels == ["Feasible", "Rejected", "Failed", "All"]
    assert tab.results.rowCount() == 1
    tab.filter_combo.setCurrentText("Rejected")
    assert tab.results.rowCount() == 1
    reason = tab.results.item(0, 0).toolTip()
    assert "energy" in reason and "cap" in reason
    tab.filter_combo.setCurrentText("Failed")
    assert tab.results.rowCount() == 1
    assert "no stage count met" in tab.results.item(0, 0).toolTip()
    tab.filter_combo.setCurrentText("All")
    assert tab.results.rowCount() == 3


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
    tab.objective_combo.setCurrentText("Weighted objective")
    tab.weight_delay.setText("0")
    tab.weight_energy.setText("2")
    tab.cap_energy.setText("5")
    tab.knobs["width_factor"].set_mode("Search")
    # The shown result still belongs to the run that produced it.
    assert tab.run_problem is accepted
    assert tab.views == views
    assert tab.summary_label.text() == summary
    assert tab.problem().weights["energy"] == 2.0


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
    assert tab.selection_mark is not None
    (x, y), = tab.selection_mark.get_offsets()
    assert x == pytest.approx(chosen.delay_worst_s * 1e12)
    assert y == pytest.approx(chosen.energy_cycle_j * 1e12)
    tab.results.setCurrentCell(1, 0)
    other = tab.selected_candidate()
    assert other.identity != chosen.identity
    (x, y), = tab.selection_mark.get_offsets()
    assert x == pytest.approx(other.delay_worst_s * 1e12)
    assert y == pytest.approx(other.energy_cycle_j * 1e12)


def _plot_window(qtbot, pdk, tmp_path):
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
    tab._set_free("layer", True)
    tab.run_button.click()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    return tab


def test_the_axes_offer_every_numeric_table_column(qtbot, pdk, tmp_path):
    tab = _plot_window(qtbot, pdk, tmp_path)
    options = {tab.x_combo.itemText(i) for i in range(tab.x_combo.count())}
    assert {"Stages", "Base delay", "Late variation delay", "Window", "Sigma early",
            "Sigma late", "Delay / length", "Energy", "Area", "Objective"} <= options
    assert "Layer" not in options  # categorical columns are not axes

    tab.x_combo.setCurrentText("Delay / length")
    tab.y_combo.setCurrentText("Area")
    ax = tab.figure.axes[0]
    assert ax.get_xlabel() == "Delay / length (ps/um)"
    assert ax.get_ylabel() == "Area (um2)"
    view = tab.views[0]
    xs = [x for artist in tab.artist_candidates() for x, _y in artist.get_offsets()
          if len(artist.get_offsets())]
    assert view.delay_worst_s / view.route.length_um * 1e12 in [
        pytest.approx(x) for x in xs]


def test_colour_by_a_category_gives_a_legend(qtbot, pdk, tmp_path):
    tab = _plot_window(qtbot, pdk, tmp_path)
    assert "Layer" in [tab.color_combo.itemText(i) for i in range(tab.color_combo.count())]
    tab.color_combo.setCurrentText("Layer")
    legend = tab.figure.axes[0].get_legend()
    assert legend is not None and legend.get_title().get_text() == "Layer"
    assert sorted(t.get_text() for t in legend.get_texts()) == ["Metal1", "Metal3"]


def test_colour_by_a_float_gives_a_heat_scale(qtbot, pdk, tmp_path):
    tab = _plot_window(qtbot, pdk, tmp_path)
    tab.color_combo.setCurrentText("Energy")
    # One axes for the scatter and one for the colour bar; no categorical legend.
    assert len(tab.figure.axes) == 2
    assert tab.figure.axes[0].get_legend() is None
    bar = tab.figure.axes[1]
    assert bar.get_ylabel() == "Energy (pJ)"


def test_a_finished_run_flushes_the_final_plot_draw(qtbot, pdk, tmp_path):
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

    w = MainWindow(fake_tech(pdk, tmp_path), solve_fn=make_fake, debounce_ms=0,
                   optimize_search_fn=search)
    qtbot.addWidget(keep_alive(w))
    w.main_tabs.setCurrentIndex(2)
    tab = w.optimize_tab
    draws = []
    real_draw = tab.canvas.draw
    tab.canvas.draw = lambda: (draws.append(1), real_draw())[1]
    tab.run_button.click()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    # Not just a queued draw_idle: the finish paints once, so the points are
    # visible without waiting for a mouse move to trigger a repaint.
    assert draws
    assert tab.figure.axes[0].collections


def test_fit_leaves_five_percent_headroom_above_and_right(qtbot, pdk, tmp_path):
    tab = _plot_window(qtbot, pdk, tmp_path)  # delays 1 and 3 ns, areas 50 and 150
    x0, x1 = tab.figure.axes[0].get_xlim()
    y0, y1 = tab.figure.axes[0].get_ylim()
    assert x0 == 0 and y0 == 0
    # Data max 3000 ps -> fitted axis 3150 ps; a 4.0 max would become 4.2.
    assert x1 == pytest.approx(3150.0, rel=0.01)


# --- executor policy at the GUI entry points -----------------------------------


def test_a_gui_optimize_run_inherits_the_study_executor(qtbot, pdk, tmp_path):
    from longhaul.config import LsfSettings
    from longhaul.lsf import LsfExecutor
    from longhaul.optimize import search as real_search
    from longhaul.optimize_spec import load_problem

    tech = fake_tech(pdk, tmp_path)
    tech.cfg = replace(tech.cfg, execution_lsf=LsfSettings(
        enabled=True, queue="example-batch", project=None,
        work_dir=tmp_path / "shared-study-work", max_jobs=2, memory_mb=64,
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
    tab.set_problem(replace(load_problem(SHIPPED_PROBLEM), budget_sims=3, jobs=2))
    tab.run_button.click()
    qtbot.waitUntil(lambda: not tab.running, timeout=10000)
    assert seen and all(isinstance(executor, LsfExecutor) for executor in seen)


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


def test_hover_base_delay_and_delay_per_um_match_their_definitions(win):
    from longhaul.gui.optimize_tab import _delay_per_um, _hover_text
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
    text = _hover_text(view, problem, True)
    assert "Base delay 900 ps" in text
    assert "Late variation delay 1020 ps" in text
    assert _delay_per_um(view) == pytest.approx(1.0e-9 / 2000.0 * 1e12)



def test_every_fixed_parameter_is_editable_in_one_place(win):
    win.main_tabs.setCurrentIndex(2)
    tab = win.optimize_tab
    assert not tab.fixed_box.isChecked()
    tab.fixed_box.setChecked(True)
    assert tab.fixed_content.isVisibleTo(tab)
    tab.spacing_slider.setValue(2.0)
    tab.via_slider.setValue("2")
    tab.supply_slider.setValue(10.0)
    tab.cap_slider.setValue(1.5)
    tab.sigma_slider.setValue(1.5)
    tab.end_load_check.setChecked(True)
    problem = tab.problem()
    assert problem.locked["spacing_factor"] == 2.0
    assert problem.locked["via_cuts"] == 2
    assert problem.locked["supply_pin_ohms"] == 10.0
    assert problem.locked["cap_multiplier"] == 1.5
    assert problem.sigma == 1.5
    assert problem.locked["end_load"] is True
    # Import remains the explicit way to replace the whole snapshot.
    tab.spacing_slider.setValue(1.0)
    tab.copy_from_main()
    assert tab.problem().locked["spacing_factor"] == win.route().spacing_factor
