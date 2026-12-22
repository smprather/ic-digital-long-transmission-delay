# tests/test_sweep_plan.py
from dataclasses import replace

import pytest

from longhaul.catalog import Catalog
from longhaul.errors import PlanError
from longhaul.grid import value_at
from longhaul.sweep import curve_label, plan_sweep
from longhaul.sweep_spec import parse_sweep


def plan(pdk, catalog=None, backend=None, **sweep):
    return plan_sweep(parse_sweep({"sweep": sweep}), pdk.cfg, catalog or pdk.catalog,
                      pdk.stack, pdk.th, wire_rc_backend=backend)


def test_sweep_routes_carry_the_sides(pdk):
    spec = parse_sweep({
        "sweep": {"x": {"param": "length_um", "values": [1000.0, 2000.0]}},
        "sides": {"period_ns": 5.0, "mode": "same",
                  "phase_deg": 30.0, "stagger": 0.1}})
    planned = plan_sweep(spec, pdk.cfg, pdk.catalog, pdk.stack, pdk.th)

    assert planned.routes
    assert all(route.sides == spec.sides.effective()
               for route in (r.route for r in planned.routes))


LENGTH = {"param": "length_um", "from": 1000.0, "to": 20000.0}
SIX_CURVES = [{"param": "drive", "values": [1, 4, 16]},
              {"param": "layer", "values": ["Metal3", "TopMetal1"]}]


def test_a_fixed_layer_resolves_the_config_plane_rules(pdk):
    cfg = replace(pdk.cfg, layer="Metal2", below_layer="one_below",
                  above_layer="one_above")
    planned = plan_sweep(parse_sweep({"sweep": {
        "x": {"param": "length_um", "values": [1000.0]},
        "fixed": {"layer": "Metal3"}}}), cfg, pdk.catalog, pdk.stack, pdk.th)

    routes = [r.route for r in planned.routes]
    assert routes
    assert all((r.layer, r.below_layer, r.above_layer) == ("Metal3", "Metal2", "Metal4")
               for r in routes)


def test_the_budget_is_split_across_curves_with_endpoints_kept(pdk):
    p = plan(pdk, x=LENGTH, group_by=SIX_CURVES, max_points=200)
    assert len(p.x_values) == 33 and (p.x_values[0], p.x_values[-1]) == (1000.0, 20000.0)
    assert all(x % 100.0 == 0 for x in p.x_values)
    assert len(p.routes) == 198 and len(p.curves) == 6
    assert curve_label(p.routes[0].points[0].curve) == "drive=1, layer=Metal3"
    assert [r.route.length_um for r in p.routes[:33]] == list(p.x_values)


def test_a_short_grid_is_not_padded(pdk):
    p = plan(pdk, x={"param": "width_factor", "from": 1.0, "to": 2.0})
    assert p.x_values == (1.0, 1.5, 2.0)


def test_values_snap_to_the_grid_and_dedupe(pdk):
    p = plan(pdk, x={"param": "below_scale", "values": [1.10, 1.12, 1.3]})
    assert p.x_values == (1.1, 1.3)


def test_fixed_route_values_keep_their_precision(pdk):
    p = plan(pdk, x={"param": "below_scale", "values": [1.10, 1.12, 1.3]},
             fixed={"length_um": 3000.1234, "width_factor": 1.25, "max_tran_ns": 0.47})
    assert p.x_values == (1.1, 1.3)
    assert len(p.routes) == 2
    assert all(item.route.length_um == 3000.1234 and item.route.width_factor == 1.25
               for item in p.routes)
    assert all(point.max_tran_ns == 0.47 for item in p.routes for point in item.points)


def test_grouping_by_sigma_makes_a_curve_per_sigma_without_touching_routes(pdk):
    p = plan(pdk, x={"param": "length_um", "values": [1000.0, 2000.0]},
             group_by=[{"param": "sigma", "values": [1.0, 3.0]}])
    assert len(p.routes) == 2 and len(p.curves) == 2
    assert {pt.sigma for r in p.routes for pt in r.points} == {1.0, 3.0}
    assert curve_label(p.routes[0].points[0].curve) == "sigma=1"
    assert {r.route.length_um for r in p.routes} == {1000.0, 2000.0}


def test_sigma_as_the_x_axis(pdk):
    p = plan(pdk, x={"param": "sigma", "from": 0.0, "to": 2.0, "count": 3})
    assert p.x_values == (0.0, 1.0, 2.0)
    assert len(p.routes) == 1
    assert [pt.x for pt in p.routes[0].points] == [0.0, 1.0, 2.0]
    assert [pt.sigma for pt in p.routes[0].points] == [0.0, 1.0, 2.0]


def test_a_width_sweep_snaps_its_default_to_itself(pdk):
    from longhaul.config import Range

    cfg = replace(pdk.cfg, width_factor=Range(1.15, 1.05, 2.05, 0.1))
    p = plan_sweep(parse_sweep({"sweep": {
        "x": {"param": "width_factor", "values": [1.15]}, "max_points": 10}}),
        cfg, pdk.catalog, pdk.stack, pdk.th)
    assert p.x_values == (1.15,)
    assert p.routes[0].route.width_factor == 1.15


def test_sweep_values_are_the_slider_grid(pdk):
    p = plan(pdk, x={"param": "below_scale"})
    assert p.x_values == tuple(value_at(0.0, 0.05, k) for k in range(41))


@pytest.mark.parametrize("sweep, match", [
    ({"x": LENGTH, "group_by": [{"param": "drive"}, {"param": "layer"}], "max_points": 20},
     r"25 curves exceed max_points = 20"),
    ({"x": {"param": "length_um", "from": 1000.0, "to": 2000.0},
      "group_by": [{"param": "drive"}], "max_points": 9}, r"at least 2"),
    ({"x": {"param": "layer"}, "group_by": [{"param": "drive"}], "max_points": 20},
     r"max_points = 20"),
    ({"x": {"param": "layer"}, "group_by": [{"param": "below_layer"}]}, r"below_layer"),
    ({"x": {"param": "drive"}, "group_by": [{"param": "layer"}, {"param": "vth"},
      {"param": "max_tran_ns", "values": [0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8]}],
      "max_points": 10000}, r"32"),
    ({"x": {"param": "length_um"}}, r"sweep\.x.*from and to"),
    ({"x": {"param": "length_um", "from": 2000.0, "to": 1000.0}}, r"sweep\.x"),
    ({"x": {"param": "layer", "values": ["Metal9"]}}, r"Metal9"),
    ({"x": {"param": "layer"}, "below": "Metal9"}, r"sweep\.below"),
    ({"x": {"param": "drive"}, "fixed": {"layer": "Metal9"}}, r"no valid points.*Metal9"),
])
def test_refusals(pdk, sweep, match):
    with pytest.raises(PlanError, match=match):
        plan(pdk, **sweep)


def test_max_tran_costs_nothing(pdk):
    p = plan(pdk, x=LENGTH, max_points=10,
             group_by=[{"param": "max_tran_ns", "values": [1.0, 0.3, 0.5]}])
    assert len(p.routes) == 10 and p.point_count == 30 and len(p.curves) == 3
    assert [pt.max_tran_ns for pt in p.routes[0].points] == [0.3, 0.5, 1.0]


def test_max_tran_on_x_plots_every_grid_value(pdk):
    p = plan(pdk, x={"param": "max_tran_ns", "from": 0.1, "to": 1.0},
             group_by=[{"param": "drive", "values": [1, 4]}])
    assert len(p.routes) == 2 and len(p.x_values) == 19
    assert [pt.x for pt in p.routes[0].points] == list(p.x_values)


def test_limits_outside_the_configured_span_are_skipped_and_listed(pdk):
    p = plan(pdk, x={"param": "drive", "values": [1, 4]},
             group_by=[{"param": "max_tran_ns", "values": [0.5, 3.0]}])
    assert all([pt.max_tran_ns for pt in r.points] == [0.5] for r in p.routes)
    assert len(p.skipped) == 2 and all(
        "3" in s and "0.05..2 ns span" in s for s in p.skipped)


def test_missing_cells_are_skipped_and_listed(pdk):
    cells = {k: v for k, v in pdk.catalog.cells.items() if k != ("std", "inv", 16)}
    p = plan(pdk, catalog=Catalog(cells), x={"param": "drive", "values": [4, 16]},
             group_by=[{"param": "family", "values": ["buf", "inv"]}])
    assert len(p.routes) == 3
    assert len(p.skipped) == 1 and "family=inv" in p.skipped[0] and "no such cell" in p.skipped[0]


def test_below_and_above_rules_follow_the_layer(pdk):
    p = plan(pdk, x={"param": "layer"})
    assert [(r.route.layer, r.route.below_layer, r.route.above_layer) for r in p.routes] == [
        ("Metal1", "FOX", "Metal2"), ("Metal2", "Metal1", "Metal3"),
        ("Metal3", "Metal2", "Metal4"), ("Metal4", "Metal3", "TopMetal1"),
        ("TopMetal1", "Metal4", "none")]
    p = plan(pdk, x={"param": "layer"}, below="fox", above="one_above")
    assert [(r.route.below_layer, r.route.above_layer) for r in p.routes] == [
        ("FOX", "Metal2"), ("FOX", "Metal3"), ("FOX", "Metal4"),
        ("FOX", "TopMetal1"), ("FOX", "none")]
    p = plan(pdk, x={"param": "layer"}, below="one_below", above="none")
    assert [(r.route.below_layer, r.route.above_layer) for r in p.routes] == [
        ("FOX", "none"), ("Metal1", "none"), ("Metal2", "none"),
        ("Metal3", "none"), ("Metal4", "none")]


def test_a_layer_sweep_keeps_an_explicit_below_scale(pdk):
    # The config starts on FOX (which normalizes any scale to 1.0). The layer
    # rule must move the plane before the route sees the requested scale.
    cfg = replace(pdk.cfg, below_layer="FOX")
    p = plan_sweep(parse_sweep({"sweep": {
        "name": "scales", "max_points": 6, "below": "one_below",
        "x": {"param": "layer", "values": ["Metal3", "Metal4"]},
        "group_by": [{"param": "below_scale", "values": [0.5, 1.5]}]}}),
        cfg, pdk.catalog, pdk.stack, pdk.th)
    assert p.skipped == ()
    for item in p.routes:
        curve = dict(item.points[0].curve)
        assert item.route.below_layer == {
            "Metal3": "Metal2", "Metal4": "Metal3"}[item.route.layer]
        assert item.route.below_scale == curve["below_scale"]


def test_a_layer_sweep_keeps_fixed_scales_after_plane_resolution(pdk):
    cfg = replace(pdk.cfg, layer="Metal2", below_layer="FOX", above_layer="none")
    p = plan_sweep(parse_sweep({"sweep": {
        "max_points": 6, "below": "one_below", "above": "one_above",
        "x": {"param": "layer", "values": ["Metal2", "Metal3"]},
        "fixed": {"below_scale": 0.4, "above_scale": 0.6}}}),
        cfg, pdk.catalog, pdk.stack, pdk.th)
    assert p.skipped == ()
    assert all((item.route.below_scale, item.route.above_scale) == (0.4, 0.6)
               for item in p.routes)


def test_a_layer_sweep_keeps_raw_config_scale_defaults(pdk):
    # default_route would normalize these to 1.0 because the config starts on
    # FOX/none; the layer sweep resolves both planes to metal, so the raw
    # configured defaults must survive.
    cfg = replace(
        pdk.cfg, below_layer="FOX", above_layer="none",
        below_scale=replace(pdk.cfg.below_scale, default=0.25),
        above_scale=replace(pdk.cfg.above_scale, default=0.35))
    p = plan_sweep(parse_sweep({"sweep": {
        "max_points": 6, "below": "one_below", "above": "one_above",
        "x": {"param": "layer", "values": ["Metal2", "Metal3"]}}}),
        cfg, pdk.catalog, pdk.stack, pdk.th)
    assert p.skipped == ()
    assert all((item.route.below_scale, item.route.above_scale) == (0.25, 0.35)
               for item in p.routes)


@pytest.mark.parametrize("scale_is_x", [True, False])
def test_a_below_plane_axis_keeps_the_scale_in_either_axis_order(pdk, scale_is_x):
    cfg = replace(pdk.cfg, below_layer="one_below")
    scale_axis = {"param": "below_scale", "values": [0.5, 1.5]}
    layer_axis = {"param": "below_layer", "values": ["FOX", "Metal3"]}
    p = plan_sweep(parse_sweep({"sweep": {
        "max_points": 6, "fixed": {"layer": "Metal4"},
        "x": scale_axis if scale_is_x else layer_axis,
        "group_by": [layer_axis if scale_is_x else scale_axis]}}),
        cfg, pdk.catalog, pdk.stack, pdk.th)
    assert p.skipped == ()
    for item in p.routes:
        point = item.points[0]
        curve = dict(point.curve)
        scale = point.x if scale_is_x else curve["below_scale"]
        expected_layer = curve["below_layer"] if scale_is_x else point.x
        assert item.route.below_layer == expected_layer
        expected = 1.0 if item.route.below_layer == "FOX" else scale
        assert item.route.below_scale == expected


@pytest.mark.parametrize("scale_is_x", [True, False])
def test_an_above_plane_axis_keeps_the_scale_in_either_axis_order(pdk, scale_is_x):
    cfg = replace(pdk.cfg, below_layer="one_below", above_layer="one_above")
    scale_axis = {"param": "above_scale", "values": [0.5, 1.5]}
    layer_axis = {"param": "above_layer", "values": ["none", "Metal4"]}
    p = plan_sweep(parse_sweep({"sweep": {
        "max_points": 6, "fixed": {"layer": "Metal3"},
        "x": scale_axis if scale_is_x else layer_axis,
        "group_by": [layer_axis if scale_is_x else scale_axis]}}),
        cfg, pdk.catalog, pdk.stack, pdk.th)
    assert p.skipped == ()
    for item in p.routes:
        point = item.points[0]
        curve = dict(point.curve)
        scale = point.x if scale_is_x else curve["above_scale"]
        expected_layer = curve["above_layer"] if scale_is_x else point.x
        assert item.route.above_layer == expected_layer
        expected = 1.0 if item.route.above_layer == "none" else scale
        assert item.route.above_scale == expected


# --- Task 11: a concrete layer rule must serve every swept layer --------------

LAYER_X = {"param": "layer", "values": ["Metal2", "Metal1", "Metal3"]}


def test_a_concrete_below_layer_that_cannot_apply_is_refused_with_the_fix(pdk):
    with pytest.raises(PlanError) as caught:
        plan(pdk, x=LAYER_X, below="Metal1")
    assert str(caught.value) == (
        "Routing layer is free but Metal below is fixed to Metal1, which only "
        "Metal2 can sit on (Metal1, Metal3 dropped). Set Metal below to a rule "
        "(one below, fox) or lock the layer.")


def test_a_concrete_above_layer_that_cannot_apply_is_refused_with_the_fix(pdk):
    with pytest.raises(PlanError) as caught:
        plan(pdk, x=LAYER_X, above="Metal2")
    assert str(caught.value) == (
        "Routing layer is free but Metal above is fixed to Metal2, which only "
        "Metal1 can sit under (Metal2, Metal3 dropped). Set Metal above to a "
        "rule (one above, none) or lock the layer.")


def test_a_concrete_plane_on_a_layer_group_axis_is_refused(pdk):
    with pytest.raises(PlanError, match=r"Metal below is fixed to Metal1"):
        plan(pdk, x={"param": "drive", "values": [4]},
             group_by=[{"param": "layer", "values": ["Metal1", "Metal2"]}],
             below="Metal1")


def test_a_concrete_plane_compatible_with_every_swept_layer_is_allowed(pdk):
    p = plan(pdk, x={"param": "layer", "values": ["Metal2"]},
             below="Metal1", above="Metal3")
    assert [(r.route.layer, r.route.below_layer, r.route.above_layer)
            for r in p.routes] == [("Metal2", "Metal1", "Metal3")]
    assert p.skipped == ()


def test_the_plan_records_the_resolved_below_and_above_of_every_layer(pdk):
    p = plan(pdk, x={"param": "layer", "values": ["Metal2", "Metal3"]})
    assert [(r.layer, r.below_rule, r.below, r.above_rule, r.above) for r in p.layer_rules] == [
        ("Metal2", "one_below", "Metal1", "one_above", "Metal3"),
        ("Metal3", "one_below", "Metal2", "one_above", "Metal4")]
    assert p.skipped == ()


def test_a_refused_width_is_skipped_and_never_asked_at_run(pdk, tmp_path):
    from functools import partial
    from types import SimpleNamespace

    from helpers import WidthLimitBackend, fake_tech
    from helpers import route as make_route

    from longhaul.model import rc_precheck, wire_geometry

    narrow = wire_geometry(pdk.stack, make_route(pdk, layer="Metal4", width_factor=1.0))[0]
    wide = wire_geometry(pdk.stack, make_route(pdk, layer="Metal4", width_factor=4.0))[0]
    backend = WidthLimitBackend("Metal4", (narrow + wide) / 2)
    tech = fake_tech(pdk, tmp_path, wire_rc_backend=backend)
    spec = parse_sweep({"sweep": {
        "x": {"param": "width_factor", "values": [1.0, 4.0]},
        "fixed": {"layer": "Metal4"}}})
    planned = plan_sweep(spec, pdk.cfg, pdk.catalog, pdk.stack, pdk.th,
                         wire_rc_backend=backend,
                         rc_precheck=partial(rc_precheck, tech))
    assert [r.route.width_factor for r in planned.routes] == [1.0]
    assert len(planned.skipped) == 1
    # The bare KeyError argument, not str(KeyError(...)) with its quotes.
    assert ("wire RC: planes: KeyError: Metal4 has no table entry"
            in planned.skipped[0])

    before = backend.calls

    def fake_solve(tech_, route_, limit, **kwargs):
        tech_.wire(route_)  # the run's wire path: answers come from the memo
        return SimpleNamespace(status="met")

    from longhaul.sweep import run_sweep

    results = list(run_sweep(tech, planned, "sweep-test", solve_fn=fake_solve))
    assert results and all(result.result is not None for result in results)
    assert backend.calls == before


def test_explicit_local_job_limit_enables_overlapping_sweep_points(pdk, tmp_path):
    from threading import Barrier

    from helpers import fake_sweep_solve, fake_tech

    from longhaul.sweep import run_sweep

    tech = fake_tech(pdk, tmp_path)
    tech.cfg = replace(tech.cfg, local_max_jobs=2)
    planned = plan(pdk, x={"param": "length_um", "values": [1000.0, 2000.0]})
    active = Barrier(2, timeout=3)

    def solve_together(*args, **kwargs):
        active.wait()
        return fake_sweep_solve(*args, **kwargs)

    results = list(run_sweep(tech, planned, "parallel-local", solve_fn=solve_together))
    assert len(results) == 2 and all(result.result is not None for result in results)


def test_run_sweep_prechecks_a_plan_built_without_the_planner(pdk, tmp_path):
    from types import SimpleNamespace

    from helpers import WidthLimitBackend, fake_tech
    from helpers import route as make_route

    from longhaul.model import wire_geometry
    from longhaul.sweep import run_sweep

    narrow = wire_geometry(pdk.stack, make_route(pdk, layer="Metal4", width_factor=1.0))[0]
    wide = wire_geometry(pdk.stack, make_route(pdk, layer="Metal4", width_factor=4.0))[0]
    backend = WidthLimitBackend("Metal4", (narrow + wide) / 2)
    tech = fake_tech(pdk, tmp_path, wire_rc_backend=backend)
    spec = parse_sweep({"sweep": {
        "x": {"param": "width_factor", "values": [1.0, 4.0]},
        "fixed": {"layer": "Metal4"}}})
    planned = plan_sweep(spec, pdk.cfg, pdk.catalog, pdk.stack, pdk.th,
                         wire_rc_backend=backend)  # no planner-side precheck
    assert [r.route.width_factor for r in planned.routes] == [1.0, 4.0]
    assert backend.calls == 0

    solved = []

    def fake_solve(tech_, route_, limit, **kwargs):
        tech_.wire(route_)
        solved.append(route_.width_factor)
        return SimpleNamespace(status="met")

    results = list(run_sweep(tech, planned, "sweep-test", solve_fn=fake_solve))
    assert solved == [1.0]
    # One evaluation per distinct geometry, all before the first solve; the
    # solve itself reads the memo.
    assert backend.calls == 2
    by_width = {result.route.width_factor: result for result in results}
    assert by_width[1.0].result is not None
    assert by_width[4.0].result is None
    assert ("wire RC: planes: KeyError: Metal4 has no table entry"
            in by_width[4.0].error)


def test_a_nan_capacitance_is_refused_at_plan_time(pdk, tmp_path):
    from functools import partial

    from helpers import NanCapBackend, fake_tech
    from helpers import route as make_route

    from longhaul.model import rc_precheck, wire_geometry

    narrow = wire_geometry(pdk.stack, make_route(pdk, layer="Metal4", width_factor=1.0))[0]
    wide = wire_geometry(pdk.stack, make_route(pdk, layer="Metal4", width_factor=4.0))[0]
    backend = NanCapBackend("Metal4", (narrow + wide) / 2)
    tech = fake_tech(pdk, tmp_path, wire_rc_backend=backend)
    spec = parse_sweep({"sweep": {
        "x": {"param": "width_factor", "values": [1.0, 4.0]},
        "fixed": {"layer": "Metal4"}}})
    planned = plan_sweep(spec, pdk.cfg, pdk.catalog, pdk.stack, pdk.th,
                         wire_rc_backend=backend,
                         rc_precheck=partial(rc_precheck, tech))
    assert [r.route.width_factor for r in planned.routes] == [1.0]
    assert len(planned.skipped) == 1
    assert "wire RC: planes: ConfigError:" in planned.skipped[0]
    assert "c=nan" in planned.skipped[0]


def test_a_missing_plane_pair_skips_the_layer_with_the_route_reason(pdk):
    from helpers import PlaneChoiceBackend

    backend = PlaneChoiceBackend(
        below={"Metal3": ("Metal2",)},
        above={"Metal3": ("Metal4", "TopMetal1")},
        pairs={"Metal3": {("Metal2", "TopMetal1")}})
    p = plan(pdk, x={"param": "layer", "values": ["Metal2", "Metal3"]},
             backend=backend)
    assert [r.route.layer for r in p.routes] == ["Metal2"]
    assert len(p.skipped) == 1
    assert ("above_layer: 'Metal4' does not pair with below_layer 'Metal2' on Metal3 "
            "in the planes backend; with Metal2 below it offers TopMetal1") in p.skipped[0]
    by_layer = {rule.layer: rule for rule in p.layer_rules}
    assert by_layer["Metal3"].above is None and not by_layer["Metal3"].usable
    assert "does not pair" in by_layer["Metal3"].reason


def test_backend_without_fox_skips_the_layer_under_a_fox_rule(pdk):
    from helpers import PlaneChoiceBackend

    backend = PlaneChoiceBackend(below={"TopMetal1": ("Metal4",)})
    p = plan(pdk, x={"param": "layer"}, below="fox", backend=backend)
    assert [r.route.layer for r in p.routes] == ["Metal1", "Metal2", "Metal3", "Metal4"]
    assert all(r.route.below_layer == "FOX" for r in p.routes)
    assert any("TopMetal1" in s for s in p.skipped)
    by_layer = {rule.layer: rule for rule in p.layer_rules}
    assert by_layer["TopMetal1"].below is None and not by_layer["TopMetal1"].usable
    assert by_layer["TopMetal1"].reason == (
        "below_layer: 'FOX' is not offered below TopMetal1 by the planes "
        "backend; choose one of Metal4")


def test_backend_offers_a_non_adjacent_below_plane(pdk):
    from helpers import PlaneChoiceBackend

    backend = PlaneChoiceBackend(below={"Metal3": ("Metal1",)})
    p = plan(pdk, x={"param": "layer", "values": ["Metal3"]}, below="Metal1",
             backend=backend)
    assert [(r.route.layer, r.route.below_layer) for r in p.routes] == [("Metal3", "Metal1")]
    assert p.skipped == ()


def test_below_layer_axis_on_a_fixed_layer_takes_the_backend_choices(pdk):
    from helpers import PlaneChoiceBackend

    backend = PlaneChoiceBackend(below={"Metal4": ("Metal2", "FOX", "Metal1")})
    p = plan(pdk, x={"param": "below_layer"}, fixed={"layer": "Metal4"}, backend=backend)
    assert p.x_values == ("FOX", "Metal1", "Metal2")
    assert {r.route.below_layer for r in p.routes} == {"FOX", "Metal1", "Metal2"}


def test_a_fixed_layer_has_no_layer_rules(pdk):
    assert plan(pdk, x={"param": "drive", "values": [1, 4]}).layer_rules == ()


def test_the_described_plan_names_the_actual_below_and_above(pdk, tmp_path):
    from helpers import fake_tech

    from longhaul.sweep import describe, preview
    p = plan(pdk, x={"param": "layer", "values": ["Metal2"]}, below="Metal1")
    lines = describe(p, preview(fake_tech(pdk, tmp_path), p))
    text = "\n".join(lines)
    assert "Metal2: layer below Metal1" in text
    assert p.skipped == ()


def test_wide_wires_take_the_smallest_feasible_via_cut_count(pdk):
    p = plan(pdk, x={"param": "width_factor"}, fixed={"layer": "Metal4", "via_cuts": 1})
    by_width = {r.route.width_factor: r.route.via_cuts for r in p.routes}
    assert by_width[1.0] == 1 and by_width[10.0] == 2

    # An explicitly swept cut count is a real choice: one cut on a wide wire is
    # skipped, while two cuts plans the route with the count in its identity.
    explicit = plan(pdk, x={"param": "width_factor"},
                    group_by=[{"param": "via_cuts", "values": [1, 2]}],
                    fixed={"layer": "Metal4"})
    pairs = {(r.route.width_factor, r.route.via_cuts) for r in explicit.routes}
    assert (10.0, 1) not in pairs and (10.0, 2) in pairs and (1.0, 1) in pairs
    assert any("via_cuts" in entry for entry in explicit.skipped)


def test_invalid_fixed_via_cuts_are_not_promoted(pdk):
    with pytest.raises(PlanError, match=r"via_cuts: 0 is not one of"):
        plan(pdk, x=LENGTH, fixed={"via_cuts": 0})


@pytest.mark.parametrize("axis", [
    {"param": "length_um", "from": float("nan"), "to": 2000.0},
    {"param": "length_um", "from": 1000.0, "to": float("inf")},
    {"param": "length_um", "values": [float("nan")]},
])
def test_non_finite_numbers_are_refused_not_crashed(pdk, axis):
    with pytest.raises(PlanError, match=r"sweep\.x.*finite"):
        plan(pdk, x=axis)


def test_duplicate_listed_values_are_dropped(pdk):
    p = plan(pdk, x={"param": "drive", "values": [4, 1, 4]})
    assert p.x_values == (4, 1) and len(p.routes) == 2


def test_max_tran_group_orders_routes_by_the_rest_of_the_curve_then_x(pdk):
    p = plan(pdk, x={"param": "length_um", "from": 1000.0, "to": 2000.0}, max_points=6,
             group_by=[{"param": "max_tran_ns", "values": [0.5, 0.3]},
                       {"param": "drive", "values": [4, 1]}])
    assert [(r.route.drive, r.route.length_um) for r in p.routes][:2] == [(4, 1000.0), (4, 1500.0)]
    assert [pt.max_tran_ns for pt in p.routes[0].points] == [0.3, 0.5]
    assert curve_label(p.curves[0]) == "max_tran_ns=0.3, drive=4"


@pytest.mark.parametrize("key, rule", [("below_layer", "sweep.below"), ("above_layer", "sweep.above")])
def test_fixed_below_or_above_is_refused_while_layer_varies(pdk, key, rule):
    value = "FOX" if key == "below_layer" else "none"
    with pytest.raises(PlanError, match=rf"fixed\.{key}.*layer varies.*{rule}"):
        plan(pdk, x={"param": "layer"}, fixed={key: value})


BELOW_LAYER = {"param": "below_layer"}


def test_the_same_parameter_as_x_and_group_by_is_refused(pdk):
    spec = replace(parse_sweep({"sweep": {"x": {"param": "drive", "values": [1, 4]}}}),
                   group_by=(parse_sweep({"sweep": {"x": {"param": "drive", "values": [1]}}}).x,))
    with pytest.raises(PlanError, match="drive is already the x axis or grouped"):
        plan_sweep(spec, pdk.cfg, pdk.catalog, pdk.stack, pdk.th)


def test_a_parameter_grouped_twice_is_refused(pdk):
    base = parse_sweep({"sweep": {"x": LENGTH}})
    axis = parse_sweep({"sweep": {"x": {"param": "drive", "values": [1]}}}).x
    spec = replace(base, group_by=(axis, axis))
    with pytest.raises(PlanError, match=r"group_by\[1\].*drive is already the x axis or grouped"):
        plan_sweep(spec, pdk.cfg, pdk.catalog, pdk.stack, pdk.th)


def test_skips_collapse_to_one_line_per_curve_and_reason(pdk, tmp_path):
    from helpers import fake_tech

    from longhaul.sweep import describe, preview
    p = plan(pdk, x={"param": "length_um", "from": 1000.0, "to": 3000.0},
             group_by=[BELOW_LAYER], max_points=500)
    assert len(p.skipped) > 20  # every skipped point stays recorded
    pv = preview(fake_tech(pdk, tmp_path), p)
    lines = describe(p, pv)
    skip_lines = lines[2:]
    assert 0 < len(skip_lines) <= 6
    assert any("values)" in s for s in skip_lines)
    capped = describe(p, pv, max_skip_lines=1)
    assert len(capped) == 4 and "more" in capped[-1]


def test_a_sweep_range_may_leave_the_slider_bounds(pdk):
    # supply_pin_ohms is configured 0..200 only as a slider placeholder; a sweep
    # that asks for 10..1000 must plan 1000, not silently stop at 200.
    p = plan(pdk, x={"param": "supply_pin_ohms", "from": 10.0, "to": 1000.0},
             max_points=200)
    assert p.x_values[0] == 10.0 and p.x_values[-1] == 1000.0
    assert len(p.x_values) == 100


def test_vdd_boost_axis_plans_boosted_routes(pdk):
    p = plan(pdk, x={"param": "vdd_boost_pct", "values": [0.0, 6.0, 12.0]})
    assert p.x_values == (0.0, 6.0, 12.0)
    assert [r.route.vdd_boost_pct for r in p.routes] == [0.0, 6.0, 12.0]


def test_vdd_boost_default_axis_spans_the_configured_range(pdk):
    # No from/to: the axis is the whole [supply.vdd_boost_pct] range.
    p = plan(pdk, x={"param": "vdd_boost_pct"}, max_points=100)
    assert p.x_values[0] == pdk.cfg.vdd_boost_pct.min
    assert p.x_values[-1] == pdk.cfg.vdd_boost_pct.max


@pytest.mark.parametrize("boost", [25.0, -11.0])
def test_a_fixed_vdd_boost_outside_the_range_is_refused(pdk, boost):
    with pytest.raises(PlanError, match=r"sweep\.fixed\.vdd_boost_pct.*lies outside"):
        plan(pdk, x={"param": "length_um", "values": [1000.0]},
             fixed={"vdd_boost_pct": boost})


def test_a_vdd_boost_axis_value_outside_the_range_is_skipped(pdk):
    # Both bounds are enforced (validate_route, as for the densities): the
    # in-range point plans, the out-of-range one is recorded as skipped.
    p = plan(pdk, x={"param": "vdd_boost_pct", "values": [0.0, 25.0]})
    assert [r.route.vdd_boost_pct for r in p.routes] == [0.0]
    assert any("vdd_boost_pct" in s for s in p.skipped)


def test_a_step_samples_both_endpoints(pdk):
    p = plan(pdk, x={"param": "supply_pin_ohms", "from": 10.0, "to": 200.0,
                     "step": 25.0}, max_points=200)
    # Step 25 on a 10-ohm grid: every 20 ohms, with the far endpoint kept even
    # though the step does not divide the range.
    assert p.x_values == (10.0, 30.0, 50.0, 70.0, 90.0, 110.0, 130.0, 150.0,
                          170.0, 190.0, 200.0)


def test_a_count_distributes_points_evenly_with_endpoints(pdk):
    p = plan(pdk, x={"param": "supply_pin_ohms", "from": 10.0, "to": 100.0,
                     "count": 4}, max_points=200)
    assert p.x_values == (10.0, 40.0, 70.0, 100.0)


@pytest.mark.parametrize("sampling", [{"count": 11}, {"step": 100.0}])
def test_explicit_x_sampling_must_fit_max_points(pdk, sampling):
    with pytest.raises(PlanError) as e:
        plan(pdk, x={"param": "length_um", "from": 1000.0, "to": 2000.0, **sampling},
             max_points=2)
    message = str(e.value)
    assert "11" in message and "max_points = 2" in message


def test_explicit_sampling_that_fits_keeps_its_endpoints(pdk):
    p = plan(pdk, x={"param": "length_um", "from": 1000.0, "to": 2000.0,
                     "count": 5}, max_points=5)
    assert p.x_values == (1000.0, 1200.0, 1500.0, 1800.0, 2000.0)
    assert len(p.routes) == 5


def test_a_transition_limit_axis_or_group_costs_one_route_slot(pdk):
    # A limit axis has many points on one physical route.
    p = plan(pdk, x={"param": "max_tran_ns", "values": [0.3, 0.4, 0.5, 0.6]},
             max_points=1)
    assert len(p.routes) == 1 and len(p.routes[0].points) == 4
    # A limit group adds curves, not routes: the two x values are the routes.
    p = plan(pdk, x={"param": "length_um", "from": 1000.0, "to": 2000.0, "count": 2},
             group_by=[{"param": "max_tran_ns", "values": [0.3, 0.4, 0.5, 0.6]}],
             max_points=2)
    assert len(p.routes) == 2 and len(p.curves) == 4


def test_a_grouped_tiny_step_is_rejected_before_materializing(pdk):
    with pytest.raises(PlanError, match=r"exceed max_points = 2"):
        plan(pdk, x={"param": "length_um", "from": 1000.0, "to": 2000.0},
             group_by=[{"param": "supply_pin_ohms", "from": 10.0, "to": 100.0,
                        "step": 1e-6}], max_points=2)


@pytest.mark.parametrize("value", [float("inf"), float("nan")])
def test_a_nonfinite_step_is_refused(pdk, value):
    with pytest.raises(PlanError, match=r"sweep\.x\.step"):
        plan(pdk, x={"param": "length_um", "from": 1000.0, "to": 2000.0,
                     "step": value})


def test_a_huge_finite_step_keeps_the_endpoints(pdk):
    axis = {"param": "max_tran_ns", "from": 0.4, "to": 0.5, "step": 1e308}
    assert plan(pdk, x=axis, max_points=1).x_values == (0.4, 0.5)


def test_a_finite_value_outside_the_grid_index_range_is_refused(pdk):
    with pytest.raises(PlanError, match=r"sweep\.x\.values"):
        plan(pdk, x={"param": "max_tran_ns", "values": [1e308]})


@pytest.mark.parametrize("x,groups", [
    ({"param": "max_tran_ns", "from": 0.05, "to": 1e9}, []),
    ({"param": "max_tran_ns", "from": 0.05, "to": 20000.0},
     [{"param": "drive", "values": [1, 2, 4]}]),
    ({"param": "length_um", "from": 1000.0, "to": 40000000.0},
     [{"param": "max_tran_ns", "values": [0.3, 0.4, 0.5]}]),
])
def test_transition_plot_budget_is_checked_before_sampling(pdk, monkeypatch, x, groups):
    def no_sampling(*args):
        pytest.fail("the oversized x axis was materialized")

    monkeypatch.setattr("longhaul.sweep.grid.spaced", no_sampling)
    with pytest.raises(PlanError, match=r"exceed the limit of 1,000,000 plotted points"):
        plan(pdk, x=x, group_by=groups, max_points=500_000)


def test_a_grouped_numeric_axis_accepts_a_step(pdk):
    p = plan(pdk, x=LENGTH,
             group_by=[{"param": "supply_pin_ohms", "from": 10.0, "to": 100.0,
                        "step": 30.0}], max_points=200)
    grouped = sorted({pt.curve[0][1] for r in p.routes for pt in r.points})
    assert grouped == [10.0, 40.0, 70.0, 100.0]


def test_fixed_defaults_and_planned_routes_carry_no_sides(pdk):
    from longhaul.sides import SideRoutes
    from longhaul.sweep import fixed_defaults

    assert "sides" not in fixed_defaults(pdk.cfg, pdk.catalog, pdk.stack)
    planned = plan(pdk, x={"param": "length_um", "values": [1000.0]})
    assert all(r.route.sides == SideRoutes() for r in planned.routes)


def test_sweep_skips_a_layer_without_track_data(pdk):
    stack = replace(pdk.stack, routing=tuple(
        replace(layer, pitch_y_um=None) if layer.name == "Metal1" else layer
        for layer in pdk.stack.routing))
    p = plan_sweep(
        parse_sweep({"sweep": {"x": {"param": "layer",
                                     "values": ["Metal1", "Metal2"]}}}),
        pdk.cfg, pdk.catalog, stack, pdk.th)
    assert [r.route.layer for r in p.routes] == ["Metal2"]
    assert any("Metal1 has no track pitch" in reason for reason in p.skipped)


def test_a_shielded_axis_plans_both_shielded_and_unshielded_routes(pdk):
    from longhaul.sides import SideRoutes

    spec = parse_sweep({"sweep": {
        "x": {"param": "shielded", "values": [False, True]},
        "fixed": {"spacing_factor": 1.5, "max_tran_ns": 0.5}},
        "sides": {"period_ns": 6.0, "mode": "same"}})
    planned = plan_sweep(spec, pdk.cfg, pdk.catalog, pdk.stack, pdk.th)
    by_shield = {r.route.shielded: r.route for r in planned.routes}
    assert set(by_shield) == {False, True}
    assert by_shield[False].sides == SideRoutes(period_ns=6.0, mode="same").effective()
    assert by_shield[True].sides == SideRoutes(period_ns=6.0)
    assert all(r.spacing_factor == 1.5 for r in by_shield.values())


def test_a_shielded_fixed_route_carries_shielded_and_um_per_bit(pdk):
    planned = plan(pdk, x={"param": "length_um", "values": [1000.0]},
                   fixed={"shielded": True, "max_tran_ns": 0.5})
    route = planned.routes[0].route
    assert route.shielded is True
    from longhaul.model import track_geometry

    g = track_geometry(pdk.stack, route)
    assert g.shielded is True and g.um_per_bit == pytest.approx(2 * g.tracks * g.pitch_um)
