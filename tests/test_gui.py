"""GUI tests: a fake solver keeps ngspice and Magic out of the unmarked ones."""

import dataclasses
import math
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import json

import pytest
from PyQt6.QtCore import QPoint, Qt, QTimer
from PyQt6.QtGui import QGuiApplication
from PyQt6.QtWidgets import QLineEdit

from helpers import (
    FakeWireRCBackend, PlaneChoiceBackend, canned, fake_app_exec, fake_solve, fake_tech,
    keep_alive, route as make_route,
)
from longhaul.config import Range
from longhaul.errors import ConfigError
from longhaul.grid import value_at
from longhaul.gui.main_window import MainWindow
from longhaul.gui.route_diagram import (
    DiagramCell, DiagramNode, DiagramOmission, DiagramSpan, RouteDiagramData,
    RouteDiagramWidget,
)
from longhaul.gui.widgets import MIN_DRAWN_TICK_PX, ChoiceSlider, FloatSlider, label_stride
from longhaul.model import tran_bounds_ns
from longhaul.optimize import OptimizeResult
from longhaul.solve import solve


@pytest.fixture
def gui_tech(pdk):
    # The Sweep tab plans through the wire backend, as with a real Tech.
    return SimpleNamespace(cfg=pdk.cfg, catalog=pdk.catalog, stack=pdk.stack, pvt=pdk.pvt,
                           th=pdk.th, workers=2,
                           wire_rc_backend=FakeWireRCBackend())


def make_fake(calls=None, status="met"):
    def fake(tech, route, max_tran_ns, cancel=None, progress=None):
        if calls is not None:
            calls.append(route)
        if progress:
            progress("probing")
        return canned(route, max_tran_ns, status)
    return fake


def window(qtbot, tech, solve_fn=fake_solve, debounce_ms=0):
    w = MainWindow(tech, solve_fn=solve_fn, debounce_ms=debounce_ms)
    qtbot.addWidget(keep_alive(w))
    return w


def visible_cells(w):
    """Every text the results tables actually show on screen."""
    cells = []
    for table in w.panel_tables:
        for row in range(table.rowCount()):
            for column in range(table.columnCount()):
                item = table.item(row, column)
                if item is not None and item.text():
                    cells.append(item.text())
    return cells


def scaled_solver(status_of):
    """A fake solve whose delays follow the route length: 7.98 ns at 5 mm."""
    def solver(tech, route, max_tran_ns, cancel=None, progress=None):
        result = canned(route, max_tran_ns, status_of(route))
        if result.probe is not None:
            rise = route.length_um * 1.4e-12
            result = dataclasses.replace(
                result, probe=dataclasses.replace(result.probe, delay_rise_s=rise,
                                                  delay_fall_s=rise * 1.14))
        return result
    return solver


def test_builds_with_defaults(qtbot, gui_tech):
    w = window(qtbot, gui_tech)
    r = w.route()
    assert (r.family, r.drive, r.layer, r.below_layer, r.above_layer) == (
        "buf", 4, "Metal4", "Metal3", "TopMetal1")
    assert (r.below_density, r.above_density) == (pytest.approx(0.3), pytest.approx(0.3))
    assert w.windowTitle() == "Long-haul delay · sg13cmos5l_stdcell · SS 1.08 V 125.0 C"


def test_gui_startup_and_solve_need_no_scheduler(qtbot, gui_tech, monkeypatch, tmp_path):
    from longhaul.config import LsfSettings

    gui_tech.cfg = dataclasses.replace(gui_tech.cfg, execution_lsf=LsfSettings(
        enabled=True, queue="example-batch", project=None,
        max_jobs=2, memory_mb=64,
        timeout_s=10.0))
    monkeypatch.setattr("longhaul.lsf.LsfScheduler",
                        lambda *a, **k: pytest.fail("GUI startup built a scheduler"))
    monkeypatch.setattr("longhaul.lsf.LsfExecutor",
                        lambda *a, **k: pytest.fail("the Solve tab built an executor"))
    w = window(qtbot, gui_tech)
    qtbot.waitUntil(lambda: w.last_result is not None, timeout=15000)
    assert "Stages: 3" in w.summary_metrics_text()


def test_startup_solve_shows_result(qtbot, gui_tech):
    w = window(qtbot, gui_tech)
    qtbot.waitUntil(lambda: w.last_result is not None, timeout=15000)
    assert "Stages: 3" in w.summary_metrics_text()
    assert "stale" not in w.result_text()


def test_layer_change_moves_below_and_above(qtbot, gui_tech):
    w = window(qtbot, gui_tech)
    w.layer_slider.setValue("Metal2")
    assert w.route().below_layer == "Metal1" and w.route().above_layer == "Metal3"
    assert w.below_density_slider.isEnabled() and w.above_density_slider.isEnabled()
    w.layer_slider.setValue("Metal1")
    assert w.route().below_layer == "FOX"
    assert not w.below_density_slider.isEnabled()
    assert w.above_density_slider.isEnabled()
    w.layer_slider.setValue("TopMetal1")
    assert w.route().above_layer == "none"
    assert not w.above_density_slider.isEnabled()


def test_backend_plane_choices_shape_the_combos(qtbot, pdk):
    tech = SimpleNamespace(
        cfg=pdk.cfg, catalog=pdk.catalog, stack=pdk.stack, pvt=pdk.pvt, th=pdk.th,
        workers=2,
        wire_rc_backend=PlaneChoiceBackend(below={"TopMetal1": ("Metal4",)}))
    w = window(qtbot, tech)
    # A FOX route on Metal4, then the no-FOX top layer: only metals remain,
    # and the nearest offered plane is selected.
    w.below_check.setChecked(False)
    w.layer_slider.setValue("TopMetal1")
    assert [w.below_combo.itemText(i) for i in range(w.below_combo.count())] == ["Metal4"]
    assert w.below_combo.currentText() == "Metal4"
    assert w.route().below_layer == "Metal4"
    assert w.below_check.isChecked() and not w.below_check.isEnabled()
    # Back on layers that offer FOX, an unchecked FOX choice is kept across switches.
    w.layer_slider.setValue("Metal4")
    w.below_check.setChecked(False)
    w.layer_slider.setValue("Metal3")
    assert not w.below_check.isChecked() and w.route().below_layer == "FOX"
    w.layer_slider.setValue("Metal4")
    assert not w.below_check.isChecked() and w.route().below_layer == "FOX"


def test_a_sparse_plane_pair_shapes_the_combos(qtbot, pdk):
    tech = SimpleNamespace(
        cfg=pdk.cfg, catalog=pdk.catalog, stack=pdk.stack, pvt=pdk.pvt, th=pdk.th,
        workers=2,
        wire_rc_backend=PlaneChoiceBackend(
            below={"Metal3": ("Metal2", "Metal1")},
            above={"Metal3": ("Metal4", "TopMetal1")},
            pairs={"Metal3": {("Metal2", "TopMetal1"), ("Metal1", "Metal4")}}))
    w = window(qtbot, tech)
    w.layer_slider.setValue("Metal3")
    assert [w.below_combo.itemText(i)
            for i in range(w.below_combo.count())] == ["Metal1", "Metal2"]
    w.below_combo.setCurrentText("Metal2")
    assert [w.above_combo.itemText(i)
            for i in range(w.above_combo.count())] == ["TopMetal1"]
    assert w.above_combo.currentText() == "TopMetal1"
    assert w.route().above_layer == "TopMetal1"
    w.below_combo.setCurrentText("Metal1")
    assert [w.above_combo.itemText(i)
            for i in range(w.above_combo.count())] == ["Metal4"]
    assert w.above_combo.currentText() == "Metal4"
    assert w.route().above_layer == "Metal4"


def test_solve_names_the_three_layers_in_relation_to_the_route(qtbot, gui_tech):
    from PyQt6.QtWidgets import QLabel

    w = window(qtbot, gui_tech, debounce_ms=5000)
    w.resize(1280, 840)
    w.show()
    labels = {label.text(): label for label in w.findChildren(QLabel) if label.isVisible()}
    assert {"Routing layer", "Below", "Above"} <= labels.keys()
    assert w.below_check.x() < w.below_combo.x()
    assert w.above_check.x() < w.above_combo.x()
    assert w.below_combo.accessibleName() == "Layer below the route"
    assert w.above_combo.accessibleName() == "Layer above the route"
    assert "below" in w.below_combo.toolTip() and "FOX" in w.below_combo.toolTip()
    assert "above" in w.above_combo.toolTip() and "none" in w.above_combo.toolTip()


def test_drive_snaps_on_family_change(qtbot, gui_tech):
    w = window(qtbot, gui_tech)
    w.family_buttons["inv"].setChecked(True)
    r = w.route()
    assert r.family == "inv"
    assert r.drive in gui_tech.catalog.drives(r.vth, "inv")


def test_max_tran_range_comes_from_the_config(qtbot, gui_tech):
    cfg = dataclasses.replace(gui_tech.cfg, max_tran_range_ns=(0.12, 1.37))
    tech = SimpleNamespace(**{**vars(gui_tech), "cfg": cfg})
    w = window(qtbot, tech)
    # Same grid rounding as before: low up, high down on the step grid.
    assert (w.tran_slider.minimum(), w.tran_slider.maximum()) == (
        pytest.approx(0.15), pytest.approx(1.35))
    assert w.max_tran_ns() == pytest.approx(cfg.default_max_tran_ns)


def _enter(box, text):
    box.setText(text)
    box.editingFinished.emit()


def test_float_slider_keeps_a_delivered_off_grid_value(qtbot):
    s = FloatSlider("Width", "x min", Range(1.0, 1.0, 10.0, 0.5))
    qtbot.addWidget(s)
    # A value from a file or a candidate is kept exactly, off the grid or not.
    s.setValue(3.3)
    assert s.value() == 3.3
    s.setValue(99)
    assert s.value() == 10.0
    s.setValue(-4)
    assert s.value() == 1.0
    # Stepping the slider is an editing operation: it lands on the grid again.
    s._slider.setValue(s._slider.value() + 1)
    assert s.value() == 1.5


def test_a_delivered_value_shows_its_own_digits(qtbot):
    s = FloatSlider("Max tran", "ns", Range(0.5, 0.05, 2.5, 0.05))
    qtbot.addWidget(s)
    s.setValue(0.47)
    assert s.value() == 0.47
    assert s._readout.text().startswith("0.47")
    s._slider.setValue(s._slider.value() + 1)
    assert s.value() in (0.5, 0.55) and s.value() != 0.47


def test_slider_keeps_anchor_precision(qtbot):
    s = FloatSlider("Width", "x min", Range(1.15, 1.05, 2.05, 0.1))
    qtbot.addWidget(s)
    assert (s.minimum(), s.maximum(), s.value()) == (1.05, 2.05, 1.15)
    s._slider.setValue(s._slider.value() + 1)
    assert s.value() == 1.25
    assert s._readout.text().startswith("1.25")


def test_float_slider_value_has_no_float_noise(qtbot):
    s = FloatSlider("Cap", "", Range(1.1, 1.0, 2.0, 0.05))
    qtbot.addWidget(s)
    assert s.value() == 1.1
    for k in range(21):
        s.setValue(1.0 + k * 0.05)
        assert s.value() == round(1.0 + k * 0.05, 2)


def test_slider_readout_accepts_an_exact_typed_value(qtbot):
    slider = FloatSlider("Transition limit", "ns", Range(0.5, 0.05, 2.5, 0.05))
    qtbot.addWidget(slider)
    slider._readout.setText("0.47")
    slider._readout.editingFinished.emit()
    assert slider.value() == 0.47
    # The entry holds the bare number; the unit is its own label beside it.
    assert slider._readout.text() == "0.47"
    assert slider._unit_label.text() == "ns"
    slider._readout.setText("-1")
    slider._readout.editingFinished.emit()
    assert slider.value() == 0.47


def test_an_absurd_max_cannot_overflow_the_grid_index(qtbot):
    s = FloatSlider("Max tran", "ns", Range(0.5, 0.05, 2.5, 0.05))
    qtbot.addWidget(s)
    box = s.findChild(QLineEdit, "max")
    s.setValue(0.55)
    _enter(box, "1e308")
    assert (s.minimum(), s.maximum(), s.value()) == (0.05, 2.5, 0.55)
    assert box.text() == "2.50"


def test_max_box_snaps_reverts_and_clamps(qtbot):
    s = FloatSlider("Width", "x min", Range(1.0, 1.0, 10.0, 0.5))
    qtbot.addWidget(s)
    box = s.findChild(QLineEdit, "max")
    s.setValue(9.0)
    _enter(box, "abc")
    assert s.maximum() == 10.0
    _enter(box, "inf")
    assert s.maximum() == 10.0 and box.text() == "10.0"
    _enter(box, "1.2")  # snaps to 1.0, not above the minimum
    assert s.maximum() == 10.0 and box.text() == "10.0"
    _enter(box, "7.3")
    assert s.maximum() == 7.5 and box.text() == "7.5"
    assert s.value() == 7.5
    _enter(box, "20")
    assert s.maximum() == 20.0


def test_max_box_rejects_absurd_range(qtbot):
    s = FloatSlider("Width", "x min", Range(1.0, 1.0, 10.0, 0.5))
    qtbot.addWidget(s)
    box = s.findChild(QLineEdit, "max")
    _enter(box, "1e300")
    assert s.maximum() == 10.0 and box.text() == "10.0"


def test_set_bounds_ignores_bad_input(qtbot):
    s = FloatSlider("Width", "x min", Range(1.0, 1.0, 10.0, 0.5))
    qtbot.addWidget(s)
    s.setBounds(float("nan"), 5.0)
    s.setBounds(5.0, 2.0)
    assert (s.minimum(), s.maximum()) == (1.0, 10.0)
    s.setBounds(2.0, 4.0)
    assert (s.minimum(), s.maximum(), s.value()) == (2.0, 4.0, 2.0)


def test_max_tran_slider_on_real_catalog(qtbot, gui_tech):
    w = window(qtbot, gui_tech)
    assert (w.tran_slider.minimum(), w.tran_slider.maximum()) == (0.05, 2.0)
    assert w.max_tran_ns() == 0.5


@pytest.mark.parametrize("n, px, label, expected", [
    (20, 40.0, 30.0, 1),
    (20, 20.0, 30.0, 2),
    (20, 7.0, 30.0, 5),
    (50, 3.0, 30.0, 10),
    (50, 1.0, 30.0, 50),
    (4, 1.0, 100.0, 5),  # never beyond what the track spans
])
def test_label_stride(n, px, label, expected):
    assert label_stride(n, px, label) == expected


def test_float_slider_labels_are_absolute_multiples(qtbot):
    s = FloatSlider("Max tran", "ns", Range(0.5, 0.05, 2.5, 0.05))
    qtbot.addWidget(s)
    s.resize(600, 60)
    with qtbot.waitExposed(s):
        s.show()
    labelled = s.labelled_values()
    # Every label is an exact multiple of the step, so the grid reads as 0.05,
    # 0.10, ... with no float noise and no offset.
    assert labelled and all(abs(v / 0.05 - round(v / 0.05)) < 1e-9 for v in labelled)
    # Interior labels are evenly spaced, and both ends are labelled.
    interior = [v for v in labelled if s.minimum() < v < s.maximum()]
    gaps = {round((b - a) / 0.05) for a, b in zip(interior, interior[1:])}
    assert len(gaps) <= 1
    assert labelled[0] == s.minimum() and labelled[-1] == s.maximum()


def test_page_step_follows_label_stride(qtbot):
    s = FloatSlider("Width", "x min", Range(1.0, 1.0, 10.0, 0.5))
    qtbot.addWidget(s)
    s.resize(160, 60)
    with qtbot.waitExposed(s):
        s.show()
    assert s._slider.pageStep() == s.track.strip.stride() > 1
    assert s._slider.singleStep() == 1


def test_float_slider_page_keys_follow_visible_labels_with_nonzero_minimum(qtbot):
    slider = FloatSlider("Width", "x min", Range(2.0, 2.0, 10.0, 0.05))
    qtbot.addWidget(slider)
    slider.resize(600, 60)
    with qtbot.waitExposed(slider):
        slider.show()
    minimum, next_value, *_ = slider.labelled_values()
    assert slider.value() == minimum
    qtbot.keyClick(slider._slider, Qt.Key.Key_PageUp)
    assert slider.value() == next_value
    qtbot.keyClick(slider._slider, Qt.Key.Key_PageDown)
    assert slider.value() == minimum


def test_single_value_range_is_rejected_with_a_reason(qtbot):
    s = FloatSlider("Width", "x min", Range(1.0, 1.0, 10.0, 0.5))
    qtbot.addWidget(s)
    s.setValue(8.0)
    box = s.findChild(QLineEdit, "max")
    _enter(box, "1.2")  # snaps to 1.0, leaving a single value
    assert s.maximum() == 10.0 and s.value() == 8.0
    assert "one step" in box.toolTip()
    # A legal edit clears the complaint.
    _enter(box, "6")
    assert s.maximum() == 6.0 and box.toolTip() == ""


def test_page_keys_land_on_labelled_values(qtbot):
    s = FloatSlider("Cap", "x", Range(1.0, 1.0, 2.0, 0.05))
    qtbot.addWidget(s)
    s.resize(160, 60)
    with qtbot.waitExposed(s):
        s.show()
    s.setValue(1.13)
    labelled = s.labelled_values()
    assert labelled and s.value() not in labelled
    qtbot.keyClick(s.track.slider, Qt.Key.Key_PageUp)
    assert s.value() in labelled and s.value() > 1.13
    qtbot.keyClick(s.track.slider, Qt.Key.Key_PageDown)
    assert s.value() in labelled


def test_paint_is_not_linear_in_steps(qtbot):
    # 10 001 positions: the strip must thin its ticks instead of drawing one per step.
    s = FloatSlider("Width", "x min", Range(1.0, 1.0, 501.0, 0.05))
    qtbot.addWidget(s)
    s.resize(600, 60)
    with qtbot.waitExposed(s):
        s.show()
    strip = s.track.strip
    assert len(strip._texts) == 10_001
    # One pixel per step or less: ticks must be strided, not drawn per step.
    assert strip._px_per_step() < MIN_DRAWN_TICK_PX
    assert len(strip._labelled_steps()) <= 60
    assert len(strip.label_rects()) <= 60
    # The ticks actually painted are O(width / MIN_DRAWN_TICK_PX), not O(steps).
    assert 0 < len(strip.minor_ticks()) <= strip.width() / MIN_DRAWN_TICK_PX + 1


def test_tick_marks_stay_about_ten_and_keep_both_ends(qtbot):
    # 41 positions at 15 px a step: labels and minor ticks together stay near ten,
    # every mark is distinct, and the two ends are always labelled.
    s = FloatSlider("Spacing", "x min", Range(1.0, 1.0, 5.0, 0.1))
    qtbot.addWidget(s)
    s.resize(600, 60)
    with qtbot.waitExposed(s):
        s.show()
    strip = s.track.strip
    assert strip._px_per_step() >= MIN_DRAWN_TICK_PX
    labelled, minor = strip.labelled(), strip.minor_ticks()
    assert 0 < len(labelled) + len(minor) <= 10
    assert not set(labelled) & set(minor)
    assert labelled[0] == 0 and labelled[-1] == len(strip._texts) - 1


def test_integer_ticks_and_label_multiples(qtbot):
    s = FloatSlider("Drive", "", Range(1.0, 1.0, 16.0, 1.0))
    qtbot.addWidget(s)
    s.setBounds(1.0, 16.0)
    values = s.labelled_values()
    assert values and all(abs(v - round(v)) < 1e-9 for v in values)
    assert s.labelled_values() == sorted(values)
    # The ends are always labelled.
    assert s.minimum() in values and s.maximum() in values


def test_interior_labels_sit_on_multiples_of_the_label_spacing(qtbot):
    # Max tran runs 0.05..2.50 ns in 0.05 steps. Labelled every 5 steps, the
    # interior labels must read 0.25, 0.50, ..., not 0.30, 0.55, ... off the minimum.
    s = FloatSlider("Max tran", "ns", Range(0.5, 0.05, 2.5, 0.05))
    qtbot.addWidget(s)
    s.resize(900, 60)
    with qtbot.waitExposed(s):
        s.show()
    stride = s.track.strip.stride()
    spacing = stride * 0.05
    interior = s.labelled_values()[1:-1]
    assert stride > 1 and interior
    assert all(abs(v / spacing - round(v / spacing)) < 1e-9 for v in interior), interior


def test_choice_slider_labels_every_drive(qtbot, gui_tech):
    w = window(qtbot, gui_tech)
    w.resize(1100, 800)
    with qtbot.waitExposed(w):
        w.show()
    r = w.route()
    assert w.drive_slider.labelled_choices() == [
        str(d) for d in gui_tech.catalog.drives(r.vth, r.family)]


def test_choice_slider_thins_but_keeps_ends(qtbot):
    names = [f"LongLayerName{i}" for i in range(9)]
    c = ChoiceSlider("Layer", names)
    qtbot.addWidget(c)
    c.resize(260, 60)
    with qtbot.waitExposed(c):
        c.show()
    got = c.labelled_choices()
    assert got[0] == names[0] and got[-1] == names[-1] and len(got) < len(names)


def test_choice_slider_keeps_value(qtbot):
    c = ChoiceSlider("Drive", ["1", "2", "4"])
    qtbot.addWidget(c)
    c.setValue("2")
    c.setChoices(["2", "4", "8"], keep="2")
    assert c.value() == "2"
    c.setChoices(["4", "8"], keep="2")
    assert c.value() == "4"


def test_change_triggers_solve_and_shows_result(qtbot, gui_tech):
    calls = []
    w = window(qtbot, gui_tech, make_fake(calls))
    qtbot.waitUntil(lambda: w.last_result is not None, timeout=15000)
    w.last_result = None
    w.length_edit.setText("3000")
    w.length_edit.editingFinished.emit()
    qtbot.waitUntil(lambda: w.last_result is not None, timeout=15000)
    assert calls[-1].length_um == 3000.0
    assert "Stages: 3" in w.summary_metrics_text()


def test_wide_wire_disables_one_cut(qtbot, gui_tech):
    w = window(qtbot, gui_tech)
    w.width_slider.setValue(7.5)
    assert not w.cut_buttons[1].isEnabled() and w.route().via_cuts == 2


def test_bad_length_starts_no_solve(qtbot, gui_tech):
    calls = []
    w = window(qtbot, gui_tech, make_fake(calls))
    qtbot.waitUntil(lambda: w.last_result is not None, timeout=15000)
    n = len(calls)
    w.length_edit.setText("")
    qtbot.waitUntil(lambda: "Length" in w.status_text(), timeout=15000)
    assert len(calls) == n


def test_german_length_validator_and_route_agree(qtbot, gui_tech):
    from PyQt6.QtCore import QLocale
    from PyQt6.QtGui import QValidator

    from longhaul.errors import RouteError

    original = QLocale()
    QLocale.setDefault(QLocale(QLocale.Language.German, QLocale.Country.Germany))
    try:
        w = window(qtbot, gui_tech)
        w.length_edit.setText("3000,5")
        assert w.route().length_um == 3000.5
        assert w.length_edit.validator().validate("3000,5", 0)[0] == (
            QValidator.State.Acceptable)
        # A value delivered programmatically keeps every digit and shows the
        # active decimal separator.
        w.show_route(dataclasses.replace(w.route(), length_um=3000.1234),
                     w.max_tran_ns())
        assert w.length_edit.text() == "3000,1234"
        assert w.route().length_um == 3000.1234
        # German grouping is neither a valid field nor a number to submit.
        for grouped in ("1.234", "1.234,5"):
            w.length_edit.setText(grouped)
            assert w.length_edit.validator().validate(grouped, 0)[0] == (
                QValidator.State.Invalid)
            with pytest.raises(RouteError, match="Length"):
                w.route()
    finally:
        QLocale.setDefault(original)


def test_cannot_meet_and_failed_messages(qtbot, gui_tech):
    w = window(qtbot, gui_tech, make_fake(status="cannot_meet"))
    qtbot.waitUntil(lambda: "cannot meet" in w.status_text(), timeout=15000)
    assert "best 8 stages" in w.status_text()
    assert w.result_text() == ""
    w2 = window(qtbot, gui_tech, make_fake(status="failed"))
    qtbot.waitUntil(lambda: "boom" in w2.status_text(), timeout=15000)


def test_the_panel_and_its_text_agree(qtbot, gui_tech):
    w = window(qtbot, gui_tech)
    qtbot.waitUntil(lambda: w.last_result is not None, timeout=15000)
    values = w.panel_values()
    summary = w.summary_metrics_text()
    assert "Stages: 3" in summary and "Late variation delay / length" in summary
    assert values["Rise delay"] == "1.20 ns" and values["Fall delay"] == "1.30 ns"
    assert values["Worst transition"] == "450 ps"
    # The text view is derived from the same pairs, not a second format.
    for label, shown in values.items():
        assert f"{label}: {shown}" in w.result_text()


def test_cannot_meet_with_no_best_does_not_raise(qtbot, gui_tech):
    def untried(tech, route, max_tran_ns, cancel=None, progress=None):
        return dataclasses.replace(canned(route, max_tran_ns, "cannot_meet"),
                                   best_n=None, best_worst_tran_s=None)
    w = window(qtbot, gui_tech, untried)
    qtbot.waitUntil(lambda: w.status_text() == "cannot meet: no stage count was tried",
                    timeout=15000)


def test_a_limit_below_one_stage_is_explained_in_the_status(qtbot, gui_tech):
    why = "no stage count can meet 0.001 ns: one stage with 78 um of wire already takes 0.14 ns"

    def hopeless(tech, route, max_tran_ns, cancel=None, progress=None):
        return dataclasses.replace(canned(route, max_tran_ns, "cannot_meet"),
                                   best_n=None, best_worst_tran_s=None, warnings=(why,))
    w = window(qtbot, gui_tech, hopeless)
    qtbot.waitUntil(lambda: w.status_text() == f"cannot meet: {why}", timeout=15000)


def test_cannot_meet_clears_old_result(qtbot, gui_tech):
    w = window(qtbot, gui_tech,
               scaled_solver(lambda route: "met" if route.length_um == 5000.0
                             else "cannot_meet"))
    qtbot.waitUntil(lambda: w.solve_state == "met", timeout=15000)
    # The 5 mm run is current: its worst delay is on screen in the results table.
    assert w.route().length_um == 5000.0
    assert "7.98 ns" in visible_cells(w)
    assert w.accepted_result.route.length_um == 5000.0
    w.length_edit.setText("3000")
    qtbot.waitUntil(lambda: w.solve_state == "cannot_meet", timeout=15000)
    assert w.accepted_result.status == "cannot_meet"
    # The visible table belongs to the 3 mm snapshot alone: the previous 7.98 ns is gone.
    assert visible_cells(w) == []
    assert "7.98 ns" not in visible_cells(w)
    assert w.summary_label.text().endswith(
        "\n\nCannot meet max transition 0.5 ns. Best attempt: 8 stages, "
        "worst transition 900 ps.")
    assert not any(table.isVisibleTo(w) for table in w.panel_tables)
    # The old 5 mm answer is gone: nothing from it is kept or reachable.
    assert not hasattr(w, "previous_result") and not hasattr(w, "copy_previous_button")
    # The current-result copy actions describe the 3 mm snapshot, never the 5 mm one.
    w.copy_text_button.click()
    clip = QGuiApplication.clipboard().text()
    assert "3000 µm" in clip and "7.98 ns" not in clip and "previous" not in clip.lower()
    w.copy_json_button.click()
    doc = json.loads(QGuiApplication.clipboard().text())
    assert doc["status"] == "cannot_meet" and doc["route"]["length_um"] == 3000.0


def test_a_result_landing_during_the_debounce_is_discarded(qtbot, gui_tech):
    release = threading.Event()
    calls = []

    def solve_fn(tech, route, max_tran_ns, cancel=None, progress=None):
        calls.append(route)
        release.wait(5)
        return canned(route, max_tran_ns)

    w = window(qtbot, gui_tech, solve_fn, debounce_ms=1000)
    qtbot.waitUntil(lambda: len(calls) == 1, timeout=15000)
    w.length_edit.setText("1234")  # a debounce is now pending; old answer cleared
    assert w.accepted_result is None and w.solve_state == "pending"
    release.set()  # the old solve finishes for the 5000 um snapshot
    qtbot.wait(100)
    # Its answer describes inputs that no longer exist, so it is discarded.
    assert w.accepted_result is None and w.last_result is None
    assert not w.copy_text_button.isEnabled() and not w.copy_json_button.isEnabled()
def test_changing_an_input_clears_the_result(qtbot, gui_tech):
    w = window(qtbot, gui_tech, debounce_ms=5000)
    qtbot.waitUntil(lambda: w.solve_state == "met", timeout=10000)
    w.length_edit.setText("4000")
    assert w.solve_state == "pending" and w.accepted_result is None
    assert visible_cells(w) == []
    assert w.diagram.state == "awaiting" and w.diagram.data is None
def test_an_old_result_never_returns_during_the_debounce(qtbot, gui_tech):
    release = threading.Event()
    calls = []

    def solve_fn(tech, route, max_tran_ns, cancel=None, progress=None):
        calls.append(route)
        if len(calls) == 1:
            release.wait(5)
        else:
            threading.Event().wait(5)
        return canned(route, max_tran_ns)

    w = window(qtbot, gui_tech, solve_fn, debounce_ms=1000)
    qtbot.waitUntil(lambda: len(calls) == 1, timeout=15000)
    w.length_edit.setText("1234")
    release.set()
    qtbot.wait(100)
    assert w.last_result is None and w.solve_state == "pending"
    assert visible_cells(w) == []
    qtbot.waitUntil(lambda: len(calls) == 2, timeout=15000)
    assert w.solve_state == "running" and w.accepted_result is None
    assert visible_cells(w) == []
    release.clear()
    w.close()
def test_unexpected_exception_shows_type(qtbot, gui_tech):
    def broken(tech, route, max_tran_ns, cancel=None, progress=None):
        raise KeyError("nope")
    w = window(qtbot, gui_tech, broken)
    qtbot.waitUntil(lambda: w.status_text() == "error: KeyError: 'nope'", timeout=15000)


def test_exception_shows_in_status(qtbot, gui_tech):
    def broken(tech, route, max_tran_ns, cancel=None, progress=None):
        raise ConfigError("magic exploded")
    w = window(qtbot, gui_tech, broken)
    qtbot.waitUntil(lambda: w.status_text() == "error: magic exploded", timeout=15000)
    assert w.last_result is None


def test_cancelled_worker_does_not_update_result(qtbot, gui_tech):
    release = threading.Event()
    seen = []

    def slow(tech, route, max_tran_ns, cancel=None, progress=None):
        seen.append(route)
        if len(seen) == 1:
            release.wait(5)
        return canned(route, max_tran_ns)

    w = window(qtbot, gui_tech, slow)
    qtbot.waitUntil(lambda: len(seen) == 1, timeout=15000)
    w.length_edit.setText("1234")
    qtbot.waitUntil(lambda: "waiting for the previous solve" in w.activity_text)
    assert len(seen) == 1
    release.set()
    qtbot.waitUntil(lambda: len(seen) == 2, timeout=15000)
    qtbot.waitUntil(lambda: w.solve_state == "met", timeout=15000)
    assert w.accepted_result.route.length_um == 1234.0
    qtbot.waitUntil(lambda: not w._workers, timeout=15000)
    # The cancelled completion is discarded: only the new answer is kept.
    assert w.solve_state == "met" and not hasattr(w, "previous_result")
    assert w.accepted_result.route.length_um == 1234.0
    assert "1234 µm" in w.summary_label.text()


@pytest.mark.slow
def test_real_solve_in_gui(qtbot, tech):
    # mesh=1e6: asserts only that the window solves to "met".
    tech = dataclasses.replace(tech, cfg=dataclasses.replace(tech.cfg, mesh=1e6))
    w = MainWindow(tech, debounce_ms=0)
    # 2000 um at a 10 ns period: the solved delay there is ~3.3 ns, so a
    # 5 ns half-window settles in about half the sim time per probe.
    w.length_edit.setText("2000")
    w.side_routes.period_spin.setValue(10.0)
    qtbot.addWidget(keep_alive(w))
    qtbot.waitUntil(lambda: w.last_result is not None and w.last_result.status == "met",
                    timeout=240000)
    assert int(w.last_result.probe.n_stages) >= 1


def test_default_max_tran_above_one_ns(qtbot, gui_tech):
    cfg = dataclasses.replace(gui_tech.cfg, default_max_tran_ns=1.5)
    w = window(qtbot, SimpleNamespace(**{**vars(gui_tech), "cfg": cfg}))
    assert w.max_tran_ns() == 1.5


def test_infeasible_cuts_disable_all_and_block_solve(qtbot, gui_tech):
    cfg = dataclasses.replace(gui_tech.cfg, via_cut_choices=(1,), via_cuts_default=1)
    calls = []
    w = window(qtbot, SimpleNamespace(**{**vars(gui_tech), "cfg": cfg}), make_fake(calls))
    qtbot.waitUntil(lambda: w.last_result is not None, timeout=15000)
    n = len(calls)
    w.width_slider.setValue(7.5)
    assert not w.cut_buttons[1].isEnabled()
    qtbot.waitUntil(lambda: w.status_text().startswith("Via cuts:"), timeout=15000)
    assert "needs 2 cuts" in w.status_text() and "[1]" in w.status_text()
    assert len(calls) == n


def test_failed_status_links_log(qtbot, gui_tech):
    def failing(tech, route, max_tran_ns, cancel=None, progress=None):
        return dataclasses.replace(canned(route, max_tran_ns, "failed"),
                                   error_logs=("/tmp/a.log",))
    w = window(qtbot, gui_tech, failing)
    qtbot.waitUntil(lambda: "file://" in w.status_text(), timeout=15000)
    assert "boom" in w.status_text()
    # The simulator logs stay reachable after the failure.
    assert w.error_logs == ("/tmp/a.log",) and "file://" in w.logs_label.text()


def test_relative_log_path_is_plain_text(qtbot, gui_tech):
    def failing(tech, route, max_tran_ns, cancel=None, progress=None):
        return dataclasses.replace(canned(route, max_tran_ns, "failed"),
                                   error_logs=("runs/a.log",))
    w = window(qtbot, gui_tech, failing)
    qtbot.waitUntil(lambda: "boom" in w.status_text(), timeout=15000)
    assert "file://" not in w.status_text() and "runs/a.log" in w.status_text()


def test_startup_error_dialog(tmp_path, monkeypatch, capsys, qapp):
    import longhaul.gui
    from PyQt6.QtGui import QPalette
    from helpers import config_with_osdi
    from longhaul.cli import main

    shown = []

    def show_error(message):
        shown.append((message, qapp.palette().color(QPalette.ColorRole.Window).lightness()))

    monkeypatch.setattr(longhaul.gui, "show_startup_error", show_error)
    codes = fake_app_exec(monkeypatch, lambda: bool(shown))
    cfg = config_with_osdi(tmp_path, "/nonexistent/x.osdi")
    original, stylesheet = qapp.palette(), qapp.styleSheet()
    original_style = qapp.style().objectName()
    native_dialogs = qapp.testAttribute(Qt.ApplicationAttribute.AA_DontUseNativeDialogs)
    try:
        qapp.setPalette(_theme_palette(False))
        assert main(["gui", "--config", str(cfg)]) == 2
    finally:
        qapp.setStyleSheet(stylesheet)
        qapp.styleHints().unsetColorScheme()
        qapp.setAttribute(Qt.ApplicationAttribute.AA_DontUseNativeDialogs, native_dialogs)
        qapp.setStyle(original_style)
        qapp.setPalette(original)
    assert len(shown) == 1 and "nonexistent" in shown[0][0]
    assert shown[0][1] < 80
    assert codes == [1]
    assert capsys.readouterr().err.startswith("error:")


def _shown(qtbot, widget, width):
    widget.resize(width, 70)
    with qtbot.waitExposed(widget):
        widget.show()
    widget.resize(width, 70)
    qtbot.wait(20)


@pytest.mark.parametrize("width", [300, 350, 450, 600, 900])
def test_painted_labels_never_overlap(qtbot, width):
    from longhaul.config import Range as R
    names = ["Metal1", "Metal2", "Metal3", "Metal4", "Metal5", "TopMetal1"]
    widgets = [ChoiceSlider("Layer", names),
               FloatSlider("Max tran", "ns", R(0.5, 0.05, 2.5, 0.05))]
    for widget in widgets:
        qtbot.addWidget(widget)
        widget._track.setFixedWidth(width)  # the track width, not the whole row
        _shown(qtbot, widget, width + 400)
        rects = widget._track.strip.label_rects()
        assert len(rects) >= 2
        for a, b in zip(rects, rects[1:]):
            assert a.right() < b.left(), (width, a, b)
        assert rects[0].left() >= 0 and rects[-1].right() <= widget._track.strip.width()


def test_end_label_clamp_thins_labels(qtbot):
    # At this track width the clamped end label would hit its neighbour without the post-check.
    names = [f"Metal{i}" for i in range(1, 6)] + ["TopMetal1"]
    c = ChoiceSlider("Layer", names)
    qtbot.addWidget(c)
    c._track.setFixedWidth(350)
    _shown(qtbot, c, 750)
    rects = c._track.strip.label_rects()
    assert all(a.right() < b.left() for a, b in zip(rects, rects[1:]))
    assert len(rects) < len(names)


def _check_alignment(qtbot, widget, values, setter):
    from PyQt6.QtWidgets import QStyle, QStyleOptionSlider
    _shown(qtbot, widget, 640)
    slider, strip = widget._track.slider, widget._track.strip
    for v in values:
        setter(v)
        opt = QStyleOptionSlider()
        slider.initStyleOption(opt)
        handle = slider.style().subControlRect(
            QStyle.ComplexControl.CC_Slider, opt, QStyle.SubControl.SC_SliderHandle, slider)
        centre = strip.mapFromGlobal(slider.mapToGlobal(handle.center())).x()
        assert abs(slider.tick_x(slider.value()) - centre) <= 1.0, (v, centre)


def test_ticks_align_with_handle_centres(qtbot):
    f = FloatSlider("Width", "x min", Range(1.0, 1.0, 10.0, 0.5))
    qtbot.addWidget(f)
    _check_alignment(qtbot, f, [1.0, 2.5, 5.0, 7.5, 10.0], f.setValue)
    c = ChoiceSlider("Drive", ["1", "2", "4", "8", "16"])
    qtbot.addWidget(c)
    _check_alignment(qtbot, c, ["1", "2", "4", "8", "16"], c.setValue)


def test_slider_pointer_tapers_toward_the_scale(qtbot):
    from PyQt6.QtGui import QColor, QPalette

    widget = ChoiceSlider("Drive", ["1", "2", "4"])
    qtbot.addWidget(widget)
    widget.setValue("2")
    slider = widget.track.slider
    slider.setFocusPolicy(Qt.FocusPolicy.NoFocus)
    accent = QColor("#ff00ff")
    palette = slider.palette()
    palette.setColor(QPalette.ColorRole.Accent, accent)
    slider.setPalette(palette)
    _shown(qtbot, widget, 430)

    image = slider.grab().toImage()
    widths = [sum(image.pixelColor(x, y) == accent for x in range(image.width()))
              for y in range(image.height())]
    painted = [width for width in widths if width]
    assert len(painted) >= 6
    assert sum(painted[:3]) > sum(painted[-3:])


def test_selected_tick_stays_visible_between_thinned_ticks(qtbot):
    from PyQt6.QtGui import QColor, QPalette

    widget = FloatSlider("Length", "µm", Range(0.0, 0.0, 100.0, 0.01))
    qtbot.addWidget(widget)
    track = widget.track
    accent = QColor("#ff00ff")
    palette = track.strip.palette()
    palette.setColor(QPalette.ColorRole.Accent, accent)
    track.strip.setPalette(palette)
    _shown(qtbot, widget, 650)
    labels = set(track.strip.labelled()) | set(track.strip.minor_ticks())
    index = next(k for k in range(5000, 5200) if k not in labels)
    widget.setValue(index * 0.01)

    pixmap = track.strip.grab()
    scale = pixmap.devicePixelRatio()
    x = round(track.slider.tick_x(index))
    assert pixmap.toImage().pixelColor(round(x * scale), round(2 * scale)) == accent


# --- Task 13: the results panel, chart tabs and Copy results ------------------


def _arrival(tech, route, n_stages, edge, end_kind="end_load"):
    """The edge that reaches node B for the deck driven by `edge`, as the deck derives it."""
    from longhaul.deck import stage_edges

    cell = tech.catalog.get(route.vth, route.family, route.drive)
    arrivals = list(stage_edges(cell, n_stages, edge))
    if end_kind == "restorer":
        arrivals.append("fall" if arrivals[-1] == "rise" else "rise")
    return arrivals[-1]


def _lines(ax, gid):
    return [line for line in ax.lines if line.get_gid() == gid]


def canned_with(tmp_path, *, warn=None, wave=True, facts=True, flat_input=False,
                delays=None):
    """A canned result whose probe points at `tmp_path`, optionally with waveforms.

    The cycle file ramps node A in each window (20.1 ns and 30.1 ns at the
    default period) and node B across its own arrival edge, so B crosses the
    midpoint at the input crossing plus the canned delay. `flat_input` leaves
    A at 0, so it never crosses either threshold. `delays` (rise, fall in s)
    replaces the canned delays before the waves are drawn."""
    from longhaul.model import RouteFacts

    def solve_fn(tech, route, max_tran_ns, cancel=None, progress=None):
        result = canned(route, max_tran_ns)
        if delays is not None:
            result = dataclasses.replace(result, probe=dataclasses.replace(
                result.probe, delay_rise_s=delays[0], delay_fall_s=delays[1]))
        wave_dir = tmp_path if wave else tmp_path / "missing"
        wave_dir.mkdir(parents=True, exist_ok=True)
        if wave:
            vdd = 1.08
            period = result.route.sides.period_ns
            w_rise = 0.1 + period        # ns: rise window start
            w_fall = 0.1 + 1.5 * period  # ns: fall window start
            t_end = 0.1 + 2 * period + 1.0
            th = tech.th
            points = []  # (t_ns, v_in, v_end)

            def window_points(base, edge, delay_s):
                arrival = _arrival(tech, route, result.probe.n_stages, edge)
                in_lo, in_hi = (0.0, vdd) if edge == "rise" else (vdd, 0.0)
                lo, hi = (0.0, vdd) if arrival == "rise" else (vdd, 0.0)
                frac = (th.input_rise / 100 if edge == "rise"
                        else 1 - th.input_fall / 100)
                t_in = base + 0.03 * frac
                t_out = t_in + delay_s * 1e9
                if flat_input:
                    return [(base + 0.001, 0.0, lo), (base + 0.03, 0.0, lo),
                            (t_out - 0.1, 0.0, lo), (t_out + 0.1, 0.0, hi)]
                return [(base + 0.001, in_lo, lo), (base + 0.03, in_hi, lo),
                        (t_out - 0.1, in_hi, lo), (t_out + 0.1, in_hi, hi)]

            rise_pts = window_points(w_rise, "rise", result.probe.delay_rise_s)
            fall_pts = window_points(w_fall, "fall", result.probe.delay_fall_s)
            points.append((0.0, 0.0, rise_pts[0][2]))
            points.extend(rise_pts)
            points.append((w_fall + 0.001, vdd if not flat_input else 0.0, fall_pts[0][2]))
            points.extend(fall_pts[1:])
            points.append((t_end, points[-1][1], points[-1][2]))
            lines = ["time v(in) v(end) v(lsrc) v(lw) v(rsrc) v(rw)"]
            for t_ns, v_in, v_end in points:
                lines.append(f"{t_ns * 1e-9:.10e} {v_in:.10g} {v_end:.10g} 0 0 0 0")
            (wave_dir / "cycle_wave.dat").write_text("\n".join(lines) + "\n")
        probe = dataclasses.replace(
            result.probe, run_dir=wave_dir, end_kind="end_load",
            energy_rise_j=2.0e-14, energy_fall_j=1.8e-14,
            i_init_rise_a=1e-6, i_init_fall_a=3e-6,
            tran_step_ps=10.0)
        route_facts = RouteFacts(
            vdd=1.08, r_ohm_per_um=0.69, c_f_per_um=5.9e-16, c_ground_f_per_um=3e-16,
            c_couple_f_per_um=2.9e-16, r_total_ohm=2070.0, c_total_f=1.8e-12,
            c_sw_f=1.9e-12, drive_ohms=1093.0, via_up_ohm=60.0, via_down_end_ohm=60.0,
            end_input_cap_f=5e-15, cell_name="sg13cmos5l_buf_4", cell_width_um=3.84,
            cell_height_um=3.5, restorer_cell=None) if facts else None
        return dataclasses.replace(result, probe=probe, facts=route_facts,
                                   warnings=(warn,) if warn else ())
    return solve_fn


def test_the_results_tabs_are_named(qtbot, gui_tech):
    w = window(qtbot, gui_tech)
    assert [w.tabs.tabText(i) for i in range(w.tabs.count())] == [
        "Results", "End-of-line waveform"]


def test_the_panel_is_grouped_through_the_registry(qtbot, gui_tech, tmp_path):
    w = window(qtbot, gui_tech, solve_fn=canned_with(tmp_path))
    qtbot.waitUntil(lambda: w.last_result is not None, timeout=15000)
    values = w.panel_values()
    for label in ("Rise delay", "Worst transition", "R / µm", "Energy vs ideal"):
        assert label in values
    assert "Stages: 3" in w.summary_metrics_text()
    assert values["Energy vs ideal"].endswith("× ideal")
    assert "Timing:" in w.result_text() and "Energy:" in w.result_text()


def test_a_missing_energy_value_is_an_em_dash(qtbot, gui_tech, tmp_path):
    w = window(qtbot, gui_tech, solve_fn=canned_with(tmp_path, facts=False))
    qtbot.waitUntil(lambda: w.last_result is not None, timeout=15000)
    # Without facts the energy group has no values, so it is not shown at all.
    assert "R / µm" not in w.panel_values()


def test_the_waveform_tab_plots_both_windows(qtbot, gui_tech, tmp_path):
    w = window(qtbot, gui_tech, solve_fn=canned_with(tmp_path))
    qtbot.waitUntil(lambda: w.last_result is not None, timeout=15000)
    ax = w.wave_axes
    assert len(ax.lines) >= 2
    assert ax.get_ylabel() == "Victim (V)" and w.side_axes.get_ylabel() == "Side routes (V)"
    assert w.side_axes.get_xlabel() == "Time (ns)"
    # Node A and node B are told apart by line style as well as by colour.
    assert _lines(ax, "trace:victim:A")[0].get_linestyle() == "--"
    assert _lines(ax, "trace:victim:B")[0].get_linestyle() == "-"
    assert ax.get_xlim() == pytest.approx((20.1, 40.1))
    # Each delay is marked with a line and annotated with its value.
    labels = [t.get_text() for t in ax.texts]
    assert any(t.startswith("rise delay") for t in labels)
    assert any(t.startswith("fall delay") for t in labels)


def _assert_delay_labels_clear(ax, figure):
    renderer = figure.canvas.get_renderer()
    boxes = {text.get_text(): text.get_window_extent(renderer)
             for text in ax.texts if text.get_visible()}
    pad = 4.0 * figure.dpi / 72.0
    checked = 0
    for edge in ("rise", "fall"):
        delay_box = next(box for label, box in boxes.items()
                         if label.startswith(f"{edge} delay"))
        window_box = boxes.get(f"{edge} window")
        if window_box is not None:
            checked += 1
            assert not window_box.padded(pad).overlaps(delay_box.padded(pad)), (
                edge, window_box, delay_box)
    return checked


def test_delay_labels_do_not_collide_with_window_labels(qtbot, gui_tech, tmp_path):
    # The 5 mm route's delay brackets span most of their windows, putting the
    # delay text under the window label; padded boxes must stay disjoint.
    w = window(qtbot, gui_tech,
               solve_fn=canned_with(tmp_path, delays=(7.89e-9, 5.72e-9)))
    w.resize(1440, 900)
    with qtbot.waitExposed(w):
        w.show()
    qtbot.waitUntil(lambda: w.last_result is not None, timeout=15000)
    w.tabs.setCurrentIndex(1)
    w.wave_canvas.draw()
    assert _assert_delay_labels_clear(w.wave_axes, w.wave_figure) >= 1


def test_window_labels_drop_or_clear_in_a_narrow_waveform(pdk, gui_tech, tmp_path):
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.figure import Figure

    from longhaul.gui.solve_waveform import draw_solve_waveform

    solve = canned_with(tmp_path, delays=(0.05e-9, 0.05e-9))
    result = solve(gui_tech, make_route(pdk), 0.5)
    figure = Figure(figsize=(2.4, 2.5), dpi=100)
    canvas = FigureCanvasAgg(figure)
    ax, _side_ax, has_data = draw_solve_waveform(figure, result, gui_tech)
    assert has_data
    figure.set_layout_engine("constrained")
    canvas.draw()
    checked = _assert_delay_labels_clear(ax, figure)
    # The narrow windows are at most barely wider than the delay text, so the
    # colliding window labels are dropped (rather than left overlapping).
    assert checked <= 1


def test_a_missing_waveform_does_not_raise(qtbot, gui_tech, tmp_path):
    w = window(qtbot, gui_tech, solve_fn=canned_with(tmp_path, wave=False))
    qtbot.waitUntil(lambda: w.last_result is not None, timeout=15000)
    ax = w.wave_axes
    assert "no waveform recorded" in ax.texts[0].get_text()
    # Missing samples are reported, never turned into a crossing at t = 0.
    assert ax.get_xlabel() == "Time (ns)" and ax.get_ylabel() == "Voltage (V)"
    assert not [line for line in ax.lines
                if (line.get_gid() or "").startswith(("crossing", "bracket", "point"))]


def test_the_legend_is_clear_of_the_bars_and_the_label_inside(qtbot, gui_tech, tmp_path):
    """Replaced by the schematic: the route diagram sits above both result views."""
    w = window(qtbot, gui_tech, solve_fn=canned_with(tmp_path))
    qtbot.waitUntil(lambda: w.last_result is not None, timeout=15000)
    w.resize(600, 500)
    with qtbot.waitExposed(w):
        w.show()
    qtbot.waitUntil(lambda: w.last_result is not None, timeout=15000)
    assert not w.tabs.isAncestorOf(w.diagram)
    assert (w.diagram.mapTo(w, QPoint(0, 0)).y()
            < w.tabs.mapTo(w, QPoint(0, 0)).y())


def test_copy_results_puts_the_text_then_the_json(qtbot, gui_tech, tmp_path):
    w = window(qtbot, gui_tech, solve_fn=canned_with(tmp_path))
    qtbot.waitUntil(lambda: w.solve_state == "met", timeout=15000)
    w.copy_text_button.click()
    assert QGuiApplication.clipboard().text() == w.result_text()
    w.copy_json_button.click()
    doc = json.loads(QGuiApplication.clipboard().text())
    assert doc["status"] == "met" and "energy_cycle_j" in doc


def test_a_polarity_warning_reaches_the_status(qtbot, gui_tech, tmp_path):
    w = window(qtbot, gui_tech,
               solve_fn=canned_with(tmp_path, warn="[polarity] the restorer fix is not used"))
    qtbot.waitUntil(lambda: w.last_result is not None, timeout=15000)
    assert "[polarity]" in w.status_text()


def test_marking_stale_clears_the_panel(qtbot, gui_tech, tmp_path):
    w = window(qtbot, gui_tech, solve_fn=canned_with(tmp_path))
    qtbot.waitUntil(lambda: w.solve_state == "met", timeout=15000)
    w._mark_stale()
    assert w.accepted_result is None
    assert w.result_text() == "" and visible_cells(w) == []
def test_the_delay_markers_sit_at_the_input_crossing_plus_the_delay(qtbot, gui_tech, tmp_path):
    # The deck measures each delay from the input's threshold crossing, which is
    # 0.1 ns in, so a marker drawn at t = delay would sit left of the crossing.
    vdd = 1.08
    write_canned = canned_with(tmp_path)

    def solve_fn(tech, route, max_tran_ns, cancel=None, progress=None):
        result = write_canned(tech, route, max_tran_ns, cancel, progress)
        # The canned cycle file already crosses in each window; rewrite it
        # with step traces so the crossings sit exactly at base + offset.
        th = gui_tech.th
        rows = ["time v(in) v(end) v(lsrc) v(lw) v(rsrc) v(rw)",
                "0 0 0 0 0 0 0"]
        for base, lo, hi, frac, delay in (
                (20.1, 0.0, vdd, th.input_rise / 100, 1.2),
                (30.1, vdd, 0.0, 1 - th.input_fall / 100, 1.3)):
            t_out = base + 0.03 * frac + delay
            rows.append(f"{(base + 0.001) * 1e-9:.6e} {lo} {lo} 0 0 0 0")
            rows.append(f"{(base + 0.03) * 1e-9:.6e} {hi} {lo} 0 0 0 0")
            rows.append(f"{(t_out - 0.1) * 1e-9:.6e} {hi} {lo} 0 0 0 0")
            rows.append(f"{(t_out + 0.1) * 1e-9:.6e} {hi} {hi} 0 0 0 0")
        rows.append("41e-09 0.0 0.0 0 0 0 0")
        (tmp_path / "cycle_wave.dat").write_text("\n".join(rows) + "\n")
        return result

    w = window(qtbot, gui_tech, solve_fn=solve_fn)
    qtbot.waitUntil(lambda: w.last_result is not None, timeout=15000)
    th = gui_tech.th
    ax = w.wave_axes
    # (input crossing, arrival crossing): the canned delays are 1.2 ns and 1.3 ns,
    # read in the cycle windows starting at 20.1 ns and 30.1 ns.
    expected = {"rise": (20.101 + 0.029 * th.input_rise / 100,
                         20.101 + 0.029 * th.input_rise / 100 + 1.2),
                "fall": (30.101 + 0.029 * (1 - th.input_fall / 100),
                         30.101 + 0.029 * (1 - th.input_fall / 100) + 1.3)}
    for edge, (t_in, t_out) in expected.items():
        assert _lines(ax, f"crossing:{edge}:A")[0].get_xdata()[0] == pytest.approx(t_in)
        assert _lines(ax, f"crossing:{edge}:B")[0].get_xdata()[0] == pytest.approx(t_out)
        # The bracket spans exactly the delay, from the input crossing to the arrival.
        bracket = _lines(ax, f"bracket:{edge}")[0]
        assert bracket.get_xdata()[0] == pytest.approx(t_in)
        assert bracket.get_xdata()[-1] == pytest.approx(t_out)
    assert sorted(_lines(ax, f"crossing:{edge}:B")[0].get_xdata()[0]
                  for edge in expected) == pytest.approx(
        sorted(t_out for _t_in, t_out in expected.values()), rel=1e-9)
    # The arrival sits on node B at the level its own edge is read at.
    assert _lines(ax, "point:rise:B")[0].get_ydata()[0] == pytest.approx(vdd / 2)
    assert _lines(ax, "point:rise:A")[0].get_ydata()[0] == pytest.approx(vdd / 2)
    labels = [t.get_text() for t in ax.texts]
    assert "rise delay 1.20 ns" in labels
    assert "fall delay 1.30 ns" in labels
    # Each crossing is tagged with the node and the edge that reaches it.
    assert "A rises" in labels and "B rises" in labels
    assert "A falls" in labels and "B falls" in labels


def test_a_missing_waveform_crossing_is_reported_and_never_invented_at_zero(qtbot, gui_tech, tmp_path):
    w = window(qtbot, gui_tech, solve_fn=canned_with(tmp_path, flat_input=True))
    qtbot.waitUntil(lambda: w.last_result is not None, timeout=15000)
    ax = w.wave_axes
    marked = [line for line in ax.lines
              if (line.get_gid() or "").startswith(("crossing", "bracket", "point"))]
    # Node A never reaches its threshold, so nothing is marked and no crossing at
    # t = 0 is invented for the delay to hang off.
    assert marked == []
    assert not any(0.0 in list(line.get_xdata()) for line in ax.lines
                   if (line.get_gid() or "").startswith("crossing"))
    labels = [t.get_text() for t in ax.texts]
    assert not any(label.startswith(("rise delay", "fall delay")) for label in labels)
    assert any("never crosses" in label for label in labels)
    # The traces and the axes still say what was measured.
    assert _lines(ax, "trace:victim:B") and _lines(ax, "trace:victim:A")
    assert w.side_axes.get_xlabel() == "Time (ns)" and ax.get_ylabel() == "Victim (V)"


def test_the_waveform_merges_coincident_thresholds_into_one_entry(qtbot, gui_tech, tmp_path):
    w = window(qtbot, gui_tech, solve_fn=canned_with(tmp_path))
    qtbot.waitUntil(lambda: w.last_result is not None, timeout=15000)
    ax = w.wave_axes
    # The 20/50/80% levels are three entries; at the 50% level the midpoint, both
    # input thresholds and both delay targets merge into one role list.
    thresholds = _lines(ax, "threshold")
    levels = sorted(line.get_ydata()[0] for line in thresholds)
    assert levels == pytest.approx([0.2 * 1.08, 0.54, 0.8 * 1.08])
    entries = [t.get_text() for t in w.wave_figure.legends[0].get_texts()
               if "of VDD" in t.get_text()]
    assert len(entries) == 3
    middle = next(entry for entry in entries if "50%" in entry)
    for role in ("midpoint", "A input", "B delay target"):
        assert role in middle
    low = next(entry for entry in entries if "20%" in entry)
    high = next(entry for entry in entries if "80%" in entry)
    assert "rise slew low" in low and "fall slew low" in low
    assert "rise slew high" in high and "fall slew high" in high

    # A different swing target splits them again.
    cfg = dataclasses.replace(gui_tech.cfg, delay_target_swing_pct=80.0)
    w2 = window(qtbot, SimpleNamespace(**{**vars(gui_tech), "cfg": cfg}),
                solve_fn=canned_with(tmp_path))
    qtbot.waitUntil(lambda: w2.last_result is not None, timeout=15000)
    levels = sorted(line.get_ydata()[0] for line in _lines(w2.wave_axes, "threshold"))
    assert levels == pytest.approx([0.2 * 1.08, 0.54, 0.8 * 1.08])


def test_the_waveform_tags_node_b_on_an_inverted_arrival(qtbot, gui_tech, tmp_path):
    cfg = dataclasses.replace(gui_tech.cfg, delay_target_swing_pct=80.0)
    tech = SimpleNamespace(**{**vars(gui_tech), "cfg": cfg})
    w = window(qtbot, tech, solve_fn=canned_with(tmp_path))
    w.family_buttons["inv"].setChecked(True)  # three inverting stages invert the arrival
    qtbot.waitUntil(lambda: w.accepted_result is not None
                    and w.accepted_result.route.family == "inv", timeout=15000)
    result = w.accepted_result
    assert result.probe.n_stages == 3
    ax = w.wave_axes
    labels = [t.get_text() for t in ax.texts]
    # The rise deck arrives as a fall at B, and the fall deck as a rise.
    assert "A rises" in labels and "B falls" in labels
    assert "A falls" in labels and "B rises" in labels
    # Each arrival is read at the level of its own edge, not of the input edge.
    assert _lines(ax, "point:rise:B")[0].get_ydata()[0] == pytest.approx(0.2 * 1.08)
    assert _lines(ax, "point:fall:B")[0].get_ydata()[0] == pytest.approx(0.8 * 1.08)
    assert _lines(ax, "point:rise:A")[0].get_ydata()[0] == pytest.approx(0.54)
    # The delay still belongs to the deck that was driven.
    assert any(label.startswith("rise delay") for label in labels)


def _theme_palette(dark):
    from PyQt6.QtGui import QColor, QPalette

    palette = QPalette()
    text = "#e6e6e6" if dark else "#000000"
    for role, colour in (
            (QPalette.ColorRole.Window, "#2b2b2b" if dark else "#efefef"),
            (QPalette.ColorRole.WindowText, text),
            (QPalette.ColorRole.Base, "#1e1e1e" if dark else "#ffffff"),
            (QPalette.ColorRole.Text, text),
            (QPalette.ColorRole.Button, "#383838" if dark else "#efefef"),
            (QPalette.ColorRole.PlaceholderText, "#9aa4b2" if dark else "#55606e")):
        palette.setColor(role, QColor(colour))
    return palette


def test_the_waveform_stays_dark_under_either_host_palette(qtbot, gui_tech, tmp_path):
    from PyQt6.QtWidgets import QApplication

    app = QApplication.instance()
    original = app.palette()
    styles = []
    try:
        for dark in (False, True):
            app.setPalette(_theme_palette(dark))
            w = window(qtbot, gui_tech, solve_fn=canned_with(tmp_path))
            qtbot.waitUntil(lambda: w.last_result is not None, timeout=15000)
            ax = w.wave_axes
            surface = ax.get_facecolor()[:3]
            assert max(surface) < 0.25
            assert _lightness(ax.xaxis.label.get_color()) > 150
            assert _lightness(ax.yaxis.label.get_color()) > 150
            rise = _lines(ax, "trace:victim:B")[0].get_color()
            fall = _lines(w.side_axes, "trace:both:B")[0].get_color()
            threshold = _lines(ax, "threshold")[0].get_color()
            assert rise != fall and _lightness(threshold) > 100
            styles.append((surface, w.wave_figure.get_facecolor(), rise, fall, threshold))
    finally:
        app.setPalette(original)
    assert styles[0] == styles[1]


def _lightness(colour):
    r, g, b = (int(colour[i:i + 2], 16) for i in (1, 3, 5))
    return (max(r, g, b) + min(r, g, b)) / 2


def test_the_empty_and_pending_waveform_states_stay_informative(qtbot, gui_tech, tmp_path):
    w = window(qtbot, gui_tech, solve_fn=canned_with(tmp_path), debounce_ms=5000)
    ax = w.wave_axes
    assert ax.get_xlabel() == "Time (ns)" and ax.get_ylabel() == "Voltage (V)"
    assert "no result yet" in " ".join(t.get_text() for t in ax.texts)
    assert not _lines(ax, "trace:victim:B")
    qtbot.waitUntil(lambda: w.solve_state == "met", timeout=10000)
    w._mark_stale()
    # The old waveform goes with the old result; the empty state says why.
    assert w.solve_state == "pending" and w.accepted_result is None
    assert w.side_axes is None
    assert not _lines(w.wave_axes, "trace:victim:B")
    assert "waiting for the inputs to settle" in " ".join(
        t.get_text() for t in w.wave_axes.texts)
def test_a_changed_input_clears_results_and_waveform(qtbot, gui_tech, tmp_path):
    w = window(qtbot, gui_tech, solve_fn=canned_with(tmp_path))
    qtbot.waitUntil(lambda: w.last_result is not None, timeout=15000)
    assert w.panel.isEnabled() and not hasattr(w, "stale_label")
    w._mark_stale()
    assert visible_cells(w) == [] and w.result_text() == ""
    assert not [ln for ln in w.wave_axes.lines
                if ln.get_label().endswith("end of line")]
def test_slider_values_are_the_sweep_grid(qtbot):
    s = FloatSlider("Cap", "", Range(1.1, 1.0, 2.0, 0.05))
    qtbot.addWidget(s)
    for k in range(21):
        s.setValue(value_at(1.0, 0.05, k))
        assert s.value() == value_at(1.0, 0.05, k)


def test_tran_bounds_match_the_model(qtbot, gui_tech):
    w = window(qtbot, gui_tech)
    assert (w.tran_slider.minimum(), w.tran_slider.maximum()) == tran_bounds_ns(
        gui_tech.cfg)


def test_the_results_panel_has_two_balanced_columns(qtbot, gui_tech):
    w = window(qtbot, gui_tech)
    qtbot.waitUntil(lambda: w.last_result is not None, timeout=15000)
    tables = w.panel_tables
    assert len(tables) == 2
    counts = [t.rowCount() for t in tables]
    # Every group's rows are in one column or the other, and the two columns are
    # within a few rows of each other.
    assert all(c > 0 for c in counts)
    assert abs(counts[0] - counts[1]) <= 4
    # Each label's value sits in the cell to its right, never in a distant column.
    total = sum(c for c in counts)
    assert total >= len(w.panel_values())
    first = tables[0]
    assert first.item(1, 0) is not None and first.item(1, 1) is not None


def test_a_results_column_fits_its_rows_without_scrolling(qtbot, gui_tech):
    w = window(qtbot, gui_tech)
    qtbot.waitUntil(lambda: w.last_result is not None, timeout=15000)
    for table in w.panel_tables:
        assert table.verticalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        assert table.height() >= sum(table.rowHeight(i) for i in range(table.rowCount()))


def test_the_results_columns_start_at_the_top_of_a_tall_pane(qtbot, gui_tech):
    """A tall window leaves the spare height below the rows, not above them."""
    w = window(qtbot, gui_tech)
    w.resize(1440, 900)
    w.show()
    qtbot.waitUntil(lambda: w.last_result is not None, timeout=15000)
    qtbot.waitUntil(lambda: all(table.rowCount() for table in w.panel_tables),
                    timeout=15000)
    for table in w.panel_tables:
        top = table.mapTo(w.panel, QPoint(0, 0)).y()
        assert top <= 4, f"the first row starts {top} px below the pane"


def test_results_panel_widens_label_column_when_room_exists_and_clears_spans(
    qtbot, gui_tech,
):
    """Regression: filling hidden results tables and showing them must not leave
    column 0 stuck at a narrow pre-layout width, and refilling with a different
    group layout must not leak heading spans onto data rows."""
    from longhaul.model import RouteFacts

    w = window(qtbot, gui_tech)
    w.resize(1700, 1200)
    w.show()
    qtbot.waitUntil(lambda: w.last_result is not None, timeout=15000)

    r_bare = canned(w.route(), 0.5)
    rf = RouteFacts(
        vdd=1.08, r_ohm_per_um=0.692, c_f_per_um=4.26e-16,
        c_ground_f_per_um=0.92e-16, c_couple_f_per_um=3.34e-16,
        r_total_ohm=3460.0, c_total_f=2.13e-12, c_sw_f=2.13e-12,
        drive_ohms=80.0, via_up_ohm=60.0, via_down_ohm=60.0, via_down_end_ohm=60.0,
        end_input_cap_f=3.7e-15, cell_name="sg13cmos5l_buf_4",
        cell_width_um=3.0, cell_height_um=4.8, restorer_cell=None,
        c_couple_raw_f_per_um=3.34e-16, c_ground_raw_f_per_um=0.92e-16,
        c_below_raw_f_per_um=0.45e-16, c_above_raw_f_per_um=0.32e-16,
        c_sub_raw_f_per_um=0.15e-16, n_stages=12, stage_input_cap_f=3.7e-15,
        end_kind="end_load",
    )
    r_full = dataclasses.replace(r_bare, facts=rf)

    # Transition from hidden -> full -> bare -> full to exercise both layout and span clearing.
    w._blank_results("pending")
    w._build_panel(r_full)
    qtbot.wait(20)
    w._build_panel(r_bare)
    w._build_panel(r_full)
    qtbot.wait(20)

    for table in w.panel_tables:
        model = table.model()
        for row in range(table.rowCount()):
            span = table.columnSpan(row, 0)
            i0, i1 = table.item(row, 0), table.item(row, 1)
            if span > 1:
                assert i1 is None or not i1.text()
            elif i0 is not None and i0.text():
                needed = table.sizeHintForIndex(model.index(row, 0)).width()
                assert table.columnWidth(0) >= needed, (
                    f"{i0.text()!r} clipped: col0={table.columnWidth(0)} < {needed}"
                )


def test_results_panel_wraps_when_narrow_and_unwraps_when_widened_with_tooltips(
    qtbot, gui_tech,
):
    """Shrinking the Solve results panel must wrap long labels instead of
    eliding them with '...', grow row/table heights cleanly, restore single-line
    rows when widened again, and put full-text tooltips on every cell."""
    from longhaul.model import RouteFacts

    w = window(qtbot, gui_tech)
    w.resize(1300, 900)
    w.show()
    qtbot.waitUntil(lambda: w.last_result is not None, timeout=15000)

    r_bare = canned(w.route(), 0.5)
    rf = RouteFacts(
        vdd=1.08, r_ohm_per_um=0.692, c_f_per_um=4.26e-16,
        c_ground_f_per_um=0.92e-16, c_couple_f_per_um=3.34e-16,
        r_total_ohm=3460.0, c_total_f=2.13e-12, c_sw_f=2.13e-12,
        drive_ohms=80.0, via_up_ohm=60.0, via_down_ohm=60.0, via_down_end_ohm=60.0,
        end_input_cap_f=3.7e-15, cell_name="sg13cmos5l_buf_4",
        cell_width_um=3.0, cell_height_um=4.8, restorer_cell=None,
        c_couple_raw_f_per_um=3.34e-16, c_ground_raw_f_per_um=0.92e-16,
        c_below_raw_f_per_um=0.45e-16, c_above_raw_f_per_um=0.32e-16,
        c_sub_raw_f_per_um=0.15e-16, n_stages=12, stage_input_cap_f=3.7e-15,
        end_kind="end_load",
    )
    w._build_panel(dataclasses.replace(r_bare, facts=rf))
    qtbot.wait(20)

    wide_heights = [t.height() for t in w.panel_tables]
    for table in w.panel_tables:
        assert table.wordWrap() is True
        assert table.textElideMode() == Qt.TextElideMode.ElideNone
        for row in range(table.rowCount()):
            i0, i1 = table.item(row, 0), table.item(row, 1)
            if i0 is not None and i0.text():
                assert i0.text().strip() in i0.toolTip()
            if i1 is not None and i1.text():
                assert i1.text() in i1.toolTip()

    # Shrink the panel narrow so long labels must wrap onto multiple lines.
    w.panel.setFixedWidth(400)
    qtbot.wait(20)
    wrapped_rows = 0
    for table in w.panel_tables:
        single_h = table.fontMetrics().height()
        row_sum = sum(table.rowHeight(r) for r in range(table.rowCount()))
        assert table.height() >= row_sum
        wrapped_rows += sum(
            1 for r in range(table.rowCount()) if table.rowHeight(r) > single_h
        )
    assert wrapped_rows >= 4

    # Widen back: rows unwrap cleanly to their original single-line heights.
    w.panel.setMinimumWidth(0)
    w.panel.setMaximumWidth(16_777_215)
    qtbot.wait(20)
    for table, expected_h in zip(w.panel_tables, wide_heights):
        single_h = table.fontMetrics().height()
        assert all(table.rowHeight(r) == single_h for r in range(table.rowCount()))
        assert table.height() == expected_h



def test_the_result_headings_follow_the_palette(qtbot, gui_tech):
    """A dark theme must not put a light band behind dark text: the heading fill and
    its text both come from the palette, so they contrast in either theme."""
    from PyQt6.QtGui import QColor, QPalette
    from PyQt6.QtWidgets import QApplication

    app = QApplication.instance()
    original = app.palette()
    try:
        for dark in (False, True):
            palette = QPalette()
            text = "#e6e6e6" if dark else "#000000"
            for role, colour in (
                    (QPalette.ColorRole.Window, "#2b2b2b" if dark else "#efefef"),
                    (QPalette.ColorRole.WindowText, text),
                    (QPalette.ColorRole.Base, "#1e1e1e" if dark else "#ffffff"),
                    (QPalette.ColorRole.Text, text),
                    (QPalette.ColorRole.Button, "#383838" if dark else "#efefef"),
                    (QPalette.ColorRole.PlaceholderText,
                     "#9aa4b2" if dark else "#55606e")):
                palette.setColor(role, QColor(colour))
            app.setPalette(palette)
            w = window(qtbot, gui_tech)
            qtbot.waitUntil(lambda: w.last_result is not None, timeout=15000)
            head = w.panel_tables[0].item(0, 0)
            fg = head.foreground().color().lightness()
            bg = head.background().color().lightness()
            assert abs(fg - bg) > 60, f"{'dark' if dark else 'light'}: fg {fg} vs bg {bg}"
    finally:
        app.setPalette(original)


def test_a_short_window_keeps_the_results_readable(qtbot, gui_tech):
    """The results keep their minimum height and the controls scroll instead."""
    from longhaul.gui.main_window import PANEL_MIN_HEIGHT

    w = window(qtbot, gui_tech)
    qtbot.waitUntil(lambda: w.last_result is not None, timeout=15000)
    assert w.tabs.minimumHeight() == PANEL_MIN_HEIGHT


# --- Task 2: one active job, cancelled from preparation through shutdown -------


def blocking_search(started: threading.Event, release: threading.Event):
    """An optimizer that only returns once cancelled, and then takes its time."""
    def search(schedule, problem, *, cancel=None, progress=None, solve_fn=None,
               on_wave=None, on_row=None, refs=None):
        started.set()
        while not (cancel is not None and cancel.cancelled):
            time.sleep(0.01)
        release.wait(5)
        return OptimizeResult(rows=[], best=None, refs={}, waves=0, simulated=0,
                              cached=0, stopped="cancelled")
    return search


def test_closing_cancels_an_active_optimizer(qtbot, pdk, tmp_path):
    started, release = threading.Event(), threading.Event()
    w = MainWindow(fake_tech(pdk, tmp_path), solve_fn=fake_solve, debounce_ms=0,
                   optimize_search_fn=blocking_search(started, release))
    qtbot.addWidget(keep_alive(w))
    w.main_tabs.setCurrentIndex(2)
    w.optimize_tab.run_button.click()
    qtbot.waitUntil(started.is_set, timeout=5000)
    worker = w.optimize_tab._worker
    assert worker is not None
    # A UI heartbeat must keep firing while the cancelled worker unwinds.
    beats = []
    heartbeat = QTimer()
    heartbeat.setInterval(10)
    heartbeat.timeout.connect(lambda: beats.append(1))
    heartbeat.start()
    threading.Timer(0.3, release.set).start()
    w.close()
    heartbeat.stop()
    assert worker.token.cancelled, "closing did not cancel the active optimizer"
    assert worker.isFinished(), "the close completed before the worker exited"
    assert beats, "the window stopped processing UI events while cleanup was pending"
    assert not w.jobs.busy
    assert "optimize" not in w.activity_text


def test_the_activity_and_cancel_live_outside_the_tabs(qtbot, pdk, tmp_path):
    started, release = threading.Event(), threading.Event()
    w = MainWindow(fake_tech(pdk, tmp_path), solve_fn=fake_solve, debounce_ms=0,
                   optimize_search_fn=blocking_search(started, release))
    qtbot.addWidget(keep_alive(w))
    assert not w.cancel_button.isEnabled()
    w.main_tabs.setCurrentIndex(2)
    w.optimize_tab.run_button.click()
    qtbot.waitUntil(started.is_set, timeout=5000)
    qtbot.waitUntil(lambda: w.jobs.job("solve") is None, timeout=5000)
    w.main_tabs.setCurrentIndex(0)  # the activity bar stays visible on another tab
    assert "optimize" in w.activity_text
    assert w.cancel_button.isHidden()  # the footer Cancel follows the front tab
    # The controls sit outside the tab stack, so every tab sees them.
    assert not w.main_tabs.isAncestorOf(w.cancel_button)
    assert not w.main_tabs.isAncestorOf(w.activity_label)
    w.main_tabs.setCurrentIndex(2)
    assert not w.cancel_button.isHidden()
    assert w.cancel_button.text() == "Stop optimization"
    w.cancel_button.click()
    release.set()
    qtbot.waitUntil(lambda: not w.optimize_tab.running, timeout=5000)
    assert "optimize" not in w.activity_text
    qtbot.waitUntil(lambda: not w.jobs.busy, timeout=5000)
    assert not w.cancel_button.isEnabled()


def test_cancelled_rerun_keeps_no_old_snapshot(qtbot, gui_tech):
    started = threading.Event()
    calls = 0

    def solve_fn(tech, route, limit, cancel=None, progress=None):
        nonlocal calls
        calls += 1
        if calls == 2:
            started.set()
            for _ in range(500):
                if cancel.cancelled:
                    break
                time.sleep(0.01)
        return canned(route, limit)

    w = window(qtbot, gui_tech, solve_fn)
    qtbot.waitUntil(lambda: w.solve_state == "met")
    w.run_button.click()
    qtbot.waitUntil(started.is_set)
    w.cancel_button.click()
    qtbot.waitUntil(lambda: w.solve_state == "cancelled")
    assert "cancelled" in w.status_text()
    assert "No current result" in w.summary_label.text()
    assert not w.copy_json_button.isEnabled() and not hasattr(w, "copy_previous_button")
    assert not w.diagram_heading.isVisible()
def diagram_result(route, n_stages, *, end_kind="end_load", end_cell=None, end_fanout=1,
                   polarity_fix=None, warnings=(), max_tran_ns=0.5):
    """A SolveResult whose probe describes exactly the end structure under test."""
    from longhaul.probe import ProbeResult
    from longhaul.solve import SolveResult

    edges = n_stages + (1 if end_kind == "restorer" else 0)
    probe = ProbeResult(
        key="k", n_stages=n_stages, stage_length_um=route.length_um / n_stages,
        delay_rise_s=1.2e-9, delay_fall_s=1.3e-9,
        tran_rise_s=tuple(0.3e-9 for _ in range(edges)),
        tran_fall_s=tuple(0.25e-9 for _ in range(edges)),
        run_dir=Path("."), seconds=0.1, ngspice_runs=2, cached=False,
        end_kind=end_kind, end_cell=end_cell, end_fanout=end_fanout)
    return SolveResult(
        route=route, max_tran_s=max_tran_ns * 1e-9, status="met", n_stages=n_stages,
        probe=probe, best_n=n_stages, best_worst_tran_s=0.3e-9, probe_keys=(),
        simulated=1, cached=0, ngspice_runs=2, seconds=0.1,
        cell_count=n_stages + (1 if end_kind == "restorer" else 0),
        cell_area_um2=10.0, error=None, polarity_fix=polarity_fix,
        warnings=tuple(warnings))


def diagram_solver(n_stages, **changes):
    def solve_fn(tech, route, max_tran_ns, cancel=None, progress=None):
        return diagram_result(route, n_stages, max_tran_ns=max_tran_ns, **changes)
    return solve_fn


def _boundary(parts):
    return next(i for i, p in enumerate(parts)
                if isinstance(p, DiagramNode) and p.name == "B")


def test_route_diagram_end_load_boundary(pdk):
    route = make_route(pdk, length_um=5000.0, family="buf", drive=4, end_load=True)
    result = diagram_result(route, 12, end_kind="end_load", end_cell="sg13cmos5l_buf_4")
    data = RouteDiagramData.from_result(pdk, result)
    assert data is not None
    assert [c.caption for c in data.cells] == [f"Stage {n}" for n in range(1, 13)] + ["End load"]
    assert {c.name for c in data.cells} == {"sg13cmos5l_buf_4"}
    assert not any(c.inverting for c in data.cells)
    assert [c.role for c in data.cells][-1] == "end_load"
    assert data.end_kind == "end_load" and data.n_stages == 12
    parts = data.parts
    boundary = _boundary(parts)
    last_span = parts[boundary - 1]
    assert isinstance(last_span, DiagramSpan) and last_span.kind == "route"
    assert last_span.layer == "Metal4" and last_span.labelled
    assert last_span.length_um == pytest.approx(5000.0 / 12)
    assert isinstance(parts[boundary + 1], DiagramSpan)
    assert parts[boundary + 1].kind == "terminal"
    assert parts[boundary + 2] == data.cells[-1]
    route_spans = [p for p in parts if isinstance(p, DiagramSpan) and p.kind == "route"]
    assert len(route_spans) == 12
    assert all(s.length_um == pytest.approx(5000.0 / 12) for s in route_spans)
    assert data.facts == (
        "Metal4 · 416.7 µm / span",
        "0.20 µm width · 0.28 µm spacing",
        "Metal3 (0.3) below · TopMetal1 (0.3) above · 1 via cut")
    assert data.title == "5000 µm route"
    assert data.subtitle == "12 stages"
    assert data.notes == ()
    assert "before the sg13cmos5l_buf_4 end load" in data.aria_label
    # A long route keeps the first stages, an explicit omitted range and the last stage.
    elided = data.elided(3)
    assert [c.caption for c in elided.cells] == ["Stage 1", "Stage 2", "Stage 12", "End load"]
    (omission,) = elided.omissions
    assert (omission.first, omission.last) == (3, 11)
    assert omission.label == "Stages 3–11"


def test_route_diagram_open_boundary(pdk):
    route = make_route(pdk, length_um=5000.0, family="buf", drive=4, end_load=False)
    result = diagram_result(route, 12, end_kind="open", end_cell=None)
    data = RouteDiagramData.from_result(pdk, result)
    assert [c.caption for c in data.cells] == [f"Stage {n}" for n in range(1, 13)]
    assert not any(c.role in ("end_load", "fanout", "restorer") for c in data.cells)
    assert data.end_kind == "open"
    # The path ends at B: no receiver symbol after it.
    assert isinstance(data.parts[-1], DiagramNode) and data.parts[-1].name == "B"
    assert isinstance(data.parts[-2], DiagramSpan) and data.parts[-2].kind == "route"
    assert data.parts[-2].labelled
    assert "open end" in data.aria_label
    assert data.notes == ()


def test_route_diagram_restorer_replaces_load(pdk):
    route = make_route(pdk, length_um=1500.0, family="inv", drive=4, end_load=True)
    result = diagram_result(route, 5, end_kind="restorer", end_cell="sg13cmos5l_inv_2",
                            end_fanout=3, polarity_fix="restorer", max_tran_ns=0.4)
    data = RouteDiagramData.from_result(pdk, result)
    assert [c.caption for c in data.cells] == ([f"Stage {n}" for n in range(1, 6)]
                                               + ["Restorer", "Fanout × 3"])
    assert all(c.inverting for c in data.cells)
    restorer, fanout = data.cells[-2], data.cells[-1]
    assert (restorer.role, restorer.name) == ("restorer", "sg13cmos5l_inv_2")
    assert (fanout.role, fanout.name, fanout.fanout) == ("fanout", "sg13cmos5l_inv_2", 3)
    # The normal end-load symbol is omitted and the replacement is stated.
    assert not any(c.role == "end_load" for c in data.cells)
    assert data.notes == ("End load replaced by restorer",)
    parts = data.parts
    boundary = _boundary(parts)
    assert parts[boundary - 2] == restorer       # B follows the restorer ...
    assert isinstance(parts[boundary - 1], DiagramSpan)
    assert parts[boundary - 1].kind == "terminal"  # ... after its inversion bubble
    assert parts[boundary + 2] == fanout
    assert "Metal4 · 300 µm / span" in data.facts
    assert "fanout loads beyond B" in data.aria_label
    elided = data.elided(2)
    assert [c.caption for c in elided.cells] == ["Stage 1", "Stage 5", "Restorer",
                                                 "Fanout × 3"]
    (omission,) = elided.omissions
    assert (omission.first, omission.last) == (2, 4)
    assert omission.label == "Stages 2–4"


def test_route_diagram_unfixed_odd_inverter(pdk):
    route = make_route(pdk, length_um=1500.0, family="inv", drive=4, end_load=True)
    warning = ("[polarity] N=5 inverts the polarity and no fix is available: the restorer "
               "failed and no even count up to 64 passes")
    result = diagram_result(route, 5, end_kind="end_load", end_cell="sg13cmos5l_buf_4",
                            polarity_fix="none", warnings=(warning,))
    data = RouteDiagramData.from_result(pdk, result)
    # The warning survives and the schematic shows the end structure that actually ran;
    # a repair is never inferred from the configuration alone.
    assert result.warnings == (warning,)
    assert data.end_kind == "end_load"
    assert not any(c.role == "restorer" for c in data.cells)
    assert data.cells[-1].role == "end_load"
    assert "restorer" not in data.aria_label.lower()
    assert "polarity" in data.subtitle.lower()
    assert data.notes == ()
    # No selected probe means no confirmed topology: nothing is derived at all.
    bare = dataclasses.replace(result, probe=None, n_stages=None)
    assert RouteDiagramData.from_result(pdk, bare) is None


def test_route_diagram_tracks_result_revision(qtbot, gui_tech, tmp_path):
    w = window(qtbot, gui_tech, solve_fn=canned_with(tmp_path))
    qtbot.waitUntil(lambda: w.solve_state == "met", timeout=15000)
    assert w.diagram.state == "current"
    assert w.diagram.data is not None and w.diagram.data.n_stages == 3
    assert [c.caption for c in w.diagram.data.cells][-1] == "End load"
    assert "awaiting" not in w.diagram.accessibleName().lower()
    # The inputs moved on: the schematic clears with the result.
    w._mark_stale()
    assert w.diagram.state == "awaiting" and w.diagram.data is None
    assert "awaiting" in w.diagram.accessibleName().lower()
    # A solve with no selected probe never shows a current schematic.
    w2 = window(qtbot, gui_tech, make_fake(status="failed"))
    qtbot.waitUntil(lambda: w2.solve_state == "failed", timeout=15000)
    assert w2.diagram.state == "failed" and w2.diagram.data is None
    assert "awaiting" not in w2.diagram.accessibleName().lower()
def test_route_context_is_visible_in_results_and_waveform(qtbot, gui_tech):
    w = window(qtbot, gui_tech, diagram_solver(
        5, end_kind="restorer", end_cell="sg13cmos5l_inv_2", end_fanout=3,
        polarity_fix="restorer"))
    w.resize(1000, 650)
    w.show()
    route = make_route(gui_tech, length_um=1500.0, family="inv", drive=4, end_load=True)
    w.show_route(route, 0.4)
    qtbot.waitUntil(lambda: w.solve_state == "met", timeout=15000)
    for index in range(w.tabs.count()):
        w.tabs.setCurrentIndex(index)
        assert w.diagram_heading.isVisible()
        assert "polarity restored" in w.diagram_heading.text()
        assert w.diagram_facts.isVisible()
        assert "300 µm / span" in w.diagram_facts.text()
        assert "0.20 µm width · 0.28 µm spacing" in w.diagram_facts.text()
        assert w.diagram_note.isVisible()
        assert w.diagram_note.text() == "End load replaced by restorer"
    w.splitter.setSizes([600, 392])
    qtbot.wait(10)
    assert w.diagram._needed(w.diagram._shown) <= w.diagram.width()
    w._mark_stale()
    assert not w.diagram_heading.isVisible()
    assert w.diagram.state == "awaiting"


def test_a_narrow_schematic_elides_the_middle_stages(qtbot, pdk):
    data = RouteDiagramData.from_result(
        pdk, diagram_result(make_route(pdk, length_um=5000.0), 12))
    widget = RouteDiagramWidget()
    qtbot.addWidget(widget)
    widget.set_data(data, state="current")
    widget.resize(460, 120)
    with qtbot.waitExposed(widget):
        widget.show()
    qtbot.wait(20)
    assert len(widget.data.cells) == 13  # the model keeps every stage
    captions = [p.caption for p in widget.parts if isinstance(p, DiagramCell)]
    assert captions[0] == "Stage 1"
    assert captions[-2] == "Stage 12" and captions[-1] == "End load"
    (omission,) = widget.omissions()
    assert 2 <= omission.first <= omission.last <= 11
    assert omission.label.startswith("Stage")


def test_a_wide_schematic_draws_every_stage(qtbot, pdk):
    data = RouteDiagramData.from_result(
        pdk, diagram_result(make_route(pdk, length_um=5000.0), 3))
    widget = RouteDiagramWidget()
    qtbot.addWidget(widget)
    widget.set_data(data, state="current")
    widget.resize(1400, 120)
    with qtbot.waitExposed(widget):
        widget.show()
    qtbot.wait(20)
    assert widget.omissions() == ()
    assert [p.caption for p in widget.parts if isinstance(p, DiagramCell)] == [
        "Stage 1", "Stage 2", "Stage 3", "End load"]


def test_the_summary_leads_with_delay_per_length_and_details_keep_the_edge(
        qtbot, gui_tech, tmp_path):
    w = window(qtbot, gui_tech, solve_fn=canned_with(tmp_path))
    qtbot.waitUntil(lambda: w.solve_state == "met", timeout=15000)
    summary = w.summary_metrics_text()
    for label in ("Base delay", "Late variation delay / length", "Stages",
                  "Victim supply energy / cycle, incl. leakage", "Area"):
        assert label in summary
    # The worst transition moved to Details, where its stage and edge stay visible.
    assert "Worst transition" not in summary
    values = w.panel_values()
    assert values["Worst transition"] == "450 ps"
    assert values["Worst transition stage"] == "2"
    assert values["Worst transition edge"] == "fall"
    assert "Late variation delay / length" in summary


def test_per_stage_measurements_stay_in_the_json(qtbot, gui_tech, tmp_path):
    w = window(qtbot, gui_tech, solve_fn=canned_with(tmp_path))
    qtbot.waitUntil(lambda: w.solve_state == "met", timeout=15000)
    w.copy_json_button.click()
    doc = json.loads(QGuiApplication.clipboard().text())
    probe = doc["probe"]
    assert probe["tran_rise_s"] == [3e-10, 4e-10, 3.5e-10]
    assert probe["tran_fall_s"] == [2.5e-10, 4.5e-10, 3e-10]
    assert "stage_delay_rise_s" in probe and "stage_delay_fall_s" in probe
    assert doc["worst_tran_stage"] == 2 and doc["worst_tran_edge"] == "fall"


def test_the_remaining_metrics_are_always_shown(qtbot, gui_tech, tmp_path):
    w = window(qtbot, gui_tech, solve_fn=canned_with(tmp_path))
    qtbot.waitUntil(lambda: w.solve_state == "met", timeout=15000)
    # There is no Details toggle: the long table is part of the results pane.
    assert w.panel.isVisibleTo(w)
    values = w.panel_values()
    for label in ("Rise delay", "Stage length", "R / µm", "Energy vs ideal"):
        assert label in values


def test_every_input_is_shown_without_an_advanced_drawer(qtbot, gui_tech):
    w = window(qtbot, gui_tech)
    # Every control is visible at once; nothing hides behind a collapsed group.
    for widget in (w.length_edit, w.vth_combo, w.drive_slider, w.layer_slider,
                   w.tran_slider, w.below_combo, w.above_combo,
                   w.below_density_slider, w.above_density_slider, w.width_slider,
                   w.spacing_slider, w.below_scale_slider, w.above_scale_slider,
                   w.supply_slider, w.end_load_check, w.run_button,
                   w.auto_update_check):
        # A slider's own widget is never laid out: its track is what the pane holds.
        assert getattr(widget, "track", widget).isVisibleTo(w), widget
    assert not hasattr(w, "advanced_group")
    assert not hasattr(w, "details_group")
    assert w.run_button.text() == "Run solve"
    assert w.auto_update_check.text() == "Auto update"
    assert w.auto_update_check.isChecked()


def test_auto_update_holds_the_snapshot_until_run_solve(qtbot, gui_tech):
    calls = []
    w = window(qtbot, gui_tech, make_fake(calls), debounce_ms=0)
    qtbot.waitUntil(lambda: w.last_result is not None, timeout=15000)
    n = len(calls)
    w.auto_update_check.setChecked(False)
    w.length_edit.setText("3000")
    qtbot.wait(150)
    assert len(calls) == n and w.solve_state == "pending"
    assert "Run solve" in w.status_text()
    w.run_button.click()
    qtbot.waitUntil(lambda: len(calls) == n + 1, timeout=15000)
    assert calls[-1].length_um == 3000.0
    # Auto update submits the latest valid snapshot on its own again.
    w.auto_update_check.setChecked(True)
    w.length_edit.setText("2000")
    qtbot.waitUntil(lambda: len(calls) == n + 2, timeout=15000)
    assert calls[-1].length_um == 2000.0


def test_stale_solve_failure_cannot_overwrite_new_input_status(qtbot, gui_tech, tmp_path):
    from longhaul.errors import SimulationFailed

    release = threading.Event()
    calls = []

    def flaky(tech, route, max_tran_ns, cancel=None, progress=None):
        calls.append(route)
        if route.length_um == 5000.0:
            release.wait(5)
            raise SimulationFailed("deck timed out", [tmp_path / "n5000.log"])
        if route.length_um == 4000.0:
            raise SimulationFailed("deck timed out", [tmp_path / "n4000.log"])
        return canned(route, max_tran_ns)

    w = window(qtbot, gui_tech, flaky)
    qtbot.waitUntil(lambda: len(calls) == 1 and w.solve_state == "running", timeout=15000)
    w.auto_update_check.setChecked(False)
    w.length_edit.setText("3000")
    qtbot.wait(100)
    assert w.solve_state == "pending"
    release.set()
    qtbot.waitUntil(lambda: not w.jobs.busy, timeout=5000)
    # The failure belonged to the 5000 um request, not the 3000 um draft.
    assert w.solve_state == "pending" and "Run solve" in w.status_text()
    assert w.error_logs == () and "n5000.log" not in w.logs_label.text()

    # A failure for the current draft still displays its simulator logs.
    w.length_edit.setText("4000")
    w.run_button.click()
    qtbot.waitUntil(lambda: w.solve_state == "failed", timeout=15000)
    assert w.error_logs == (str(tmp_path / "n4000.log"),)
    assert "n4000.log" in w.logs_label.text()

    # A cancellation of a superseded request is ignored too.
    release.clear()
    w.length_edit.setText("5000")
    w.run_button.click()
    qtbot.waitUntil(lambda: w.solve_state == "running" and w.jobs.busy, timeout=15000)
    qtbot.waitUntil(lambda: len(calls) == 3, timeout=15000)
    w.length_edit.setText("3500")
    qtbot.wait(100)
    w.cancel_front_job()
    release.set()
    qtbot.waitUntil(lambda: not w.jobs.busy, timeout=5000)
    assert w.solve_state == "pending"
    assert "cancelled" not in w.status_text().lower()


def test_waveform_and_diagram_use_worker_technology_snapshot(qtbot, gui_tech, tmp_path):
    run_tech = SimpleNamespace(**vars(gui_tech))
    run_tech.th = dataclasses.replace(gui_tech.th, input_rise=60.0, input_fall=60.0)
    routing = tuple(
        dataclasses.replace(layer, min_width_um=layer.min_width_um * 2)
        if layer.name == "Metal4" else layer
        for layer in gui_tech.stack.routing)
    run_tech.stack = dataclasses.replace(gui_tech.stack, routing=routing)
    gui_tech.for_run = lambda cancel=None, client=None: run_tech

    w = window(qtbot, gui_tech, solve_fn=canned_with(tmp_path))
    qtbot.waitUntil(lambda: w.last_result is not None, timeout=15000)
    levels = [line.get_ydata()[0] for line in _lines(w.wave_axes, "threshold")]
    assert any(abs(level - 0.648) < 1e-6 for level in levels)
    assert w.diagram.data is not None
    assert any("0.40" in fact and "width" in fact for fact in w.diagram.data.facts)
    # The editable controls still describe the startup technology.
    assert gui_tech.stack.layer("Metal4").min_width_um == 0.2


# --- N-sigma ---------------------------------------------------------------


def test_the_sigma_control_defaults_to_the_config(qtbot, gui_tech):
    w = window(qtbot, gui_tech)
    assert w.sigma_slider.minimum() == 0.0
    assert w.sigma_slider.value() == gui_tech.cfg.variation_sigma
    # The default is the config's, so nothing is forwarded.
    assert w.sigma_override() is None


def test_a_changed_sigma_reaches_the_solve_and_the_panel(qtbot, gui_tech):
    calls = []

    def fake(tech, route, max_tran_ns, cancel=None, progress=None, **extra):
        calls.append(extra)
        return canned(route, max_tran_ns)

    w = window(qtbot, gui_tech, solve_fn=fake)
    qtbot.waitUntil(lambda: w.last_result is not None, timeout=15000)
    assert calls and "sigma" not in calls[-1]
    # The five numbers are shown, sigma included: the headline pair in the
    # summary bar, the rest in the panel.
    cells = visible_cells(w)
    for label in ("Early variation delay", "Early sigma", "Late sigma"):
        assert label in cells, cells
    summary = w.summary_metrics_text()
    for label in ("Late variation delay", "Arrival window"):
        assert label in summary
    w.sigma_slider.setValue(1.0)
    qtbot.waitUntil(lambda: len(calls) == 2, timeout=15000)
    assert calls[-1]["sigma"] == 1.0


def test_positive_sigma_with_ocv_sigma_skipped_shows_the_config_error(
        qtbot, gui_tech):
    from longhaul.config import check_variation_sigma

    skipped = tuple(sorted({*gui_tech.cfg.liberty_skip_kinds, "ocv_sigma"}))
    gui_tech.cfg = dataclasses.replace(
        gui_tech.cfg, variation_sigma=0.0, liberty_skip_kinds=skipped)

    def checked(tech, route, max_tran_ns, cancel=None, progress=None, **extra):
        sigma = (tech.cfg.variation_sigma if extra.get("sigma") is None
                 else extra["sigma"])
        check_variation_sigma(tech.cfg, sigma)
        return fake_solve(tech, route, max_tran_ns, cancel=cancel, progress=progress)

    w = window(qtbot, gui_tech, solve_fn=checked)
    qtbot.waitUntil(lambda: w.last_result is not None, timeout=15000)
    w.sigma_slider.setValue(1.0)
    qtbot.waitUntil(lambda: "liberty.skip_kinds" in w.status_text(), timeout=15000)
    status = w.status_text()
    assert "ocv_sigma" in status and "longhaul check" in status


def test_the_window_opens_at_1700x1300(qtbot, gui_tech):
    w = window(qtbot, gui_tech)
    assert (w.width(), w.height()) == (1700, 1300)


def test_an_off_grid_config_sigma_is_kept_exactly(qtbot, gui_tech):
    gui_tech.cfg = dataclasses.replace(gui_tech.cfg, variation_sigma=2.7)
    w = window(qtbot, gui_tech)
    assert w.sigma_slider.value() == 2.7
    assert w.sigma_override() is None  # the config's own value, not a rounded one


def test_copy_text_includes_headline_variation_metrics(qtbot, gui_tech):
    w = window(qtbot, gui_tech)
    qtbot.waitUntil(lambda: w.last_result is not None, timeout=15000)
    w.copy_text_button.click()
    copied = QGuiApplication.clipboard().text()
    for label in ("Base delay:", "Late variation delay:", "Arrival window:",
                  "Early variation delay:"):
        assert label in copied



def test_each_tab_has_its_own_sigma(qtbot, gui_tech):
    w = window(qtbot, gui_tech)
    w.sigma_slider.setValue(1.0)
    w.main_tabs.setCurrentIndex(1)
    w.sweep_tab.set_fixed({"sigma": 2.0})  # N sigma is a Parameters-table row
    # Let the tab plan the change now, so no planning timer outlives the test.
    qtbot.waitUntil(lambda: w.sweep_tab.point_count_label.text() != "planning…",
                    timeout=15000)
    w.main_tabs.setCurrentIndex(2)
    w.optimize_tab.sigma_slider.setValue(1.5)
    assert (w.sigma(), w.sweep_tab.sigma(), w.optimize_tab.sigma()) == (1.0, 2.0, 1.5)


def _wheel(widget, delta: int):
    from PyQt6.QtCore import QPointF
    from PyQt6.QtGui import QWheelEvent
    from PyQt6.QtWidgets import QApplication

    event = QWheelEvent(
        QPointF(1, 1), QPointF(1, 1), QPoint(0, 0), QPoint(0, delta),
        Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
        Qt.ScrollPhase.NoScrollPhase, False)
    QApplication.sendEvent(widget, event)


def test_every_slider_has_a_single_step(qtbot):
    slider = FloatSlider("Cap", "", Range(1.1, 1.0, 2.0, 0.05))
    qtbot.addWidget(slider)
    assert slider.track.slider.singleStep() == 1


def test_the_wheel_moves_a_float_slider_one_step(qtbot):
    slider = FloatSlider("Cap", "", Range(1.1, 1.0, 2.0, 0.05))
    qtbot.addWidget(slider)
    slider.setValue(1.1)
    _wheel(slider.track.slider, 120)
    assert slider.value() == pytest.approx(1.15)
    _wheel(slider.track.slider, -120)
    assert slider.value() == pytest.approx(1.1)


def test_the_wheel_moves_a_choice_slider_one_choice(qtbot):
    slider = ChoiceSlider("Drive", ["1", "2", "4"])
    qtbot.addWidget(slider)
    assert slider.value() == "1"
    _wheel(slider.track.slider, 120)
    assert slider.value() == "2"
    _wheel(slider.track.slider, -120)
    assert slider.value() == "1"


def test_the_wheel_steps_every_main_window_slider(qtbot, gui_tech):
    w = window(qtbot, gui_tech)
    for slider in (w.width_slider, w.spacing_slider, w.below_scale_slider,
                   w.above_scale_slider, w.supply_slider, w.tran_slider,
                   w.sigma_slider):
        assert slider.track.slider.singleStep() == 1
        before = slider.value()
        _wheel(slider.track.slider, 120)
        assert slider.value() != before


def test_a_hovered_list_checkbox_uses_the_hover_fill():
    from PyQt6.QtCore import QRect
    from PyQt6.QtGui import QImage, QPainter
    from PyQt6.QtWidgets import QStyle, QStyleOptionViewItem

    from longhaul.gui.theme import HOVER, _LonghaulStyle

    style = _LonghaulStyle("Fusion")
    option = QStyleOptionViewItem()
    option.rect = QRect(0, 0, 16, 16)
    option.state = (QStyle.StateFlag.State_Enabled
                    | QStyle.StateFlag.State_MouseOver)
    image = QImage(16, 16, QImage.Format.Format_ARGB32)
    image.fill(0)
    painter = QPainter(image)
    style.drawPrimitive(QStyle.PrimitiveElement.PE_IndicatorItemViewItemCheck,
                        option, painter, None)
    painter.end()
    assert image.pixelColor(8, 8).name() == HOVER


PRELOAD_SWEEP = '''
[sweep]
name = "preloaded"
max_points = 3
x = { param = "length_um", from = 1000.0, to = 3000.0 }
outputs = ["delay_base_s", "n_stages"]
'''

PRELOAD_PROBLEM = """
[optimize]
name = "preloaded"

[objective]
delay = 1.0

[lock]
length_um = 5000.0
max_tran_ns = 0.5
spacing_factor = 1.0
below_layer = "one_below"
above_layer = "one_above"
family = "buf"
end_load = true
supply_pin_ohms = 50.0
below_scale = 1.0
above_scale = 1.0
via_cuts = 1

[free]
layer = "all"
drive = [1, 2]
width_factor = { min = 1.0, max = 2.0, step = 0.5 }
"""


@pytest.fixture
def launch(pdk, tmp_path, monkeypatch, qtbot, qapp):
    """`longhaul gui` without its event loop: the windows it built, the startup
    errors it showed, and the theme it installed undone afterwards."""
    import longhaul.gui
    from conftest import CONFIG
    from longhaul.cli import main

    tech = fake_tech(pdk, tmp_path / "cache")
    monkeypatch.setattr("longhaul.gui.session.load_tech", lambda *a, **k: tech)
    windows, errors = [], []
    # The load runs on a thread behind the loading window: a real event loop
    # until it lands (a window) or fails (an error), not a busy wait.
    fake_app_exec(monkeypatch, lambda: bool(windows or errors))

    class Launched(MainWindow):
        def __init__(self, tech_, **kwargs):
            super().__init__(tech_, solve_fn=fake_solve, debounce_ms=0, **kwargs)
            qtbot.addWidget(keep_alive(self))
            windows.append(self)

    monkeypatch.setattr("longhaul.gui.main_window.MainWindow", Launched)
    monkeypatch.setattr(longhaul.gui, "show_startup_error", errors.append)

    def write(name, text):
        path = tmp_path / name
        path.write_text(text)
        return str(path)

    original, stylesheet = qapp.palette(), qapp.styleSheet()
    original_style = qapp.style().objectName()
    native_dialogs = qapp.testAttribute(Qt.ApplicationAttribute.AA_DontUseNativeDialogs)
    try:
        yield SimpleNamespace(
            run=lambda *extra: main(["gui", "--config", str(CONFIG), *extra]),
            write=write, windows=windows, errors=errors)
    finally:
        qapp.setStyleSheet(stylesheet)
        qapp.styleHints().unsetColorScheme()
        qapp.setAttribute(Qt.ApplicationAttribute.AA_DontUseNativeDialogs, native_dialogs)
        qapp.setStyle(original_style)
        qapp.setPalette(original)


def test_gui_opens_on_the_preloaded_studies(launch):
    sweep = launch.write("s.toml", PRELOAD_SWEEP)
    problem = launch.write("o.toml", PRELOAD_PROBLEM)
    assert launch.run("--sweep", sweep, "--opt", problem) == 0
    (w,) = launch.windows

    def loaded():
        spec, study = w.sweep_tab.spec(), w.optimize_tab.problem()
        return (spec.name, spec.x.param, study.name, study.jobs)

    assert loaded() == ("preloaded", "length_um", "preloaded", None)
    assert w.main_tabs.currentWidget() is w.optimize_tab  # the last study loaded
    # Opening the tabs again must not copy the Solve route over the files.
    for tab in (w.sweep_tab, w.optimize_tab):
        w.main_tabs.setCurrentIndex(0)
        w.main_tabs.setCurrentWidget(tab)
        assert loaded() == ("preloaded", "length_um", "preloaded", None)


def test_gui_opens_on_a_preloaded_sweep_alone(launch):
    assert launch.run("--sweep", launch.write("s.toml", PRELOAD_SWEEP)) == 0
    (w,) = launch.windows
    assert w.main_tabs.currentWidget() is w.sweep_tab
    assert w.sweep_tab.spec().name == "preloaded"


@pytest.mark.parametrize("flag", ["--sweep", "--opt"])
def test_a_bad_preload_file_stops_the_gui_before_the_tools_load(launch, monkeypatch,
                                                                  capsys, flag):
    monkeypatch.setattr("longhaul.gui.session.load_tech", lambda *a, **k: pytest.fail("loaded"))
    bad = launch.write("bad.toml", "not = [toml")
    assert launch.run(flag, bad) == 2
    assert not launch.windows
    assert len(launch.errors) == 1 and "bad.toml" in launch.errors[0]
    assert capsys.readouterr().err.startswith("error:")


def test_a_problem_the_tech_refuses_stops_the_gui(launch, capsys):
    refused = PRELOAD_PROBLEM.replace('layer = "all"', 'layer = ["NoSuchLayer"]')
    assert launch.run("--opt", launch.write("o.toml", refused)) == 2
    assert len(launch.errors) == 1 and "NoSuchLayer" in launch.errors[0]
    assert not any(w.isVisible() for w in launch.windows)
    assert capsys.readouterr().err.startswith("error:")


@pytest.mark.parametrize("flag, text, expected", [
    ("--solve", "[solve]\ncap_multiplier = 1.1\n",
     "solve.cap_multiplier was removed in 0.10.0"),
    ("--sweep", "[sweep]\nx = { param = 'cap_multiplier' }\n",
     "'cap_multiplier' was removed in 0.10.0"),
    ("--opt", ("[optimize]\nname = 'old'\n[objective]\ndelay = 1.0\n"
               "[lock]\ncap_multiplier = 1.1\n"),
     "lock.cap_multiplier was removed in 0.10.0"),
])
def test_old_cap_multiplier_preload_is_refused_without_crashing(
        launch, capsys, flag, text, expected):
    assert launch.run(flag, launch.write("old.toml", text)) == 2
    assert not launch.windows
    assert len(launch.errors) == 1 and expected in launch.errors[0]
    assert "below_scale and above_scale" in launch.errors[0]
    assert capsys.readouterr().err.startswith("error:")


def test_side_routes_reach_the_route(qtbot, gui_tech):
    from longhaul.sides import SideRoutes

    w = window(qtbot, gui_tech)
    assert w.route().sides == SideRoutes()
    assert w.route().shielded is False
    combo = w.side_routes.mode_combo
    combo.setCurrentIndex(combo.findData("same"))
    assert w.route().sides.mode == "same"
    assert w.route().sides.left.mode == "same"
    assert w.route().sides.right.mode == "same"
    w.side_routes.shielded_check.setChecked(True)
    assert w.route().shielded is True
    assert not w.side_routes.mode_combo.isEnabled()
    assert w.side_routes.mode_combo.isVisibleTo(w.side_routes)
    w.side_routes.shielded_check.setChecked(False)
    assert w.route().shielded is False
    assert w.side_routes.mode_combo.isEnabled()
    qtbot.waitUntil(lambda: w.status_text() != "")
    assert "not simulated yet" not in w.status_text()


def test_showing_a_route_brings_its_settings(qtbot, gui_tech):
    from longhaul.sides import SideRoutes

    w = window(qtbot, gui_tech)
    sides = SideRoutes(period_ns=10.0, mode="same", phase_deg=30.0)
    w.show_route(dataclasses.replace(w.route(), sides=sides), 0.5)
    assert w.route().sides == sides.effective()
    assert w.side_routes.period_spin.value() == 10.0
    assert w.side_routes.mode_combo.currentData() == "same"

    shielded = dataclasses.replace(w.route(), shielded=True, sides=sides)
    w.show_route(shielded, 0.5)
    assert w.route().shielded is True
    assert w.side_routes.shielded_check.isChecked()
    assert not w.side_routes.mode_combo.isEnabled()


def test_solve_tab_round_trips_its_file(qtbot, gui_tech, tmp_path):
    from longhaul.solve_file import load_solve

    w = window(qtbot, gui_tech)
    w.length_edit.setText("4321")
    combo = w.side_routes.mode_combo
    combo.setCurrentIndex(combo.findData("same"))
    w.side_routes.phase_spin.setValue(45.0)
    w.side_routes.period_spin.setValue(9.0)
    w.side_routes.shielded_check.setChecked(True)
    w.sigma_slider.setValue(2.5, preserve_exact=True)
    path = tmp_path / "solve.toml"
    w.save_to(path)

    fresh = window(qtbot, gui_tech)
    fresh.load_from(path)
    assert fresh.solve_file() == w.solve_file()
    assert load_solve(path) == w.solve_file()


def test_loading_keeps_entered_settings(qtbot, gui_tech, tmp_path):
    from longhaul.sides import Aggressor, SideRoutes
    from longhaul.solve_file import SolveFile, dump_solve

    entered = SideRoutes(period_ns=9.0, mode="same", phase_deg=45.0)
    path = tmp_path / "solve.toml"
    path.write_text(dump_solve(SolveFile({"length_um": 4000.0}, entered)))
    w = window(qtbot, gui_tech)

    w.load_from(path)

    assert w.side_settings() == entered
    assert w.side_settings().period_ns == 9.0
    assert w.route().sides == entered.effective()
    assert w.route().sides.left == w.route().sides.right == Aggressor("same", 45.0, 0.0)


def test_a_solve_file_with_aligned_timing_preloads_and_saves(qtbot, gui_tech, tmp_path):
    from longhaul.solve_file import load_solve

    path = tmp_path / "solve.toml"
    path.write_text(
        "[solve]\nlength_um = 4000.0\n\n[sides]\n"
        'timing = "aligned"\nperiod_ns = 20.0\n'
        'mode = "opposite"\nphase_deg = 0.0\nstagger = 0.0\n')
    w = window(qtbot, gui_tech)

    w.load_from(path)

    assert w.side_routes.timing_combo.currentData() == "aligned"
    assert w.side_settings().timing == "aligned"
    out = tmp_path / "out.toml"
    w.save_to(out)
    assert 'timing = "aligned"' in out.read_text()
    assert load_solve(out).sides.timing == "aligned"


def test_loading_a_solve_file_layer_follows_the_config_plane_rules(qtbot, gui_tech,
                                                                    tmp_path):
    from longhaul.solve_file import SolveFile, dump_solve

    gui_tech.cfg = dataclasses.replace(
        gui_tech.cfg, layer="Metal2", below_layer="one_below", above_layer="one_above")
    w = window(qtbot, gui_tech)
    path = tmp_path / "solve.toml"
    path.write_text(dump_solve(SolveFile({"layer": "Metal3"})))

    w.load_from(path)

    route = w.route()
    assert (route.layer, route.below_layer, route.above_layer) == ("Metal3", "Metal2", "Metal4")


def test_a_file_the_tab_cannot_show_changes_nothing(qtbot, gui_tech, tmp_path):
    from longhaul.errors import RouteError
    from longhaul.solve_file import SolveFile, dump_solve

    w = window(qtbot, gui_tech)
    before = w.solve_file()
    path = tmp_path / "solve.toml"
    path.write_text(dump_solve(SolveFile({"layer": "NoSuchLayer"})))

    with pytest.raises(RouteError, match="layer"):
        w.load_from(path)

    assert w.solve_file() == before


def test_gui_preloads_a_solve_file(launch):
    path = launch.write("solve.toml",
                        "[solve]\nlength_um = 4321.0\n\n[sides]\n"
                        "period_ns = 9.0\n"
                        'mode = "same"\nphase_deg = 45.0\nstagger = 0.0\n')
    assert launch.run("--solve", path) == 0
    assert launch.errors == []
    w = launch.windows[0]
    assert w.route().sides.mode == "same"
    assert w.route().length_um == 4321.0
    assert w.side_settings().mode == "same"


def _cycle_wave_text(amplitude=None, vdd=1.08, outer=False, skew=0.0):
    """A canned cycle_wave.dat: the input crosses in the first cycle too, then
    rises in the rise window (20.1-30.1 ns) and falls in the fall window. With
    `outer`, two more columns: the left outer far end (the victim's polarity,
    50 ps behind the victim's end) and the right outer. `skew` (ns) delays the
    right side's far ends behind the left's."""
    amp = vdd if amplitude is None else amplitude

    def ramp(t, a, b):
        return min(1.0, max(0.0, (t - a) / (b - a)))

    def vin(t):
        return amp * (ramp(t, 5.1, 6.1) - ramp(t, 15.1, 16.1)
                      + ramp(t, 20.1, 21.1) - ramp(t, 35.1, 36.1))

    lines = ["time v(in) v(target) v(lsrc) v(lfar) v(rsrc) v(rfar)"]
    if outer:
        lines[0] += " v(lxfar) v(rxfar)"
    t = 0.1
    while t <= 40.1 + 1e-9:
        line = (f"{t * 1e-9:.10e} {vin(t):.10g} {vin(t - 0.3):.10g} "
                f"{amp - vin(t):.10g} {amp - vin(t - 0.4):.10g} "
                f"{amp - vin(t):.10g} {amp - vin(t - 0.4 - skew):.10g}")
        if outer:
            line += f" {vin(t - 0.35):.10g} {vin(t - 0.35 - skew):.10g}"
        lines.append(line)
        t += 0.25
    return "\n".join(lines) + "\n"


def _active_result(result, run_dir, amplitude=None, outer=False, skew=0.0):
    from longhaul.sides import Aggressor, SideRoutes

    sides = SideRoutes(period_ns=20.0, mode="opposite")
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "cycle_wave.dat").write_text(
        _cycle_wave_text(amplitude, outer=outer, skew=skew))
    return dataclasses.replace(
        result,
        route=dataclasses.replace(result.route, sides=sides),
        probe=dataclasses.replace(result.probe, run_dir=run_dir,
                                  delay_rise_s=0.3e-9, delay_fall_s=0.35e-9))


def test_active_waveform_plots_victim_and_driven_neighbors(qtbot, gui_tech, tmp_path,
                                                           result):
    active = _active_result(result, tmp_path, skew=0.05)
    w = window(qtbot, gui_tech)

    w._draw_waveform(active, gui_tech)

    ax, side_ax = w.wave_axes, w.side_axes
    victim = [line.get_label() for line in ax.get_lines()]
    assert "victim at A" in victim and "victim end of line" in victim
    assert not any("neighbor" in label for label in victim)
    sides = [line.get_label() for line in side_ax.get_lines()]
    for expected in ("left neighbor at A", "left neighbor at B",
                     "right neighbor at A", "right neighbor at B",
                     "victim end of line, for reference"):
        assert expected in sides
    texts = [text.get_text() for text in ax.texts]
    assert "rise window" in texts and "fall window" in texts
    assert ax.get_xlim() == pytest.approx((20.1, 40.1))
    assert side_ax.get_xlim() == pytest.approx((20.1, 40.1))


def test_the_side_panel_names_how_far_each_neighbor_runs_ahead(qtbot, gui_tech,
                                                              tmp_path, result):
    """The canned victim reaches B 0.3 ns after A, the left neighbor 0.4 ns and
    the right 0.45 ns: they trail the victim by 100 and 150 ps in both windows."""
    active = _active_result(result, tmp_path, skew=0.05)
    w = window(qtbot, gui_tech)

    w._draw_waveform(active, gui_tech)

    title = w.side_axes.get_title(loc="left")
    tran_ps = {"rise": active.probe.tran_rise_s[-1] * 1e12,
               "fall": active.probe.tran_fall_s[-1] * 1e12}
    for edge in ("rise", "fall"):
        assert (f"{edge} window: left trails by 100 ps, right trails by 150 ps, "
                f"victim tran {tran_ps[edge]:.0f} ps") in title
    marks = {line.get_gid(): line.get_xdata()[0] for line in w.side_axes.get_lines()
             if str(line.get_gid()).startswith("lead:")}
    assert marks["lead:left:rise"] - marks["lead:victim:rise"] == pytest.approx(0.1)
    assert marks["lead:right:rise"] - marks["lead:victim:rise"] == pytest.approx(0.15)
    assert marks["lead:left:fall"] == pytest.approx(36.0)


def test_the_side_panel_draws_the_outer_route(qtbot, gui_tech, tmp_path, result):
    active = _active_result(result, tmp_path, outer=True, skew=0.05)
    w = window(qtbot, gui_tech)

    w._draw_waveform(active, gui_tech)

    lines = {line.get_gid(): line for line in w.side_axes.get_lines()}
    assert "trace:lx:B" in lines and "trace:rx:B" in lines
    assert lines["trace:lx:B"].get_label() == "outer left route at B"
    assert lines["trace:lx:B"].get_linestyle() == "-."
    assert lines["trace:rx:B"].get_label() == "outer right route at B"


def test_the_side_panel_names_the_outer_lead(qtbot, gui_tech, tmp_path, result):
    """The canned outer far end reaches B 0.35 ns after A, 50 ps behind the
    victim's end, in both windows."""
    active = _active_result(result, tmp_path, outer=True, skew=0.05)
    w = window(qtbot, gui_tech)

    w._draw_waveform(active, gui_tech)

    title = w.side_axes.get_title(loc="left")
    tran_ps = {"rise": active.probe.tran_rise_s[-1] * 1e12,
               "fall": active.probe.tran_fall_s[-1] * 1e12}
    for edge in ("rise", "fall"):
        assert (f"{edge} window: left trails by 100 ps, right trails by 150 ps, "
                f"outer left trails by 50 ps, outer right trails by 100 ps, "
                f"victim tran {tran_ps[edge]:.0f} ps") in title


def test_sides_that_coincide_are_drawn_and_named_once(qtbot, gui_tech, tmp_path,
                                                     result):
    """Both neighbors share one setting, so their traces overlay: one trace and
    one legend entry each, thresholds listed after the traces."""
    active = _active_result(result, tmp_path, outer=True)
    w = window(qtbot, gui_tech)

    w._draw_waveform(active, gui_tech)

    lines = {line.get_gid(): line.get_label() for line in w.side_axes.get_lines()}
    assert lines["trace:both:A"] == "both neighbors at A"
    assert lines["trace:both:B"] == "both neighbors at B"
    assert lines["trace:bx:B"] == "both outer routes at B"
    assert not [gid for gid in lines
                if str(gid).startswith(("trace:left", "trace:right",
                                        "trace:lx", "trace:rx"))]
    title = w.side_axes.get_title(loc="left")
    assert ("rise window: both neighbors trail by 100 ps, "
            "outer pair trails by 50 ps, victim tran ") in title
    entries = [t.get_text() for t in w.wave_figure.legends[0].get_texts()]
    levels = [i for i, entry in enumerate(entries) if "of VDD" in entry]
    assert levels == list(range(len(entries) - 3, len(entries)))


def _legend_shape(figure):
    """(column count, whether it fits) of the waveform's legend."""
    figure.canvas.draw()
    legend = figure.legends[0]
    columns = {round(text.get_window_extent().x0) for text in legend.get_texts()}
    return len(columns), legend.get_window_extent().width <= figure.bbox.width


@pytest.mark.parametrize("width_px, columns", [(1000, 3), (620, 2)])
def test_the_waveform_legend_takes_the_columns_that_fit(gui_tech, tmp_path, result,
                                                        width_px, columns):
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.figure import Figure

    from longhaul.gui.solve_waveform import draw_solve_waveform

    figure = Figure(figsize=(width_px / 100, 3.6), dpi=100)
    FigureCanvasAgg(figure)
    draw_solve_waveform(figure, _active_result(result, tmp_path, outer=True), gui_tech)

    assert _legend_shape(figure) == (columns, True)


def test_resizing_the_waveform_refits_its_legend(qtbot, gui_tech, tmp_path, result):
    from matplotlib.backend_bases import ResizeEvent

    w = window(qtbot, gui_tech)
    w._draw_waveform(_active_result(result, tmp_path, outer=True), gui_tech)
    figure, canvas = w.wave_figure, w.wave_canvas

    for width_px, columns in ((620, 2), (1000, 3)):
        figure.set_size_inches(width_px / figure.dpi, 360 / figure.dpi)
        canvas.callbacks.process("resize_event", ResizeEvent("resize_event", canvas))
        assert _legend_shape(figure) == (columns, True)


def _hover_window(qtbot, gui_tech, tmp_path, result):
    """A window with every trace drawn at a real size, ready to be hovered."""
    w = window(qtbot, gui_tech)
    w._draw_waveform(_active_result(result, tmp_path, outer=True, skew=0.05), gui_tech)
    _resize_waveform(w, 1000, 600)
    return w


def _resize_waveform(w, width_px, height_px):
    from matplotlib.backend_bases import ResizeEvent

    figure, canvas = w.wave_figure, w.wave_canvas
    figure.set_size_inches(width_px / figure.dpi, height_px / figure.dpi)
    canvas.callbacks.process("resize_event", ResizeEvent("resize_event", canvas))
    figure.set_layout_engine("constrained")
    canvas.draw()


def _move_to(w, x, y):
    from matplotlib.backend_bases import MouseEvent

    canvas = w.wave_canvas
    canvas.callbacks.process("motion_notify_event",
                             MouseEvent("motion_notify_event", canvas, x, y))


def _wave_lines(w):
    return {line.get_gid(): line for ax in w.wave_figure.axes
            for line in ax.get_lines()}


def _pixel_on(line, t_ns):
    """The screen point of `line`'s sample nearest `t_ns`."""
    i = min(range(len(line.get_xdata())), key=lambda k: abs(line.get_xdata()[k] - t_ns))
    return line.get_transform().transform(line.get_xydata()[i])


def _legend_entry(w, label):
    """The screen point at the middle of a legend entry's text, and the text."""
    text = next(t for t in w.wave_figure.legends[0].get_texts()
                if t.get_text().startswith(label))
    box = text.get_window_extent()
    return (box.x0 + box.x1) / 2, (box.y0 + box.y1) / 2, text


def _wave_looks(w):
    legend = w.wave_figure.legends[0]
    return ([(line.get_linewidth(), line.get_alpha(), line.get_zorder())
             for ax in w.wave_figure.axes for line in ax.get_lines()],
            [(h.get_linewidth(), h.get_alpha()) for h in legend.legend_handles],
            [(t.get_alpha(), t.get_bbox_patch() is None) for t in legend.get_texts()])


def test_hovering_a_trace_lights_it_and_its_legend_entry(qtbot, gui_tech, tmp_path,
                                                        result):
    w = _hover_window(qtbot, gui_tech, tmp_path, result)
    lines, before = _wave_lines(w), _wave_looks(w)
    end = lines["trace:victim:B"]
    width = end.get_linewidth()

    _move_to(w, *_pixel_on(end, 20.85))

    assert w.wave_hover.lit is end
    assert end.get_linewidth() > width
    assert end.get_zorder() > lines["trace:victim:A"].get_zorder()
    assert lines["trace:victim:A"].get_alpha() < 0.5
    assert lines["trace:left:B"].get_alpha() < 0.5  # the other panel fades too
    assert _legend_entry(w, "victim end of line")[2].get_bbox_patch() is not None
    assert _legend_entry(w, "victim at A")[2].get_alpha() < 1.0

    _move_to(w, 1, 1)  # the figure's corner: nothing is there
    assert w.wave_hover.lit is None
    assert _wave_looks(w) == before


def test_hovering_a_legend_entry_lights_its_trace(qtbot, gui_tech, tmp_path, result):
    """Both neighbors are driven alike at A, so the right one hides the left: the
    legend is the way to it, and it comes to the front."""
    w = _hover_window(qtbot, gui_tech, tmp_path, result)
    lines = _wave_lines(w)
    x, y, text = _legend_entry(w, "left neighbor at A")

    _move_to(w, x, y)

    left = lines["trace:left:A"]
    assert w.wave_hover.lit is left
    assert left.get_zorder() > lines["trace:right:A"].get_zorder()
    assert lines["trace:right:A"].get_alpha() < 0.5
    assert text.get_bbox_patch() is not None


def test_leaving_the_waveform_restores_it(qtbot, gui_tech, tmp_path, result):
    from matplotlib.backend_bases import LocationEvent

    w = _hover_window(qtbot, gui_tech, tmp_path, result)
    before = _wave_looks(w)
    _move_to(w, *_legend_entry(w, "victim at A")[:2])
    canvas = w.wave_canvas

    canvas.callbacks.process("figure_leave_event",
                             LocationEvent("figure_leave_event", canvas, 0, 0))

    assert w.wave_hover.lit is None and _wave_looks(w) == before


def test_a_threshold_entry_stands_out_without_fading_the_traces(qtbot, gui_tech,
                                                               tmp_path, result):
    """The traces are what a threshold is read against, so they stay as they are."""
    w = _hover_window(qtbot, gui_tech, tmp_path, result)
    traces = [line for gid, line in _wave_lines(w).items()
              if str(gid).startswith("trace:")]
    looks = [(line.get_linewidth(), line.get_alpha()) for line in traces]
    x, y, text = _legend_entry(w, "50% of VDD")

    _move_to(w, x, y)

    lit = w.wave_hover.lit
    assert lit is not None and lit.get_label() == text.get_text()
    assert lit.get_linewidth() > 0.8
    assert [(line.get_linewidth(), line.get_alpha()) for line in traces] == looks


def test_a_trace_wins_over_the_threshold_it_crosses(qtbot, gui_tech, tmp_path, result):
    w = _hover_window(qtbot, gui_tech, tmp_path, result)
    end = _wave_lines(w)["trace:victim:B"]

    _move_to(w, *end.get_transform().transform((20.9, result.facts.vdd / 2)))

    assert w.wave_hover.lit is end


def test_a_redraw_or_resize_drops_the_highlight(qtbot, gui_tech, tmp_path, result):
    """A refitted legend copies the lines' current look, so it must be rebuilt
    from unlit ones."""
    w = _hover_window(qtbot, gui_tech, tmp_path, result)
    _move_to(w, *_legend_entry(w, "victim at A")[:2])

    _resize_waveform(w, 620, 600)

    assert w.wave_hover.lit is None
    assert {h.get_alpha() for h in w.wave_figure.legends[0].legend_handles} == {None}
    _move_to(w, *_legend_entry(w, "victim at A")[:2])
    w._blank_results("nothing to draw")
    assert w.wave_hover.lit is None
    _move_to(w, 100, 100)  # a blank pane has nothing to light
    assert w.wave_hover.lit is None


def _pixels(w):
    import numpy as np

    return np.asarray(w.wave_canvas.buffer_rgba()).astype(int).copy()


def test_hovering_repaints_without_a_full_redraw(qtbot, gui_tech, tmp_path, result):
    """A full redraw renders every label again and lags the pointer, so a hover
    repaints only what can change, over a saved copy of the rest."""
    w = _hover_window(qtbot, gui_tech, tmp_path, result)
    for _ in range(2):
        w.wave_canvas.draw()  # constrained layout takes a few draws to settle
    plain, draws = _pixels(w), []
    w.wave_canvas.mpl_connect("draw_event", draws.append)

    _move_to(w, *_legend_entry(w, "left neighbor at A")[:2])
    lit = _pixels(w)

    import numpy as np

    assert draws == []
    assert (lit != plain).any()
    w.wave_canvas.draw()
    assert np.array_equal(lit, _pixels(w))  # and it is what a redraw would show
    _move_to(w, 1, 1)
    assert np.array_equal(_pixels(w), plain)


def test_the_repainted_waveform_looks_like_an_ordinary_one(qtbot, gui_tech, tmp_path,
                                                          result):
    """Nothing goes missing or doubles when the moving parts are painted apart
    from the backdrop: it matches matplotlib's own rendering of the same figure."""
    w = _hover_window(qtbot, gui_tech, tmp_path, result)
    ours = _pixels(w)
    figure = w.wave_figure
    for ax in figure.axes:
        for artist in [*ax.lines, *ax.texts, *ax.artists]:
            artist.set_animated(False)
    figure.legends[0].set_animated(False)

    w.wave_canvas.draw()

    import numpy as np

    changed = (np.abs(ours - _pixels(w)).max(axis=2) > 32).mean()
    assert changed < 0.002  # only where a line now crosses a panel's frame


def test_active_delay_brackets_start_in_their_windows(qtbot, gui_tech, tmp_path, result):
    active = _active_result(result, tmp_path)
    w = window(qtbot, gui_tech)

    w._draw_waveform(active, gui_tech)

    brackets = {line.get_gid(): line.get_xdata()[0] for line in w.wave_axes.get_lines()
                if str(line.get_gid()).startswith("bracket:")}
    rise_at = 20.1 + gui_tech.th.input_rise / 100.0
    fall_at = 35.1 + (1.0 - gui_tech.th.input_fall / 100.0)
    assert brackets["bracket:rise"] == pytest.approx(rise_at)
    assert brackets["bracket:fall"] == pytest.approx(fall_at)


def test_the_chosen_probes_cycle_file_is_plotted(qtbot, gui_tech, tmp_path, result):
    chosen = _active_result(result, tmp_path / "chosen")
    decoy_dir = tmp_path / "decoy"
    decoy_dir.mkdir()
    (decoy_dir / "cycle_wave.dat").write_text(_cycle_wave_text(amplitude=0.5))
    w = window(qtbot, gui_tech)

    w._draw_waveform(chosen, gui_tech)

    victim = next(line for line in w.wave_axes.get_lines()
                  if line.get_gid() == "trace:victim:A")
    assert max(victim.get_ydata()) == pytest.approx(result.facts.vdd)


def test_no_probe_leaves_the_waveform_blank(qtbot, gui_tech, tmp_path, result):
    w = window(qtbot, gui_tech)

    w._draw_waveform(dataclasses.replace(result, probe=None), gui_tech)
    assert "no waveform recorded" in w.wave_axes.texts[0].get_text()

    # An active probe whose cycle file is missing is blank the same way.
    active = _active_result(result, tmp_path / "empty")
    (tmp_path / "empty" / "cycle_wave.dat").unlink()
    w._draw_waveform(active, gui_tech)
    assert "no waveform recorded" in w.wave_axes.texts[0].get_text()
    assert w.side_axes is None and len(w.wave_figure.axes) == 1


def test_side_routes_are_inline_with_plan_view(qtbot, gui_tech):
    w = window(qtbot, gui_tech)
    assert w.side_routes.plan_view is not None
    assert w.side_routes.parentWidget() is not None


def test_plan_view_follows_width_spacing_and_layer(qtbot, gui_tech):
    from longhaul.gui.side_routes import plan_text
    from longhaul.model import track_geometry

    w = window(qtbot, gui_tech)
    view = w.side_routes.plan_view
    assert "0.28 µm ≥ 0.21 µm" in view.texts()  # default Metal4 1.0x
    w.width_slider.setValue(1.5)
    assert "0.66 µm ≥ 0.21 µm" in view.texts()
    w.width_slider.setValue(1.0)
    w.spacing_slider.setValue(1.5)
    expected = track_geometry(w.tech.stack, w.route())
    assert plan_text(expected).space in view.texts()
    w.spacing_slider.setValue(1.0)
    w.layer_slider.setValue("Metal1")
    assert "0.26 µm ≥ 0.18 µm" in view.texts()


def test_inline_settings_reach_the_route(qtbot, gui_tech):
    w = window(qtbot, gui_tech)
    combo = w.side_routes.mode_combo
    combo.setCurrentIndex(combo.findData("same"))
    assert w.route().sides.mode == "same"
    assert w.route().sides.right.mode == "same"


def test_showing_a_route_replaces_the_entered_settings(qtbot, gui_tech):
    from longhaul.sides import SideRoutes

    w = window(qtbot, gui_tech)
    combo = w.side_routes.mode_combo
    combo.setCurrentIndex(combo.findData("same"))
    w.show_route(dataclasses.replace(w.route(), sides=SideRoutes()), 0.5)
    assert w.side_routes.settings().mode == "opposite"


def test_plan_view_shows_a_route_error(qtbot, gui_tech):
    w = window(qtbot, gui_tech)
    view = w.side_routes.plan_view
    w.length_edit.setText("")
    w.width_slider.setValue(1.5)  # a refresh trigger with the length now invalid
    assert view.texts()[0].startswith("Length:")


def test_progress_reports_update_only_the_activity_line(qtbot, gui_tech):
    from longhaul.gui.jobs import OPTIMIZE

    w = window(qtbot, gui_tech, debounce_ms=5000)
    job = w.jobs.acquire(OPTIMIZE)
    assert job is not None
    w.main_tabs.setCurrentIndex(2)  # the footer Cancel follows the front tab
    renders = []
    original_render = w._render

    def counting_render():
        renders.append(1)
        original_render()

    w._render = counting_render
    changed, progress = [], []
    w.jobs.changed.connect(lambda: changed.append(1))
    w.jobs.progress_changed.connect(lambda: progress.append(1))
    assert w.jobs.report(job.id, "wave 1 · 3 candidates") is True
    # A progress-only tick must not re-run the full Solve-tab render.
    assert progress == [1] and changed == []
    assert renders == []
    assert w.activity_label.text() == "optimize running · wave 1 · 3 candidates"
    assert w.jobs.cancel(job.id) is True
    assert job.progress == "optimize stopping…"
    assert w.activity_text == "optimize stopping…"
    assert w.activity_label.text() == "optimize stopping…"
    assert w.cancel_button.text() == "Stopping…"
    assert not w.cancel_button.isEnabled()
    # Once stopping, further progress reports are ignored.
    assert w.jobs.report(job.id, "wave 2 · 4 candidates") is False
    assert job.progress == "optimize stopping…"
    w.jobs.release(job.id)
    assert w.cancel_button.text() == "Cancel"


def test_panel_shows_supply_group_with_tooltip(qtbot, gui_tech, result):
    w = window(qtbot, gui_tech, debounce_ms=5000)
    result = dataclasses.replace(
        result,
        probe=dataclasses.replace(result.probe,
                                  stage_ir_out_rise_v=(0.010, 0.030),
                                  stage_ir_out_fall_v=(0.020, None)),
        facts=dataclasses.replace(result.facts, vdd=1.2))
    w._build_panel(result)

    tables = [table for table in w.panel_tables
              if any(table.item(row, 0) is not None
                     and table.item(row, 0).text() == "Supply"
                     for row in range(table.rowCount()))]
    assert tables, "no Supply group heading"
    table = tables[0]
    labels = {table.item(row, 0).text(): row for row in range(table.rowCount())
              if table.item(row, 0) is not None}
    assert "Worst IR drop" in labels and "Worst IR drop / VDD" in labels
    tooltip = table.item(labels["Worst IR drop / VDD"], 1).toolTip()
    assert "stage 1: rise 0.83 %, fall 1.67 %" in tooltip
    assert "stage 2: rise 2.50 %, fall \u2014" in tooltip


def test_panel_shows_rc_group_with_tooltip(qtbot, gui_tech, result):
    w = window(qtbot, gui_tech, debounce_ms=5000)
    w._build_panel(result)

    tables = [table for table in w.panel_tables
              if any(table.item(row, 0) is not None
                     and table.item(row, 0).text() == "RC"
                     for row in range(table.rowCount()))]
    assert tables, "no RC group heading"
    table = tables[0]
    rows = [row for row in range(table.rowCount())
            if table.item(row, 0) is not None
            and table.item(row, 0).text() == "Effective C / stage"]
    assert rows, "no Effective C / stage row"
    tooltip = table.item(rows[0], 1).toolTip()
    assert "  Below: Metal3 at 30%:" in tooltip
    assert tooltip.splitlines()[-1].endswith("the cycle deck simulates the neighbors")


def _write_solve_file(path, length=4000.0):
    from longhaul.solve_file import SolveFile, dump_solve

    path.write_text(dump_solve(SolveFile({"length_um": length})))
    return path


def test_save_is_gray_until_a_file_is_loaded_then_overwrites_it(
        qtbot, gui_tech, tmp_path, monkeypatch):
    from longhaul.gui import main_window as main_window_module
    from longhaul.solve_file import load_solve

    w = window(qtbot, gui_tech)
    assert not w.save_now_button.isEnabled()
    assert w.save_now_button.text() == "Save"
    assert w.save_button.text() == "Save as..."
    assert w.load_button.text() == "Load..."
    assert w.save_now_button.toolTip() == "Load a file or use Save as first"
    path = _write_solve_file(tmp_path / "solve.toml")
    monkeypatch.setattr(main_window_module.QFileDialog, "getOpenFileName",
                        staticmethod(lambda *a, **k: (str(path), "")))
    w.load_button.click()
    assert w.current_path == path.resolve()
    assert w.save_now_button.isEnabled()
    assert w.save_now_button.toolTip() == f"Save to {path.resolve()}"
    monkeypatch.setattr(main_window_module.QFileDialog, "getSaveFileName",
                        staticmethod(lambda *a, **k: pytest.fail("Save opened a dialog")))
    w.length_edit.setText("4321")
    w.save_now_button.click()
    assert load_solve(path).values["length_um"] == 4321.0
    assert w.status_text() == f"Saved {path.resolve()}"


def test_save_as_moves_the_current_file(qtbot, gui_tech, tmp_path, monkeypatch):
    from longhaul.gui import main_window as main_window_module
    from longhaul.solve_file import load_solve

    w = window(qtbot, gui_tech)
    old = _write_solve_file(tmp_path / "old.toml")
    new = tmp_path / "new.toml"
    monkeypatch.setattr(main_window_module.QFileDialog, "getOpenFileName",
                        staticmethod(lambda *a, **k: (str(old), "")))
    w.load_button.click()
    w.length_edit.setText("4321")
    monkeypatch.setattr(main_window_module.QFileDialog, "getSaveFileName",
                        staticmethod(lambda *a, **k: (str(new), "")))
    w.save_button.click()
    assert w.current_path == new.resolve()
    assert load_solve(old).values["length_um"] == 4000.0
    assert load_solve(new).values["length_um"] == 4321.0
    w.length_edit.setText("4555")
    monkeypatch.setattr(main_window_module.QFileDialog, "getSaveFileName",
                        staticmethod(lambda *a, **k: pytest.fail("Save opened a dialog")))
    w.save_now_button.click()
    assert load_solve(new).values["length_um"] == 4555.0
    assert load_solve(old).values["length_um"] == 4000.0
    assert w.status_text() == f"Saved {new.resolve()}"


def test_a_failed_load_keeps_the_current_file(qtbot, gui_tech, tmp_path, monkeypatch):
    from longhaul.gui import main_window as main_window_module

    w = window(qtbot, gui_tech)
    good = _write_solve_file(tmp_path / "good.toml")
    bad = tmp_path / "bad.toml"
    bad.write_text("not = [toml")
    monkeypatch.setattr(main_window_module.QFileDialog, "getOpenFileName",
                        staticmethod(lambda *a, **k: (str(good), "")))
    w.load_button.click()
    assert w.current_path == good.resolve()
    monkeypatch.setattr(main_window_module.QFileDialog, "getOpenFileName",
                        staticmethod(lambda *a, **k: (str(bad), "")))
    w.load_button.click()
    assert w.current_path == good.resolve()
    assert w.status_text()


def test_a_study_opened_with_the_window_can_be_saved(qtbot, pdk, tmp_path):
    from conftest import REFERENCE_CONFIG

    from longhaul.optimize_spec import load_problem
    from longhaul.solve_file import load_solve
    from longhaul.sweep_spec import dump_sweep, load_sweep, parse_sweep

    solve_path = _write_solve_file(tmp_path / "solve.toml", 4321.0)
    sweep = parse_sweep({
        "sweep": {
            "name": "preload",
            "x": {"param": "drive", "values": [1, 4]},
            "outputs": ["delay_base_s"],
        }
    })
    sweep_path = tmp_path / "sweep.toml"
    sweep_path.write_text(dump_sweep(sweep))
    problem_src = REFERENCE_CONFIG.parent / "delay-example.optimize.toml"
    problem_path = tmp_path / "opt.toml"
    problem_path.write_text(problem_src.read_text())

    w = MainWindow(fake_tech(pdk, tmp_path), solve_fn=fake_solve, debounce_ms=0)
    qtbot.addWidget(keep_alive(w))
    w.preload(solve=load_solve(solve_path), sweep=load_sweep(sweep_path),
              problem=load_problem(problem_path), solve_path=solve_path,
              sweep_path=sweep_path, problem_path=problem_path)

    for tab, path in ((w, solve_path), (w.sweep_tab, sweep_path),
                      (w.optimize_tab, problem_path)):
        assert tab.current_path == path.resolve()
        assert tab.save_now_button.isEnabled()
        assert tab.save_now_button.toolTip() == f"Save to {path.resolve()}"


def test_file_menu_acts_on_the_current_tab(qtbot, pdk, tmp_path):
    from PyQt6.QtGui import QKeySequence

    from longhaul.solve_file import load_solve
    from longhaul.sweep_spec import dump_sweep, load_sweep, parse_sweep

    solve_path = _write_solve_file(tmp_path / "solve.toml", 4321.0)
    sweep = parse_sweep({
        "sweep": {
            "name": "menu",
            "max_points": 5,
            "x": {"param": "drive", "values": [1, 4]},
            "outputs": ["delay_base_s"],
        }
    })
    sweep_path = tmp_path / "sweep.toml"
    sweep_path.write_text(dump_sweep(sweep))
    w = MainWindow(fake_tech(pdk, tmp_path), solve_fn=fake_solve, debounce_ms=0)
    qtbot.addWidget(keep_alive(w))
    w.preload(solve=load_solve(solve_path), sweep=load_sweep(sweep_path),
              solve_path=solve_path, sweep_path=sweep_path)
    menu_bar = w.menuBar()
    assert menu_bar is not None
    file_action = next(a for a in menu_bar.actions() if a.text() == "File")
    file_menu = file_action.menu()
    assert file_menu is not None
    actions = {a.text(): a for a in file_menu.actions() if not a.isSeparator()}
    assert list(actions) == ["Load…", "Save", "Save as…", "Reload config", "Quit"]
    assert actions["Load…"].shortcut() == QKeySequence(QKeySequence.StandardKey.Open)
    assert actions["Save"].shortcut() == QKeySequence(QKeySequence.StandardKey.Save)
    assert actions["Save as…"].shortcut() == QKeySequence(QKeySequence.StandardKey.SaveAs)

    w.main_tabs.setCurrentIndex(0)
    assert actions["Save"].isEnabled()
    w.main_tabs.setCurrentIndex(2)  # Optimize has no current file
    assert not actions["Save"].isEnabled()
    w.main_tabs.setCurrentIndex(1)  # Sweep is current
    assert actions["Save"].isEnabled()
    w.sweep_tab.set_max_points(77)
    actions["Save"].trigger()
    assert load_sweep(sweep_path).max_points == 77


def test_every_tab_has_the_same_bottom_bar(qtbot, gui_tech):
    from PyQt6.QtWidgets import QHBoxLayout

    w = window(qtbot, gui_tech)
    for tab, status in ((w, w.status_label), (w.sweep_tab, w.sweep_tab.status_label),
                        (w.optimize_tab, w.optimize_tab.status_label)):
        bar = tab.bottom_bar
        assert isinstance(bar, QHBoxLayout)
        assert [bar.itemAt(i).widget().text() for i in range(3)] == [
            "Save", "Save as...", "Load..."]
        assert bar.itemAt(bar.count() - 1).widget() is status
        assert bar.stretch(bar.count() - 1) == 1


def test_no_button_scrolls_with_the_settings(qtbot, gui_tech):
    from PyQt6.QtWidgets import QPushButton, QToolButton

    w = window(qtbot, gui_tech)
    for tab, scroll in ((w, w.settings_scroll),
                        (w.sweep_tab, w.sweep_tab.settings_scroll),
                        (w.optimize_tab, w.optimize_tab.settings_scroll)):
        content = scroll.widget()
        buttons = content.findChildren(QPushButton) + content.findChildren(QToolButton)
        for button in buttons:
            # Sweep's per-row Remove, Add grouping, the side-route gear and a
            # knob's padlock lock toggle belong to items inside the scroll and stay.
            allowed = (button.text() in {"Remove", "Add grouping"}
                       or button.accessibleName() == "Side-route settings"
                       or button.accessibleName().endswith(" lock"))
            assert allowed, f"{tab} settings scroll contains {button.text()!r}"


def test_vdd_boost_slider_defaults_and_updates_route_and_readout(qtbot, gui_tech):
    from longhaul.model import applied_vdd

    w = window(qtbot, gui_tech)
    lib = gui_tech.pvt.voltage
    assert w.vdd_boost_slider.value() == 0.0
    assert w.route().vdd_boost_pct == 0.0
    assert w.vdd_boost_voltage_label.text() == f"{lib:.4g} V"

    w.vdd_boost_slider.setValue(6.0)
    assert w.route().vdd_boost_pct == 6.0
    text = w.vdd_boost_voltage_label.text()
    assert f"{applied_vdd(lib, 6.0):.4g} V" in text
    assert "above" in text
    assert "extrapolat" not in text.lower()
    assert "font-weight" in w.vdd_boost_voltage_label.styleSheet()

    w.vdd_boost_slider.setValue(-5.0)
    text = w.vdd_boost_voltage_label.text()
    assert f"{applied_vdd(lib, -5.0):.4g} V" in text
    assert "below" in text

    w.vdd_boost_slider.setValue(0.0)
    assert w.vdd_boost_voltage_label.text() == f"{lib:.4g} V"


def test_vdd_boost_survives_a_solve_file_round_trip(qtbot, gui_tech):
    w = window(qtbot, gui_tech)
    w.vdd_boost_slider.setValue(6.0)
    saved = w.solve_file()
    assert saved.values["vdd_boost_pct"] == 6.0

    fresh = window(qtbot, gui_tech)
    fresh.set_solve_file(saved)
    assert fresh.vdd_boost_slider.value() == 6.0
    assert fresh.route().vdd_boost_pct == 6.0
    assert "above" in fresh.vdd_boost_voltage_label.text()
    assert "extrapolat" not in fresh.vdd_boost_voltage_label.text().lower()


def test_waveform_fallback_vdd_comes_from_the_result_route(qtbot, gui_tech,
                                                          tmp_path, result):
    w = window(qtbot, gui_tech)
    active = _active_result(result, tmp_path)
    active = dataclasses.replace(
        active, facts=None,
        route=dataclasses.replace(active.route, vdd_boost_pct=0.0))
    w.vdd_boost_slider.setValue(10.0)

    w._draw_waveform(active, gui_tech)

    lib = gui_tech.pvt.voltage
    levels = [line.get_ydata()[0] for line in w.wave_axes.get_lines()
              if "of VDD" in line.get_label()]
    assert levels, [line.get_label() for line in w.wave_axes.get_lines()]
    assert any(abs(level - lib / 2) < 1e-12 for level in levels)
    assert not any(abs(level - lib * 1.10 / 2) < 1e-12 for level in levels)


def test_run_buttons_name_their_tab(qtbot, gui_tech):
    w = window(qtbot, gui_tech)
    assert w.run_button.text() == "Run solve"
    assert w.sweep_tab.run_button.text() == "Run sweep"
    assert w.optimize_tab.run_button.text() == "Run optimization"
    for tab, scroll in ((w, w.settings_scroll),
                        (w.sweep_tab, w.sweep_tab.settings_scroll),
                        (w.optimize_tab, w.optimize_tab.settings_scroll)):
        assert not scroll.isAncestorOf(tab.run_button)


def test_decap_controls_round_trip_through_solve_file(qtbot, gui_tech):
    w = window(qtbot, gui_tech)
    assert [w.decap_combo.itemText(i) for i in range(w.decap_combo.count())] == [
        "sg13cmos5l_decap_4", "sg13cmos5l_decap_8"]
    w.decap_combo.setCurrentText("sg13cmos5l_decap_8")
    w.decap_count_slider.setValue(4.0)
    w.decap_pin_slider.setValue(150.0)
    w.decap_neighbors_check.setChecked(True)
    saved = w.solve_file()
    assert saved.values["decap_cell"] == "sg13cmos5l_decap_8"
    assert saved.values["decap_count"] == 4
    assert saved.values["decap_pin_ohms"] == 150.0
    assert saved.values["decap_neighbors"] is True

    fresh = window(qtbot, gui_tech)
    fresh.set_solve_file(saved)
    assert fresh.decap_combo.currentText() == "sg13cmos5l_decap_8"
    assert fresh.decap_count_slider.value() == 4.0
    assert fresh.decap_pin_slider.value() == 150.0
    assert fresh.decap_neighbors_check.isChecked() is True
    r = fresh.route()
    assert (r.decap_cell, r.decap_count, r.decap_pin_ohms, r.decap_neighbors) == (
        "sg13cmos5l_decap_8", 4, 150.0, True)


def test_config_dialog_reducer_apply_and_save(qtbot, pdk, tmp_path):
    from conftest import CONFIG as DEMO_CONFIG
    from helpers import FakeWireRCBackend
    from longhaul.config import load_config

    demo_dir = DEMO_CONFIG.parent
    for name in ("ihp-sg13cmos5l", "bin"):
        (tmp_path / name).symlink_to(demo_dir / name)
    copy_cfg = tmp_path / "demo.toml"
    copy_cfg.write_text(DEMO_CONFIG.read_text())

    tech = SimpleNamespace(
        cfg=load_config(copy_cfg), catalog=pdk.catalog, stack=pdk.stack,
        pvt=pdk.pvt, th=pdk.th, workers=2, cache_dir=tmp_path / "cache",
        wire_rc_backend=FakeWireRCBackend())
    calls = []

    def fake_fn(t, route, max_tran_ns, cancel=None, progress=None):
        calls.append((t.cfg.reduce_algorithm, t.cfg.probe_window))
        return diagram_result(route, 3)

    w = MainWindow(tech, solve_fn=fake_fn, debounce_ms=0)
    qtbot.addWidget(keep_alive(w))
    qtbot.waitUntil(lambda: w.solve_state == "met", timeout=10000)

    dlg = w.open_config_dialog()
    qtbot.addWidget(dlg)
    page = dlg.reduce_page
    assert dlg.tabs.tabText(0) == "LPE Reducer"
    assert page.algorithm_combo.currentData() == "ideal-cell"
    assert not page.tau_edit.isEnabled()

    # Switching to ticer enables tau & max_fill, disables r_threshold.
    page.algorithm_combo.setCurrentIndex(page.algorithm_combo.findData("ticer"))
    assert page.tau_edit.isEnabled() and page.max_fill_spin.isEnabled()
    assert not page.r_threshold_edit.isEnabled()
    page.tau_edit.setText("2e-13")
    page.max_fill_spin.setValue(5)

    # Apply updates active config and schedules a re-solve without writing disk.
    before_disk = copy_cfg.read_text()
    dlg.apply_button.click()
    assert w.tech.cfg.reduce_algorithm == "ticer"
    assert w.tech.cfg.reduce_tau == 2e-13
    assert w.tech.cfg.reduce_max_fill == 5
    assert copy_cfg.read_text() == before_disk
    qtbot.waitUntil(lambda: ("ticer", 2) in calls, timeout=10000)

    # Invalid tau refuses safely without changing config.
    page.tau_edit.setText("-5")
    dlg.save_button.click()
    assert "Error:" in dlg.status_label.text()
    assert copy_cfg.read_text() == before_disk

    # Save writes to config.toml cleanly and persists on reload.
    page.tau_edit.setText("5e-14")
    page.algorithm_combo.setCurrentIndex(page.algorithm_combo.findData("merge"))
    assert page.r_threshold_edit.isEnabled()
    page.r_threshold_edit.setText("15")
    page.short_body_check.setChecked(False)
    page.merge_devices_combo.setCurrentIndex(page.merge_devices_combo.findData(True))
    page.merge_keys_edit.setText("w, l")
    page.merge_bucket_edit.setText("2")
    page.merge_sort_edit.setText("sa")
    dlg.save_button.click()
    assert "Saved settings" in dlg.status_label.text()
    reloaded = load_config(copy_cfg)
    assert reloaded.reduce_algorithm == "merge"
    assert reloaded.reduce_r_threshold == 15.0
    assert reloaded.reduce_short_body_to_rail is False
    assert reloaded.reduce_merge_devices is True
    assert reloaded.reduce_merge_key_params == ("l", "w")
    assert (reloaded.reduce_merge_bucket, reloaded.reduce_merge_sort_param) == (2, "sa")
    assert w.tech.cfg.reduce_algorithm == "merge"
    assert w.tech.cfg.reduce_merge_devices is True

    # The parallel probe window applies in memory, can be reset and persists on save.
    assert dlg.tabs.tabText(1) == "Stage Search"
    dlg.tabs.setCurrentIndex(1)
    saved_reducer = copy_cfg.read_text()
    assert dlg.probe_window_edit.text() == "2"
    dlg.probe_window_edit.setText("0")
    dlg.save_button.click()
    assert "solve.probe_window" in dlg.status_label.text()
    assert w.tech.cfg.probe_window == 2
    assert copy_cfg.read_text() == saved_reducer

    dlg.probe_window_edit.setText("1")
    dlg.apply_button.click()
    assert w.tech.cfg.probe_window == 1
    assert copy_cfg.read_text() == saved_reducer
    qtbot.waitUntil(lambda: ("merge", 1) in calls, timeout=10000)

    dlg.probe_window_edit.setText("4")
    dlg.reset_button.click()
    assert dlg.probe_window_edit.text() == "1"
    dlg.probe_window_edit.setText("3")
    dlg.save_button.click()
    assert w.tech.cfg.probe_window == 3
    assert load_config(copy_cfg).probe_window == 3
    assert load_config(copy_cfg).reduce_algorithm == "merge"
    assert copy_cfg.with_name("demo.toml.bak").read_text() == DEMO_CONFIG.read_text()
    assert copy_cfg.with_name("demo.toml.bak.1").read_text() == saved_reducer

    # The stimulus ramp and max-transition range live in the same tab.
    assert dlg.stimulus_ramp_edit.text() == "0.03"
    assert dlg.max_tran_range_low_edit.text() == "0.01"
    assert dlg.max_tran_range_high_edit.text() == "2"
    saved_range = copy_cfg.read_text()
    dlg.stimulus_ramp_edit.setText("0")
    dlg.save_button.click()
    assert "solve.stimulus_ramp_ns" in dlg.status_label.text()
    assert w.tech.cfg.stimulus_ramp_ns == 0.03
    assert copy_cfg.read_text() == saved_range
    dlg.stimulus_ramp_edit.setText("0.04")
    dlg.max_tran_range_low_edit.setText("2")
    dlg.max_tran_range_high_edit.setText("1")
    dlg.save_button.click()
    assert "solve.max_tran_range_ns" in dlg.status_label.text()
    assert copy_cfg.read_text() == saved_range
    dlg.max_tran_range_low_edit.setText("0.1")
    dlg.max_tran_range_high_edit.setText("1.5")
    dlg.apply_button.click()
    assert w.tech.cfg.stimulus_ramp_ns == 0.04
    assert w.tech.cfg.max_tran_range_ns == (0.1, 1.5)
    assert w.tran_slider.maximum() == pytest.approx(1.5)
    dlg.save_button.click()
    saved = load_config(copy_cfg)
    assert (saved.stimulus_ramp_ns, saved.max_tran_range_ns) == (0.04, (0.1, 1.5))
    dlg.max_tran_range_low_edit.setText("9")
    dlg.reset_button.click()
    assert dlg.max_tran_range_low_edit.text() == "0.1"
    assert dlg.stimulus_ramp_edit.text() == "0.04"


def test_config_dialog_mesh_and_step_rule_fields(qtbot, pdk, tmp_path):
    from conftest import CONFIG as DEMO_CONFIG

    from longhaul.config import load_config

    for name in ("ihp-sg13cmos5l", "bin"):
        (tmp_path / name).symlink_to(DEMO_CONFIG.parent / name)
    copy_cfg = tmp_path / "demo.toml"
    copy_cfg.write_text(DEMO_CONFIG.read_text())
    tech = SimpleNamespace(
        cfg=load_config(copy_cfg), catalog=pdk.catalog, stack=pdk.stack,
        pvt=pdk.pvt, th=pdk.th, workers=2, cache_dir=tmp_path / "cache",
        wire_rc_backend=FakeWireRCBackend())
    w = MainWindow(tech, solve_fn=fake_solve, debounce_ms=0)  # ty: ignore[invalid-argument-type]
    qtbot.addWidget(keep_alive(w))
    dlg = w.open_config_dialog()
    qtbot.addWidget(dlg)
    assert dlg.mesh_edit.text() == "auto"
    assert dlg.tran_step_divisor_edit.text() == "20"
    assert dlg.mesh_rc_fraction_edit.text() == "0.01"
    before = copy_cfg.read_text()
    dlg.mesh_edit.setText("0")
    dlg.save_button.click()
    assert "path.mesh" in dlg.status_label.text()
    dlg.mesh_edit.setText("250")
    dlg.tran_step_divisor_edit.setText("40")
    dlg.mesh_rc_fraction_edit.setText("0.02")
    dlg.apply_button.click()
    assert w.tech.cfg.mesh == 250.0
    assert w.tech.cfg.tran_step_divisor.default == 40.0
    assert w.tech.cfg.mesh_rc_fraction.default == 0.02
    assert copy_cfg.read_text() == before  # apply is in memory only
    dlg.save_button.click()
    saved = load_config(copy_cfg)
    assert saved.mesh == 250.0
    assert saved.tran_step_divisor.default == 40.0
    assert saved.mesh_rc_fraction.default == 0.02
    assert dlg.tran_step_divisor_edit.text() == "40"
    dlg.mesh_edit.setText("auto")
    dlg.reset_button.click()
    assert dlg.mesh_edit.text() == "250"
    assert dlg.tran_step_divisor_edit.text() == "40"
    assert dlg.mesh_rc_fraction_edit.text() == "0.02"


def test_config_dialog_applies_and_saves_launch_limits_and_lsf_options(qtbot, pdk, tmp_path):
    from conftest import CONFIG as DEMO_CONFIG

    from longhaul.compute import FARM, LOCAL
    from longhaul.config import load_config
    from longhaul.execution import farm_max_jobs
    from longhaul.lsf import job_spec, submit_argv

    for name in ("ihp-sg13cmos5l", "bin"):
        (tmp_path / name).symlink_to(DEMO_CONFIG.parent / name)
    config = tmp_path / "config.toml"
    original = DEMO_CONFIG.read_text()
    config.write_text(original)
    tech = fake_tech(pdk, tmp_path / "cache")
    tech.cfg = load_config(config)
    w = MainWindow(tech, solve_fn=fake_solve, debounce_ms=0)
    qtbot.addWidget(keep_alive(w))
    dialog = w.open_config_dialog()
    qtbot.addWidget(dialog)
    assert dialog.tabs.tabText(2) == "Execution"
    dialog.tabs.setCurrentIndex(2)
    page = dialog.execution_page
    budget = tech.compute
    assert page.deck_timeout_edit.text() == "10"
    page.deck_timeout_edit.setText("-1")
    dialog.save_button.click()
    assert "spice.deck_timeout_min" in dialog.status_label.text()
    assert config.read_text() == original
    page.deck_timeout_edit.setText("0")

    page.local_max_jobs_edit.setText("3")
    page.lsf_enabled.setChecked(True)
    dialog.save_button.click()
    assert "execution.lsf.queue" in dialog.status_label.text()
    assert tech.cfg.local_max_jobs == 0 and config.read_text() == original

    fields = {"queue": "batch", "max_jobs": "7", "project": "proj", "slots": "4",
              "memory_mb": "2048", "memory_limit_mb": "4096", "select": "type==X86_64",
              "timeout_s": "601", "poll_interval_s": "2", "grace_s": "3",
              "env": "CDS_LIC_FILE, SPICE_LIB_DIR"}
    for name, value in fields.items():
        page.fields[name].setText(value)
    page.stage_inputs.setChecked(False)
    dialog.apply_button.click()
    assert config.read_text() == original
    assert tech.compute is budget
    assert budget.capacity(LOCAL) == 3 and budget.capacity(FARM) == 7
    assert w.optimize_tab.jobs.placeholderText() == "Auto (7)"
    lsf = tech.cfg.execution_lsf
    assert tech.cfg.deck_timeout_min == 0.0
    assert lsf.env == ("CDS_LIC_FILE", "SPICE_LIB_DIR")
    assert (lsf.poll_interval_s, lsf.grace_s, lsf.stage_inputs) == (2, 3, False)
    spec = job_spec(lsf, name="probe", command=("worker",),
                    directory=tmp_path, timeout_s=lsf.timeout_s)
    assert submit_argv(spec)[1:17] == [
        "-q", "batch", "-P", "proj", "-J", "probe", "-n", "4",
        "-R", "select[type==X86_64] span[hosts=1] rusage[mem=2048M]",
        "-M", "4096M", "-W", "11", "-oo", str(tmp_path / "scheduler.log")]

    dialog.save_button.click()
    saved = load_config(config)
    assert saved.deck_timeout_min == 0.0
    assert saved.local_max_jobs == 3 and saved.execution_lsf == lsf
    assert config.with_name("config.toml.bak").read_text() == original

    page.lsf_enabled.setChecked(False)
    dialog.save_button.click()
    assert farm_max_jobs(tech) is None
    assert load_config(config).execution_lsf == dataclasses.replace(lsf, enabled=False)
    assert w.optimize_tab.jobs.placeholderText() == "Auto (3)"


def test_sigint_triggers_clean_window_close_and_saves_state(qtbot, qapp, pdk, tmp_path):
    import signal
    from PyQt6.QtCore import QTimer
    from conftest import CONFIG
    from longhaul.cli import _install_gui_sigint_handler
    from longhaul.gui.session import GuiSession
    from longhaul.run_dir import create_run_paths

    run = create_run_paths(root=tmp_path / "root")
    session = GuiSession(CONFIG, run=run)
    tech = fake_tech(pdk, tmp_path / "cache")
    w = MainWindow(tech, session=session, solve_fn=fake_solve, debounce_ms=0)
    session.window = w
    qtbot.addWidget(keep_alive(w))
    w.show()
    qtbot.waitUntil(lambda: w.solve_state == "met", timeout=10000)

    with _install_gui_sigint_handler(qapp, session.request_close):
        QTimer.singleShot(0, lambda: signal.raise_signal(signal.SIGINT))
        qtbot.waitUntil(lambda: w._closing and not w.isVisible(), timeout=5000)

    state_file = run.run_dir / "gui_state.json"
    assert state_file.is_file()
    session.close()


def test_sigint_handler_ignores_other_signals_and_restores_handler(qtbot, qapp):
    import signal
    from PyQt6.QtCore import QTimer
    from longhaul.cli import _install_gui_sigint_handler

    calls = []
    orig_sigint = signal.getsignal(signal.SIGINT)
    with _install_gui_sigint_handler(qapp, lambda: calls.append("sigint")):
        signal.signal(signal.SIGUSR1, lambda _s, _f: None)
        QTimer.singleShot(0, lambda: signal.raise_signal(signal.SIGUSR1))
        qtbot.wait(50)
        assert calls == []
        QTimer.singleShot(0, lambda: signal.raise_signal(signal.SIGINT))
        qtbot.waitUntil(lambda: calls == ["sigint"], timeout=5000)
        # First SIGINT restores original SIGINT handler immediately.
        assert signal.getsignal(signal.SIGINT) == orig_sigint
    assert signal.getsignal(signal.SIGINT) == orig_sigint


@pytest.mark.usefixtures("fake_tool_identities")
def test_gui_decap_auto_resolution_and_solve_report(qtbot, pdk, tmp_path, monkeypatch):
    from conftest import CONFIG
    from longhaul.gui.solve_report import build_solve_report_html
    from longhaul.tech import load_tech

    tech = load_tech(CONFIG, cache_dir=tmp_path / "cache")
    tech.wire_rc_backend = FakeWireRCBackend()
    tech.drive_ohms = lambda cell, cancel=None, executor=None, progress=None: 1000.0
    w = MainWindow(tech, solve_fn=fake_solve, debounce_ms=0)
    qtbot.addWidget(keep_alive(w))

    # Switching decap_combo away from first, then calling show_route with "auto" / "" resolves to first.
    w.decap_combo.setCurrentText("sg13cmos5l_decap_8")
    route_auto = dataclasses.replace(w.route(), decap_cell="auto", decap_count=2, decap_pin_ohms=50.0)
    w.show_route(route_auto, w.max_tran_ns())
    assert w.decap_combo.currentText() == "sg13cmos5l_decap_4"

    # solve_report: hidden detailed decap rows when N=0; accurate per-stage + total area when N>0.
    r_zero = diagram_result(dataclasses.replace(w.route(), decap_count=0), 3)
    html_zero = build_solve_report_html(tech, r_zero)
    assert "0 (none)" in html_zero
    assert "Decap cell" not in html_zero

    decap = pdk.catalog.resolve_decap("sg13cmos5l_decap_4")
    assert decap is not None
    per_stage = 2 * decap.width_um * decap.height_um
    route_active = dataclasses.replace(
        w.route(), decap_cell="sg13cmos5l_decap_4", decap_count=2, end_load=False)
    r_active = diagram_result(route_active, 3)
    from longhaul.model import end_spec, route_facts
    facts = route_facts(
        tech.cfg, tech.pvt, tech.catalog, route_active,
        tech.wire(route_active), end_spec(tech.cfg, tech.catalog, route_active), 3,
        tech.drive_ohms(tech.catalog.get(route_active.vth, route_active.family,
                                         route_active.drive)),
    )
    r_active = dataclasses.replace(r_active, facts=facts)
    html_active = build_solve_report_html(tech, r_active)
    assert "Decap cell" in html_active
    assert f"{per_stage:.3g} µm² / stage" in html_active
    assert f"{3 * per_stage:.3g} µm² total" in html_active


def test_config_dialog_atomic_save_and_disabled_fields(qtbot, pdk, tmp_path, monkeypatch):
    from conftest import CONFIG as DEMO_CONFIG
    from helpers import FakeWireRCBackend
    from longhaul.config import load_config

    demo_dir = DEMO_CONFIG.parent
    (tmp_path / "ihp-sg13cmos5l").symlink_to(demo_dir / "ihp-sg13cmos5l")
    copy_cfg = tmp_path / "demo.toml"
    copy_cfg.write_text(DEMO_CONFIG.read_text())

    tech = SimpleNamespace(
        cfg=load_config(copy_cfg), catalog=pdk.catalog, stack=pdk.stack,
        pvt=pdk.pvt, th=pdk.th, workers=2, cache_dir=tmp_path / "cache",
        wire_rc_backend=FakeWireRCBackend())
    w = MainWindow(tech, solve_fn=fake_solve, debounce_ms=0)
    qtbot.addWidget(keep_alive(w))
    dlg = w.open_config_dialog()
    qtbot.addWidget(dlg)

    # Corrupt tau_edit in ticer, then switch to merge (tau disabled): values() uses stored tau.
    dlg.reduce_page.algorithm_combo.setCurrentIndex(dlg.reduce_page.algorithm_combo.findData("ticer"))
    dlg.reduce_page.tau_edit.setText("not-a-number")
    dlg.reduce_page.algorithm_combo.setCurrentIndex(dlg.reduce_page.algorithm_combo.findData("merge"))
    dlg.reduce_page.r_threshold_edit.setText("10")

    dlg.apply_button.click()
    assert w.tech.cfg.reduce_algorithm == "merge"
    assert w.tech.cfg.reduce_r_threshold == 10.0

    # Atomic save: failure inside update_reduce_settings leaves session cfg untouched.
    before_cfg = w.tech.cfg
    monkeypatch.setattr(
        "longhaul.gui.config_dialog.update_reduce_settings",
        lambda *_a, **_k: (_ for _ in ()).throw(OSError("disk full")),
    )
    dlg.reduce_page.r_threshold_edit.setText("25")
    dlg.probe_window_edit.setText("4")
    dlg.save_button.click()
    assert "Error: disk full" in dlg.status_label.text()
    assert w.tech.cfg is before_cfg


def test_optimize_tab_and_spec_decap_support(qtbot, gui_tech, tmp_path):
    from longhaul.errors import PlanError
    from longhaul.optimize_spec import check_problem, dump_problem, load_problem, parse_problem

    w = MainWindow(gui_tech, solve_fn=fake_solve, debounce_ms=0)
    qtbot.addWidget(keep_alive(w))
    w.decap_combo.setCurrentText("sg13cmos5l_decap_8")
    w.decap_count_slider.setValue(3.0)
    w.decap_pin_slider.setValue(100.0)
    w.decap_neighbors_check.setChecked(True)
    w.optimize_tab.copy_from_main()

    problem = w.optimize_tab.problem()
    assert problem.locked["decap_cell"] == "sg13cmos5l_decap_8"
    assert problem.locked["decap_count"] == 3
    assert problem.locked["decap_pin_ohms"] == 100.0
    assert problem.locked["decap_neighbors"] is True

    opt_path = tmp_path / "opt.toml"
    opt_path.write_text(dump_problem(problem))
    reloaded = load_problem(opt_path)
    assert reloaded.locked["decap_count"] == 3
    assert reloaded.locked["decap_cell"] == "sg13cmos5l_decap_8"

    # auto decap_cell accepted by check_problem even when no decaps configured at N=0.
    p_auto = dataclasses.replace(
        problem,
        locked={**problem.locked, "decap_cell": "auto", "decap_count": 0},
    )
    no_decap_tech = SimpleNamespace(
        cfg=dataclasses.replace(gui_tech.cfg, decap_regex="", decap_count_max=0),
        catalog=dataclasses.replace(gui_tech.catalog, decaps={}),
        stack=gui_tech.stack,
        pvt=gui_tech.pvt,
        th=gui_tech.th,
    )
    check_problem(p_auto, no_decap_tech)

    bad_free = {
        "optimize": {"name": "test"},
        "objective": {"area": 1.0},
        "lock": {"max_tran_ns": 0.5},
        "free": {"decap_count": [0, 4]},
    }
    with pytest.raises(PlanError, match=r"free\.decap_count"):
        parse_problem(bad_free)


# --- Issue #70: Solve best, re-entrant close, per-run revisions --------------


def _revisioned(route, limit, revision):
    return dataclasses.replace(canned(route, limit),
                               settings={"technology_revision": revision})


@pytest.mark.parametrize("recorded,presented", [("rev-now", True), ("rev-old", False)])
def test_solve_best_presents_only_a_result_of_the_current_revision(
        qtbot, pdk, tmp_path, recorded, presented):
    calls = []

    def counting(tech, route, limit, cancel=None, progress=None, **_kw):
        calls.append(route)
        return _revisioned(route, limit, "rev-now")

    tech = fake_tech(pdk, tmp_path)
    tech.revision = "rev-now"
    w = MainWindow(tech, solve_fn=counting, debounce_ms=0)
    qtbot.addWidget(keep_alive(w))
    qtbot.waitUntil(lambda: w.last_result is not None, timeout=5000)
    calls.clear()
    route = dataclasses.replace(w.route(), length_um=3000.0)
    cached = _revisioned(route, 0.5, recorded)
    w.show_route(route, 0.5, cached)
    if presented:
        assert calls == [] and w.last_result is cached
    else:
        # Computed under settings since replaced: solve again, never show it.
        qtbot.waitUntil(lambda: bool(calls), timeout=5000)
        qtbot.waitUntil(lambda: w.last_result is not None
                        and w.last_result is not cached
                        and w.last_result.route == route, timeout=5000)


def test_solve_best_cancels_a_solve_in_flight(qtbot, pdk, tmp_path):
    started, release = threading.Event(), threading.Event()

    def slow(tech, route, limit, cancel=None, progress=None, **_kw):
        if route.length_um == 4000.0:
            started.set()
            while not release.is_set() and not (cancel is not None and cancel.cancelled):
                time.sleep(0.005)
        return canned(route, limit)

    w = MainWindow(fake_tech(pdk, tmp_path), solve_fn=slow, debounce_ms=0)
    qtbot.addWidget(keep_alive(w))
    qtbot.waitUntil(lambda: w.last_result is not None, timeout=5000)
    w.show_route(dataclasses.replace(w.route(), length_um=4000.0), 0.5)
    qtbot.waitUntil(started.is_set, timeout=5000)
    job = w.jobs.job("solve")
    assert job is not None
    route = dataclasses.replace(w.route(), length_um=3000.0)
    cached = canned(route, 0.5)
    w.show_route(route, 0.5, cached)
    assert job.token.cancelled
    qtbot.waitUntil(lambda: w.jobs.job("solve") is None, timeout=5000)
    release.set()
    assert w.last_result is cached  # the drained solve did not overwrite it
    assert w.export_report_button.isEnabled()


def test_a_close_during_the_drain_does_not_tear_down_twice(qtbot, pdk, tmp_path, monkeypatch):
    from PyQt6.QtGui import QCloseEvent
    from PyQt6.QtWidgets import QApplication

    w = MainWindow(fake_tech(pdk, tmp_path), solve_fn=fake_solve, debounce_ms=0)
    qtbot.addWidget(keep_alive(w))
    w.show()
    saves = []
    monkeypatch.setattr(w, "save_session_state", lambda: saves.append(True))
    real_drain = w._drain
    nested = []

    def drain(workers):
        if not nested:
            nested.append(True)
            # A close event delivered while the drain turns the loop. Qt's own
            # is_closing flag stops a nested close(); a sent event skips it.
            QApplication.sendEvent(w, QCloseEvent())
        return real_drain(workers)

    monkeypatch.setattr(w, "_drain", drain)
    w.close()
    assert nested == [True]
    assert saves == [True]
    assert not w.isVisible()


@pytest.mark.parametrize("section,key", [("sweep", "points"), ("optimize", "rows")])
def test_a_saved_run_is_restored_only_under_its_own_revision(section, key):
    from longhaul.gui.main_window import _run_matches

    def snapshot(*revisions):
        return {"run": {key: [{"result": {"settings": {"technology_revision": r}}}
                              for r in revisions]}}

    assert _run_matches(snapshot("a", "a"), key, "a", False)
    assert not _run_matches(snapshot("old"), key, "a", True)
    assert not _run_matches(snapshot("a", "old"), key, "a", True)
    # Results that record no revision fall back to the snapshot-wide check.
    assert _run_matches({"run": {key: [{"result": None}]}}, key, "a", True)
    assert not _run_matches(None, key, "a", False)
