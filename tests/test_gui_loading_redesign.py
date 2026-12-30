"""Task 3 GUI loading redesign: section order, enable checkboxes, graying."""

from dataclasses import replace

import pytest
from conftest import REFERENCE_CONFIG
from helpers import (
    PlaneChoiceBackend,
    fake_solve,
    fake_sweep_solve,
    fake_tech,
    keep_alive,
)
from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QCheckBox, QLabel

from longhaul.gui.labels import setting_label
from longhaul.gui.main_window import MainWindow
from longhaul.gui.optimize_tab import hover_card
from longhaul.gui.widgets import (
    DENSITY_UNSUPPORTED_HELP,
    SIDE_ROUTES_HELP,
    SectionHeading,
)
from longhaul.optimize import CandidateRow, scored_view
from longhaul.optimize_spec import load_problem
from longhaul.sweep_spec import parse_sweep
from longhaul.wire_rc import AnalyticalWireRCBackend

SIDE_HELP = SIDE_ROUTES_HELP
SHIPPED_PROBLEM = REFERENCE_CONFIG.parent / "delay-example.optimize.toml"


def _window(qtbot, pdk, tmp_path, backend=None):
    tech = fake_tech(pdk, tmp_path, wire_rc_backend=backend)
    w = MainWindow(tech, solve_fn=fake_solve, debounce_ms=5000,
                   sweep_solve_fn=fake_sweep_solve)
    qtbot.addWidget(keep_alive(w))
    return w


def _headings(widget):
    return [heading.text() for heading in widget.findChildren(SectionHeading)]


def _combo_tokens(combo):
    return [combo.itemData(i) for i in range(combo.count())]


def _combo_texts(combo):
    return [combo.itemText(i) for i in range(combo.count())]


def test_solve_sections_and_plane_rows(qtbot, pdk, tmp_path):
    w = _window(qtbot, pdk, tmp_path)
    headings = _headings(w.settings_scroll.widget())
    wanted = ["Inputs", "Geometry", "Neighbor Routes", "Below", "Above", "Pre-driver & Load", "Supply",
              "Decoupling Cap"]
    assert [headings.index(name) for name in wanted] == sorted(
        headings.index(name) for name in wanted)
    assert w.below_check.text() == "Metal below"
    assert w.above_check.text() == "Metal above"
    assert w.below_check.isChecked() and w.above_check.isChecked()
    assert w.below_plane.layout().indexOf(w.below_check) < \
        w.below_plane.layout().indexOf(w.below_combo)
    grid = w.settings_scroll.widget().layout()
    neighbor_heading = next(
        h for h in w.settings_scroll.widget().findChildren(SectionHeading)
        if h.text() == "Neighbor Routes"
    )
    order = [w.width_slider._name_label, neighbor_heading,
             w.spacing_slider._name_label, w.side_routes,
             w.below_plane, w.below_density_slider._name_label,
             w.below_scale_slider._name_label, w.above_plane,
             w.above_density_slider._name_label,
             w.above_scale_slider._name_label]
    positions = [grid.getItemPosition(grid.indexOf(widget))[:2] for widget in order]
    assert positions == sorted(positions)
    assert w.side_routes.toolTip() == SIDE_HELP
    assert w.side_routes.accessibleName() == "Side routes"
    assert w.side_routes.plan_view is not None


def test_solve_metal_checkbox_round_trip_and_graying(qtbot, pdk, tmp_path):
    w = _window(qtbot, pdk, tmp_path)
    assert w.route().below_layer == "Metal3"
    assert w.route().above_layer == "TopMetal1"
    w.below_scale_slider.setValue(1.5)
    w.above_scale_slider.setValue(1.2)
    assert w.route().below_scale == pytest.approx(1.5)
    assert w.route().above_scale == pytest.approx(1.2)

    w.below_check.setChecked(False)
    assert w.route().below_layer == "FOX"
    assert w.route().below_scale == 1.0
    assert not w.below_combo.isEnabled()
    assert not w.below_density_slider.isEnabled()
    assert not w.below_scale_slider.isEnabled()
    assert w.above_combo.isEnabled() and w.above_scale_slider.isEnabled()

    w.below_check.setChecked(True)
    assert w.route().below_layer == "Metal3"
    assert w.route().below_scale == pytest.approx(1.5)
    assert w.below_combo.isEnabled() and w.below_density_slider.isEnabled()
    assert w.below_scale_slider.isEnabled()

    w.above_check.setChecked(False)
    assert w.route().above_layer == "none"
    assert w.route().above_scale == 1.0
    assert not w.above_combo.isEnabled()
    assert not w.above_density_slider.isEnabled()
    assert not w.above_scale_slider.isEnabled()
    w.above_check.setChecked(True)
    assert w.route().above_layer == "TopMetal1"
    assert w.route().above_scale == pytest.approx(1.2)
    assert w.above_combo.isEnabled() and w.above_scale_slider.isEnabled()


def test_solve_last_metal_choice_and_stack_ends(qtbot, pdk, tmp_path):
    w = _window(qtbot, pdk, tmp_path)
    # Moving down a layer changes the adjacent metal below; unchecking FOX and
    # rechecking restores that last metal choice.
    w.layer_slider.setValue("Metal3")
    assert w.below_check.isChecked()
    assert w.below_combo.currentText() == "Metal2"
    w.below_check.setChecked(False)
    assert w.route().below_layer == "FOX"
    w.below_check.setChecked(True)
    assert w.route().below_layer == "Metal2"

    # Bottom layer: no metal below, so the enable checkbox is disabled and FOX
    # is the only encoding. Top layer: the same for above/none.
    w.layer_slider.setValue("Metal1")
    assert not w.below_check.isEnabled()
    assert not w.below_check.isChecked()
    assert w.route().below_layer == "FOX"
    assert not w.below_combo.isEnabled()
    assert not w.below_density_slider.isEnabled()
    assert not w.below_scale_slider.isEnabled()
    w.layer_slider.setValue("TopMetal1")
    # The FOX choice is kept when the new layer also offers it; the remembered
    # metal choice (Metal2, unavailable here) falls back to the nearest metal.
    assert w.below_check.isEnabled() and not w.below_check.isChecked()
    assert w.below_combo.currentText() == "Metal4"
    assert w.route().below_layer == "FOX"
    assert not w.above_check.isEnabled()
    assert not w.above_check.isChecked()
    assert w.route().above_layer == "none"
    assert not w.above_density_slider.isEnabled()
    assert not w.above_scale_slider.isEnabled()
    w.below_check.setChecked(True)
    assert w.route().below_layer == "Metal4"
    assert w.below_combo.isEnabled()


def test_solve_sparse_backend_choices_and_missing_fox(qtbot, pdk, tmp_path):
    backend = PlaneChoiceBackend(below={"TopMetal1": ("Metal4",)})
    w = _window(qtbot, pdk, tmp_path, backend=backend)
    w.below_check.setChecked(False)
    w.layer_slider.setValue("TopMetal1")
    assert [w.below_combo.itemText(i)
            for i in range(w.below_combo.count())] == ["Metal4"]
    assert w.route().below_layer == "Metal4"
    assert w.below_check.isChecked()
    assert not w.below_check.isEnabled()
    assert w.below_combo.isEnabled()


def test_no_plane_backend_disables_the_metal_checkboxes(qtbot, pdk, tmp_path):
    backend = AnalyticalWireRCBackend()
    w = _window(qtbot, pdk, tmp_path, backend=backend)
    for tab in (w, w.optimize_tab, w.sweep_tab):
        assert not tab.below_check.isEnabled()
        assert not tab.below_check.isChecked()
        assert not tab.above_check.isEnabled()
        assert not tab.above_check.isChecked()
        assert tab.below_check.toolTip() == DENSITY_UNSUPPORTED_HELP
        assert tab.above_check.toolTip() == DENSITY_UNSUPPORTED_HELP
    assert w.route().below_layer == "FOX" and w.route().above_layer == "none"
    assert not w.below_scale_slider.isEnabled()
    assert not w.above_scale_slider.isEnabled()
    assert not w.below_density_slider.isEnabled()
    assert not w.above_density_slider.isEnabled()
    w.main_tabs.setCurrentIndex(2)
    assert w.optimize_tab.problem().locked["below_layer"] == "fox"
    assert w.optimize_tab.problem().locked["above_layer"] == "none"


def test_optimize_fixed_sections_and_plane_controls(qtbot, pdk, tmp_path):
    w = _window(qtbot, pdk, tmp_path)
    w.main_tabs.setCurrentIndex(2)
    tab = w.optimize_tab
    headings = _headings(tab.fixed_content)
    # The Solve tab's section order, Inputs to Supply.
    assert headings[:8] == ["Inputs", "Geometry", "Neighbor Routes", "Below", "Above",
                            "Pre-driver & Load", "Supply", "Decoupling Cap"]
    assert tab.below_check.text() == "Metal below"
    assert tab.above_check.text() == "Metal above"
    assert tab.side_routes.toolTip() == SIDE_HELP
    assert tab.side_routes.accessibleName() == "Side routes"
    assert tab.side_routes.plan_view is None
    assert _combo_texts(tab.below_combo)[:2] == ["One below", "Metal1"]
    assert "FOX" not in _combo_texts(tab.below_combo)
    assert _combo_texts(tab.above_combo)[:2] == ["One above", "Metal1"]
    assert "None" not in _combo_texts(tab.above_combo)
    layout = tab.fixed_content.layout()

    def _item_index(target):
        direct = layout.indexOf(target)
        if direct >= 0:
            return direct
        for i in range(layout.count()):
            child = layout.itemAt(i).layout()
            if child is not None and child.indexOf(target) >= 0:
                return i
        return -1

    order = [tab.sigma_slider, tab.via_slider, tab.below_plane,
             tab.below_density_slider, tab.below_scale_slider, tab.above_plane,
             tab.above_density_slider, tab.above_scale_slider,
             tab.predriver_combo, tab.supply_slider]
    positions = [_item_index(widget) for widget in order]
    assert all(pos >= 0 for pos in positions)
    assert positions == sorted(positions)


def test_optimize_metal_checkbox_round_trip_and_fixed_values(qtbot, pdk, tmp_path):
    w = _window(qtbot, pdk, tmp_path)
    w.main_tabs.setCurrentIndex(2)
    tab = w.optimize_tab
    tab.set_problem(load_problem(SHIPPED_PROBLEM))
    assert tab.below_check.isChecked() and tab.above_check.isChecked()
    assert tab.below_combo.currentData() == "one_below"
    assert tab.above_combo.currentData() == "one_above"

    w.main_tabs.setCurrentIndex(0)
    w.below_scale_slider.setValue(1.5)
    w.above_scale_slider.setValue(1.2)
    w.main_tabs.setCurrentIndex(2)
    tab.below_scale_slider.setValue(1.3)
    tab.above_scale_slider.setValue(1.15)
    assert tab.problem().locked["below_scale"] == pytest.approx(1.3)
    assert tab.problem().locked["above_scale"] == pytest.approx(1.15)

    tab.below_check.setChecked(False)
    assert tab.problem().locked["below_layer"] == "fox"
    assert not tab.below_combo.isEnabled()
    assert not tab.below_density_slider.isEnabled()
    assert not tab.below_scale_slider.isEnabled()
    assert tab.above_check.isChecked() and tab.above_scale_slider.isEnabled()
    tab.below_check.setChecked(True)
    assert tab.problem().locked["below_layer"] == "one_below"
    assert tab.below_combo.isEnabled() and tab.below_density_slider.isEnabled()
    assert tab.below_scale_slider.isEnabled()

    # A concrete metal choice survives an off/on round trip.
    tab.below_combo.setCurrentIndex(tab.below_combo.findData("Metal1"))
    assert tab.problem().locked["below_layer"] == "Metal1"
    tab.below_check.setChecked(False)
    assert tab.problem().locked["below_layer"] == "fox"
    tab.below_check.setChecked(True)
    assert tab.problem().locked["below_layer"] == "Metal1"

    tab.above_check.setChecked(False)
    assert tab.problem().locked["above_layer"] == "none"
    assert not tab.above_combo.isEnabled()
    assert not tab.above_density_slider.isEnabled()
    assert not tab.above_scale_slider.isEnabled()
    tab.above_check.setChecked(True)
    assert tab.problem().locked["above_layer"] == "one_above"
    assert tab.above_combo.isEnabled() and tab.above_scale_slider.isEnabled()


def test_optimize_loads_sentinel_and_metal_planes_into_the_checkbox(qtbot, pdk, tmp_path):
    w = _window(qtbot, pdk, tmp_path)
    w.main_tabs.setCurrentIndex(2)
    tab = w.optimize_tab
    problem = load_problem(SHIPPED_PROBLEM)
    tab.set_problem(replace(problem, locked={
        **problem.locked, "below_layer": "fox", "above_layer": "none"}))
    assert not tab.below_check.isChecked() and not tab.above_check.isChecked()
    assert tab.below_combo.currentData() == "one_below"
    assert tab.above_combo.currentData() == "one_above"
    assert not tab.below_combo.isEnabled() and not tab.above_combo.isEnabled()
    tab.set_problem(replace(problem, locked={
        **problem.locked, "below_layer": "Metal3", "above_layer": "TopMetal1"}))
    assert tab.below_check.isChecked() and tab.above_check.isChecked()
    assert tab.below_combo.currentData() == "Metal3"
    assert tab.above_combo.currentData() == "TopMetal1"


def test_sweep_rule_checkboxes_round_trip(qtbot, pdk, tmp_path):
    w = _window(qtbot, pdk, tmp_path)
    w.main_tabs.setCurrentIndex(1)
    tab = w.sweep_tab
    tab.x_combo.setCurrentIndex(tab.x_combo.findData("layer"))
    assert tab.below_check.text() == "Metal below"
    assert tab.above_check.text() == "Metal above"
    assert tab.side_routes.toolTip() == SIDE_HELP
    assert tab.side_routes.plan_view is None
    assert tab.below_check.isChecked() and tab.above_check.isChecked()
    assert tab.below_combo.currentData() == "one_below"
    assert tab.above_combo.currentData() == "one_above"
    assert "fox" not in _combo_tokens(tab.below_combo)
    assert "none" not in _combo_tokens(tab.above_combo)
    assert tab.below_combo.itemText(0) == "One below"
    assert tab.above_combo.itemText(0) == "One above"

    tab.below_check.setChecked(False)
    assert tab.spec().below == "fox"
    assert not tab.below_combo.isEnabled()
    tab.below_check.setChecked(True)
    assert tab.spec().below == "one_below"
    assert tab.below_combo.isEnabled()

    tab.below_combo.setCurrentIndex(tab.below_combo.findData("Metal2"))
    assert tab.spec().below == "Metal2"
    tab.below_check.setChecked(False)
    assert tab.spec().below == "fox"
    tab.below_check.setChecked(True)
    assert tab.spec().below == "Metal2"

    tab.above_check.setChecked(False)
    assert tab.spec().above == "none"
    assert not tab.above_combo.isEnabled()
    tab.above_check.setChecked(True)
    assert tab.spec().above == "one_above"
    assert tab.above_combo.isEnabled()
    tab.above_combo.setCurrentIndex(tab.above_combo.findData("Metal4"))
    tab.above_check.setChecked(False)
    tab.above_check.setChecked(True)
    assert tab.spec().above == "Metal4"


def test_sweep_set_spec_loads_rule_checkboxes(qtbot, pdk, tmp_path):
    w = _window(qtbot, pdk, tmp_path)
    w.main_tabs.setCurrentIndex(1)
    tab = w.sweep_tab
    base = parse_sweep({"sweep": {
        "x": {"param": "layer"},
        "below": "fox", "above": "none",
    }})
    tab.set_spec(base)
    assert not tab.below_check.isChecked() and not tab.above_check.isChecked()
    assert not tab.below_combo.isEnabled() and not tab.above_combo.isEnabled()
    assert tab.spec().below == "fox" and tab.spec().above == "none"
    tab.set_spec(replace(base, below="Metal2", above="one_above"))
    assert tab.below_check.isChecked() and tab.above_check.isChecked()
    assert tab.below_combo.currentData() == "Metal2"
    assert tab.above_combo.currentData() == "one_above"
    assert tab.spec().below == "Metal2" and tab.spec().above == "one_above"


def test_sweep_rule_checkboxes_disable_density_and_scale_cells(qtbot, pdk, tmp_path):
    w = _window(qtbot, pdk, tmp_path)
    w.main_tabs.setCurrentIndex(1)
    tab = w.sweep_tab
    tab.x_combo.setCurrentIndex(tab.x_combo.findData("layer"))
    tab.below_check.setChecked(False)
    tab.above_check.setChecked(False)
    for name in ("below_density", "above_density", "below_scale", "above_scale"):
        item = tab.fixed_table.item(tab._fixed_row[name], 1)
        assert not bool(item.flags())
    tab.below_check.setChecked(True)
    tab.above_check.setChecked(True)
    for name in ("below_density", "above_density", "below_scale", "above_scale"):
        item = tab.fixed_table.item(tab._fixed_row[name], 1)
        assert bool(item.flags() & Qt.ItemFlag.ItemIsEditable)


def test_hover_detail_shows_scaled_planes_without_cap_mult_row(qtbot, pdk, tmp_path):
    w = _window(qtbot, pdk, tmp_path)
    w.main_tabs.setCurrentIndex(2)
    tab = w.optimize_tab
    tab.set_problem(load_problem(SHIPPED_PROBLEM))
    route = replace(w.route(), below_scale=1.2, above_scale=1.1)
    row = CandidateRow(route=route, status="met", n_stages=3, max_tran_ns=0.5,
                       delay_worst_s=1e-9, delay_base_s=1e-9,
                       delay_late_s=1e-9, window_s=0.0, energy_cycle_j=1e-12,
                       area_um2=50.0)
    view = scored_view(tab.problem(), [row], {"delay": 1e-9})[0]
    text = hover_card(view, tab.problem(), True).text()
    assert "Cap mult" not in text
    assert "Metal3 (0.3, ×1.2)" in text
    assert "TopMetal1 (0.3, ×1.1)" in text


def test_shared_setting_labels_and_side_help_are_used(qtbot, pdk, tmp_path):
    w = _window(qtbot, pdk, tmp_path)
    labels = {label.text() for label in w.findChildren(QLabel)}
    checks = {check.text() for check in w.findChildren(QCheckBox)}
    assert {"Metal below", "Metal above"} <= checks
    assert {"Density", "Scale"} <= labels
    assert setting_label("below_scale") == "Below scale"
    for tab in (w, w.optimize_tab, w.sweep_tab):
        assert tab.side_routes.toolTip() == SIDE_HELP


def test_the_scale_sliders_say_what_the_scale_stands_for(qtbot, pdk, tmp_path):
    # An effective Miller factor on the signal routes above and below: it may
    # go below 1 (same-direction switching), and the slider says so.
    w = _window(qtbot, pdk, tmp_path)
    for tab in (w, w.optimize_tab):
        for slider in (tab.below_scale_slider, tab.above_scale_slider):
            tip = slider.toolTip()
            assert "signal routes" in tip and "Miller" in tip
            assert "below 1" in tip and "with it" in tip
            assert slider.minimum() == 0.0
    assert "substrate is never scaled" in w.below_scale_slider.toolTip()
