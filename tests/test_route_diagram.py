"""The enhanced Solve schematic: scene building, widget interaction, exports.

Covers `build_schematic_scene` / `draw_schematic` for every neighbor mode,
stagger offsets, stage-count extremes, default-stage selection, widget
click-to-zoom, SVG/PNG exports in both themes, the MainWindow export
button, and one golden-pixel test for the demo solve.
"""

import dataclasses
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from helpers import FakeWireRCBackend, keep_alive
from helpers import route as make_route

from longhaul.gui.main_window import MainWindow
from longhaul.gui.route_diagram import (
    DiagramCell,
    DiagramNode,
    DiagramOmission,
    DiagramSpan,
    RouteDiagramData,
    RouteDiagramWidget,
    SchematicColors,
    build_schematic_scene,
    export_schematic_png,
    export_schematic_svg,
    render_schematic_image,
)
from longhaul.sides import SideRoutes

GOLDEN = Path(__file__).parent / "golden" / "schematic_demo.png"
CELL = "sg13cmos5l_buf_4"


# ---------------------------------------------------------------------------
# builders
# ---------------------------------------------------------------------------

def _parts(n, end_kind, *, end_cell_name=None, end_fanout=1, inverting=False):
    parts = [DiagramNode("A", "Input"), DiagramSpan("terminal")]
    for stage in range(1, n + 1):
        parts.append(DiagramCell(CELL, inverting, f"Stage {stage}", "stage", stage))
        parts.append(DiagramSpan("route", "Metal4", 500.0,
                                 labelled=(stage == n)))
    if end_kind == "restorer":
        parts.append(DiagramCell(end_cell_name or CELL, inverting, "Restorer",
                                 "restorer"))
        parts.append(DiagramSpan("terminal"))
        parts.append(DiagramNode("B", "Delay target"))
        parts.append(DiagramSpan("terminal"))
        parts.append(DiagramCell(end_cell_name or CELL, inverting,
                                 f"Fanout × {end_fanout}", "fanout",
                                 fanout=end_fanout))
    elif end_kind == "end_load":
        parts.append(DiagramNode("B", "Delay target"))
        parts.append(DiagramSpan("terminal"))
        parts.append(DiagramCell(end_cell_name or CELL, inverting, "End load",
                                 "end_load"))
    else:
        parts.append(DiagramNode("B", "Delay target"))
    # The labelled span is the last route span before B (as from_result marks).
    if end_kind != "open":
        last_route = max(i for i, p in enumerate(parts)
                         if isinstance(p, DiagramSpan) and p.kind == "route")
        parts[last_route] = dataclasses.replace(parts[last_route], labelled=True)
    return tuple(parts)


def make_data(n=3, *, mode="opposite", shielded=False, stagger=0.0, end_kind="open",
              end_cell_name=None, end_cell_inverting=False, end_fanout=1,
              inverting=False, stage_length_um=500.0, default_stage=1,
              delays=(), irs=(), cc_side_stage_f=20e-15):
    return RouteDiagramData(
        parts=_parts(n, end_kind, end_cell_name=end_cell_name,
                     end_fanout=end_fanout, inverting=inverting),
        n_stages=n, end_kind=end_kind,
        route_length_um=stage_length_um * n,
        title=f"{stage_length_um * n:g} µm route",
        subtitle=f"{n} stage" + ("s" if n != 1 else ""),
        facts=("Metal4 · 500 µm / span",), notes=(),
        aria_label="test schematic",
        layer="Metal4", stage_length_um=stage_length_um,
        cell_name=CELL, cell_inverting=inverting,
        end_cell_name=end_cell_name, end_cell_inverting=end_cell_inverting,
        end_fanout=end_fanout,
        sides=SideRoutes(mode=mode, stagger=stagger), shielded=shielded,
        r_stage_ohm=12.0, via_r_stage_ohm=2.0,
        via_up_ohm=1.0, via_down_ohm=1.0, via_down_end_ohm=1.0,
        via_cuts=2, pin_layer="Metal1", end_pin_layer="Metal1",
        vdd_v=1.08, supply_pin_ohms=5.0,
        cg_stage_f=40e-15,
        cg_split=(("under Metal3", 25e-15), ("over TopMetal1", 10e-15),
                  ("substrate", 5e-15)),
        cc_side_stage_f=cc_side_stage_f,
        cc_side_route_f=(cc_side_stage_f * n if cc_side_stage_f else None),
        stage_delays_s=tuple(delays), stage_ir_v=tuple(irs),
        default_stage=default_stage,
    )


def make_result(pdk, n=3, *, end_kind="end_load", end_cell=CELL, end_fanout=1,
                delays=(), irs=(), sides=None, length_um=5000.0,
                family="buf", end_load=True):
    from longhaul.probe import ProbeResult
    from longhaul.solve import SolveResult

    route = make_route(pdk, length_um=length_um, family=family, drive=4,
                       end_load=end_load)
    if sides is not None:
        route = dataclasses.replace(route, sides=sides)
    edges = n + (1 if end_kind == "restorer" else 0)
    probe = ProbeResult(
        key="k", n_stages=n, stage_length_um=length_um / n,
        delay_rise_s=1.2e-9, delay_fall_s=1.3e-9,
        tran_rise_s=tuple(0.3e-9 for _ in range(edges)),
        tran_fall_s=tuple(0.25e-9 for _ in range(edges)),
        run_dir=Path("."), seconds=0.1, ngspice_runs=2, cached=False,
        end_kind=end_kind, end_cell=end_cell, end_fanout=end_fanout,
        stage_delay_rise_s=tuple(delays), stage_delay_fall_s=tuple(delays),
        stage_ir_out_rise_v=tuple(irs), stage_ir_out_fall_v=tuple(irs))
    return SolveResult(
        route=route, max_tran_s=0.5e-9, status="met", n_stages=n, probe=probe,
        best_n=n, best_worst_tran_s=0.3e-9, probe_keys=(), simulated=1,
        cached=0, ngspice_runs=2, seconds=0.1,
        cell_count=edges, cell_area_um2=10.0, error=None)


def scene_for(data, width=1280, height=760, **kwargs):
    return build_schematic_scene(data, width, height, **kwargs)


def items(scene, kind):
    return scene.by_kind(kind)


def lane_items(scene, kind, lane, *, zoom=None):
    out = []
    for item in scene.by_kind(kind):
        meta = item.meta_dict()
        if meta.get("lane") != lane:
            continue
        if zoom is not None and bool(meta.get("zoom")) != zoom:
            continue
        out.append(item)
    return out


def glyph_directions(scene, lane, *, zoom):
    return [item.label for item in lane_items(scene, "edge_glyph", lane, zoom=zoom)]


# ---------------------------------------------------------------------------
# (1) neighbor modes: lanes, glyphs, ties, shields, outer lanes
# ---------------------------------------------------------------------------

def test_opposite_mode_has_outer_lanes_fall_glyphs_and_couplings():
    data = make_data(3, mode="opposite")
    scene = scene_for(data)

    assert scene.lanes == ("outer_left", "left", "victim", "right", "outer_right")
    # Overview glyphs: victim, both opposite neighbors, and outer secondaries (copy victim).
    assert glyph_directions(scene, "victim", zoom=False) == ["rise"]
    assert glyph_directions(scene, "left", zoom=False) == ["fall"]
    assert glyph_directions(scene, "right", zoom=False) == ["fall"]
    assert glyph_directions(scene, "outer_left", zoom=False) == ["rise"]
    assert glyph_directions(scene, "outer_right", zoom=False) == ["rise"]
    # Zoom glyphs mirror the overview directions.
    assert glyph_directions(scene, "victim", zoom=True) == ["rise"]
    assert glyph_directions(scene, "left", zoom=True) == ["fall"]

    for lane in ("left", "victim", "right", "outer_left", "outer_right"):
        repeaters = lane_items(scene, "repeater", lane, zoom=False)
        assert [r.stage for r in repeaters] == [1, 2, 3], lane
    # Only the victim's overview repeaters carry stage numbers.
    assert [r.label for r in lane_items(scene, "repeater", "victim", zoom=False)] \
        == ["1", "2", "3"]
    assert all(r.label == "" for r in lane_items(scene, "repeater", "left", zoom=False))
    # Victim lane gets hitboxes for click-to-zoom.
    assert [stage for stage, _box in scene.stage_hitboxes] == [1, 2, 3]

    # Dotted couplings on every adjacent pair; victim-touching ones are
    # "coupling", outer stubs are "outer_coupling".
    links = {(item.meta_dict()["between"], item.role)
             for item in items(scene, "coupling_link")}
    assert (("left", "victim"), "coupling") in links
    assert (("victim", "right"), "coupling") in links
    assert (("outer_left", "left"), "outer_coupling") in links
    assert (("right", "outer_right"), "outer_coupling") in links


def test_same_mode_has_rise_glyphs_everywhere():
    data = make_data(3, mode="same")
    scene = scene_for(data)

    assert "outer_left" in scene.lanes and "outer_right" in scene.lanes
    assert glyph_directions(scene, "victim", zoom=False) == ["rise"]
    assert glyph_directions(scene, "left", zoom=False) == ["rise"]
    assert glyph_directions(scene, "right", zoom=False) == ["rise"]
    assert glyph_directions(scene, "left", zoom=True) == ["rise"]
    labels = {item.meta_dict()["lane"]: item.label
              for item in items(scene, "lane_label")}
    assert labels["left"] == "left · same"


def test_static0_mode_ties_to_zero_with_no_outer_lane():
    data = make_data(3, mode="static0")
    scene = scene_for(data)

    assert scene.lanes == ("left", "victim", "right")
    labels = {item.meta_dict()["lane"]: (item.label, item.sublabel)
              for item in items(scene, "lane_label")}
    assert labels["left"][0] == "left · static0"
    assert "held 0" in labels["left"][1]
    ties = [i for i in items(scene, "static0_tie") if not i.meta_dict().get("zoom")]
    assert ties and all(t.label == "0" for t in ties)
    assert all(t.role == "static0" for t in ties)
    # Static neighbors still draw repeaters, but emit no edge glyph.
    assert lane_items(scene, "repeater", "left", zoom=False)
    assert glyph_directions(scene, "left", zoom=False) == []
    assert glyph_directions(scene, "victim", zoom=False) == ["rise"]
    # The zoom of stage 1 shows the tie into the zoomed repeater too.
    scene1 = scene_for(data, selected_stage=1)
    zoom_ties = [i for i in items(scene1, "static0_tie") if i.meta_dict().get("zoom")]
    assert zoom_ties and all(t.label == "0" for t in zoom_ties)


def test_shield_mode_draws_wire_and_ground_taps_with_zero_repeaters():
    data = make_data(3, shielded=True)
    scene = scene_for(data)

    assert scene.lanes == ("left", "victim", "right")
    for lane in ("left", "right"):
        assert lane_items(scene, "shield_wire", lane, zoom=False)
        assert lane_items(scene, "ground_tap", lane, zoom=False)
        assert lane_items(scene, "repeater", lane, zoom=False) == []
        assert lane_items(scene, "repeater", lane, zoom=True) == []
        labels = [i for i in items(scene, "lane_label")
                  if i.meta_dict().get("lane") == lane]
        assert labels and "grounded" in labels[0].sublabel
    zoom_shield = [i for i in items(scene, "shield_wire") if i.meta_dict().get("zoom")]
    assert zoom_shield and all("grounded shield" in i.label for i in zoom_shield)
    assert glyph_directions(scene, "left", zoom=False) == []


@pytest.mark.parametrize(("mode", "shielded", "primary", "outer"), [
    ("opposite", False, "opposite", True),
    ("same", False, "same", True),
    ("static0", False, "static0", False),
    ("opposite", True, "shield", False),
])
def test_both_sides_always_share_the_neighbor_mode(mode, shielded, primary, outer):
    data = make_data(3, mode=mode, shielded=shielded)
    scene = scene_for(data)
    labels = {i.meta_dict()["lane"]: i.label
              for i in items(scene, "lane_label")}
    assert labels["left"] == f"left · {primary}"
    assert labels["right"] == f"right · {primary}"
    assert ("outer_left" in scene.lanes) is outer
    assert ("outer_right" in scene.lanes) is outer
    assert glyph_directions(scene, "left", zoom=False) == \
        glyph_directions(scene, "right", zoom=False)


def test_outer_secondary_lanes_are_dimmer_than_victim_and_neighbor():
    colors = SchematicColors.dark()
    assert colors.for_role("outer_left") == colors.outer
    assert colors.for_role("outer_right") == colors.outer
    assert colors.outer != colors.victim
    assert colors.outer != colors.neighbor
    assert colors.for_role("outer_coupling") == colors.outer_coupling
    assert colors.outer_coupling != colors.coupling

    data = make_data(3, mode="opposite")
    scene = scene_for(data)
    outer_repeaters = lane_items(scene, "repeater", "outer_left", zoom=False)
    assert outer_repeaters and all(r.role == "outer_left" for r in outer_repeaters)
    outer_labels = [i for i in items(scene, "lane_label")
                    if i.meta_dict().get("lane") == "outer_left"]
    assert outer_labels and outer_labels[0].label == "outer · secondary"
    # Zoom draws secondary coupling stubs for outer aggressors.
    stubs = [i for i in items(scene, "coupling_cap")
             if i.meta_dict().get("outer_stub")]
    assert stubs and all(i.role == "outer_coupling" for i in stubs)


# ---------------------------------------------------------------------------
# (2) shift / stagger
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("stagger, shift_um", [(0.5, 250.0), (0.25, 125.0)])
def test_staggered_neighbors_shift_right_and_slant_couplings(stagger, shift_um):
    data = make_data(3, stage_length_um=500.0, mode="opposite", stagger=stagger)
    scene = scene_for(data)

    def repeater_x(lane, stage):
        return next(i.x for i in lane_items(scene, "repeater", lane, zoom=False)
                    if i.stage == stage)

    stage_pitch = repeater_x("victim", 2) - repeater_x("victim", 1)
    for stage in (1, 2, 3):
        assert repeater_x("left", stage) - repeater_x("victim", stage) == pytest.approx(
            stagger * stage_pitch, rel=1e-6)
        assert repeater_x("right", stage) - repeater_x("victim", stage) == pytest.approx(
            stagger * stage_pitch, rel=1e-6)

    slanted = {(i.meta_dict()["between"]): i.meta_dict()["slanted"]
               for i in items(scene, "coupling_link")}
    assert slanted[("left", "victim")] is True
    assert slanted[("victim", "right")] is True

    # Zoom: shifted repeater matches stagger * stage pitch, slanted Cc caps, and labels.
    zoom_left = lane_items(scene, "repeater", "left", zoom=True)
    zoom_victim = lane_items(scene, "repeater", "victim", zoom=True)
    assert len(zoom_left) >= 1 and len(zoom_victim) >= 2
    zoom_pitch = zoom_victim[1].x - zoom_victim[0].x
    assert zoom_left[0].x - zoom_victim[0].x == pytest.approx(
        stagger * zoom_pitch, rel=1e-6)
    caps = {(i.meta_dict()["between"]): i.meta_dict()["slanted"]
            for i in items(scene, "coupling_cap")
            if i.meta_dict().get("zoom") and "slanted" in i.meta_dict()}
    assert caps[("left", "victim")] is True
    assert caps[("victim", "right")] is True

    labels = {i.meta_dict()["lane"]: i.sublabel
              for i in items(scene, "zoom_label")}
    assert f"shifted {shift_um:g} µm" in labels["left"]
    assert f"shifted {shift_um:g} µm" in labels["right"]


def test_unstaggered_couplings_are_vertical():
    data = make_data(3, mode="opposite")
    scene = scene_for(data)

    assert all(i.meta_dict()["slanted"] is False
               for i in items(scene, "coupling_link"))
    assert all(i.meta_dict()["slanted"] is False
               for i in items(scene, "coupling_cap")
               if i.meta_dict().get("zoom") and "slanted" in i.meta_dict())
    labels = {i.meta_dict()["lane"]: i.sublabel
              for i in items(scene, "zoom_label")}
    assert "shifted" not in labels["left"]


# ---------------------------------------------------------------------------
# (3) stage counts and end structures
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("n", [1, 2, 3, 4, 5, 6])
def test_stage_counts_draw_every_stage_when_wide(n):
    scene = scene_for(make_data(n), width=1600, height=760)
    assert scene.shown_stages == tuple(range(1, n + 1))
    assert scene.omission is None
    assert [r.label for r in lane_items(scene, "repeater", "victim", zoom=False)] \
        == [str(i) for i in range(1, n + 1)]
    heading = next(i for i in items(scene, "annotation")
                   if i.role == "zoom_heading")
    assert heading.label.startswith(f"STAGE {scene.selected_stage} OF {n}")


def test_single_stage_has_no_omission_and_stage_one_zoom():
    scene = scene_for(make_data(1))
    assert scene.shown_stages == (1,)
    assert scene.omission is None
    assert scene.selected_stage == 1
    heading = next(i for i in items(scene, "annotation")
                   if i.role == "zoom_heading")
    assert heading.label.startswith("STAGE 1 OF 1")


@pytest.mark.parametrize("n", [17, 32])
def test_long_routes_elide_the_middle_with_an_omission(n):
    scene = scene_for(make_data(n), width=760, height=760)
    assert scene.omission is not None
    assert isinstance(scene.omission, DiagramOmission)
    assert 1 in scene.shown_stages and n in scene.shown_stages
    assert len(scene.shown_stages) < n
    assert scene.omission.first <= scene.omission.last
    assert all(s not in scene.shown_stages
               for s in range(scene.omission.first, scene.omission.last + 1))
    victim_omissions = [i for i in items(scene, "omission")
                        if i.meta_dict().get("lane") == "victim"]
    assert victim_omissions and victim_omissions[0].label == scene.omission.label


def test_restorer_and_fanout_end_structure():
    data = make_data(5, end_kind="restorer", end_cell_name="sg13cmos5l_inv_2",
                     end_cell_inverting=True, end_fanout=3, inverting=True,
                     default_stage=5)
    scene = scene_for(data)

    end_cells = {(i.meta_dict().get("cell_role")): i
                 for i in items(scene, "end_cell")
                 if not i.meta_dict().get("zoom")
                 and i.role == "victim"}
    assert set(end_cells) == {"restorer", "fanout"}
    assert end_cells["fanout"].label == "×3"
    assert end_cells["fanout"].meta_dict()["fanout"] == 3
    assert any(i.kind == "node_b" for i in items(scene, "node_b"))
    # Zooming the last stage shows the restorer end cell there too.
    zoom_restorer = [i for i in items(scene, "end_cell")
                     if i.meta_dict().get("zoom")
                     and i.meta_dict().get("cell_role") == "restorer"]
    assert zoom_restorer


def test_end_load_end_structure():
    data = make_data(4, end_kind="end_load", end_cell_name=CELL,
                     default_stage=4)
    scene = scene_for(data)

    end_loads = [i for i in items(scene, "end_cell")
                 if i.meta_dict().get("cell_role") == "end_load"
                 and not i.meta_dict().get("zoom")
                 and i.role == "victim"]
    assert end_loads and end_loads[0].label == "End load"
    node_b = next(i for i in items(scene, "node_b") if i.label == "B")
    assert node_b.x < end_loads[0].x  # B sits before the load it measures up to


def test_predrivers_and_neighbor_end_loads_are_drawn(pdk):
    result = make_result(pdk, 4, end_kind="end_load", end_cell=CELL, length_um=2000.0)
    result = dataclasses.replace(
        result, route=dataclasses.replace(result.route, predriver="sg13cmos5l_inv_2"))
    data = RouteDiagramData.from_result(pdk, result)
    assert data is not None
    assert data.predriver_cell_name == "sg13cmos5l_inv_2"
    assert data.predriver_inverting is True
    assert "pre-driver sg13cmos5l_inv_2" in data.facts
    scene = scene_for(data)
    preds = [i for i in items(scene, "end_cell")
             if i.meta_dict().get("cell_role") == "predriver"]
    assert {i.meta_dict().get("lane") for i in preds} == {
        "outer_left", "left", "victim", "right", "outer_right"}
    assert all(i.meta_dict().get("inverting") is True for i in preds)
    victim_pre = next(i for i in preds if i.meta_dict().get("lane") == "victim")
    node_a = next(i for i in items(scene, "node_a") if i.label == "A")
    assert victim_pre.x < node_a.x
    assert "stack_top" in node_a.meta_dict() and "stack_bottom" in node_a.meta_dict()
    node_b = next(i for i in items(scene, "node_b")
                  if i.label == "B" and not i.meta_dict().get("zoom"))
    assert "stack_top" in node_b.meta_dict() and "stack_bottom" in node_b.meta_dict()
    non_victim_loads = [i for i in items(scene, "end_cell")
                        if i.meta_dict().get("cell_role") == "end_load"
                        and i.meta_dict().get("lane") in ("outer_left", "left", "right", "outer_right")]
    assert {i.meta_dict().get("lane") for i in non_victim_loads} == {
        "outer_left", "left", "right", "outer_right"}
    assert all(i.x > node_b.x for i in non_victim_loads)

    # Shielded route has only the victim pre-driver and no neighbor end loads.
    shield_res = dataclasses.replace(
        result, route=dataclasses.replace(result.route, shielded=True))
    shield_scene = scene_for(RouteDiagramData.from_result(pdk, shield_res))
    shield_preds = [i for i in items(shield_scene, "end_cell")
                    if i.meta_dict().get("cell_role") == "predriver"]
    assert {i.meta_dict().get("lane") for i in shield_preds} == {"victim"}
    assert not [i for i in items(shield_scene, "end_cell")
                if i.meta_dict().get("cell_role") == "end_load"
                and i.meta_dict().get("lane") in ("outer_left", "left", "right", "outer_right")]


def test_open_end_has_no_end_cell():
    scene = scene_for(make_data(4, end_kind="open"))
    assert all(i.meta_dict().get("cell_role") != "end_load"
               for i in items(scene, "end_cell"))
    assert all(i.meta_dict().get("cell_role") != "restorer"
               for i in items(scene, "end_cell"))
    assert any(i.kind == "node_b" and i.label == "B" for i in items(scene, "node_b"))
    assert any(i.kind == "node_a" and i.label == "A" for i in items(scene, "node_a"))


def test_zoom_separates_driver_and_receiver_via_pillar_resistors():
    data = make_data(4, end_kind="end_load", end_cell_name=CELL,
                     default_stage=2)
    scene = scene_for(data)

    # Middle pi resistor carries only the metal wire resistance (no lumped via text).
    vic_res = [i for i in items(scene, "resistor")
               if i.meta_dict().get("lane") == "victim"]
    assert len(vic_res) == 1
    assert vic_res[0].label == "R 12.0 \u03a9"
    assert "via" not in vic_res[0].label.lower()

    # Victim gets both a driver-output up-via resistor and a receiver-input down-via resistor.
    vic_vias = [i for i in items(scene, "via_resistor")
                if i.meta_dict().get("lane") == "victim"]
    assert len(vic_vias) == 2
    by_side = {i.meta_dict()["side"]: i for i in vic_vias}
    up, down = by_side["up"], by_side["down"]
    assert up.label == "Rvia 1.00 \u03a9"
    assert up.sublabel == "2-via pillar Metal1\u2192Metal4"
    assert up.meta_dict()["from_layer"] == "Metal1"
    assert up.meta_dict()["to_layer"] == "Metal4"
    assert up.meta_dict()["cuts"] == 2

    assert down.label == "Rvia 1.00 \u03a9"
    assert down.sublabel == "2-via pillar Metal4\u2192Metal1"
    assert down.meta_dict()["from_layer"] == "Metal4"
    assert down.meta_dict()["to_layer"] == "Metal1"

    # Electrical ordering in X: driver -> up-via -> wire R -> down-via -> next receiver.
    vic_reps = sorted(lane_items(scene, "repeater", "victim", zoom=True), key=lambda i: i.x)
    assert len(vic_reps) == 2
    assert vic_reps[0].x < up.x and up.x2 == pytest.approx(vic_res[0].x)
    assert vic_res[0].x2 == pytest.approx(down.x) and down.x2 == pytest.approx(vic_reps[1].x)

    # Active neighbor rows also draw unlabelled via resistors; shield rows draw none.
    left_vias = [i for i in items(scene, "via_resistor")
                 if i.meta_dict().get("lane") == "left"]
    assert len(left_vias) == 2 and all(i.label == "" for i in left_vias)

    shield_scene = scene_for(make_data(3, shielded=True))
    assert [i for i in items(shield_scene, "via_resistor")
            if i.meta_dict().get("lane") == "left"] == []


def test_zoom_via_resistors_open_end_custom_end_cell_and_zero_via():
    # Open end on the last stage omits the receiver-side down-via resistor.
    open_data = make_data(4, end_kind="open", default_stage=4)
    open_scene = scene_for(open_data)
    open_vias = [i for i in items(open_scene, "via_resistor")
                 if i.meta_dict().get("lane") == "victim"]
    assert [i.meta_dict()["side"] for i in open_vias] == ["up"]

    # Last stage with distinct end_pin_layer and via_down_end_ohm uses them on the receiver side.
    end_data = dataclasses.replace(
        make_data(4, end_kind="end_load", end_cell_name=CELL, default_stage=4),
        via_up_ohm=60.0, via_down_ohm=60.0, via_down_end_ohm=45.0,
        via_cuts=3, pin_layer="Metal1", end_pin_layer="Metal2",
    )
    end_scene = scene_for(end_data)
    end_vias = {i.meta_dict()["side"]: i for i in items(end_scene, "via_resistor")
                if i.meta_dict().get("lane") == "victim"}
    assert end_vias["up"].label == "Rvia 60.0 \u03a9"
    assert end_vias["up"].sublabel == "3-via pillar Metal1\u2192Metal4"
    assert end_vias["down"].label == "Rvia 45.0 \u03a9"
    assert end_vias["down"].sublabel == "3-via pillar Metal4\u2192Metal2"

    # Zero via resistance (e.g., routing on the pin layer) omits via resistors altogether.
    zero_data = dataclasses.replace(
        make_data(3, default_stage=2),
        layer="Metal1",
        via_r_stage_ohm=0.0, via_up_ohm=0.0, via_down_ohm=0.0, via_down_end_ohm=0.0,
    )
    zero_scene = scene_for(zero_data)
    assert items(zero_scene, "via_resistor") == ()


def test_from_result_populates_via_pillar_fields_from_lef_and_facts(pdk):
    from longhaul.model import RouteFacts

    base = make_result(pdk, 4, end_kind="end_load", end_cell=CELL, length_um=2000.0)
    rf = RouteFacts(
        vdd=1.08, r_ohm_per_um=0.5, c_f_per_um=2e-16,
        c_ground_f_per_um=1e-16, c_couple_f_per_um=1e-16,
        r_total_ohm=1000.0, c_total_f=4e-13, c_sw_f=4e-13,
        drive_ohms=80.0, via_up_ohm=60.0, via_down_ohm=60.0, via_down_end_ohm=55.0,
        end_input_cap_f=3e-15, cell_name=CELL, cell_width_um=3.0, cell_height_um=4.8,
        restorer_cell=None, n_stages=4, stage_input_cap_f=3e-15, end_kind="end_load",
    )
    data = RouteDiagramData.from_result(pdk, dataclasses.replace(base, facts=rf))
    assert data is not None
    cell = pdk.catalog.get(base.route.vth, base.route.family, base.route.drive)
    assert data.pin_layer == cell.pin_layer
    assert data.end_pin_layer == cell.pin_layer
    assert data.via_cuts == base.route.via_cuts
    assert data.via_up_ohm == 60.0
    assert data.via_down_ohm == 60.0
    assert data.via_down_end_ohm == 55.0
    assert data.vdd_v == 1.08
    assert data.supply_pin_ohms == base.route.supply_pin_ohms


def test_zoom_driver_supply_rails_with_and_without_series_resistance(pdk):
    # Mid-level stage zoom omits VDD/VSS taps now that the dedicated Driver Supply
    # zoom always renders VDD, both series resistors (even 0 ohm), and the connected
    # decap cell with N=<count> (even when N=0) and neighbor scope label.
    data = dataclasses.replace(
        make_data(3, mode="opposite"),
        vdd_v=1.134, supply_pin_ohms=5.0,
        decap_cell="sg13cmos5l_decap_8", decap_count=4, decap_pin_ohms=100.0,
        decap_neighbors=True,
    )
    scene = scene_for(data)
    assert items(scene, "driver_supply") == ()

    dz_head = next(i for i in items(scene, "annotation")
                   if i.role == "driver_zoom_heading")
    assert dz_head.label == f"DRIVER SUPPLY \u00b7 stage {scene.selected_stage}"
    dz = next(i for i in items(scene, "driver_zoom_circuit"))
    assert dz.label == "VDD 1.134 V"
    assert dz.sublabel == "5.00 \u03a9"
    assert dz.meta_dict()["supply_pin_ohms"] == 5.0
    assert dz.meta_dict()["decap_cell"] == "sg13cmos5l_decap_8"
    assert dz.meta_dict()["decap_count"] == 4
    assert dz.meta_dict()["decap_pin_ohms"] == 100.0
    assert dz.meta_dict()["decap_ohms_label"] == "100 \u03a9/ea"
    assert dz.meta_dict()["decap_neighbors"] is True
    assert dz.meta_dict()["decap_scope_label"] == "Victim and neighbors"

    # Even at nominal VDD, R=0 ohm, and N=0 decaps, Driver Supply zoom stays visible with
    # VDD voltage, "0 ohm" series resistors, and connected decap cell labeled N=0.
    ideal_data = dataclasses.replace(
        data, supply_pin_ohms=0.0, vdd_v=1.08,
        decap_cell="sg13cmos5l_decap_4", decap_count=0,
        decap_pin_ohms=0.0, decap_neighbors=False,
    )
    ideal_scene = scene_for(ideal_data)
    ideal_dz = next(i for i in items(ideal_scene, "driver_zoom_circuit"))
    assert ideal_dz.label == "VDD 1.08 V"
    assert ideal_dz.sublabel == "0 \u03a9"
    assert ideal_dz.meta_dict()["supply_pin_ohms"] == 0.0
    assert ideal_dz.meta_dict()["decap_cell"] == "sg13cmos5l_decap_4"
    assert ideal_dz.meta_dict()["decap_count"] == 0
    assert ideal_dz.meta_dict()["decap_neighbors"] is False
    assert ideal_dz.meta_dict()["decap_scope_label"] == "Victim route only"

    # Result extraction propagates selected decap cell/count (resolving default when N=0,
    # and resolving "auto" in both from_result and _best_attempt).
    res_data = RouteDiagramData.from_result(pdk, make_result(pdk, 3))
    assert res_data.decap_cell == "sg13cmos5l_decap_4"
    assert res_data.decap_count == 0

    r_auto = make_result(pdk, 3)
    r_auto = dataclasses.replace(r_auto, route=dataclasses.replace(r_auto.route, decap_cell="auto"))
    assert RouteDiagramData.from_result(pdk, r_auto).decap_cell == "sg13cmos5l_decap_4"

    r_cannot = dataclasses.replace(
        r_auto, status="cannot_meet", n_stages=None, probe=None, best_n=3, facts=None,
    )
    assert RouteDiagramData.from_result(pdk, r_cannot).decap_cell == "sg13cmos5l_decap_4"


def test_driver_zoom_svg_annotations_and_layout_bounds(qapp, pdk):
    from longhaul.gui.route_diagram import render_schematic_image, render_schematic_svg

    rich = dataclasses.replace(
        make_data(3, mode="opposite"),
        vdd_v=1.134, supply_pin_ohms=5.0,
        decap_cell="sg13cmos5l_decap_8", decap_count=4, decap_pin_ohms=100.0,
        decap_neighbors=True,
    )
    import re

    svg = render_schematic_svg(rich, width=960, height=440)[0]
    svg_text = " ".join(re.findall(r"<text[^>]*>(.*?)</text>", svg)).replace(" / ", "/")
    # Qt SVG splits across '/' or middle ellipses: check concatenated text runs too.
    svg_flat = "".join(re.findall(r"<text[^>]*>(.*?)</text>", svg))
    for expected in (
        "DRIVER SUPPLY", "VDD 1.134 V", "5.00 \u03a9", "100 \u03a9/ea",
        "N=4", "sg13cm", "Victim and neighbors", "VSS",
    ):
        assert expected in svg_text or expected in svg_flat

    empty_decap = dataclasses.replace(
        rich, vdd_v=None, supply_pin_ohms=0.0,
        decap_cell="", decap_count=0, decap_pin_ohms=0.0, decap_neighbors=False,
    )
    svg_empty = render_schematic_svg(empty_decap, width=840, height=380)[0]
    svg_empty_flat = "".join(re.findall(r"<text[^>]*>(.*?)</text>", svg_empty))
    for expected in ("VDD", "0 \u03a9", "N=0", "Victim route only"):
        assert expected in svg_empty_flat

    # Narrow/short canvas near minimumSizeHint stays in-bounds without crashing or clipping Stage Zoom.
    img, scene = render_schematic_image(rich, width=280, height=240, scale=1.0)
    assert (img.width(), img.height()) == (280, 240)
    zoom_box = next(i for i in items(scene, "zoom_box"))
    assert zoom_box.x + zoom_box.width <= 280.0


# ---------------------------------------------------------------------------
# (4) default stage selection + widget click-to-zoom
# ---------------------------------------------------------------------------

def test_default_stage_is_the_worst_delay(pdk):
    delays = (1e-12, 5e-12, 3e-12, 9e-12)  # stage 4 is worst
    result = make_result(pdk, 4, delays=delays)
    data = RouteDiagramData.from_result(pdk, result)
    assert data.default_stage == 4
    assert data.default_stage_reason == "worst delay"

    scene = scene_for(data)
    assert scene.selected_stage == 4
    heading = next(i for i in items(scene, "annotation")
                   if i.role == "zoom_heading")
    assert heading.label.startswith("STAGE 4 OF 4")
    assert "worst delay" in heading.label


def test_default_stage_falls_back_to_worst_ir_drop(pdk):
    irs = (0.01, 0.05, 0.02, 0.03)  # stage 2 drops most; no delay tuples
    result = make_result(pdk, 4, irs=irs)
    data = RouteDiagramData.from_result(pdk, result)
    assert data.default_stage == 2
    assert data.default_stage_reason == "worst IR drop"

    scene = scene_for(data)
    assert scene.selected_stage == 2
    heading = next(i for i in items(scene, "annotation")
                   if i.role == "zoom_heading")
    assert heading.label.startswith("STAGE 2 OF 4")
    assert "worst IR" in heading.label


def test_default_stage_without_metrics_is_stage_two(pdk):
    data = RouteDiagramData.from_result(pdk, make_result(pdk, 5))
    assert data.default_stage == 2
    assert data.default_stage_reason is None


def test_clicking_a_stage_hitbox_selects_it_and_moves_the_zoom(qtbot, pdk):
    from PyQt6.QtCore import QPoint, Qt
    from PyQt6.QtTest import QTest

    data = RouteDiagramData.from_result(pdk, make_result(pdk, 5))
    widget = RouteDiagramWidget()
    qtbot.addWidget(widget)
    widget.set_data(data, state="current")
    widget.resize(1200, 420)
    with qtbot.waitExposed(widget):
        widget.show()
    qtbot.waitUntil(lambda: widget.scene is not None, timeout=5000)

    selected = []
    widget.stage_selected.connect(selected.append)
    boxes = dict(widget.scene.stage_hitboxes)
    assert set(boxes) == {1, 2, 3, 4, 5}
    center = boxes[3].center()
    QTest.mouseClick(widget, Qt.MouseButton.LeftButton,
                       Qt.KeyboardModifier.NoModifier,
                       QPoint(int(center.x()), int(center.y())))

    qtbot.waitUntil(lambda: widget.selected_stage == 3, timeout=5000)
    assert selected == [3]
    qtbot.waitUntil(
        lambda: widget.scene is not None and widget.scene.selected_stage == 3,
        timeout=5000)
    heading = next(i for i in widget.scene.by_kind("annotation")
                   if i.role == "zoom_heading")
    assert heading.label.startswith("STAGE 3 OF 5")


# ---------------------------------------------------------------------------
# (5) SVG / PNG exports and the MainWindow export button
# ---------------------------------------------------------------------------

def _rgb_array(image):
    """The image as an (h, w, 3) array, honouring QImage row padding."""
    import numpy as np

    rgb = image.convertToFormat(image.Format.Format_RGB888)
    bits = rgb.bits()
    bits.setsize(rgb.sizeInBytes())
    raw = np.frombuffer(bytes(bits), dtype=np.uint8)
    rows = raw.reshape(rgb.height(), rgb.bytesPerLine())
    return rows[:, : rgb.width() * 3].reshape(rgb.height(), rgb.width(), 3)


def _pixel_stats(image):
    import numpy as np

    pixels = _rgb_array(image)
    corner = tuple(int(c) for c in pixels[0, 0])
    luminance = pixels.astype(int).sum(axis=2)
    return {
        "corner": corner,
        "unique": len(np.unique(pixels.reshape(-1, 3), axis=0)),
        "dark": int((luminance < 150).sum()),
        "light": int((luminance > 600).sum()),
        "non_bg": int((pixels != corner).any(axis=2).sum()),
    }


def test_svg_export_is_valid_and_annotated(qapp, tmp_path, pdk):
    data = RouteDiagramData.from_result(pdk, make_result(pdk, 4))
    dest = tmp_path / "schematic.svg"

    scene = export_schematic_svg(data, dest)

    text = dest.read_text()
    assert text.lstrip().startswith("<?xml")
    assert "<svg" in text
    assert "OVERVIEW" not in text
    assert "DRIVER SUPPLY" in text
    assert "STAGE" in text and "OF 4" in text
    assert scene.selected_stage == data.default_stage


def test_png_export_is_valid_in_both_themes(qapp, tmp_path, pdk):
    data = RouteDiagramData.from_result(pdk, make_result(pdk, 4))
    stats = {}
    for theme in ("dark", "light"):
        dest = tmp_path / f"schematic-{theme}.png"
        export_schematic_png(data, dest, theme_mode=theme)
        assert dest.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
        from PyQt6.QtGui import QImage

        image = QImage(str(dest))
        assert not image.isNull()
        assert image.width() == 2 * 1280 and image.height() == 2 * 760
        stats[theme] = _pixel_stats(image)
        # Both themes are legible: plenty of ink against the background.
        assert stats[theme]["unique"] > 50
        assert stats[theme]["non_bg"] > 1000
    assert stats["dark"]["corner"] != stats["light"]["corner"]
    assert stats["dark"]["corner"][0] < 64       # dark background
    assert stats["light"]["corner"][0] > 200      # light background
    assert stats["dark"]["light"] > 1000          # bright ink on dark
    assert stats["light"]["dark"] > 1000          # dark ink on light


@pytest.fixture
def gui_tech(pdk, tmp_path):
    return SimpleNamespace(cfg=pdk.cfg, catalog=pdk.catalog, stack=pdk.stack,
                           pvt=pdk.pvt, th=pdk.th, workers=2,
                           cache_dir=tmp_path / "cache",
                           wire_rc_backend=FakeWireRCBackend())


def test_main_window_export_button_and_export_schematic_to(qtbot, gui_tech, tmp_path):
    def solve_fn(tech, route, max_tran_ns, cancel=None, progress=None):
        result = make_result(gui_tech, 3, end_kind="end_load",
                             end_cell=CELL, length_um=route.length_um)
        return dataclasses.replace(result, route=route)

    w = MainWindow(gui_tech, solve_fn=solve_fn, debounce_ms=0)
    qtbot.addWidget(keep_alive(w))
    assert not w.export_schematic_button.isEnabled()

    w.show()
    qtbot.waitUntil(lambda: w.solve_state == "met", timeout=10000)
    qtbot.waitUntil(lambda: w.export_schematic_button.isEnabled(), timeout=5000)


    dest_svg = tmp_path / "from-window.svg"
    w.export_schematic_to(dest_svg)
    assert "<svg" in dest_svg.read_text()
    dest_png = tmp_path / "from-window.png"
    w.export_schematic_to(dest_png, theme_mode="light")
    assert dest_png.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"


def test_svg_export_raises_on_unwritable_path(qapp, tmp_path, pdk):
    data = RouteDiagramData.from_result(pdk, make_result(pdk, 4))
    dir_target = tmp_path / "existing_dir"
    dir_target.mkdir()
    with pytest.raises(OSError, match="could not write schematic SVG"):
        export_schematic_svg(data, dir_target)

    if os.geteuid() != 0:
        ro_target = tmp_path / "readonly.svg"
        ro_target.write_text("stale")
        ro_target.chmod(0o444)
        try:
            with pytest.raises(OSError, match="could not write schematic SVG"):
                export_schematic_svg(data, ro_target)
            assert ro_target.read_text() == "stale"
        finally:
            ro_target.chmod(0o644)


def test_export_schematic_dialog_resets_rich_text_on_error(qtbot, gui_tech, tmp_path, monkeypatch):
    from PyQt6.QtCore import Qt

    def solve_fn(tech, route, max_tran_ns, cancel=None, progress=None):
        result = make_result(gui_tech, 3, end_kind="end_load",
                             end_cell=CELL, length_um=route.length_um)
        return dataclasses.replace(result, route=route)

    w = MainWindow(gui_tech, solve_fn=solve_fn, debounce_ms=0)
    qtbot.addWidget(keep_alive(w))
    w.show()
    qtbot.waitUntil(lambda: w.solve_state == "met", timeout=10000)

    opened: list[Path] = []
    monkeypatch.setattr("longhaul.gui.main_window.open_with_desktop_handler",
                        lambda p: opened.append(Path(p)) or True)

    good_dest = tmp_path / "good.svg"
    monkeypatch.setattr(w, "_ask_schematic_export",
                        lambda _default: (str(good_dest), "SVG — dark theme (*.svg)", True))
    w._export_schematic_dialog()
    assert w.status_label.textFormat() == Qt.TextFormat.RichText
    assert len(opened) == 1

    dir_dest = tmp_path / "unwritable_dir.svg"
    dir_dest.mkdir()
    monkeypatch.setattr(w, "_ask_schematic_export",
                        lambda _default: (str(dir_dest), "SVG — dark theme (*.svg)", True))
    w._export_schematic_dialog()
    assert w.status_label.textFormat() == Qt.TextFormat.PlainText
    assert "could not write schematic SVG" in w.status_label.text()
    assert len(opened) == 1  # failed export must not launch desktop handler


# ---------------------------------------------------------------------------
# (6) golden pixel test for the demo solve
# ---------------------------------------------------------------------------

def _demo_data(pdk):
    result = make_result(pdk, 12, end_kind="end_load", end_cell=CELL,
                         length_um=5000.0)
    data = RouteDiagramData.from_result(pdk, result)
    assert data is not None
    return data


def test_schematic_demo_matches_golden(qapp, pdk):
    image, _scene = render_schematic_image(_demo_data(pdk))
    if os.environ.get("UPDATE_GOLDEN"):
        GOLDEN.parent.mkdir(parents=True, exist_ok=True)
        assert image.save(str(GOLDEN), "PNG")
        return
    assert GOLDEN.is_file(), "regenerate with UPDATE_GOLDEN=1"

    from PyQt6.QtGui import QImage

    golden = QImage(str(GOLDEN))
    assert not golden.isNull()
    assert (golden.width(), golden.height()) == (image.width(), image.height())

    import numpy as np

    a = _rgb_array(image)
    b = _rgb_array(golden)
    if a.shape == b.shape and bool((a == b).all()):
        return  # exact match on this platform
    assert a.size == b.size
    diff = np.abs(a.astype(int) - b.astype(int))
    differing = float((diff.reshape(-1, 3).max(axis=1) > 0).mean())
    # Tolerate only antialiasing-scale edges, never a layout change.
    assert differing <= 0.002, f"{differing:.4%} of pixels differ from golden"
    assert int(diff.max()) <= 32


def _svg_text(data, width, height):
    """The schematic's rendered text runs, joined (Qt splits some)."""
    import re

    from longhaul.gui.route_diagram import render_schematic_svg

    svg, _scene = render_schematic_svg(data, width=width, height=height)
    return svg, "".join(re.findall(r"<text[^>]*>(.*?)</text>", svg, re.DOTALL))


def test_the_omission_label_sits_above_every_lane():
    scene = scene_for(make_data(17, mode="opposite"), width=940, height=360)
    label = next(i for i in items(scene, "omission") if i.label)
    highest = min(i.y for i in items(scene, "omission"))
    assert label.meta_dict()["label_y"] < highest


def test_via_labels_shorten_before_they_are_elided(qapp):
    _svg, text = _svg_text(make_data(3, mode="opposite"), 940, 360)
    assert "Metal1\u2192Metal4" in text and "Metal4\u2192Metal1" in text
    assert "\u2026\u2192" not in text


def test_the_secondary_coupling_label_shortens_where_it_would_hit_a_cap(qapp):
    data = make_data(3, mode="opposite")
    _svg, narrow = _svg_text(data, 940, 360)
    assert "Cc \u00b7 secondary" in narrow
    assert "Cc 20.0 fF \u00b7 secondary" not in narrow
    _svg, wide = _svg_text(data, 1900, 500)
    assert "Cc 20.0 fF \u00b7 secondary" in wide


def test_a_decap_that_is_not_fitted_is_drawn_dashed(qapp):
    fitted = dataclasses.replace(make_data(3), decap_cell="sg13cmos5l_decap_4",
                                 decap_count=4)
    absent = dataclasses.replace(fitted, decap_count=0)
    dashed = [_svg_text(data, 940, 360)[0].count("stroke-dasharray")
              for data in (fitted, absent)]
    assert dashed[1] > dashed[0]


def test_zoom_connectors_do_not_strike_through_lane_labels(qapp):
    """The dashed lines to the driver zoom cross the neighbor labels: they pass
    behind the text."""
    image, scene = render_schematic_image(make_data(3, mode="opposite"),
                                          width=940, height=360, scale=1.0)
    pixels = _rgb_array(image).astype(int)
    crossings = 0
    for label in items(scene, "zoom_label"):
        if label.meta_dict()["lane"] == "victim":
            continue
        for line in items(scene, "driver_zoom_connector"):
            for x in range(int(label.x) + 2, int(label.x) + 60):
                y = line.y + (line.y2 - line.y) * (x - line.x) / (line.x2 - line.x)
                if abs(y - label.y) > 5:
                    continue
                crossings += 1
                r, g, b = pixels[round(y), x]
                assert not (g > 90 and g > b + 5), (x, round(y), (r, g, b))
    assert crossings  # the geometry still puts a connector across a label


def test_the_cg_footnote_names_the_plane_on_each_side(pdk):
    from test_outputs import _rc_result

    data = RouteDiagramData.from_result(pdk, _rc_result())
    assert data is not None
    names = [name for name, _value in data.cg_split]
    assert names == ["Metal3 below", "TopMetal1 above", "substrate"]


def test_diagram_zoom_controls_pan_and_stage_hit_testing(qtbot, pdk):
    from PyQt6.QtCore import QPoint, Qt
    from PyQt6.QtTest import QTest

    from longhaul.gui.route_diagram import make_schematic_zoom_controls

    data = RouteDiagramData.from_result(pdk, make_result(pdk, 5))
    widget = RouteDiagramWidget()
    qtbot.addWidget(widget)
    widget.set_data(data, state="current")
    widget.resize(1000, 400)
    zoom_out_btn, reset_btn, zoom_in_btn, expand_btn = make_schematic_zoom_controls(widget)
    assert expand_btn is None
    assert not zoom_out_btn.isEnabled()
    assert not reset_btn.isEnabled()
    assert reset_btn.text() == "Fit"
    assert zoom_in_btn.isEnabled()

    with qtbot.waitExposed(widget):
        widget.show()
    qtbot.waitUntil(lambda: widget.scene is not None, timeout=5000)

    zoom_in_btn.click()
    assert widget.zoom == 1.25
    assert widget.is_zoomed
    assert reset_btn.text() == "125%"
    assert reset_btn.isEnabled()
    assert zoom_out_btn.isEnabled()

    # Clicking a stage while zoomed and panned still resolves through the view transform.
    zoom_in_btn.click()
    assert widget.zoom == 1.5
    boxes = dict(widget.scene.stage_hitboxes)
    center = boxes[4].center()
    # Center the view on stage 4 via set_zoom anchor math, or directly click transformed pos.
    pan_x, pan_y = widget.pan
    click_x = int(center.x() * widget.zoom - pan_x)
    click_y = int(center.y() * widget.zoom - pan_y)
    QTest.mouseClick(widget, Qt.MouseButton.LeftButton,
                       Qt.KeyboardModifier.NoModifier,
                       QPoint(click_x, click_y))
    qtbot.waitUntil(lambda: widget.selected_stage == 4, timeout=5000)

    # Dragging pans and clamps inside widget bounds.
    start = QPoint(200, 200)
    QTest.mousePress(widget, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, start)
    QTest.mouseMove(widget, QPoint(140, 170))
    QTest.mouseRelease(widget, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, QPoint(140, 170))
    px, py = widget.pan
    assert 0.0 <= px <= widget.width() * (widget.zoom - 1.0)
    assert 0.0 <= py <= widget.height() * (widget.zoom - 1.0)

    reset_btn.click()
    assert widget.zoom == 1.0
    assert widget.pan == (0.0, 0.0)
    assert not widget.is_zoomed
    assert reset_btn.text() == "Fit"


def test_schematic_dialog_esc_unzooms_before_closing(qtbot, pdk):
    from PyQt6.QtCore import Qt
    from PyQt6.QtTest import QTest

    from longhaul.gui.route_diagram import SchematicDialog

    data = RouteDiagramData.from_result(pdk, make_result(pdk, 5))
    dialog = SchematicDialog(data, state="current", selected_stage=2)
    qtbot.addWidget(dialog)
    with qtbot.waitExposed(dialog):
        dialog.show()

    dialog.diagram.zoom_in()
    assert dialog.diagram.is_zoomed

    # First Esc un-zooms without closing the dialog.
    QTest.keyClick(dialog, Qt.Key.Key_Escape)
    assert not dialog.diagram.is_zoomed
    assert dialog.isVisible()

    # Second Esc (already at Fit) closes the dialog.
    QTest.keyClick(dialog, Qt.Key.Key_Escape)
    qtbot.waitUntil(lambda: not dialog.isVisible(), timeout=5000)


def test_main_window_schematic_zoom_expand_and_esc(qtbot, gui_tech, pdk):
    from PyQt6.QtCore import Qt
    from PyQt6.QtTest import QTest

    from helpers import keep_alive
    from longhaul.gui.main_window import MainWindow

    result = make_result(pdk, 5)
    w = MainWindow(gui_tech, solve_fn=lambda *a, **k: result, debounce_ms=0)
    qtbot.addWidget(keep_alive(w))
    with qtbot.waitExposed(w):
        w.show()
    qtbot.waitUntil(lambda: w.solve_state == "met", timeout=10000)

    assert w.diagram_header_bar.isVisible()
    assert w.diagram_zoom_in_button.isEnabled()
    assert not w.diagram_zoom_out_button.isEnabled()
    assert not w._diagram_escape_shortcut.isEnabled()

    w.diagram_zoom_in_button.click()
    assert w.diagram.is_zoomed
    assert w._diagram_escape_shortcut.isEnabled()

    # Esc un-zooms the inline schematic.
    w._diagram_escape_shortcut.activated.emit()
    assert not w.diagram.is_zoomed
    assert not w._diagram_escape_shortcut.isEnabled()

    # Expand opens a synced dialog and mirrors stage selection.
    w.diagram_expand_button.click()
    dlg = w._schematic_dialog
    assert dlg is not None and dlg.isVisible()
    dlg.diagram.select_stage(4)
    assert w.diagram.selected_stage == 4
    w.diagram.select_stage(2)
    assert dlg.diagram.selected_stage == 2
    dlg.diagram.zoom_in()
    QTest.keyClick(dlg, Qt.Key.Key_Escape)
    assert not dlg.diagram.is_zoomed and dlg.isVisible()
    QTest.keyClick(dlg, Qt.Key.Key_Escape)
    qtbot.waitUntil(lambda: w._schematic_dialog is None, timeout=5000)


class _RecordingPainter:
    """Thin QPainter proxy that records exact Qt boundingRects of painted text."""

    def __init__(self, real):
        self._real = real
        self.texts: list = []

    def drawText(self, *args):
        from PyQt6.QtCore import QRectF

        if len(args) == 3 and isinstance(args[0], QRectF):
            rect, flags, text = args
            if text and text.strip():
                self.texts.append((text, self._real.boundingRect(rect, flags, text)))
        return self._real.drawText(*args)

    def __getattr__(self, name):
        return getattr(self._real, name)


def _schematic_collisions(data: RouteDiagramData, width: int, height: int) -> list[tuple]:
    from PyQt6.QtCore import QRectF
    from PyQt6.QtGui import QImage, QPainter

    from longhaul.gui.route_diagram import draw_schematic

    img = QImage(width, height, QImage.Format.Format_ARGB32_Premultiplied)
    painter = QPainter(img)
    rec = _RecordingPainter(painter)
    scene = draw_schematic(
        rec, data, QRectF(0.0, 0.0, float(width), float(height)),
        SchematicColors.dark(), show_header=True,
    )
    painter.end()

    hits: list[tuple] = []
    # Pairwise text-vs-text (vertical inset allows tight multi-line leading).
    texts = rec.texts
    for i, (t1, r1) in enumerate(texts):
        b1 = r1.adjusted(0.5, 2.0, -0.5, -2.0)
        if b1.width() <= 0 or b1.height() <= 0:
            continue
        for t2, r2 in texts[i + 1:]:
            b2 = r2.adjusted(0.5, 2.0, -0.5, -2.0)
            if b2.width() <= 0 or b2.height() <= 0:
                continue
            inter = b1.intersected(b2)
            if inter.width() > 1.0 and inter.height() > 1.0:
                hits.append(("text-text", t1, t2, round(inter.width(), 1), round(inter.height(), 1)))

    # Text-vs-symbol (edge glyphs, repeaters, end cells, ground caps, Cc plates).
    symbols: list[tuple[str, QRectF]] = []
    for item in scene.items:
        meta = item.meta_dict()
        if item.kind == "edge_glyph":
            symbols.append(("edge_glyph", QRectF(item.x, item.y - item.height / 2, item.width, item.height)))
        elif item.kind in ("repeater", "end_cell"):
            symbols.append((item.kind, QRectF(item.x, item.y - item.height / 2, item.width, item.height)))
        elif item.kind == "ground_cap" and item.y2 is not None:
            symbols.append(("ground_cap", QRectF(item.x - 5.2, item.y + 1.0, 10.4, (item.y2 - item.y) + 5.0)))
        elif item.kind == "coupling_cap" and item.x2 is not None and item.y2 is not None:
            is_stub = bool(meta.get("outer_stub"))
            cx = (item.x + item.x2) / 2.0
            cy = (item.y + item.y2) / 2.0
            ph = 7.0 if not is_stub else 4.5
            symbols.append(("coupling_cap", QRectF(cx - ph, cy - 3.0, 2.0 * ph, 6.0)))

    for text, rect in texts:
        bt = rect.adjusted(0.5, 2.0, -0.5, -2.0)
        if bt.width() <= 0 or bt.height() <= 0:
            continue
        for kind, srect in symbols:
            inter = bt.intersected(srect)
            if inter.width() > 1.0 and inter.height() > 1.0:
                hits.append(("text-symbol", text, kind, round(inter.width(), 1), round(inter.height(), 1)))
    return hits


@pytest.mark.parametrize("width,height", [
    (920, 380),
    (960, 380),
    (1280, 380),
    (1280, 500),
    (1280, 760),
])
@pytest.mark.parametrize("mode,stagger", [
    ("opposite", 0.0),
    ("opposite", 0.25),
    ("opposite", 0.50),
    ("shield", 0.0),
    ("static0", 0.0),
    ("static0", 0.25),
])
def test_schematic_has_no_label_or_symbol_collisions(qapp, width, height, mode, stagger):
    shielded = mode == "shield"
    for n in (1, 3, 12):
        for end_kind in ("end_load", "restorer"):
            data = dataclasses.replace(
                make_data(
                    n,
                    mode="opposite" if shielded else mode,
                    shielded=shielded,
                    stagger=0.0 if shielded else stagger,
                    end_kind=end_kind,
                    end_cell_name="sg13cmos5l_buf_4",
                    end_fanout=4 if end_kind == "restorer" else 1,
                    stage_length_um=1000.0 / n,
                    default_stage=min(2, n),
                ),
                cell_name="sg13cmos5l_buf_8",
                predriver_cell_name="sg13cmos5l_buf_4",
                r_stage_ohm=42.0,
                via_up_ohm=60.0,
                via_down_ohm=60.0,
                via_cuts=1,
                pin_layer="Metal1",
                cg_stage_f=7.72e-15,
                cc_side_stage_f=67.3e-15,
                cc_side_route_f=202e-15,
                vdd_v=1.08,
                supply_pin_ohms=70.0,
                decap_cell="sg13cmos5l_decap_8",
                decap_count=4,
            )
            hits = _schematic_collisions(data, width, height)
            assert not hits, f"{width}x{height} N={n} {mode} stag={stagger} {end_kind}: {hits}"


def test_schematic_long_pdk_cell_names_elide_without_colliding(qapp):
    data = dataclasses.replace(
        make_data(3, mode="opposite", stagger=0.25, end_kind="end_load",
                  end_cell_name="sky130_fd_sc_hd__buf_4", stage_length_um=333.3,
                  default_stage=2),
        cell_name="sky130_fd_sc_hd__buf_16",
        predriver_cell_name="sky130_fd_sc_hd__buf_4",
        r_stage_ohm=42.0, via_up_ohm=60.0, via_down_ohm=60.0, via_cuts=1,
        pin_layer="Metal1", cg_stage_f=7.72e-15, cc_side_stage_f=67.3e-15,
        cc_side_route_f=202e-15, vdd_v=1.08, supply_pin_ohms=70.0,
        decap_cell="sky130_fd_sc_hd__decap_12", decap_count=4,
    )
    hits = _schematic_collisions(data, 920, 380)
    assert not hits, hits
