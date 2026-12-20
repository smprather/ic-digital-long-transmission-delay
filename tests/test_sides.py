"""Symmetric SideRoutes: parsing, migration and validation."""

import math
import re
import tomllib
from dataclasses import asdict, replace

import pytest

from longhaul.errors import PlanError, RouteError
from longhaul.model import ROUTE_SCALAR_FIELDS, default_route, validate_route
from longhaul.sides import (
    Aggressor,
    SideRoutes,
    dump_sides_table,
    legacy_sides_warning,
    parse_sides,
    parse_sides_table,
    validate_sides,
)


def test_defaults():
    s = SideRoutes()
    assert (s.period_ns, s.timing) == (20.0, "launched")
    assert s.mode == "opposite" and s.phase_deg == 0.0 and s.stagger == 0.0
    assert s.left == s.right == s.aggressor == Aggressor("opposite", 0.0, 0.0)


def test_settings_are_kept_as_entered():
    s = SideRoutes(5.0, "launched", "same", 90.0, 0.25)
    e = s.effective()
    assert (e.period_ns, e.timing, e.mode, e.phase_deg, e.stagger) == (
        5.0, "launched", "same", 90.0, 0.25)


def test_ignored_fields_are_zeroed():
    static = SideRoutes(10.0, "launched", "static0", 90.0, 0.3)
    e = static.effective()
    assert e.mode == "static0" and e.phase_deg == 0.0 and e.stagger == 0.3
    assert SideRoutes(10.0, "launched", "same", 90.0, 0.5).effective().phase_deg == 90.0


def test_json_shape_is_symmetric_and_round_trips():
    s = SideRoutes(12.5, "launched", "same", 180.0, 0.5)
    doc = s.to_json()
    assert "active" not in doc and "left" not in doc and "right" not in doc
    assert doc == {"period_ns": 12.5, "timing": "launched", "mode": "same",
                   "phase_deg": 180.0, "stagger": 0.5}
    assert parse_sides_table(doc) == s


@pytest.mark.parametrize("sides,field", [
    (SideRoutes(0.0), "sides.period_ns"),
    (SideRoutes(math.inf), "sides.period_ns"),
    (SideRoutes(20.0, "launched", "same", 181.0), "sides.phase_deg"),
    (SideRoutes(20.0, "launched", "same", 0.0, 0.6), "sides.stagger"),
    (SideRoutes(20.0, "launched", "bogus"), "sides.mode"),
    (SideRoutes(20.0, "bogus"), "sides.timing"),
])
def test_validation_names_the_field(sides, field):
    with pytest.raises(RouteError, match=rf"^{re.escape(field)}:"):
        validate_sides(sides)


def test_settings_are_always_validated():
    validate_sides(SideRoutes())
    with pytest.raises(RouteError, match=r"^sides\.period_ns:"):
        validate_sides(SideRoutes(-1.0, "launched", "bogus", 999.0, 9.0))


def test_sides_table_round_trip():
    for original in (SideRoutes(),
                     SideRoutes(period_ns=5.0, mode="same",
                                phase_deg=30.0, stagger=0.1)):
        doc = tomllib.loads(dump_sides_table(original))
        assert parse_sides_table(doc["sides"]) == original
        assert "active" not in doc["sides"]
        assert "left" not in doc["sides"] and "right" not in doc["sides"]
    # Every key is optional, with the SideRoutes() defaults.
    assert parse_sides_table({}) == SideRoutes()
    assert parse_sides_table(None) == SideRoutes()
    assert parse_sides_table({"mode": "static0", "stagger": 0.25}) == \
        SideRoutes(mode="static0", stagger=0.25)


def test_sides_table_errors_name_the_key():
    cases = [
        ({"period_ns": "x"}, r"sides\.period_ns"),
        ({"active": "yes"}, r"sides\.active was removed in 0\.10\.0"),
        ({"bogus": 1}, r"sides\.bogus"),
        ({"mode": "bogus"}, r"sides\.mode"),
        ({"phase_deg": "x"}, r"sides\.phase_deg"),
        ({"stagger": "x"}, r"sides\.stagger"),
        ({"mode": "shield"}, r"shielded = true"),
        (3, r"^sides: must be a table"),
    ]
    for raw, message in cases:
        with pytest.raises(PlanError, match=message):
            parse_sides_table(raw)


@pytest.mark.parametrize("value", [True, False])
def test_the_active_key_is_refused(value):
    with pytest.raises(PlanError, match=r"^sides\.active was removed in 0\.10\.0: "
                                       r"side routes are always simulated; "
                                       r"delete the key$"):
        parse_sides_table({"active": value})


def test_timing_defaults_to_launched_and_round_trips():
    from longhaul.sides import TIMING_LABELS, TIMINGS

    assert TIMINGS == ("launched", "aligned")
    assert TIMING_LABELS == {"launched": "Launched together",
                             "aligned": "Re-aligned at every stage"}
    assert SideRoutes().timing == "launched"
    entered = parse_sides_table({"timing": "aligned", "mode": "opposite"})
    assert entered.timing == "aligned"
    assert parse_sides_table(entered.to_json()) == entered
    # An aligned static0 neighbor does not switch, so timing collapses.
    quiet = SideRoutes(timing="aligned", mode="static0")
    assert quiet.effective().timing == "launched"
    assert SideRoutes(timing="aligned", mode="opposite").effective().timing == "aligned"
    with pytest.raises(PlanError, match=r"sides\.timing"):
        parse_sides_table({"timing": "whenever"})


def test_aligned_refuses_phase_and_stagger():
    with pytest.raises(RouteError, match=r"sides\.phase_deg"):
        validate_sides(SideRoutes(timing="aligned", mode="opposite", phase_deg=45.0))
    with pytest.raises(RouteError, match=r"sides\.stagger"):
        validate_sides(SideRoutes(timing="aligned", mode="opposite", stagger=0.5))
    # A static0 neighbor is untouched by aligned timing: its stagger stays legal.
    validate_sides(SideRoutes(timing="aligned", mode="static0", stagger=0.25))
    # Launched timing keeps both knobs.
    validate_sides(SideRoutes(mode="opposite", phase_deg=45.0, stagger=0.5))


def test_sides_is_not_a_scalar_route_field():
    from longhaul.optimize_io import ROUTE_COLUMNS
    from longhaul.optimize_spec import KNOBS, LOCKABLE
    from longhaul.sweep_io import CSV_COLUMNS

    assert "sides" not in ROUTE_SCALAR_FIELDS
    assert "sides" not in KNOBS
    assert "sides" not in LOCKABLE
    assert "sides" not in CSV_COLUMNS
    assert "sides" not in ROUTE_COLUMNS


def test_shielded_is_a_scalar_route_field_in_every_seam():
    from longhaul.optimize_io import ROUTE_COLUMNS
    from longhaul.optimize_spec import KNOBS, LOCKABLE
    from longhaul.sweep_io import CSV_COLUMNS
    from longhaul.sweep_spec import PARAMS

    assert "shielded" in ROUTE_SCALAR_FIELDS
    assert "shielded" in KNOBS and "shielded" in LOCKABLE
    assert "shielded" in CSV_COLUMNS and "shielded" in ROUTE_COLUMNS
    assert "shielded" in PARAMS


# --- symmetric model in routes and migration -----------------------------------


def test_route_carries_the_effective_value(pdk):
    route = replace(default_route(pdk.cfg, pdk.catalog, pdk.stack),
                    sides=SideRoutes(period_ns=5.0, mode="same"))
    assert route.sides.period_ns == 5.0
    assert route.sides.mode == "same" and route.sides.left == Aggressor("same")
    assert route.sides.right == Aggressor("same")


def test_shielded_route_keeps_only_the_period(pdk):
    route = replace(default_route(pdk.cfg, pdk.catalog, pdk.stack),
                    shielded=True,
                    sides=SideRoutes(period_ns=7.0, timing="aligned",
                                     mode="same", phase_deg=30.0, stagger=0.2))
    assert route.shielded is True
    assert route.sides == SideRoutes(period_ns=7.0)
    validate_route(pdk.cfg, pdk.catalog, pdk.stack, route)


def test_routes_validate_now(pdk):
    route = replace(default_route(pdk.cfg, pdk.catalog, pdk.stack),
                    sides=SideRoutes())
    validate_route(pdk.cfg, pdk.catalog, pdk.stack, route)


def test_route_rejects_a_non_boolean_shielded(pdk):
    route = replace(default_route(pdk.cfg, pdk.catalog, pdk.stack), shielded="yes")
    with pytest.raises(RouteError, match=r"^shielded: must be a boolean"):
        validate_route(pdk.cfg, pdk.catalog, pdk.stack, route)


def test_old_identical_sides_load_as_one_setting():
    parsed = parse_sides({
        "period_ns": 9.0, "timing": "aligned",
        "left": {"mode": "opposite", "phase_deg": 0.0, "stagger": 0.0},
        "right": {"mode": "opposite", "phase_deg": 0.0, "stagger": 0.0},
    })
    assert parsed.legacy and not parsed.legacy_shield and not parsed.shielded
    assert parsed.sides == SideRoutes(period_ns=9.0, timing="aligned",
                                      mode="opposite")
    warning = legacy_sides_warning(parsed)
    assert warning is not None and "one symmetric setting" in warning
    assert "left and right" in warning
    # static0 ignores phase; two old sides differing only in ignored fields match
    parsed = parse_sides({
        "left": {"mode": "static0", "phase_deg": 90.0},
        "right": {"mode": "static0", "phase_deg": 0.0},
    })
    assert parsed.sides == SideRoutes(mode="static0")
    # static0 ignores phase, not stagger: a stagger difference is still refused.
    with pytest.raises(PlanError, match="old left and right neighbors differ"):
        parse_sides({
            "left": {"mode": "static0", "stagger": 0.2},
            "right": {"mode": "static0", "stagger": 0.0},
        })


def test_old_different_sides_are_a_plan_error_naming_the_difference_and_new_form():
    with pytest.raises(PlanError) as caught:
        parse_sides({
            "left": {"mode": "same", "phase_deg": 30.0, "stagger": 0.1},
            "right": {"mode": "opposite", "phase_deg": 0.0, "stagger": 0.0},
        })
    message = str(caught.value)
    assert "left and right neighbors differ" in message
    assert "mode='same'" in message and "mode='opposite'" in message
    assert "phase_deg=30" in message and "stagger=0.1" in message
    assert "mode, phase_deg and stagger directly under [sides]" in message


@pytest.mark.parametrize("left,right", [
    ("shield", "opposite"),
    ("same", "shield"),
    ("shield", "static0"),
])
def test_a_one_sided_shield_is_refused_naming_the_new_form(left, right):
    with pytest.raises(PlanError) as caught:
        parse_sides({"left": {"mode": left}, "right": {"mode": right}})
    message = str(caught.value)
    assert "one-sided shield is no longer supported" in message
    assert f"left mode={left!r}" in message and f"right mode={right!r}" in message
    assert "shielded = true" in message
    assert "one mode, phase_deg and stagger" in message


def test_both_old_shields_migrate_to_shielded_true():
    parsed = parse_sides({
        "period_ns": 7.5, "timing": "launched",
        "left": {"mode": "shield"},
        "right": {"mode": "shield"},
    })
    assert parsed.legacy and parsed.legacy_shield and parsed.shielded
    assert parsed.sides == SideRoutes(period_ns=7.5, timing="launched")
    warning = legacy_sides_warning(parsed)
    assert warning is not None
    assert "shielded = true" in warning
    assert legacy_sides_warning(parse_sides({})) is None
    assert legacy_sides_warning(parse_sides({"mode": "same"})) is None


def test_old_and_new_sides_forms_cannot_be_mixed():
    with pytest.raises(PlanError, match=r"cannot be mixed with mode"):
        parse_sides({"left": {"mode": "same"}, "mode": "same"})
    with pytest.raises(PlanError, match=r"sides\.bogus"):
        parse_sides({"right": {"mode": "same"}, "bogus": 1})
    with pytest.raises(PlanError, match=r"sides\.left\.mode"):
        parse_sides({"left": {"mode": "bogus"}})
    with pytest.raises(PlanError, match=r"sides\.right"):
        parse_sides({"right": 3})


def test_old_history_records_miss_without_error(pdk, tmp_path):
    from longhaul.sweep import PlannedRoute, Point, SolveHistory

    route = default_route(pdk.cfg, pdk.catalog, pdk.stack)
    old_route = asdict(route)
    old_route.pop("sides")
    (tmp_path / "probes" / "abc").mkdir(parents=True)
    record = {"route": old_route, "settings": {}, "status": "met",
              "simulated": 2, "seconds": 1.0, "max_tran_s": 0.5e-9,
              "probe_keys": [{"key": "abc"}]}
    history = SolveHistory([record])
    planned = PlannedRoute(route, (Point(0.5, route.length_um, (("max_tran_ns", 0.5),)),))
    tech = __import__("types").SimpleNamespace(cache_dir=tmp_path)
    assert history.uncached_limits(tech, "{}", planned) == 1  # a miss, not an error
    assert history.median_seconds(route) == pytest.approx(1.0)
