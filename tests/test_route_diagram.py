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
from longhaul.sides import Aggressor, SideRoutes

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


def make_data(n=3, *, left=None, right=None, end_kind="open",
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
        sides=SideRoutes(left=left or Aggressor("opposite"),
                         right=right or Aggressor("opposite")),
        r_stage_ohm=12.0, via_r_stage_ohm=2.0, cg_stage_f=40e-15,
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
    data = make_data(3, left=Aggressor("opposite"), right=Aggressor("opposite"))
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
    data = make_data(3, left=Aggressor("same"), right=Aggressor("same"))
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
    data = make_data(3, left=Aggressor("static0"), right=Aggressor("static0"))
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
    data = make_data(3, left=Aggressor("shield"), right=Aggressor("shield"))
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


def test_mixed_modes_keep_outer_only_beside_active_neighbors():
    data = make_data(3, left=Aggressor("shield"), right=Aggressor("opposite"))
    scene = scene_for(data)

    assert scene.lanes == ("left", "victim", "right", "outer_right")
    assert lane_items(scene, "shield_wire", "left", zoom=False)
    assert lane_items(scene, "repeater", "right", zoom=False)


def test_outer_secondary_lanes_are_dimmer_than_victim_and_neighbor():
    colors = SchematicColors.dark()
    assert colors.for_role("outer_left") == colors.outer
    assert colors.for_role("outer_right") == colors.outer
    assert colors.outer != colors.victim
    assert colors.outer != colors.neighbor
    assert colors.for_role("outer_coupling") == colors.outer_coupling
    assert colors.outer_coupling != colors.coupling

    data = make_data(3, left=Aggressor("opposite"), right=Aggressor("opposite"))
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

def test_staggered_neighbors_shift_right_and_slant_couplings():
    data = make_data(
        3, stage_length_um=500.0,
        left=Aggressor("opposite", stagger=0.5),
        right=Aggressor("same", stagger=0.25))
    scene = scene_for(data)

    def repeater_x(lane, stage):
        return next(i.x for i in lane_items(scene, "repeater", lane, zoom=False)
                    if i.stage == stage)

    for stage in (1, 2, 3):
        assert repeater_x("left", stage) > repeater_x("victim", stage)
        assert repeater_x("right", stage) > repeater_x("victim", stage)

    slanted = {(i.meta_dict()["between"]): i.meta_dict()["slanted"]
               for i in items(scene, "coupling_link")}
    assert slanted[("left", "victim")] is True
    assert slanted[("victim", "right")] is True

    # Zoom: shifted repeater, slanted Cc caps, and the shifted row labels.
    zoom_left = lane_items(scene, "repeater", "left", zoom=True)
    zoom_victim = lane_items(scene, "repeater", "victim", zoom=True)
    assert zoom_left and zoom_victim and zoom_left[0].x > zoom_victim[0].x
    caps = {(i.meta_dict()["between"]): i.meta_dict()["slanted"]
            for i in items(scene, "coupling_cap")
            if i.meta_dict().get("zoom") and "slanted" in i.meta_dict()}
    assert caps[("left", "victim")] is True
    assert caps[("victim", "right")] is True

    labels = {i.meta_dict()["lane"]: i.sublabel
              for i in items(scene, "zoom_label")}
    assert "shifted 250 µm" in labels["left"]
    assert "shifted 125 µm" in labels["right"]


def test_unstaggered_couplings_are_vertical():
    data = make_data(3, left=Aggressor("opposite"), right=Aggressor("same"))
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
                 if not i.meta_dict().get("zoom")}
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
                 and not i.meta_dict().get("zoom")]
    assert end_loads and end_loads[0].label == "End load"
    node_b = next(i for i in items(scene, "node_b") if i.label == "B")
    assert node_b.x < end_loads[0].x  # B sits before the load it measures up to


def test_open_end_has_no_end_cell():
    scene = scene_for(make_data(4, end_kind="open"))
    assert all(i.meta_dict().get("cell_role") != "end_load"
               for i in items(scene, "end_cell"))
    assert all(i.meta_dict().get("cell_role") != "restorer"
               for i in items(scene, "end_cell"))
    assert any(i.kind == "node_b" and i.label == "B" for i in items(scene, "node_b"))
    assert any(i.kind == "node_a" and i.label == "A" for i in items(scene, "node_a"))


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
    widget.show()
    qtbot.waitExposed(widget)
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
    assert "OVERVIEW" in text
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
