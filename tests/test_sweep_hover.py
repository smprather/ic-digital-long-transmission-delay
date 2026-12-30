"""Hover readout tests for Sweep matplotlib plots (grid tiles and enlarged dialogs)."""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

import pytest
from helpers import canned_result, fake_tech, keep_alive
from helpers import route as make_route
from matplotlib.transforms import blended_transform_factory

from longhaul.gui import format as gui_format
from longhaul.gui.main_window import MainWindow
from longhaul.gui.sweep_hover import (
    SweepPlotHover,
    format_x_value,
    plotted_points,
    sweep_hover_html,
)
from longhaul.model import track_geometry
from longhaul.sweep import Point, PointResult, SweepPlan, plan_sweep
from longhaul.sweep_spec import Axis, HoverSpec, SweepSpec, dump_sweep, parse_sweep


def _make_plan(pdk, *, group_by: tuple[Axis, ...] = ()) -> SweepPlan:
    fixed = {
        "vth": "std",
        "family": "buf",
        "drive": 4,
        "layer": "Metal4",
        "below_layer": "Metal3",
        "above_layer": "TopMetal1",
        "width_factor": 1.0,
        "spacing_factor": 1.0,
        "via_cuts": 1,
        "supply_pin_ohms": 50.0,
        "max_tran_ns": 0.4,
    }
    for ax in group_by:
        fixed.pop(ax.param, None)
    spec = SweepSpec(
        name="hover-test",
        x=Axis("length_um", values=(1000.0, 2000.0, 3000.0)),
        group_by=group_by,
        fixed=fixed,
        outputs=("delay_late_s", "n_stages"),
        max_points=100,
        below="one_below",
        above="one_above",
    )
    return plan_sweep(spec, pdk.cfg, pdk.catalog, pdk.stack, pdk.th)


def _met_point(pdk, plan: SweepPlan, pt: Point, *, delay_ns: float = 0.5,
               n_stages: int = 3, polarity_fix: str | None = None) -> PointResult:
    r = make_route(pdk, length_um=float(pt.x))
    res = canned_result(r, 0.4)
    assert res.probe is not None
    probe = replace(
        res.probe,
        n_stages=n_stages,
        stage_length_um=float(pt.x) / n_stages,
        delay_rise_s=delay_ns * 1e-9,
        delay_fall_s=delay_ns * 1e-9,
        tran_rise_s=(0.25e-9,) * n_stages,
        tran_fall_s=(0.25e-9,) * n_stages,
    )
    res = replace(
        res,
        n_stages=n_stages,
        probe=probe,
        geometry=track_geometry(pdk.stack, r),
        polarity_fix=polarity_fix,
    )
    return PointResult(route=r, point=pt, result=res)


def _marker_px(hover: SweepPlotHover, index: int = 0) -> tuple[float, float]:
    ax = hover._ax
    assert ax is not None
    item = hover._points[index]
    if item.y_data is None:
        bottom = blended_transform_factory(ax.transData, ax.transAxes)
        px, py = bottom.transform((item.x_data, 0.0))
    else:
        px, py = ax.transData.transform((item.x_data, item.y_data))
    return float(px), float(py)


def _plan_points(plan: SweepPlan) -> list[Point]:
    return [pt for r in plan.routes for pt in r.points]


def test_plotted_points_includes_met_cannot_meet_failed_and_skips_cancelled(pdk):
    plan = _make_plan(pdk)
    p0, p1, p2 = _plan_points(plan)[:3]
    r0 = make_route(pdk, length_um=1000.0)
    pts = [
        _met_point(pdk, plan, p0, delay_ns=0.4, n_stages=2),
        PointResult(
            route=r0, point=p1,
            result=replace(canned_result(r0, 0.4, status="cannot_meet"),
                           best_n=6, best_worst_tran_s=0.45e-9),
        ),
        PointResult(route=r0, point=p2, result=None, error="ngspice crashed"),
        PointResult(
            route=r0, point=p0,
            result=canned_result(r0, 0.4, status="cancelled"),
        ),
    ]
    items = plotted_points(plan, pts, "delay_late_s")
    assert [it.status for it in items] == ["met", "cannot_meet", "failed"]
    assert items[0].y_data is not None
    assert items[1].y_data is None and items[2].y_data is None


def test_hover_html_single_met_cannot_meet_failed_and_stacked(pdk):
    plan = _make_plan(pdk, group_by=(Axis("drive", values=(4, 8)),))
    all_pts = _plan_points(plan)
    c0_pts = [pt for pt in all_pts if pt.curve == plan.curves[0]]
    c1_pts = [pt for pt in all_pts if pt.curve == plan.curves[1]]
    pts = [
        _met_point(pdk, plan, c0_pts[0], delay_ns=0.5, n_stages=3, polarity_fix="even"),
        _met_point(pdk, plan, c1_pts[0], delay_ns=0.5, n_stages=3),
    ]
    items = plotted_points(plan, pts, "delay_late_s")

    # Single met point in Auto mode: shows curve header, all swept params, and all plotted metrics.
    old_units = gui_format.current_units()
    try:
        gui_format.set_units(time="ps", length="um")
        single = sweep_hover_html(
            plan, "delay_late_s", [items[0]],
            hover_spec=HoverSpec(auto=True),
            plotted_metrics=("delay_late_s", "n_stages", "tracks_per_bit"),
        )
        assert "drive=4" in single
        assert "1000 µm" in single
        assert "Drive" in single
        assert "500 ps" in single
        assert "3 (even)" in single
        assert single.count("Late variation delay") == 1
        assert "Tracks / bit" in single
        # Non-plotted metrics are omitted in Auto mode.
        assert "Energy / cycle" not in single

        # Custom mode shows only the selected parameters and metrics.
        custom = sweep_hover_html(
            plan, "delay_late_s", [items[0]],
            hover_spec=HoverSpec(
                auto=False,
                params=("length_um", "layer"),
                metrics=("delay_late_s", "worst_tran_s"),
            ),
            plotted_metrics=("delay_late_s", "n_stages"),
        )
        assert "Routing layer" in custom and "Metal4" in custom
        assert "Worst transition" in custom
        assert "Stages" not in custom

        # Switching global units immediately changes the hover readout.
        gui_format.set_units(time="ns", length="mm")
        in_ns = sweep_hover_html(
            plan, "delay_late_s", [items[0]],
            hover_spec=HoverSpec(auto=True),
            plotted_metrics=("delay_late_s", "n_stages"),
        )
        assert "1 mm" in in_ns
        assert "0.500 ns" in in_ns
    finally:
        gui_format.set_units(time=old_units.time, length=old_units.length)

    # Stacked points: shared X header + both curves listed.
    stacked = sweep_hover_html(plan, "delay_late_s", items)
    assert "drive=4" in stacked and "drive=8" in stacked

    # Cannot-meet point: reports status and best transition.
    r = make_route(pdk, length_um=2000.0)
    cm = PointResult(
        route=r, point=c0_pts[1],
        result=replace(canned_result(r, 0.4, status="cannot_meet"),
                       best_n=6, best_worst_tran_s=0.45e-9),
    )
    cm_item = plotted_points(plan, [cm], "delay_late_s")[0]
    cm_html = sweep_hover_html(plan, "delay_late_s", [cm_item])
    assert "cannot meet limit" in cm_html
    assert "N=6" in cm_html

    # Failed point: reports status and HTML-escaped error.
    failed = PointResult(route=r, point=c0_pts[2], result=None, error="bad <deck>")
    f_item = plotted_points(plan, [failed], "delay_late_s")[0]
    f_html = sweep_hover_html(plan, "delay_late_s", [f_item])
    assert "failed" in f_html
    assert "bad &lt;deck&gt;" in f_html


def test_format_x_value_covers_sweep_parameter_types():
    old = gui_format.current_units()
    try:
        gui_format.set_units(time="ns", length="um")
        assert format_x_value("length_um", 2500.0) == "2500 µm"
        assert format_x_value("max_tran_ns", 0.4) == "0.4 ns"
        assert format_x_value("width_factor", 2.0) == "2.0 × min"
        assert format_x_value("shielded", True) == "yes"
        assert format_x_value("shielded", False) == "no"
        assert format_x_value("supply_pin_ohms", 50.0) == "50 Ω"
        assert format_x_value("vdd_boost_pct", 5.0) == "+5 %"
        assert format_x_value("sigma", 3.0) == "3 σ"
    finally:
        gui_format.set_units(time=old.time, length=old.length)


def test_sweep_tab_grid_and_enlarged_plot_hover(qtbot, pdk, tmp_path):
    def fake_solve(_tech, route, limit, **_kw):
        delay_s = 0.25e-9 * (route.length_um / 1000.0)
        n = max(1, round(route.length_um / 1000.0))
        res = canned_result(route, limit)
        assert res.probe is not None
        probe = replace(
            res.probe, n_stages=n, stage_length_um=route.length_um / n,
            delay_rise_s=delay_s, delay_fall_s=delay_s,
            tran_rise_s=(0.2e-9,) * n, tran_fall_s=(0.2e-9,) * n,
        )
        return replace(
            res, n_stages=n, probe=probe,
            geometry=track_geometry(pdk.stack, route),
        )

    w = MainWindow(fake_tech(pdk, tmp_path), solve_fn=fake_solve, debounce_ms=0)
    qtbot.addWidget(keep_alive(w))
    w.resize(1200, 760)
    w.main_tabs.setCurrentWidget(w.sweep_tab)
    w.show()
    qtbot.waitExposed(w)

    tab = w.sweep_tab
    spec = SweepSpec(
        name="hover-gui",
        x=Axis("length_um", values=(1000.0, 2000.0, 3000.0)),
        group_by=(),
        fixed={k: v for k, v in tab.fixed_values().items() if k != "length_um"},
        outputs=("delay_late_s", "n_stages"),
        max_points=100,
        below="one_below",
        above="one_above",
    )
    tab.set_spec(spec)
    tab.run_button.click()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    qtbot.waitUntil(lambda: "delay_late_s" in tab._painted_names, timeout=5000)

    canvas = tab.plot_canvases["delay_late_s"]
    canvas.draw()
    hover = tab._plot_hovers["delay_late_s"]
    assert len(hover._points) == 3

    # Moving onto the middle marker shows the hover card with its X & Y values.
    px, py = _marker_px(hover, 1)
    hover._on_motion(SimpleNamespace(x=px, y=py, button=None))
    assert tab._hover_card.isVisible()
    assert len(hover.hovered_points()) == 1
    assert hover.hovered_points()[0].point.point.x == pytest.approx(2000.0)
    card_text = tab._hover_card.text()
    assert "2000" in card_text or "2 mm" in card_text
    assert "Stages" in card_text

    # Moving far away hides the hover card.
    hover._on_motion(SimpleNamespace(x=0.0, y=0.0, button=None))
    assert not tab._hover_card.isVisible()
    assert hover.hovered_points() == ()

    # Leaving the figure hides an active card.
    hover._on_motion(SimpleNamespace(x=px, y=py, button=None))
    assert tab._hover_card.isVisible()
    hover._on_leave()
    assert not tab._hover_card.isVisible()

    # Switching hover to a second plot is not clobbered by a leave from the first.
    canvas2 = tab.plot_canvases["n_stages"]
    canvas2.draw()
    hover2 = tab._plot_hovers["n_stages"]
    px2, py2 = _marker_px(hover2, 0)
    hover._on_motion(SimpleNamespace(x=px, y=py, button=None))
    hover2._on_motion(SimpleNamespace(x=px2, y=py2, button=None))
    hover._on_leave()
    assert tab._hover_card.isVisible()
    assert tab._hover_card._owner is hover2
    hover2._on_leave()
    assert not tab._hover_card.isVisible()

    # Enlarged dialog also supports hover independently.
    dialog = tab.enlarge("delay_late_s")
    qtbot.waitUntil(lambda: len(dialog._sweep_hover._points) == 3, timeout=5000)
    dhover = dialog._sweep_hover
    dhover.canvas.draw()
    dpx, dpy = _marker_px(dhover, 2)
    dhover._on_motion(SimpleNamespace(x=dpx, y=dpy, button=None))
    assert dhover.card.isVisible()
    assert dhover.hovered_points()[0].point.point.x == pytest.approx(3000.0)
    dialog.close()


def test_sweep_section_headings_use_heading_role(qtbot, pdk, tmp_path):
    from longhaul.gui.widgets import SectionHeading

    w = MainWindow(fake_tech(pdk, tmp_path), solve_fn=lambda _t, r, lim, **_kw: canned_result(r, lim),
                   debounce_ms=0)
    qtbot.addWidget(keep_alive(w))
    headings = {h.text(): h for h in w.sweep_tab.findChildren(SectionHeading)}
    for expected in ("Primary Axis", "While Layer Varies", "Metrics to Plot",
                     "Neighbor Routes", "Parameters and Values"):
        assert expected in headings
        assert headings[expected].title_label.property("role") == "heading"


def test_metrics_to_plot_and_checklists_toggle_on_row_click(qtbot, pdk, tmp_path):
    from PyQt6.QtCore import QPoint, Qt

    from longhaul.gui.filter_popup import DiscretePopup
    from longhaul.gui.widgets import CheckListWidget

    w = MainWindow(fake_tech(pdk, tmp_path),
                   solve_fn=lambda _t, r, lim, **_kw: canned_result(r, lim),
                   debounce_ms=0)
    qtbot.addWidget(keep_alive(w))
    w.resize(1100, 720)
    w.main_tabs.setCurrentWidget(w.sweep_tab)
    w.show()
    qtbot.waitExposed(w)

    outputs_list = w.sweep_tab.outputs_list
    assert isinstance(outputs_list, CheckListWidget)
    assert isinstance(w.sweep_tab._x.choices, CheckListWidget)
    assert isinstance(w.optimize_tab.knobs["layer"].choices, CheckListWidget)

    # Pick an initially unchecked metric row.
    row_idx = next(
        i for i in range(outputs_list.count())
        if outputs_list.item(i).checkState() == Qt.CheckState.Unchecked
    )
    item = outputs_list.item(row_idx)
    rect = outputs_list.visualItemRect(item)

    # Clicking the label text (well right of the checkbox) toggles ON, then OFF.
    label_pos = QPoint(rect.left() + max(40, rect.width() // 2), rect.center().y())
    qtbot.mouseClick(outputs_list.viewport(), Qt.MouseButton.LeftButton, pos=label_pos)
    assert item.checkState() == Qt.CheckState.Checked
    qtbot.mouseClick(outputs_list.viewport(), Qt.MouseButton.LeftButton, pos=label_pos)
    assert item.checkState() == Qt.CheckState.Unchecked

    # Clicking directly on the checkbox indicator toggles ONCE (never double-toggles).
    box_pos = QPoint(rect.left() + 8, rect.center().y())
    qtbot.mouseClick(outputs_list.viewport(), Qt.MouseButton.LeftButton, pos=box_pos)
    assert item.checkState() == Qt.CheckState.Checked
    qtbot.mouseClick(outputs_list.viewport(), Qt.MouseButton.LeftButton, pos=box_pos)
    assert item.checkState() == Qt.CheckState.Unchecked

    # Pressing on one row and releasing on another cancels the toggle.
    other_idx = (row_idx + 1) % outputs_list.count()
    other_item = outputs_list.item(other_idx)
    other_before = other_item.checkState()
    other_rect = outputs_list.visualItemRect(other_item)
    qtbot.mousePress(outputs_list.viewport(), Qt.MouseButton.LeftButton, pos=label_pos)
    qtbot.mouseRelease(outputs_list.viewport(), Qt.MouseButton.LeftButton,
                       pos=other_rect.center())
    assert item.checkState() == Qt.CheckState.Unchecked
    assert other_item.checkState() == other_before

    # Discrete filter popup also uses CheckListWidget.
    popup = DiscretePopup("Layer", [("Metal3", 2), ("Metal4", 3)], frozenset(), w)
    qtbot.addWidget(popup)
    assert isinstance(popup.list, CheckListWidget)


def test_hover_spec_round_trips_in_sweep_toml_and_omits_when_auto(pdk):
    import tomllib

    base = _make_plan(pdk).spec
    # Default Auto omits [hover] from the dumped TOML.
    auto_text = dump_sweep(base)
    assert "[hover]" not in auto_text
    assert parse_sweep(tomllib.loads(auto_text)).hover == HoverSpec(auto=True)

    # Custom selection writes [hover] and round-trips losslessly.
    custom = replace(
        base,
        hover=HoverSpec(
            auto=False,
            params=("length_um", "drive"),
            metrics=("delay_late_s", "n_stages", "tracks_per_bit"),
        ),
    )
    custom_text = dump_sweep(custom)
    assert "[hover]" in custom_text and "auto = false" in custom_text
    loaded = parse_sweep(tomllib.loads(custom_text))
    assert loaded.hover == custom.hover


def test_sweep_hover_dialog_auto_custom_match_and_save_round_trip(qtbot, pdk, tmp_path):
    from PyQt6.QtCore import Qt

    w = MainWindow(fake_tech(pdk, tmp_path),
                   solve_fn=lambda _t, r, lim, **_kw: canned_result(r, lim),
                   debounce_ms=0)
    qtbot.addWidget(keep_alive(w))
    tab = w.sweep_tab
    w.main_tabs.setCurrentWidget(tab)
    assert tab.hover_data_button.text() == "Hover data…"
    assert tab.hover_spec() == HoverSpec(auto=True)

    # Build dialog in Auto mode: lists show live Auto selection and are disabled.
    dialog = tab.build_hover_dialog()
    qtbot.addWidget(dialog)
    assert dialog.auto_check.isChecked()
    assert not dialog.params_list.isEnabled()
    assert not dialog.metrics_list.isEnabled()
    assert not dialog.match_button.isEnabled()

    # Unchecking Auto unlocks lists pre-populated from the current sweep.
    dialog.auto_check.setChecked(False)
    assert dialog.params_list.isEnabled()
    assert dialog.metrics_list.isEnabled()
    assert dialog.match_button.isEnabled()
    initial_custom = dialog.hover_spec()
    assert not initial_custom.auto
    assert tab._x_param() in initial_custom.params
    assert initial_custom.metrics == tab.chosen_metrics()

    # Toggle an extra metric and verify hover_spec() reflects it.
    for i in range(dialog.metrics_list.count()):
        item = dialog.metrics_list.item(i)
        if item.data(Qt.ItemDataRole.UserRole) == "tracks_per_bit":
            item.setCheckState(Qt.CheckState.Checked)
            break
    edited = dialog.hover_spec()
    assert "tracks_per_bit" in edited.metrics

    # "Match current sweep" resets custom ticks back to the sweep's auto selection.
    dialog.match_button.click()
    assert dialog.hover_spec().metrics == tab.chosen_metrics()

    # Re-apply custom selection to tab and verify TOML save/load round-trip.
    tab.set_hover_spec(edited)
    path = tmp_path / "custom-hover.toml"
    tab.save_to(path)
    assert "[hover]" in path.read_text()

    tab.set_hover_spec(HoverSpec(auto=True))
    assert tab.hover_spec().auto
    tab.load_from(path)
    assert tab.hover_spec() == edited



