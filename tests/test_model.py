import itertools
from dataclasses import replace

import pytest
from helpers import PlaneChoiceBackend, SiteWireRCBackend, fake_cap, route

from longhaul.errors import ConfigError, RouteError
from longhaul.magic_cap import CapPerUm
from longhaul.model import (
    RouteInputs,
    WireModel,
    above_choices,
    applied_vdd,
    below_choices,
    default_route,
    end_spec,
    paired_above_choices,
    paired_below_choices,
    plane_pair_supported,
    resolve_above,
    resolve_below,
    resolve_config_planes,
    route_facts,
    tran_bounds_ns,
    validate_route,
    wire_from_backend,
    wire_model,
)
from longhaul.wire_rc import AnalyticalWireRCBackend, RCPerUm


def exact(value):
    """pytest.approx with no absolute floor: the default abs=1e-12 would make an
    assertion on a picofarad or femtojoule value vacuous."""
    return pytest.approx(value, rel=1e-9, abs=0.0)


def test_end_spec_variants(pdk):
    cfg, catalog = pdk.cfg, pdk.catalog
    r = route(pdk)
    assert end_spec(cfg, catalog, r).kind == "end_load"
    assert end_spec(cfg, catalog, r).cell.name == "sg13cmos5l_buf_4"
    # Even if a caller passes end_load=False, RouteInputs forces it always on.
    assert end_spec(cfg, catalog, replace(r, end_load=False)).kind == "end_load"
    assert end_spec(cfg, catalog, replace(r, end_load=False)).cell.name == "sg13cmos5l_buf_4"
    assert end_spec(cfg, catalog, r, "open").kind == "open"
    assert end_spec(cfg, catalog, r, "open").cell is None
    rest = end_spec(cfg, catalog, r, "restorer")
    assert (rest.kind, rest.cell.name, rest.fanout) == ("restorer", "sg13cmos5l_inv_2", 3)
    with pytest.raises(ValueError):
        end_spec(cfg, catalog, r, "nope")


def test_applied_vdd_scales_the_liberty_voltage():
    assert applied_vdd(1.08, 0.0) == exact(1.08)
    assert applied_vdd(1.08, 6.0) == exact(1.08 * 1.06)
    assert applied_vdd(0.675, 6.0) == exact(0.7155)
    assert applied_vdd(1.08, -10.0) == exact(1.08 * 0.9)


@pytest.mark.parametrize("boost", [25.0, -15.0])
def test_validate_route_rejects_an_out_of_range_boost(pdk, boost):
    cfg = pdk.cfg
    r = replace(route(pdk), vdd_boost_pct=boost)
    with pytest.raises(RouteError, match="vdd_boost_pct"):
        validate_route(cfg, pdk.catalog, pdk.stack, r)


@pytest.mark.parametrize("boost", [float("inf"), float("nan")])
def test_validate_route_rejects_a_non_finite_boost(pdk, boost):
    r = replace(route(pdk), vdd_boost_pct=boost)
    with pytest.raises(RouteError, match="vdd_boost_pct.*finite"):
        validate_route(pdk.cfg, pdk.catalog, pdk.stack, r)


def test_route_facts_record_applied_and_liberty_supply(pdk):
    cfg, catalog = pdk.cfg, pdk.catalog
    boosted = replace(route(pdk), vdd_boost_pct=6.0)
    wire = wire_model(*pdk.model_args, boosted, cap_fn=fake_cap)
    f = route_facts(cfg, pdk.pvt, catalog, boosted, wire,
                    end_spec(cfg, catalog, boosted), 4, 1000.0)
    assert f.vdd == exact(applied_vdd(pdk.pvt.voltage, 6.0))
    assert f.liberty_vdd == exact(pdk.pvt.voltage)
    # At the default boost the two supplies are the same number.
    plain = route(pdk)
    f0 = route_facts(cfg, pdk.pvt, catalog, plain,
                     wire_model(*pdk.model_args, plain, cap_fn=fake_cap),
                     end_spec(cfg, catalog, plain), 4, 1000.0)
    assert plain.vdd_boost_pct == 0.0
    assert f0.vdd == f0.liberty_vdd == exact(pdk.pvt.voltage)


def test_route_facts_splits_and_c_sw(pdk):
    cfg, catalog = pdk.cfg, pdk.catalog
    r = route(pdk)
    wire = wire_model(*pdk.model_args, r, cap_fn=fake_cap)
    f = route_facts(cfg, pdk.pvt, catalog, r, wire, end_spec(cfg, catalog, r), 4, 1000.0)
    assert f.vdd == exact(pdk.pvt.voltage)
    assert f.c_f_per_um == exact(f.c_ground_f_per_um + f.c_couple_f_per_um)
    assert f.r_total_ohm == exact(wire.r_ohm_per_um * r.length_um)
    assert f.c_total_f == exact(wire.c_f_per_um * r.length_um)
    cell = catalog.get(r.vth, r.family, r.drive)
    load = catalog.get(r.vth, cfg.end_load_family, cfg.end_load_drive)
    assert f.end_input_cap_f == exact(load.input_cap_f)
    assert f.c_sw_f == exact(f.c_total_f + 3 * cell.input_cap_f + load.input_cap_f)
    assert f.restorer_cell is None and f.cell_name == cell.name


def test_route_facts_restorer_end_counts_the_fanout(pdk):
    cfg, catalog = pdk.cfg, pdk.catalog
    r = route(pdk)
    wire = wire_model(*pdk.model_args, r, cap_fn=fake_cap)
    end = end_spec(cfg, catalog, r, "restorer")
    f = route_facts(cfg, pdk.pvt, catalog, r, wire, end, 2, 1000.0)
    rest = catalog.get(r.vth, cfg.restore_family, cfg.restore_drive)
    cell = catalog.get(r.vth, r.family, r.drive)
    assert f.end_input_cap_f == exact(rest.input_cap_f * (1 + cfg.restore_fanout))
    assert f.restorer_cell == rest.name
    assert f.c_sw_f == exact(f.c_total_f + cell.input_cap_f + f.end_input_cap_f)


def test_route_facts_open_end_charges_no_input(pdk):
    cfg, catalog = pdk.cfg, pdk.catalog
    r = route(pdk)
    wire = wire_model(*pdk.model_args, r, cap_fn=fake_cap)
    f = route_facts(cfg, pdk.pvt, catalog, r, wire, end_spec(cfg, catalog, r, "open"), 2, 1000.0)
    assert f.end_input_cap_f == 0.0


def test_open_route_facts_have_no_final_down_via(pdk):
    cfg, catalog = pdk.cfg, pdk.catalog
    r = route(pdk, length_um=50.0)
    wire = wire_model(*pdk.model_args, r, cap_fn=fake_cap)
    assert wire.via_down_end_ohm > 0  # the default receiver's pin layer is wired
    f = route_facts(cfg, pdk.pvt, catalog, r, wire, end_spec(cfg, catalog, r, "open"), 1, 1000.0)
    assert f.via_down_end_ohm == 0.0


@pytest.mark.slow
def test_magic_split_sums_to_ground(tech):
    route_ = default_route(tech.cfg, tech.catalog, tech.stack)
    wire = tech.wire(route_)
    assert (wire.below_scale, wire.above_scale) == (
        route_.below_scale, route_.above_scale)
    assert wire.c_below_f_per_um is not None
    assert wire.c_above_f_per_um is not None
    assert wire.c_sub_f_per_um is not None
    assert wire.c_below_f_per_um > 0
    assert (wire.c_below_f_per_um + wire.c_above_f_per_um + wire.c_sub_f_per_um
            == exact(wire.c_ground_raw_f_per_um))
    assert wire.c_ground_f_per_um == exact(
        wire.c_below_f_per_um * wire.below_scale
        + wire.c_above_f_per_um * wire.above_scale + wire.c_sub_f_per_um)


def test_analytic_split_is_all_substrate(pdk):
    backend = AnalyticalWireRCBackend()
    rc = backend.rc_per_um(pdk.cfg, pdk.pvt, "Metal4", 0.2, 0.28, None, None)
    assert rc.c_below_f_per_um == 0.0
    assert rc.c_above_f_per_um == 0.0
    assert rc.c_sub_f_per_um == rc.c_ground_f_per_um


def test_a_partial_or_inconsistent_split_is_refused(pdk):
    class SplitBackend(SiteWireRCBackend):
        def __init__(self, split):
            self.split = split

        def rc_per_um(self, *args, **kwargs):
            return RCPerUm(0.05, 2e-16, 1.2e-16, 0.8e-16, *self.split)

    r = route(pdk)
    message = ("wire RC backend site: under + over + substrate cap must equal "
               "the ground cap")
    for split in ((1.0e-16, None, None),
                  (1.0e-16, 1.0e-16, 1.0e-16),
                  (None, 1.0e-16, 1.0e-16)):
        with pytest.raises(ConfigError, match=message.replace("+", r"\+")):
            wire_from_backend(pdk.cfg, pdk.pvt, pdk.catalog, pdk.stack, None,
                              SplitBackend(split), r)


def test_a_backend_without_a_split_still_works(pdk):
    cfg, catalog = pdk.cfg, pdk.catalog
    r = route(pdk)
    wire = wire_from_backend(cfg, pdk.pvt, catalog, pdk.stack, None,
                             SiteWireRCBackend(), r)
    assert wire.c_below_f_per_um is None
    assert wire.c_above_f_per_um is None
    assert wire.c_sub_f_per_um is None
    assert (wire.below_scale, wire.above_scale) == (
        r.below_scale, r.above_scale)
    facts = route_facts(cfg, pdk.pvt, catalog, r, wire,
                        end_spec(cfg, catalog, r), 3, 1000.0)
    assert facts.c_below_raw_f_per_um is None
    assert facts.c_above_raw_f_per_um is None
    assert facts.c_sub_raw_f_per_um is None
    assert facts.c_ground_raw_f_per_um == exact(wire.c_ground_f_per_um)
    assert facts.c_couple_raw_f_per_um == exact(wire.c_couple_f_per_um)


def test_wire_model_fills_the_split_from_the_cap_fn(pdk):
    r = route(pdk)
    wire = wire_model(*pdk.model_args, r, cap_fn=fake_cap)
    assert (wire.below_scale, wire.above_scale) == (r.below_scale, r.above_scale)
    assert wire.c_below_f_per_um == exact(40e-18)
    assert wire.c_above_f_per_um == 0.0
    assert wire.c_sub_f_per_um == 0.0
    assert wire.c_ground_raw_f_per_um == exact(40e-18)
    assert wire.c_couple_f_per_um == exact(500e-18)


def test_wire_model_end_cell_override(pdk):
    # The restorer's pin layer decides the last stage's down-via resistance.
    r = route(pdk)
    rest = pdk.catalog.get(r.vth, pdk.cfg.restore_family, pdk.cfg.restore_drive)
    plain = wire_model(*pdk.model_args, r, cap_fn=fake_cap)
    over = wire_model(*pdk.model_args, r, cap_fn=fake_cap, end_cell=rest)
    assert over.via_down_end_ohm == exact(
        plain.via_down_end_ohm)  # every SG13CMOS5L cell pin is on Metal1
    assert over.via_up_ohm == exact(plain.via_up_ohm)


def test_metal4_min_width_at_ss(pdk):
    w = wire_model(*pdk.model_args, route(pdk, layer="Metal4"), cap_fn=fake_cap)
    assert isinstance(w, WireModel)
    assert w.width_um == pytest.approx(0.20) and w.spacing_um == pytest.approx(0.28)
    assert w.r_ohm_per_um == pytest.approx(0.103 / 0.2 * (1 + 3500e-6 * (125 - 26.85)))
    assert w.c_f_per_um == pytest.approx(540e-18, rel=1e-9, abs=0.0)
    assert w.cap == CapPerUm(500.0, 40.0, 0.0, 0.0)
    assert (w.cuts, w.via_up_ohm, w.via_down_ohm) == (1, pytest.approx(60.0), pytest.approx(60.0))
    assert w.via_down_end_ohm == pytest.approx(60.0)


def test_two_cuts_and_wide_wire(pdk):
    assert wire_model(*pdk.model_args, route(pdk, via_cuts=2), cap_fn=fake_cap).via_up_ohm == pytest.approx(30.0)
    w = wire_model(*pdk.model_args, route(pdk, width_factor=7.5, via_cuts=1), cap_fn=fake_cap)
    assert (w.cuts, w.via_up_ohm) == (2, pytest.approx(30.0))
    assert wire_model(*pdk.model_args, route(pdk, width_factor=2.0), cap_fn=fake_cap).spacing_um == pytest.approx(0.56)


def test_topmetal_and_metal1_vias(pdk):
    top = route(pdk, layer="TopMetal1", below_layer="Metal4", above_layer="none")
    assert wire_model(*pdk.model_args, top, cap_fn=fake_cap).via_up_ohm == pytest.approx(64.0)
    m1 = route(pdk, layer="Metal1", below_layer="FOX", above_layer="Metal2")
    w = wire_model(*pdk.model_args, m1, cap_fn=fake_cap)
    assert (w.via_up_ohm, w.via_down_ohm, w.via_down_end_ohm) == (0.0, 0.0, 0.0)


def test_cap_geometry_for_default_route(pdk):
    seen = []

    def spy(geometry):
        seen.append(geometry)
        return CapPerUm(500.0, 40.0, 0.0, 0.0)

    wire_model(*pdk.model_args, route(pdk), cap_fn=spy)
    (g,) = seen
    assert (g.layer, g.width_um, g.spacing_um, g.below, g.above, g.variant) == (
        "metal4", 0.2, 0.28, "metal3", "metal5", "hrhc")
    assert (g.below_density, g.above_density) == (pytest.approx(0.3), pytest.approx(0.3))
    assert (g.below_width_um, g.below_pitch_um) == (pytest.approx(0.20), pytest.approx(0.42))
    assert (g.above_width_um, g.above_pitch_um) == (pytest.approx(1.64), pytest.approx(3.28))


def test_cap_geometry_fox_and_none(pdk):
    seen = []
    wire_model(*pdk.model_args, route(pdk, below_layer="FOX", above_layer="none"),
               cap_fn=lambda g: seen.append(g) or CapPerUm(1.0, 1.0, 0.0, 0.0))
    assert (seen[0].below, seen[0].above) == (None, None)
    assert (seen[0].below_density, seen[0].above_density) == (1.0, 1.0)


def test_resolve_below_above_and_default_route(pdk):
    cfg, catalog, stack = pdk.cfg, pdk.catalog, pdk.stack
    assert below_choices(stack, "Metal1") == ("FOX",)
    assert below_choices(stack, "Metal4") == ("FOX", "Metal3")
    assert above_choices(stack, "Metal4") == ("TopMetal1", "none")
    assert above_choices(stack, "TopMetal1") == ("none",)
    assert resolve_below(stack, "Metal1", "one_below") == "FOX"
    assert resolve_below(stack, "Metal4", "one_below") == "Metal3"
    assert resolve_above(stack, "Metal4", "one_above") == "TopMetal1"
    assert resolve_above(stack, "TopMetal1", "one_above") == "none"
    r = default_route(cfg, catalog, stack)
    assert isinstance(r, RouteInputs)
    assert (r.family, r.drive, r.layer, r.below_layer, r.above_layer, r.length_um, r.end_load) == (
        "buf", 4, "Metal4", "Metal3", "TopMetal1", 5000.0, True)
    assert (r.below_density, r.above_density) == (pytest.approx(0.3), pytest.approx(0.3))
    assert r.vth == catalog.vths()[0]
    validate_route(cfg, catalog, stack, r)


def test_backend_plane_choices_are_normalized_to_stack_order(pdk):
    stack = pdk.stack
    backend = PlaneChoiceBackend(
        below={"Metal4": ("Metal2", "FOX", "Metal1")},
        above={"Metal2": ("none", "Metal4", "Metal3")})
    assert below_choices(stack, "Metal4", backend) == ("FOX", "Metal1", "Metal2")
    assert above_choices(stack, "Metal2", backend) == ("Metal3", "Metal4", "none")
    # A layer the hooks do not name keeps today's adjacent choices.
    assert below_choices(stack, "Metal3", backend) == ("FOX", "Metal2")
    assert above_choices(stack, "Metal3", backend) == ("Metal4", "none")


@pytest.mark.parametrize("below, layer", [
    ((), "Metal4"),                # empty
    (("Metal9",), "Metal4"),       # not in the stack
    (("Metal4",), "Metal4"),       # the layer itself
    (("TopMetal1",), "Metal4"),    # above the route layer
    (("fox",), "Metal4"),          # FOX misspelled
    (("none",), "Metal4"),          # the other side's sentinel
])
def test_invalid_below_choices_raise_config_error(pdk, below, layer):
    backend = PlaneChoiceBackend(below={layer: below})
    with pytest.raises(ConfigError, match="planes"):
        below_choices(pdk.stack, layer, backend)
    with pytest.raises(ConfigError, match=layer):
        below_choices(pdk.stack, layer, backend)


@pytest.mark.parametrize("above, layer", [
    ((), "Metal2"),
    (("Metal9",), "Metal2"),
    (("Metal2",), "Metal2"),
    (("Metal1",), "Metal2"),
    (("FOX",), "Metal2"),
    (("None",), "Metal2"),
])
def test_invalid_above_choices_raise_config_error(pdk, above, layer):
    backend = PlaneChoiceBackend(above={layer: above})
    with pytest.raises(ConfigError, match="planes"):
        above_choices(pdk.stack, layer, backend)


def test_validate_route_honors_backend_plane_choices(pdk):
    cfg, catalog, stack = pdk.cfg, pdk.catalog, pdk.stack
    backend = PlaneChoiceBackend(
        below={"TopMetal1": ("Metal4",), "Metal4": ("Metal1", "Metal2")})
    # A non-adjacent offered plane validates.
    validate_route(cfg, catalog, stack,
                   route(pdk, layer="Metal4", below_layer="Metal1", above_layer="none"),
                   wire_rc_backend=backend)
    # FOX on a layer that does not offer it: the backend-shaped message.
    with pytest.raises(RouteError) as caught:
        validate_route(cfg, catalog, stack,
                       route(pdk, layer="TopMetal1", below_layer="FOX", above_layer="none"),
                       wire_rc_backend=backend)
    assert str(caught.value) == (
        "below_layer: 'FOX' is not offered below TopMetal1 by the planes "
        "backend; choose one of Metal4")
    # The adjacent plane is refused too when the backend does not offer it.
    with pytest.raises(RouteError, match=r"is not offered below Metal4 by the planes backend"):
        validate_route(cfg, catalog, stack,
                       route(pdk, layer="Metal4", below_layer="Metal3", above_layer="none"),
                       wire_rc_backend=backend)


def _pair_backend(pairs=None):
    """The issue's sparse example: Metal3 offers Metal1/Metal2 and Metal4/Metal5."""
    return PlaneChoiceBackend(
        below={"Metal3": ("Metal2", "Metal1")},
        above={"Metal3": ("Metal4", "TopMetal1")},
        pairs={"Metal3": {("Metal2", "TopMetal1"), ("Metal1", "Metal4")}}
        if pairs is None else pairs)


def test_plane_pair_helpers(pdk):
    stack = pdk.stack
    backend = _pair_backend()
    assert plane_pair_supported(stack, "Metal3", "Metal2", "TopMetal1", backend)
    assert not plane_pair_supported(stack, "Metal3", "Metal2", "Metal4", backend)
    assert paired_above_choices(stack, "Metal3", "Metal2", backend) == ("TopMetal1",)
    assert paired_above_choices(stack, "Metal3", "Metal1", backend) == ("Metal4",)
    assert paired_below_choices(stack, "Metal3", backend) == ("Metal1", "Metal2")

    # A pair table that leaves one below with nothing narrows both helpers.
    sparse = _pair_backend({"Metal3": {("Metal1", "Metal4")}})
    assert paired_below_choices(stack, "Metal3", sparse) == ("Metal1",)
    assert paired_above_choices(stack, "Metal3", "Metal2", sparse) == ()
    assert paired_above_choices(stack, "Metal3", "Metal1", sparse) == ("Metal4",)


def test_a_backend_without_the_pair_hook_allows_every_pair(pdk):
    stack = pdk.stack
    backend = PlaneChoiceBackend(below={"Metal3": ("Metal2", "Metal1")},
                                 above={"Metal3": ("Metal4", "TopMetal1")})
    assert plane_pair_supported(stack, "Metal3", "Metal2", "Metal4", backend)
    assert paired_below_choices(stack, "Metal3", backend) == ("Metal1", "Metal2")
    assert paired_above_choices(stack, "Metal3", "Metal2", backend) == ("Metal4", "TopMetal1")
    # No backend at all: every combination is fine.
    assert plane_pair_supported(stack, "Metal3", "Metal2", "Metal4")
    assert plane_pair_supported(stack, "Metal3", "Metal2", "Metal4", SiteWireRCBackend())


def test_validate_route_accepts_only_the_existing_pairs(pdk):
    cfg, catalog, stack = pdk.cfg, pdk.catalog, pdk.stack
    backend = _pair_backend()
    for below, above in (("Metal2", "TopMetal1"), ("Metal1", "Metal4")):
        validate_route(cfg, catalog, stack,
                       route(pdk, layer="Metal3", below_layer=below, above_layer=above),
                       wire_rc_backend=backend)
    with pytest.raises(RouteError) as caught:
        validate_route(cfg, catalog, stack,
                       route(pdk, layer="Metal3", below_layer="Metal2",
                             above_layer="Metal4"),
                       wire_rc_backend=backend)
    assert str(caught.value) == (
        "above_layer: 'Metal4' does not pair with below_layer 'Metal2' on Metal3 "
        "in the planes backend; with Metal2 below it offers TopMetal1")


def test_validate_route_refuses_a_below_that_pairs_with_nothing(pdk):
    cfg, catalog, stack = pdk.cfg, pdk.catalog, pdk.stack
    backend = _pair_backend({"Metal3": {("Metal1", "Metal4")}})
    with pytest.raises(RouteError) as caught:
        validate_route(cfg, catalog, stack,
                       route(pdk, layer="Metal3", below_layer="Metal2",
                             above_layer="TopMetal1"),
                       wire_rc_backend=backend)
    assert str(caught.value) == (
        "below_layer: 'Metal2' pairs with no above plane on Metal3 "
        "in the planes backend")


def test_a_backend_without_the_pair_hook_validates_every_offered_pair(pdk):
    cfg, catalog, stack = pdk.cfg, pdk.catalog, pdk.stack
    backend = PlaneChoiceBackend(below={"Metal3": ("Metal2", "Metal1")},
                                 above={"Metal3": ("Metal4", "TopMetal1")})
    for below, above in itertools.product(("Metal1", "Metal2"), ("Metal4", "TopMetal1")):
        validate_route(cfg, catalog, stack,
                       route(pdk, layer="Metal3", below_layer=below, above_layer=above),
                       wire_rc_backend=backend)


def test_no_hook_backend_keeps_todays_choices_and_messages(pdk):
    cfg, catalog, stack = pdk.cfg, pdk.catalog, pdk.stack
    backend = SiteWireRCBackend()
    assert below_choices(stack, "Metal4", backend) == ("FOX", "Metal3")
    assert above_choices(stack, "Metal4", backend) == ("TopMetal1", "none")
    assert below_choices(stack, "Metal4") == below_choices(stack, "Metal4", backend)
    with pytest.raises(RouteError) as caught:
        validate_route(cfg, catalog, stack,
                       route(pdk, layer="Metal4", below_layer="Metal1", above_layer="none"),
                       wire_rc_backend=backend)
    assert str(caught.value) == (
        "below_layer: 'Metal1' must be FOX or Metal3 (the layer below Metal4)")


@pytest.mark.parametrize("change,field", [
    ({"length_um": 0}, "length_um"), ({"width_factor": 0.5}, "width_factor"),
    ({"spacing_factor": 0.5}, "spacing_factor"),
    ({"below_scale": -0.05}, "below_scale"), ({"above_scale": -0.05}, "above_scale"),
    ({"supply_pin_ohms": -1.0}, "supply_pin_ohms"),
    ({"below_layer": "Metal4"}, "below_layer"), ({"below_layer": "Metal2"}, "below_layer"),
    ({"above_layer": "Metal3"}, "above_layer"),
    ({"layer": "Metal1", "below_layer": "Metal1", "above_layer": "Metal2"}, "below_layer"),
    ({"layer": "Metal1", "below_layer": "FOX", "above_layer": "TopMetal1"}, "above_layer"),
    ({"layer": "TopMetal1", "below_layer": "Metal4", "above_layer": "TopMetal1"}, "above_layer"),
    ({"below_density": 0.0}, "below_density"), ({"below_density": 1.1}, "below_density"),
    ({"above_density": 0.05}, "above_density"), ({"above_density": 1.5}, "above_density"),
    ({"via_cuts": 3}, "via_cuts"), ({"drive": 3}, "drive"),
    ({"vth": "nope"}, "vth")])
def test_validate_route_rejects(pdk, change, field):
    cfg, catalog, stack = pdk.cfg, pdk.catalog, pdk.stack
    with pytest.raises(RouteError, match=field):
        validate_route(cfg, catalog, stack, route(pdk, **change))


def test_validate_route_checks_end_load_cell(pdk):
    cfg, catalog, stack = pdk.cfg, pdk.catalog, pdk.stack
    bad = replace(cfg, end_load_drive=999)
    with pytest.raises(RouteError, match="end_load"):
        validate_route(bad, catalog, stack, route(pdk))


@pytest.mark.parametrize("field", ["length_um", "width_factor", "spacing_factor",
                                   "below_scale", "above_scale", "supply_pin_ohms"])
@pytest.mark.parametrize("value", [float("inf"), float("nan"), float("-inf")])
def test_validate_route_rejects_non_finite(pdk, field, value):
    with pytest.raises(RouteError, match=rf"^{field}: "):
        validate_route(pdk.cfg, pdk.catalog, pdk.stack, route(pdk, **{field: value}))


def test_tran_bounds_come_from_the_configured_range(pdk):
    assert pdk.cfg.max_tran_range_ns == (0.01, 2.0)
    assert tran_bounds_ns(pdk.cfg) == (0.05, 2.0)


def test_wire_model_carries_neighbor_width_and_cap_geometry(pdk):
    seen = []

    def spy(geometry):
        seen.append(geometry)
        return CapPerUm(500.0, 40.0, 0.0, 0.0)

    plain = route(pdk, layer="Metal4", width_factor=2.0)
    wire_model(*pdk.model_args, plain, cap_fn=spy)
    assert seen[-1].neighbor_width_um == pytest.approx(0.4)
    shielded = replace(plain, shielded=True)
    wire_model(*pdk.model_args, shielded, cap_fn=spy)
    assert seen[-1].neighbor_width_um == pytest.approx(0.2)
    assert seen[-1].width_um == pytest.approx(0.4)
    wire = wire_model(*pdk.model_args, shielded, cap_fn=spy)
    assert wire.neighbor_width_um == pytest.approx(0.2)


def test_wire_from_backend_passes_neighbor_width_to_custom_backends(pdk):
    seen = []

    class NeighborBackend(SiteWireRCBackend):
        def rc_per_um(self, *args, neighbor_width_um=None, **kwargs):
            seen.append((kwargs["width_um"], neighbor_width_um))
            return RCPerUm(0.05, 2e-16, 1.2e-16, 0.8e-16, neighbor_r_ohm_per_um=0.16)

    r = replace(route(pdk, layer="Metal4", width_factor=2.0, shielded=True),
                below_layer="FOX", above_layer="none")
    wire = wire_from_backend(pdk.cfg, pdk.pvt, pdk.catalog, pdk.stack, pdk.rules,
                             NeighborBackend(), r)
    assert seen == [(0.4, 0.2)]
    assert wire.neighbor_r_ohm_per_um == 0.16

    # Older backends can have a nonlinear width dependence.
    class IgnoringBackend(SiteWireRCBackend):
        def rc_per_um(self, cfg, pvt, layer, width_um, spacing_um, below_layer,
                      above_layer, below_density=1.0, above_density=1.0,
                      rules=None, stack=None, cancel=None, neighbor_width_um=None):
            return RCPerUm(0.05 / width_um ** 2, 2e-16, 1.2e-16, 0.8e-16)

    wire = wire_from_backend(pdk.cfg, pdk.pvt, pdk.catalog, pdk.stack, pdk.rules,
                             IgnoringBackend(), r)
    assert wire.neighbor_r_ohm_per_um == pytest.approx(4 * wire.r_ohm_per_um)


def test_the_base_neighbor_width_is_the_victim_width_for_signals(pdk):
    from longhaul.model import neighbor_width_um

    r = route(pdk, layer="Metal4", width_factor=2.0)
    assert neighbor_width_um(pdk.stack, r) == pytest.approx(0.4)
    assert neighbor_width_um(pdk.stack, replace(r, shielded=True)) == pytest.approx(0.2)


def test_scales_survive_a_move_off_a_layer_that_had_no_such_plane(pdk):
    """The top layer has nothing above it, so its route has no above_scale; a
    route moved down from there takes the caller's scale, else the config's."""
    cfg = replace(pdk.cfg, layer="TopMetal1", above_layer="one_above",
                  above_scale=replace(pdk.cfg.above_scale, default=0.5))
    base = default_route(cfg, pdk.catalog, pdk.stack)
    assert (base.above_layer, base.above_scale) == ("none", 1.0)

    given = {"layer": "Metal4"}
    moved = resolve_config_planes(replace(base, **given), cfg, pdk.stack, given)
    assert (moved.above_layer, moved.above_scale) == ("TopMetal1", 0.5)

    given = {"layer": "Metal4", "above_scale": 1.5}
    moved = resolve_config_planes(replace(base, **given), cfg, pdk.stack, given)
    assert moved.above_scale == 1.5

    given = {"layer": "Metal4", "above_layer": "none", "above_scale": 1.5}
    bare = resolve_config_planes(replace(base, **given), cfg, pdk.stack, given)
    assert (bare.above_layer, bare.above_scale) == ("none", 1.0)
