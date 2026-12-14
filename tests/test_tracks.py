"""Track-snapped geometry: neighbors on the nearest track that clears the minimum space."""

from dataclasses import replace

import pytest

from longhaul.errors import RouteError
from longhaul.model import default_route, track_geometry, validate_route, wire_geometry
from longhaul.techlef import read_tech_lef


def _route(pdk, layer, width_factor=1.0, spacing_factor=1.0):
    return replace(default_route(pdk.cfg, pdk.catalog, pdk.stack),
                   layer=layer, width_factor=width_factor, spacing_factor=spacing_factor)


@pytest.mark.parametrize("layer,wf,sf,direction,pitch,tracks,width,min_space,space", [
    ("Metal1", 1.0, 1.0, "HORIZONTAL", 0.42, 1, 0.16, 0.18, 0.26),  # #12's sketch
    ("Metal2", 1.0, 1.0, "VERTICAL", 0.48, 1, 0.20, 0.21, 0.28),
    ("Metal1", 1.5, 1.0, "HORIZONTAL", 0.42, 1, 0.24, 0.18, 0.18),  # exact fit
    ("Metal2", 1.5, 1.0, "VERTICAL", 0.48, 2, 0.30, 0.21, 0.66),  # one skipped track
    ("Metal1", 1.0, 1.5, "HORIZONTAL", 0.42, 2, 0.16, 0.27, 0.68),  # spacing skips a track
    ("TopMetal1", 1.0, 1.0, "HORIZONTAL", 3.28, 1, 1.64, 1.64, 1.64),
    ("TopMetal1", 2.0, 1.0, "HORIZONTAL", 3.28, 2, 3.28, 1.64, 3.28),  # width = pitch
    ("TopMetal1", 3.0, 1.0, "HORIZONTAL", 3.28, 2, 4.92, 1.64, 1.64),  # width > pitch
])
def test_track_geometry(pdk, layer, wf, sf, direction, pitch, tracks, width, min_space, space):
    g = track_geometry(pdk.stack, _route(pdk, layer, wf, sf))
    assert g.layer == layer
    assert g.direction == direction
    assert g.tracks == tracks
    assert g.pitch_um == pytest.approx(pitch)
    assert g.width_um == pytest.approx(width)
    assert g.min_space_um == pytest.approx(min_space)
    assert g.space_um == pytest.approx(space)
    assert g.skipped == tracks - 1


def test_exact_fit_is_exact(pdk):
    assert track_geometry(pdk.stack, _route(pdk, "Metal1", 1.5)).exact is True
    assert track_geometry(pdk.stack, _route(pdk, "Metal1", 1.0)).exact is False


def _lef_stack(tmp_path, body):
    path = tmp_path / "t.lef"
    path.write_text(body)
    return read_tech_lef(path)


def test_float_noise_does_not_skip_a_track(tmp_path, pdk):
    # 0.3 - 0.1 < 0.2 in floating point, but on the 1e-6 grid it is an exact fit.
    stack = _lef_stack(tmp_path, (
        "LAYER M1\n  TYPE ROUTING ;\n  DIRECTION HORIZONTAL ;\n  PITCH 0.3 ;\n"
        "  WIDTH 0.1 ;\n  SPACING 0.2 ;\nEND M1\n"))
    g = track_geometry(stack, replace(_route(pdk, "M1")))
    assert g.tracks == 1
    assert g.space_um == pytest.approx(0.2)
    assert g.exact is True


def test_width_search_crosses_a_track_boundary(pdk):
    at_1_5 = track_geometry(pdk.stack, _route(pdk, "Metal1", 1.5))
    at_2_0 = track_geometry(pdk.stack, _route(pdk, "Metal1", 2.0))
    assert (at_1_5.tracks, at_1_5.space_um) == (1, pytest.approx(0.18))
    assert (at_2_0.tracks, at_2_0.space_um) == (2, pytest.approx(0.52))


def test_wire_geometry_spacing_is_the_snapped_space(pdk):
    route = _route(pdk, "Metal1")
    assert wire_geometry(pdk.stack, route)[1] == track_geometry(pdk.stack, route).space_um


def test_missing_pitch_is_a_route_error(tmp_path, pdk):
    stack = _lef_stack(tmp_path, (
        "LAYER M2\n  TYPE ROUTING ;\n  DIRECTION VERTICAL ;\n"
        "  WIDTH 0.2 ;\n  SPACING 0.21 ;\nEND M2\n"))
    with pytest.raises(RouteError, match=r"^layer: M2 has no track pitch"):
        track_geometry(stack, _route(pdk, "M2"))


def test_missing_direction_is_a_route_error(tmp_path, pdk):
    stack = _lef_stack(tmp_path, (
        "LAYER M2\n  TYPE ROUTING ;\n  PITCH 0.48 ;\n"
        "  WIDTH 0.2 ;\n  SPACING 0.21 ;\nEND M2\n"))
    with pytest.raises(RouteError, match=r"^layer: M2 has no preferred routing direction"):
        track_geometry(stack, _route(pdk, "M2"))


def test_validate_route_reports_missing_track_data(tmp_path, pdk):
    stack = _lef_stack(tmp_path, (
        "LAYER M2\n  TYPE ROUTING ;\n  DIRECTION VERTICAL ;\n"
        "  WIDTH 0.2 ;\n  SPACING 0.21 ;\nEND M2\n"))
    route = replace(_route(pdk, "M2"), below_layer="FOX", above_layer="none")
    with pytest.raises(RouteError, match="layer: M2 has no track pitch"):
        validate_route(pdk.cfg, pdk.catalog, stack, route)
