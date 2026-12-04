from dataclasses import replace

import pytest

from conftest import CONFIG
from longhaul.catalog import build_catalog
from longhaul.config import load_config
from longhaul.errors import RouteError
from longhaul.liberty import load_libraries
from longhaul.magic_cap import CapPerUm
from longhaul.magic_rules import read_magic_rules
from longhaul.model import (
    RouteInputs, WireModel, default_route, resolve_over, validate_route, wire_model,
)
from longhaul.techlef import read_tech_lef


def fake_cap(geometry):
    return CapPerUm(500.0, 40.0, 0.0, 0.0)


@pytest.fixture(scope="module")
def setup():
    cfg = load_config(CONFIG)
    libs, pvt, _ = load_libraries(cfg)
    catalog = build_catalog(cfg, libs)
    stack = read_tech_lef(cfg.lef_files[0])
    rules = read_magic_rules(cfg.magic_tech, cfg.magic_style)
    return cfg, pvt, catalog, stack, rules


def route(setup, **changes):
    cfg, _, catalog, stack, _ = setup
    return replace(default_route(cfg, catalog, stack), **changes)


def test_metal4_min_width_at_ss(setup):
    w = wire_model(*setup, route(setup, layer="Metal4"), cap_fn=fake_cap)
    assert isinstance(w, WireModel)
    assert w.width_um == pytest.approx(0.20) and w.spacing_um == pytest.approx(0.21)
    assert w.r_ohm_per_um == pytest.approx(0.103 / 0.2 * (1 + 3500e-6 * (125 - 26.85)))
    assert w.c_f_per_um == pytest.approx(540e-18 * 1.1)
    assert w.cap == CapPerUm(500.0, 40.0, 0.0, 0.0)
    assert (w.cuts, w.via_up_ohm, w.via_down_ohm) == (1, pytest.approx(60.0), pytest.approx(60.0))
    assert w.via_down_end_ohm == pytest.approx(60.0)


def test_two_cuts_and_wide_wire(setup):
    assert wire_model(*setup, route(setup, via_cuts=2), cap_fn=fake_cap).via_up_ohm == pytest.approx(30.0)
    w = wire_model(*setup, route(setup, width_factor=7.0, via_cuts=1), cap_fn=fake_cap)
    assert (w.cuts, w.via_up_ohm) == (2, pytest.approx(30.0))
    assert wire_model(*setup, route(setup, width_factor=2.0), cap_fn=fake_cap).spacing_um == pytest.approx(0.24)


def test_topmetal_and_metal1_vias(setup):
    top = route(setup, layer="TopMetal1", ground_plane="Metal4", over_layer="none")
    assert wire_model(*setup, top, cap_fn=fake_cap).via_up_ohm == pytest.approx(64.0)
    m1 = route(setup, layer="Metal1", ground_plane="FOX", over_layer="TopMetal1")
    w = wire_model(*setup, m1, cap_fn=fake_cap)
    assert (w.via_up_ohm, w.via_down_ohm, w.via_down_end_ohm) == (0.0, 0.0, 0.0)


def test_cap_geometry_for_default_route(setup):
    seen = []

    def spy(geometry):
        seen.append(geometry)
        return CapPerUm(500.0, 40.0, 0.0, 0.0)

    wire_model(*setup, route(setup), cap_fn=spy)
    (g,) = seen
    assert (g.layer, g.width_um, g.spacing_um, g.below, g.above, g.variant) == (
        "metal4", 0.2, 0.21, "metal3", "metal5", "hrhc")


def test_cap_geometry_fox_and_none(setup):
    seen = []
    wire_model(*setup, route(setup, ground_plane="FOX", over_layer="none"),
               cap_fn=lambda g: seen.append(g) or CapPerUm(1.0, 1.0, 0.0, 0.0))
    assert (seen[0].below, seen[0].above) == (None, None)


def test_resolve_over_and_default_route(setup):
    cfg, _, catalog, stack, _ = setup
    assert resolve_over(stack, "Metal4", "top") == "TopMetal1"
    assert resolve_over(stack, "TopMetal1", "top") == "none"
    assert resolve_over(stack, "Metal4", "Metal5") == "Metal5"
    r = default_route(cfg, catalog, stack)
    assert isinstance(r, RouteInputs)
    assert (r.family, r.drive, r.layer, r.over_layer, r.length_um, r.end_load) == (
        "buf", 4, "Metal4", "TopMetal1", 5000.0, True)
    assert r.vth == catalog.vths()[0]
    validate_route(cfg, catalog, stack, r)


@pytest.mark.parametrize("change,field", [
    ({"length_um": 0}, "length_um"), ({"width_factor": 0.5}, "width_factor"),
    ({"spacing_factor": 0.5}, "spacing_factor"), ({"cap_multiplier": 0.0}, "cap_multiplier"),
    ({"supply_pin_ohms": -1.0}, "supply_pin_ohms"),
    ({"ground_plane": "Metal4"}, "ground_plane"), ({"over_layer": "Metal3"}, "over_layer"),
    ({"via_cuts": 3}, "via_cuts"), ({"drive": 3}, "drive"),
    ({"vth": "nope"}, "vth")])
def test_validate_route_rejects(setup, change, field):
    cfg, _, catalog, stack, _ = setup
    with pytest.raises(RouteError, match=field):
        validate_route(cfg, catalog, stack, route(setup, **change))


def test_validate_route_checks_end_load_cell(setup):
    cfg, _, catalog, stack, _ = setup
    bad = replace(cfg, end_load_drive=999)
    with pytest.raises(RouteError, match="end_load"):
        validate_route(bad, catalog, stack, route(setup))
    validate_route(bad, catalog, stack, route(setup, end_load=False))
