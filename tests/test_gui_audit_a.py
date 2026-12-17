"""Pass-A GUI audit regressions: states, names, format and section style."""

import dataclasses
from types import SimpleNamespace

import pytest
from helpers import canned, fake_solve, fake_tech, keep_alive
from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QGroupBox

from longhaul.gui import format as gui_format
from longhaul.gui.main_window import MainWindow
from longhaul.gui.optimize_tab import _column_specs
from longhaul.gui.widgets import SectionHeading
from longhaul.optimize_spec import Problem, load_problem


@pytest.fixture
def win(qtbot, pdk, tmp_path):
    w = MainWindow(fake_tech(pdk, tmp_path), solve_fn=fake_solve, debounce_ms=0)
    qtbot.addWidget(keep_alive(w))
    return w


def _window(qtbot, pdk, tmp_path, solve_fn, debounce_ms=0):
    w = MainWindow(fake_tech(pdk, tmp_path), solve_fn=solve_fn, debounce_ms=debounce_ms)
    qtbot.addWidget(keep_alive(w))
    return w


def test_one_gui_display_format():
    assert gui_format.format_si(5000.0, "um") == "5000 µm"
    assert gui_format.format_si(0.0, "s") == "0 ps"
    assert gui_format.format_si(6.46e-9, "s") == "6.46 ns"
    assert gui_format.format_si(451e-12, "s") == "451 ps"
    assert gui_format.unit_text("1.20 ps/um") == "1.20 ps/µm"
    assert gui_format.unit_text("145 um2") == "145 µm²"
    assert gui_format.format_multiplier(1.0) == "1.0 × min"
    assert gui_format.time_column_unit(999e-12) == ("ps", 1e12)
    assert gui_format.time_column_unit(1e-9) == ("ns", 1e9)
    assert gui_format.column_value(0.0, 1e12) == "0.0"


def test_cannot_meet_shows_its_block_best_attempt_and_status(qtbot, pdk, tmp_path):
    def cannot(tech, route, max_tran_ns, cancel=None, progress=None):
        result = canned(route, max_tran_ns, "cannot_meet")
        return dataclasses.replace(result, max_tran_s=0.05e-9, best_n=64,
                                   best_worst_tran_s=97.3e-12)

    w = _window(qtbot, pdk, tmp_path, cannot)
    w.show()
    qtbot.waitUntil(lambda: w.solve_state == "cannot_meet", timeout=15000)
    head, _, block = w.summary_label.text().partition("\n\n")
    assert head.startswith("Current result — ") and head.endswith("cannot meet the limit")
    assert block == ("Cannot meet max transition 0.05 ns. Best attempt: 64 stages, "
                     "worst transition 97.3 ps.")
    assert w.summary_label.alignment() & Qt.AlignmentFlag.AlignTop
    assert w.status_text() == "cannot meet: best 64 stages, worst 97.3 ps"
    assert w.diagram_heading.text() == "best attempt · 64 stages · misses the limit"
    assert w.diagram.data is not None and w.diagram.data.n_stages == 64
    assert not any(table.isVisibleTo(w) for table in w.panel_tables)


def test_cannot_meet_without_a_best_attempt_says_no_design_meets(qtbot, pdk, tmp_path):
    def cannot(tech, route, max_tran_ns, cancel=None, progress=None):
        result = canned(route, max_tran_ns, "cannot_meet")
        return dataclasses.replace(result, max_tran_s=0.05e-9, best_n=None,
                                   best_worst_tran_s=None)

    w = _window(qtbot, pdk, tmp_path, cannot)
    w.show()
    qtbot.waitUntil(lambda: w.solve_state == "cannot_meet", timeout=15000)
    assert w.summary_label.text().endswith("\n\nCannot meet max transition 0.05 ns.")
    assert w.diagram.state == "no_design" and w.diagram.data is None
    assert "no design meets the limit" in w.diagram.accessibleName()
    assert "awaiting" not in w.diagram.accessibleName().lower()
    assert not any(table.isVisibleTo(w) for table in w.panel_tables)


def test_empty_table_frames_are_hidden_at_startup_and_on_invalid_input(
        qtbot, pdk, tmp_path):
    w = _window(qtbot, pdk, tmp_path, fake_solve, debounce_ms=5000)
    w.show()
    qtbot.wait(20)
    assert not any(table.isVisibleTo(w) for table in w.panel_tables)
    assert not w.panel_scroll.isVisibleTo(w)
    w.length_edit.setText("abc")
    w.length_edit.editingFinished.emit()
    w.run_button.click()
    qtbot.wait(20)
    assert w.status_text() == "Length: 'abc' is not a number"
    assert not any(table.isVisibleTo(w) for table in w.panel_tables)


def test_sweep_first_state_is_valid_and_hints_the_empty_plot(qtbot, pdk, tmp_path):
    w = _window(qtbot, pdk, tmp_path, fake_solve, debounce_ms=5000)
    w.show()
    w.main_tabs.setCurrentIndex(1)
    tab = w.sweep_tab
    assert tab.x_combo.currentText() == "Length (µm)"
    assert (tab.x_from.text(), tab.x_to.text()) == ("1000.0", "5000.0")
    assert tab._x.by_count.isChecked() and not tab._x.by_step.isChecked()
    assert tab._x.count.value() == 5
    assert tab.plot_hint.isVisibleTo(tab)
    assert tab.plot_hint.text() == (
        "Choose the axis and metrics, then Plan to preview or Run sweep.")
    tab.x_combo.setCurrentIndex(tab.x_combo.findData("width_factor"))
    assert float(tab.x_from.text()) == w.width_slider.minimum()
    assert float(tab.x_to.text()) == w.width_slider.maximum()
    assert tab._x.by_count.isChecked() and tab._x.count.value() == 5
    tab.x_combo.setCurrentIndex(tab.x_combo.findData("length_um"))
    tab.x_from.clear()
    tab.x_to.clear()
    tab.plan_button.click()
    assert tab.preview_label.text() == "Primary axis: Length needs From and To"


def test_layer_choices_match_while_files_keep_tokens(qtbot, pdk, tmp_path):
    w = _window(qtbot, pdk, tmp_path, fake_solve, debounce_ms=5000)
    w.main_tabs.setCurrentIndex(1)
    sweep = w.sweep_tab
    w.main_tabs.setCurrentIndex(2)
    opt = w.optimize_tab
    for tab in (sweep, opt):
        below = [tab.below_combo.itemText(i) for i in range(3)]
        above = [tab.above_combo.itemText(i) for i in range(3)]
        assert below == ["One below", *tab.tech.stack.names()[:2]]
        assert above == ["One above", *tab.tech.stack.names()[:2]]
        assert tab.below_check.isChecked() and tab.above_check.isChecked()
    opt.below_combo.setCurrentIndex(0)
    opt.above_combo.setCurrentIndex(0)
    locked = opt.problem().locked
    assert locked["below_layer"] == "one_below"
    assert locked["above_layer"] == "one_above"


def test_geometry_summary_names_the_resolved_layer(win, tmp_path):
    problem = tmp_path / "p.toml"
    problem.write_text(
        "[optimize]\nname = 'p'\n[objective]\ndelay = 1.0\n"
        "[lock]\nlength_um = 5000.0\nmax_tran_ns = 0.5\nfamily = 'buf'\n"
        "[free]\ndrive = [1, 2]\n")
    win.main_tabs.setCurrentIndex(2)
    win.optimize_tab.set_problem(load_problem(problem))
    base = win.optimize_tab.base_label.text()
    assert "above TopMetal1 (one above, 0.3, ×1.0)" in base
    assert "below Metal3 (0.3, ×1.0)" in base
    assert "length 5000.0 µm" in base
    assert "spacing ×1.0" in base
    assert "below scale" not in base


def test_setting_names_and_section_headings_are_shared(win):
    win.show()
    labels = {label.text() for label in win.findChildren(type(win.summary_label))}
    assert {"Length", "Vth", "Family", "Drive", "Routing layer", "Max transition",
            "Width", "Spacing", "Below density", "Above density", "Below scale",
            "Above scale", "Via cuts", "Supply R"} <= labels
    assert "Cell" not in labels and "Max tran" not in labels
    # The unit sits outside the value box, never inside it.
    assert win.width_slider._readout.text() == "1.0"
    assert win.width_slider._unit_label.text() == "× min"
    win.main_tabs.setCurrentIndex(2)
    opt = win.optimize_tab
    headings = {h.text(): h for h in opt.findChildren(SectionHeading)}
    assert {"Weighted Objectives", "Search Parameters", "Fixed Parameters", "Optimization Settings"} <= headings.keys()
    # The setup section titles are set larger than the body labels they
    # separate; the subsections inside Fixed Parameters stay at body size.
    body = opt.summary_label.font().pointSizeF()
    assert headings["Fixed Parameters"].title_label.font().pointSizeF() > body
    assert headings["Weighted Objectives"].title_label.font().pointSizeF() > body
    assert headings["Inputs"].title_label.font().pointSizeF() == body
    assert headings["Geometry"].title_label.font().pointSizeF() == body
    assert opt.fixed_content.isVisibleTo(opt)
    assert not opt.findChildren(QGroupBox) and not win.sweep_tab.findChildren(QGroupBox)


def test_time_columns_pick_one_unit_and_width_has_fixed_decimals():
    problem = Problem(name="p", locked={}, free={"width_factor": (1.0, 2.0)},
                      weights={"delay": 1.0}, max_tran_ns=0.5, jobs=None,
                      budget_sims=10, tol=0.1, restarts=1)

    def view(base, width):
        route = SimpleNamespace(vth="std", family="buf", drive=4, layer="Metal4",
                                width_factor=width)
        return SimpleNamespace(route=route, delay_base_s=base, delay_late_s=base,
                               window_s=0.0, sigma_early_s=0.0, sigma_late_s=0.0,
                               n_stages=3, energy_cycle_j=1e-12, area_um2=10.0,
                               score=1.0, max_tran_ns=0.5)

    slow = [view(1.5e-9, 1.5)]
    columns = {c.menu: c for c in _column_specs(problem, slow)}
    assert columns["Base delay"].header == "Base delay (ns)"
    assert columns["Base delay"].text(slow[0]) == "1.500"
    # Two designs 24 ps apart must not read the same.
    near = [view(1.6203e-9, 1.5), view(1.6438e-9, 2.0)]
    columns_near = {c.menu: c for c in _column_specs(problem, near)}
    assert [columns_near["Base delay"].text(v) for v in near] == ["1.620", "1.644"]
    assert columns["Window"].header == "Window (ps)"
    assert columns["Window"].text(slow[0]) == "0.0"
    assert columns["Width"].header == "Width (× min)"
    assert columns["Width"].text(slow[0]) == "1.5"

    fast = [view(0.5e-9, 2.0)]
    columns = {c.menu: c for c in _column_specs(problem, fast)}
    assert columns["Base delay"].header == "Base delay (ps)"
    assert columns["Base delay"].text(fast[0]) == "500.0"
    assert columns["Width"].text(fast[0]) == "2.0"
