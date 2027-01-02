from dataclasses import replace

import pytest
from helpers import canned
from helpers import route as make_route
from PyQt6.QtCore import QPointF

from longhaul.gui.sweep_hover import SweepHoverCard
from longhaul.gui.sweep_pg import (
    SweepEnlargeDialog,
    SweepLegendWidget,
    SweepPanelPlot,
    point_key,
)
from longhaul.sweep import Point, PointResult, SweepPlan
from longhaul.sweep_spec import Axis, SweepSpec


def _plan_and_points(pdk):
    r1 = make_route(pdk, length_um=1000.0, drive=1)
    r2 = make_route(pdk, length_um=2000.0, drive=1)
    r3 = make_route(pdk, length_um=3000.0, drive=1)
    spec = SweepSpec(
        name="pg-test",
        x=Axis("length_um", values=(1000.0, 2000.0, 3000.0)),
        group_by=(),
        fixed={},
        outputs=("delay_worst_s", "n_stages"),
        max_points=10,
        below="one_below",
        above="one_above",
    )
    plan = SweepPlan(spec=spec, x_param="length_um", x_values=(1000.0, 2000.0, 3000.0),
                     curves=((),), routes=(), skipped=())
    p1 = PointResult(
        route=r1,
        point=Point(max_tran_ns=0.5, x=1000.0, curve=()),
        result=replace(canned(r1, 0.5, "met"), n_stages=2),
    )
    p2 = PointResult(
        route=r2,
        point=Point(max_tran_ns=0.5, x=2000.0, curve=()),
        result=None,
        error="ngspice failed",
    )
    p3 = PointResult(
        route=r3,
        point=Point(max_tran_ns=0.5, x=3000.0, curve=()),
        result=canned(r3, 0.5, "cannot_meet"),
    )
    return plan, [p1, p2, p3]


def test_sweep_panel_plot_renders_met_failed_cannot_meet_and_selection(qtbot, pdk):
    plan, pts = _plan_and_points(pdk)
    card = SweepHoverCard(None)
    qtbot.addWidget(card)
    panel = SweepPanelPlot("delay_worst_s", card)
    qtbot.addWidget(panel)
    panel.resize(480, 320)
    panel.show()

    panel.set_data(plan, pts)
    assert panel.has_data() is True
    assert len(panel._plotted) == 3

    # Selection ring appears on both met and bottom-pinned failed/cannot_meet points.
    panel.set_selected_key(point_key(pts[0]))
    assert len(panel._selection_ring.getData()[0]) == 1

    panel.set_selected_key(point_key(pts[1]))
    assert len(panel._selection_ring.getData()[0]) == 1

    panel.set_selected_key(None)
    assert len(panel._selection_ring.getData()[0]) == 0

    # Hit test finds the met marker at its exact scene position.
    scene_pos = panel._marker_scene_pos(panel._plotted[0])
    hits = panel.hit_test(scene_pos)
    assert hits and panel._plotted[hits[0]].point == pts[0]

    # Empty space misses.
    assert panel.hit_test(QPointF(-9999.0, -9999.0)) == ()


def test_sweep_panel_plot_integer_stages_and_legend(qtbot, pdk):
    plan, pts = _plan_and_points(pdk)
    card = SweepHoverCard(None)
    qtbot.addWidget(card)
    panel = SweepPanelPlot("n_stages", card)
    qtbot.addWidget(panel)
    panel.set_data(plan, pts)
    assert panel._is_integer is True
    assert panel.has_data() is True

    legend = SweepLegendWidget()
    qtbot.addWidget(legend)
    legend.set_entries(plan, pts)
    assert len(legend._items) >= 3  # curve + cannot meet + failed

    dlg = SweepEnlargeDialog("delay_worst_s", card)
    qtbot.addWidget(dlg)
    dlg.set_data(plan, pts)
    dlg.set_selected_key(point_key(pts[2]))
    assert len(dlg.panel._selection_ring.getData()[0]) == 1


def test_single_curve_legend_depends_on_markers_in_both_views(qtbot, pdk):
    plan, pts = _plan_and_points(pdk)
    card = SweepHoverCard(None)
    qtbot.addWidget(card)
    grid = SweepLegendWidget()
    qtbot.addWidget(grid)
    dialog = SweepEnlargeDialog("n_stages", card)
    qtbot.addWidget(dialog)
    met = pts[0]
    for point, expected in [(met, False), (pts[1], True), (pts[2], True),
                            (replace(met, result=replace(met.result, polarity_fix="even")), True),
                            (replace(met, result=replace(met.result, polarity_fix="restorer")), True)]:
        grid.set_entries(plan, [point])
        dialog.set_data(plan, [point])
        assert grid.isHidden() is not expected
        assert dialog.legend.isHidden() is not expected
    two = replace(plan, curves=((), (("drive", 2),)))
    grid.set_entries(two, [met])
    dialog.set_data(two, [met])
    assert not grid.isHidden()
    assert not dialog.legend.isHidden()


def test_live_view_follows_data_until_manual_zoom_and_resets_on_fit_or_new_run(qtbot, pdk):
    plan, pts = _plan_and_points(pdk)
    card = SweepHoverCard(None)
    qtbot.addWidget(card)
    panel = SweepPanelPlot("n_stages", card)
    qtbot.addWidget(panel)
    dialog = SweepEnlargeDialog("n_stages", card)
    qtbot.addWidget(dialog)
    for widget, plot in ((panel, panel), (dialog, dialog.panel)):
        view = plot._viewbox
        widget.set_data(plan, pts[:1])
        first = view.viewRange()
        widget.set_data(plan, pts[:2])
        assert view.viewRange()[0] != first[0]
        view.setRange(xRange=(0.8, 1.2), yRange=(1, 2), padding=0)
        view.sigRangeChangedManually.emit([True, True])
        manual = view.viewRange()
        widget.set_data(plan, pts)
        assert view.viewRange() == manual
        plot.fit()
        assert view.viewRange() != manual
        widget.set_data(plan, pts[:1])
        assert view.viewRange() == first
        view.setRange(xRange=(0.8, 1.2), yRange=(1, 2), padding=0)
        view.sigRangeChangedManually.emit([True, True])
        widget.set_data(replace(plan), pts[:1])
        assert view.viewRange() == first


def test_hover_maps_cursor_once_including_pinned_points(qtbot, pdk, monkeypatch):
    plan, pts = _plan_and_points(pdk)
    card = SweepHoverCard(None)
    qtbot.addWidget(card)
    panel = SweepPanelPlot("n_stages", card)
    qtbot.addWidget(panel)
    panel.show()
    panel.set_data(plan, pts)
    positions = [panel._marker_scene_pos(pp) for pp in panel._plotted]
    monkeypatch.setattr(panel._viewbox, "mapViewToScene",
                        lambda *_: pytest.fail("per-marker scene transform"))
    mapped = []
    original = panel._viewbox.mapSceneToView

    def track(pos):
        mapped.append(pos)
        return original(pos)

    monkeypatch.setattr(panel._viewbox, "mapSceneToView", track)
    for index, pos in enumerate(positions):
        assert index in panel.hit_test(pos)
        assert panel.hit_test(pos + QPointF(7, 0), radius=5) == ()
    assert len(mapped) == 2 * len(positions)
    monkeypatch.setattr(panel._viewbox, "viewPixelSize", lambda: (float("inf"), float("inf")))
    assert panel.hit_test(positions[0]) == ()


def test_remote_hover_coalesces_latest_position_and_cancels_on_leave(qtbot, monkeypatch):
    from PyQt6.QtCore import QEvent, Qt
    from PyQt6.QtGui import QMouseEvent

    monkeypatch.setattr("longhaul.gui.sweep_pg.is_remote_display", lambda: True)
    card = SweepHoverCard(None)
    qtbot.addWidget(card)
    panel = SweepPanelPlot("n_stages", card)
    qtbot.addWidget(panel)
    positions = []
    monkeypatch.setattr(panel, "_update_hover", positions.append)
    viewport = panel.plot.viewport()

    def move(x):
        pos = QPointF(x, 10)
        event = QMouseEvent(QEvent.Type.MouseMove, pos, pos, Qt.MouseButton.NoButton,
                            Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier)
        panel.eventFilter(viewport, event)

    for x in range(10):
        move(x)
    assert not positions
    qtbot.waitUntil(lambda: bool(positions), timeout=500)
    assert positions == [QPointF(9, 10)]
    move(11)
    panel.eventFilter(viewport, QEvent(QEvent.Type.Leave))
    qtbot.wait(80)
    assert positions == [QPointF(9, 10)]
