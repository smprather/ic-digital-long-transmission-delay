"""Pass-B GUI audit regressions: layout, labels, plots and dialogs."""

import dataclasses
import itertools
import threading

import pytest
from helpers import fake_solve, fake_sweep_solve, fake_tech, keep_alive
from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QLabel
from test_gui import make_fake
from test_gui_sweep import choose

from longhaul import outputs
from longhaul.config import Range
from longhaul.gui import format as gui_format
from longhaul.gui import scatter as sc
from longhaul.gui.main_window import SUMMARY_METRICS, MainWindow
from longhaul.gui.side_routes import SideRoutesEditor
from longhaul.gui.sweep_tab import PREVIEW_HEIGHT
from longhaul.gui.widgets import (
    COL_TRACK,
    MAX_TRACK_TICKS,
    ChoiceSlider,
    FloatSlider,
)
from longhaul.optimize import CandidateRow, OptimizeResult
from longhaul.optimize_spec import load_problem


@pytest.fixture
def win(qtbot, pdk, tmp_path):
    w = MainWindow(fake_tech(pdk, tmp_path), solve_fn=fake_solve, debounce_ms=0,
                   sweep_solve_fn=fake_sweep_solve)
    qtbot.addWidget(keep_alive(w))
    return w


# --- item 7: Solve sliders ----------------------------------------------------


def test_slider_value_boxes_shrink_and_discrete_values_align(qtbot, win):
    with qtbot.waitExposed(win):
        win.show()
    grid = win.tran_slider._readout.parentWidget().layout()
    assert grid.columnStretch(COL_TRACK) == 1
    assert win.tran_slider.track.width() > win.tran_slider._readout.width()
    assert win.width_slider._readout.width() < 104
    # Every Drive stop carries its own tick label, so its readout is hidden and
    # has no column position to align; the shown readouts share one column.
    assert not win.drive_slider._readout.isVisible()
    qtbot.waitUntil(lambda: win.layer_slider._readout.x() == win.tran_slider._readout.x())
    assert win.drive_slider._readout.alignment() & Qt.AlignmentFlag.AlignLeft
    assert not win.drive_slider._readout.alignment() & Qt.AlignmentFlag.AlignRight


def test_every_slider_track_has_at_most_ten_non_overlapping_ticks(qtbot):
    widgets = (
        FloatSlider("Max transition", "ns", Range(0.5, 0.05, 2.5, 0.05)),
        ChoiceSlider("Layer", ["Metal1", "Metal2", "Metal3", "Metal4", "Metal5",
                               "TopMetal1"]),
    )
    for widget in widgets:
        qtbot.addWidget(widget)
        widget.resize(900, 60)
        with qtbot.waitExposed(widget):
            widget.show()
        strip = widget.track.strip
        labelled, minor = strip.labelled(), strip.minor_ticks()
        assert 0 < len(labelled) + len(minor) <= MAX_TRACK_TICKS
        assert labelled[0] == 0 and labelled[-1] == len(strip._texts) - 1
        rects = strip.label_rects()
        assert all(a.right() < b.left() for a, b in itertools.pairwise(rects))


# --- item 8: no scroll area inside the settings scroll ------------------------


def test_sweep_lists_and_parameter_table_fit_their_content(qtbot, win):
    win.resize(1400, 900)
    with qtbot.waitExposed(win):
        win.show()
        win.main_tabs.setCurrentIndex(1)
    tab = win.sweep_tab
    for widget in (tab.outputs_list, tab.fixed_table):
        assert widget.verticalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        assert widget.horizontalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        assert widget.verticalScrollBar().maximum() == 0
        assert widget.horizontalScrollBar().maximum() == 0
    assert tab.outputs_list.height() >= (
        tab.outputs_list.sizeHintForRow(0) * tab.outputs_list.count())
    assert tab.fixed_table.height() >= (
        tab.fixed_table.horizontalHeader().height()
        + sum(tab.fixed_table.rowHeight(r) for r in range(tab.fixed_table.rowCount())))


def test_sweep_preview_collapses_when_empty_and_caps_when_full(qtbot, win):
    tab = win.sweep_tab
    assert tab.preview_scroll.isHidden() and tab.preview_scroll.height() == 0
    with qtbot.waitExposed(win):
        win.show()
        win.main_tabs.setCurrentIndex(1)
    tab._set_preview_text("\n".join(f"line {i}" for i in range(80)))
    assert not tab.preview_scroll.isHidden()
    assert tab.preview_scroll.height() == PREVIEW_HEIGHT
    assert tab.preview_scroll.maximumHeight() == PREVIEW_HEIGHT
    tab._set_preview_text("")
    assert tab.preview_scroll.isHidden() and tab.preview_scroll.height() == 0


def test_solve_result_tables_fit_rows_and_scroll_as_one(qtbot, win):
    win.resize(1200, 700)
    win.show()
    qtbot.waitUntil(lambda: win.last_result is not None, timeout=15000)
    for table in win.panel_tables:
        assert table.verticalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        assert table.verticalScrollBar().maximum() == 0
        assert table.height() >= sum(table.rowHeight(r) for r in range(table.rowCount()))
        assert win.panel_scroll.isAncestorOf(table)


def test_solve_result_tables_never_ellipsize_values_when_narrow(qtbot, win):
    win.resize(1050, 750)
    win.show()
    qtbot.waitUntil(lambda: win.last_result is not None, timeout=15000)
    qtbot.wait(20)
    for table in win.panel_tables:
        fm = table.fontMetrics()
        widest_val = max(
            (fm.horizontalAdvance(item.text())
             for r in range(table.rowCount())
             if table.columnSpan(r, 0) == 1
             and (item := table.item(r, 1)) is not None),
            default=0,
        )
        assert table.columnWidth(1) >= widest_val + 8


# --- item 9: say things once --------------------------------------------------


def test_solve_summary_uses_the_same_output_labels_as_the_table(qtbot, win):
    qtbot.waitUntil(lambda: win.last_result is not None, timeout=15000)
    result = win.last_result
    rows = win._summary_rows(result)
    values = outputs.values(result)
    expected = [gui_format.output_label(outputs.by_name(name), result)
                for _label, name in SUMMARY_METRICS if values[name] is not None]
    assert [label for label, _shown in rows] == expected
    assert "Arrival window:" in win.summary_metrics_text()
    assert "Window:" not in win.summary_metrics_text()
    # Base delay and Worst nominal delay are distinct outputs: the critical
    # edge's nominal delay versus the larger nominal edge delay.
    base = outputs.by_name("delay_base_s")
    worst = outputs.by_name("delay_worst_s")
    assert base.name != worst.name
    assert (gui_format.output_label(base), gui_format.output_label(worst)) == (
        "Base delay", "Worst nominal delay")


def test_sweep_preview_leaves_layer_geometry_to_the_settings(qtbot, win):
    win.main_tabs.setCurrentIndex(1)
    tab = win.sweep_tab
    choose(tab.x_combo, "layer")
    tab._x.values.setText("Metal2, Metal1, Metal3")
    tab.below_combo.setCurrentText("Metal1")
    tab.plan_button.click()
    assert "Metal2: layer below Metal1" in tab.geometry_label.text()
    preview = tab.preview_label.text()
    assert "Metal2: layer below Metal1" not in preview
    assert all(line not in preview for line in tab._geometry_lines(tab.plan))


def test_optimize_header_states_the_run_once_and_bottom_bar_keeps_progress(
        qtbot, pdk, tmp_path):
    started, release = threading.Event(), threading.Event()

    def search(schedule, problem, *, cancel=None, progress=None, solve_fn=None,
               on_wave=None, on_row=None, refs=None):
        tech = schedule.tech
        base = problem.base_route(tech.cfg, tech.catalog, tech.stack)
        row = CandidateRow(
            route=base, status="met", n_stages=3, max_tran_ns=problem.max_tran_ns,
            delay_base_s=1e-9, delay_worst_s=1e-9, delay_late_s=1e-9,
            window_s=0.0, sigma_early_s=0.0, sigma_late_s=0.0,
            energy_cycle_j=1e-12, area_um2=10.0, wave=1, simulated=1)
        if refs is not None:
            refs.update({"delay": 1e-9})
        if on_row is not None:
            on_row(row)
        started.set()
        release.wait(5)
        return OptimizeResult(rows=[row], best=row, refs={"delay": 1e-9}, waves=1,
                              simulated=1, cached=0, stopped="converged")

    w = MainWindow(fake_tech(pdk, tmp_path), solve_fn=make_fake, debounce_ms=0,
                   optimize_search_fn=search)
    qtbot.addWidget(keep_alive(w))
    w.main_tabs.setCurrentIndex(2)
    tab = w.optimize_tab
    tab.run_button.click()
    qtbot.waitUntil(started.is_set, timeout=5000)
    assert tab._problem is not None
    name = tab._problem.name
    assert tab.run_label.text() == f"running {name!r}..."
    assert "running" not in tab.summary_label.text().lower()
    assert tab.status_label.text().startswith("running:")
    release.set()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    assert tab.run_label.text() == f"run {name!r}: 1 candidate · converged"
    assert tab.status_label.text().startswith(
        "converged · 1 candidate · 1 new probe ·")
    assert tab.filter_status.text().startswith("1 candidate · bold = Pareto front")


# --- item 10: IR drop labels --------------------------------------------------


def test_ir_drop_rows_have_distinct_gui_labels_and_units(qtbot, pdk, tmp_path, result):
    w = MainWindow(fake_tech(pdk, tmp_path), solve_fn=fake_solve, debounce_ms=5000)
    qtbot.addWidget(keep_alive(w))
    result = dataclasses.replace(
        result,
        probe=dataclasses.replace(result.probe,
                                  stage_ir_out_rise_v=(0.010, 0.030),
                                  stage_ir_out_fall_v=(0.020, None)),
        facts=dataclasses.replace(result.facts, vdd=1.2))
    w._build_panel(result)
    values = w.panel_values()
    assert values["Worst IR drop"] == "30.0 mV"
    assert values["Worst IR drop / VDD"] == "2.50 %"
    assert "IR drop (worst)" not in values


# --- item 11: plots -----------------------------------------------------------


def _drawn_ticks(axis):
    from PyQt6.QtGui import QImage, QPainter

    image = QImage(400, 400, QImage.Format.Format_ARGB32)
    painter = QPainter(image)
    try:
        _axis_spec, ticks, texts = axis.generateDrawSpecs(painter)
    finally:
        painter.end()
    return ticks, [text for _rect, _flags, text in texts]


def test_integer_colour_bar_ticks_and_a_flat_scale_shows_one_label(qtbot):
    bar = sc._ColourBar(sc.HeatKey("Stages", 3, 6, integer=True))
    labels = bar.labels()
    assert labels[0] == "6" and labels[-1] == "3"
    assert all(label.isdigit() for label in labels)
    assert sc._ColourBar(sc.HeatKey("Stages", 4, 4, integer=True)).labels() == ["4"]
    assert sc._ColourBar(sc.HeatKey("Energy (pJ)", 2.0, 2.0)).labels() == ["2"]


def test_empty_scatter_has_no_ticks_and_message_above_the_grid(qtbot):
    view = sc.ScatterView()
    qtbot.addWidget(view)
    view.resize(800, 420)
    with qtbot.waitExposed(view):
        view.show()
    view.set_scene(sc.Scene(message="no feasible candidate yet"))
    for name in ("left", "bottom"):
        axis = view.plot_item.getAxis(name)
        ticks, texts = _drawn_ticks(axis)
        assert ticks == [] and texts == []
        assert axis.style["showValues"] is False
    assert view._message.zValue() > max(line.zValue() for _vertical, line in view._empty_grid_lines)
    assert all(line.isVisible() for _vertical, line in view._empty_grid_lines)


def test_sweep_legend_row_hides_for_one_series(qtbot, pdk, tmp_path):
    w = MainWindow(fake_tech(pdk, tmp_path), solve_fn=fake_solve, debounce_ms=0,
                   sweep_solve_fn=fake_sweep_solve)
    qtbot.addWidget(keep_alive(w))
    w.main_tabs.setCurrentIndex(1)
    tab = w.sweep_tab
    choose(tab.x_combo, "length_um")
    tab.x_from.setText("1000")
    tab.x_to.setText("3000")
    tab._x.by_count.setChecked(True)
    tab._x.count.setValue(3)
    tab.run_button.click()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    assert tab.last_run is not None
    assert len(tab.last_run.plan.curves) == 1
    assert tab.legend_canvas.isHidden()


# --- item 12: Optimize text ---------------------------------------------------


def test_sweep_single_point_and_route_are_singular(qtbot, win):
    win.main_tabs.setCurrentIndex(1)
    tab = win.sweep_tab
    choose(tab.x_combo, "drive")
    tab._x.values.setText("4")
    tab.plan_button.click()
    assert tab.plan is not None
    assert tab.plan.point_count == 1 and len(tab.plan.routes) == 1
    assert tab.point_count_label.text() == "1 point · 1 route"
    preview = tab.preview_label.text()
    assert "(1 point)" in preview and "1 curve" in preview and "1 value" in preview
    tab.run_button.click()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    assert tab.status_label.text().startswith("done: 1 point")
    summary = tab.summary_label.text()
    assert "1 route" in summary and "1 of 1 point plotted" in summary
    assert "cached solves" in summary
    assert gui_format.count_noun(1, "cached solve") == "1 cached solve"


def test_optimize_single_cut_is_singular(win, tmp_path):
    path = tmp_path / "one-cut.toml"
    path.write_text(
        "[optimize]\nname = 'one-cut'\n"
        "[objective]\ndelay = 1.0\n"
        "[lock]\nlength_um = 5000.0\nmax_tran_ns = 0.5\nfamily = 'buf'\n"
        "via_cuts = 1\n"
        "[free]\ndrive = [4]\n")
    win.main_tabs.setCurrentIndex(2)
    win.optimize_tab.set_problem(load_problem(path))
    base = win.optimize_tab.base_label.text()
    assert "1 cut" in base and "1 cut(s)" not in base


# --- item 13: dialogs ---------------------------------------------------------


def test_side_editor_says_period_and_keeps_right_edge(qtbot):
    editor = SideRoutesEditor(plan=True)
    qtbot.addWidget(editor)
    editor.resize(400, 420)
    with qtbot.waitExposed(editor):
        editor.show()
    labels = {label.text() for label in editor.findChildren(QLabel)}
    assert "Period" in labels and "Period (ns)" not in labels
    right = editor.mode_combo["right"].geometry().right()
    assert editor.timing_combo.geometry().right() == right
    assert editor.period_spin.geometry().right() == right


def test_calibration_dialog_runs_and_names_the_pi_count(qtbot, pdk, tmp_path):
    w = MainWindow(fake_tech(pdk, tmp_path), solve_fn=fake_solve, debounce_ms=5000)
    qtbot.addWidget(keep_alive(w))
    dialog = w.open_calibrate_dialog()
    assert dialog.start_button.text() == "Run calibration"
    header = dialog.table.horizontalHeaderItem(1)
    assert header is not None and header.text() != "m" and "π" in header.text()
    assert "π segments" in header.toolTip() and "span" in header.toolTip()


# --- item 14: Sweep's Enlarge combo ------------------------------------------


def test_sweep_enlarge_combo_is_disabled_with_plot_placeholder_until_plots(win):
    tab = win.sweep_tab
    assert not tab.enlarge_combo.isEnabled()
    assert tab.enlarge_combo.placeholderText() == "Plot"
    assert tab.enlarge_combo.currentIndex() == -1 and tab.enlarge_combo.count() == 0
    tab.refresh_plots()
    assert tab.enlarge_combo.isEnabled() and tab.enlarge_combo.count() > 0
    for i in range(tab.outputs_list.count()):
        tab.outputs_list.item(i).setCheckState(Qt.CheckState.Unchecked)
    assert not tab.enlarge_combo.isEnabled()
    assert tab.enlarge_combo.placeholderText() == "Plot"
    assert tab.enlarge_combo.currentIndex() == -1 and tab.enlarge_combo.count() == 0


def test_the_bold_key_waits_for_a_candidate(qtbot, pdk, tmp_path):
    w = MainWindow(fake_tech(pdk, tmp_path), solve_fn=fake_solve, debounce_ms=5000)
    qtbot.addWidget(w)
    tab = w.optimize_tab
    tab._update_filter_status(0)
    assert tab.filter_status.text() == "0 candidates"


def test_the_enlarge_combo_fits_its_longest_metric(qtbot, pdk, tmp_path):
    w = MainWindow(fake_tech(pdk, tmp_path), solve_fn=fake_solve, debounce_ms=5000)
    qtbot.addWidget(w)
    combo = w.sweep_tab.enlarge_combo
    combo.addItems(["Base delay", "Late variation delay"])
    longest = combo.fontMetrics().horizontalAdvance("Late variation delay")
    assert combo.sizeHint().width() > longest
