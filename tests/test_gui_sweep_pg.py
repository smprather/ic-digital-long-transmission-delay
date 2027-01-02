from dataclasses import replace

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
