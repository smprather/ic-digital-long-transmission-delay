"""SideRoutes: the frozen neighbor settings on every route."""

import math
import re
from dataclasses import asdict, replace
from types import SimpleNamespace

import pytest

from longhaul.errors import RouteError
from longhaul.model import ROUTE_SCALAR_FIELDS, default_route, validate_route
from longhaul.sides import Aggressor, SideRoutes, validate_sides


def test_defaults():
    s = SideRoutes()
    assert (s.active, s.period_ns) == (False, 20.0)
    assert s.left == s.right == Aggressor("opposite", 0.0, 0.0)


def test_inactive_settings_collapse_to_the_default():
    s = SideRoutes(False, 5.0, Aggressor("same", 90.0, 0.25), Aggressor("shield"))
    assert s.effective() == SideRoutes()


def test_ignored_fields_are_zeroed_when_active():
    s = SideRoutes(True, 10.0, Aggressor("shield", 90.0, 0.3), Aggressor("static0", 45.0, 0.25))
    e = s.effective()
    assert e.left == Aggressor("shield", 0.0, 0.0)
    assert e.right == Aggressor("static0", 0.0, 0.25)
    assert SideRoutes(True, 10.0, Aggressor("same", 90.0, 0.5)).effective().left.phase_deg == 90.0


def test_json_round_trip_and_old_records():
    s = SideRoutes(True, 12.5, Aggressor("same", 180.0, 0.5), Aggressor("static0", 0.0, 0.1))
    assert SideRoutes.from_json(s.to_json()) == s
    assert SideRoutes.from_json(None) == SideRoutes()
    with pytest.raises(ValueError, match="bogus"):
        SideRoutes.from_json({"active": True, "bogus": 1})
    with pytest.raises(ValueError, match="bogus"):
        SideRoutes.from_json({"left": {"mode": "bogus"}})
    with pytest.raises(ValueError, match="period_ns"):
        SideRoutes.from_json({"period_ns": "soon"})


@pytest.mark.parametrize("sides,field", [
    (SideRoutes(True, 0.0), "sides.period_ns"),
    (SideRoutes(True, math.inf), "sides.period_ns"),
    (SideRoutes(True, 20.0, Aggressor("same", 181.0)), "sides.left.phase_deg"),
    (SideRoutes(True, 20.0, Aggressor(), Aggressor("same", 0.0, 0.6)), "sides.right.stagger"),
    (SideRoutes(True, 20.0, Aggressor("bogus")), "sides.left.mode"),
])
def test_validation_names_the_field(sides, field):
    with pytest.raises(RouteError, match=rf"^{re.escape(field)}:"):
        validate_sides(sides)


def test_inactive_settings_are_not_validated():
    validate_sides(SideRoutes(False, -1.0, Aggressor("bogus", 999.0, 9.0)))


def test_sides_table_round_trip():
    import tomllib

    from longhaul.sides import dump_sides_table, parse_sides_table

    for original in (SideRoutes(),
                     SideRoutes(active=True, period_ns=5.0,
                                left=Aggressor("same", 30.0, 0.1),
                                right=Aggressor("shield"))):
        doc = tomllib.loads(dump_sides_table(original))
        assert parse_sides_table(doc["sides"]) == original
    # Every key is optional, with the SideRoutes() defaults.
    assert parse_sides_table({}) == SideRoutes()
    assert parse_sides_table({"active": True}) == SideRoutes(active=True)
    assert parse_sides_table(None) == SideRoutes()
    assert parse_sides_table({"left": {"mode": "static0", "stagger": 0.25}}) == \
        SideRoutes(left=Aggressor("static0", 0.0, 0.25))


def test_sides_table_errors_name_the_key():
    from longhaul.errors import PlanError
    from longhaul.sides import parse_sides_table

    cases = [
        ({"period_ns": "x"}, r"sides\.period_ns"),
        ({"active": "yes"}, r"sides\.active"),
        ({"bogus": 1}, r"sides\.bogus"),
        ({"left": {"mode": "bogus"}}, r"sides\.left\.mode"),
        ({"right": {"phase_deg": "x"}}, r"sides\.right\.phase_deg"),
        ({"left": {"bogus": 1}}, r"sides\.left\.bogus"),
        ({"left": 3}, r"sides\.left"),
        (3, r"^sides: must be a table"),
    ]
    for raw, message in cases:
        with pytest.raises(PlanError, match=message):
            parse_sides_table(raw)


def test_route_carries_the_effective_value(pdk):
    route = replace(default_route(pdk.cfg, pdk.catalog, pdk.stack),
                    sides=SideRoutes(False, 5.0, Aggressor("same")))
    assert route.sides == SideRoutes()


def test_active_routes_validate_now(pdk):
    route = replace(default_route(pdk.cfg, pdk.catalog, pdk.stack),
                    sides=SideRoutes(active=True))
    validate_route(pdk.cfg, pdk.catalog, pdk.stack, route)  # step 1's refusal is gone


def test_pull_resistor_is_refused_in_active_mode(pdk):
    cfg = replace(pdk.cfg, pull_ohms=100.0)
    route = replace(default_route(pdk.cfg, pdk.catalog, pdk.stack),
                    sides=SideRoutes(active=True))
    with pytest.raises(RouteError, match=r"^sides: active side routes need "
                                         r"experimental\.pull_ohms = 0$"):
        validate_route(cfg, pdk.catalog, pdk.stack, route)


def test_timing_defaults_to_launched_and_round_trips():
    from longhaul.errors import PlanError
    from longhaul.sides import TIMING_LABELS, TIMINGS, parse_sides_table

    assert TIMINGS == ("launched", "aligned")
    assert TIMING_LABELS == {"launched": "Launched together",
                             "aligned": "Re-aligned at every stage"}
    assert SideRoutes().timing == "launched"
    assert SideRoutes(active=True).timing == "launched"
    # An old record without timing reads launched.
    old = {"active": True, "period_ns": 20.0,
           "left": {"mode": "opposite", "phase_deg": 0.0, "stagger": 0.0},
           "right": {"mode": "same", "phase_deg": 0.0, "stagger": 0.0}}
    assert SideRoutes.from_json(old).timing == "launched"
    # A table's timing is carried as entered and round-trips through JSON.
    entered = parse_sides_table({"active": True, "timing": "aligned",
                                 "left": {"mode": "opposite"},
                                 "right": {"mode": "same"}})
    assert entered.timing == "aligned"
    assert SideRoutes.from_json(entered.to_json()) == entered
    # Unknown timing names timing, as a PlanError from a table and a
    # ValueError from a JSON record.
    with pytest.raises(PlanError, match=r"sides\.timing"):
        parse_sides_table({"timing": "whenever"})
    with pytest.raises(ValueError, match="timing"):
        SideRoutes.from_json({"timing": "whenever"})


def test_effective_drops_timing_without_a_switching_side():
    quiet = SideRoutes(active=True, timing="aligned",
                       left=Aggressor("static0"), right=Aggressor("shield"))
    assert quiet.effective().timing == "launched"
    switching = SideRoutes(active=True, timing="aligned",
                           left=Aggressor("opposite"), right=Aggressor("shield"))
    assert switching.effective().timing == "aligned"
    assert switching.effective().right == Aggressor("shield")
    assert SideRoutes(active=False, timing="aligned").effective() == SideRoutes()


def test_aligned_refuses_phase_and_stagger():
    phased = SideRoutes(active=True, timing="aligned",
                        left=Aggressor("opposite", phase_deg=45.0))
    with pytest.raises(RouteError, match=r"sides\.left\.phase_deg"):
        validate_sides(phased)
    staggered = SideRoutes(active=True, timing="aligned",
                           left=Aggressor("opposite", stagger=0.5))
    with pytest.raises(RouteError, match=r"sides\.left\.stagger"):
        validate_sides(staggered)
    right = SideRoutes(active=True, timing="aligned",
                       right=Aggressor("same", phase_deg=10.0))
    with pytest.raises(RouteError, match=r"sides\.right\.phase_deg"):
        validate_sides(right)
    # A static0 side is untouched by aligned timing: its stagger stays legal.
    validate_sides(SideRoutes(active=True, timing="aligned",
                              left=Aggressor("opposite"),
                              right=Aggressor("static0", stagger=0.25)))
    # Launched timing keeps both knobs.
    validate_sides(SideRoutes(active=True,
                              left=Aggressor("opposite", phase_deg=45.0, stagger=0.5)))


def test_sides_is_not_a_scalar_route_field():
    from longhaul.optimize_io import ROUTE_COLUMNS
    from longhaul.optimize_spec import KNOBS, LOCKABLE
    from longhaul.sweep_io import CSV_COLUMNS

    assert "sides" not in ROUTE_SCALAR_FIELDS
    assert "sides" not in KNOBS
    assert "sides" not in LOCKABLE
    assert "sides" not in CSV_COLUMNS
    assert "sides" not in ROUTE_COLUMNS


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
    tech = SimpleNamespace(cache_dir=tmp_path)
    assert history.uncached_limits(tech, "{}", planned) == 1  # a miss, not an error
    assert history.median_seconds(route) == pytest.approx(1.0)
