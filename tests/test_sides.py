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
    assert (s.period_ns, s.timing) == (20.0, "launched")
    assert s.left == s.right == Aggressor("opposite", 0.0, 0.0)


def test_settings_are_kept_as_entered():
    s = SideRoutes(5.0, Aggressor("same", 90.0, 0.25), Aggressor("shield"))
    e = s.effective()
    assert (e.period_ns, e.left, e.right) == (5.0, Aggressor("same", 90.0, 0.25),
                                              Aggressor("shield", 0.0, 0.0))


def test_ignored_fields_are_zeroed():
    s = SideRoutes(10.0, Aggressor("shield", 90.0, 0.3), Aggressor("static0", 45.0, 0.25))
    e = s.effective()
    assert e.left == Aggressor("shield", 0.0, 0.0)
    assert e.right == Aggressor("static0", 0.0, 0.25)
    assert SideRoutes(10.0, Aggressor("same", 90.0, 0.5)).effective().left.phase_deg == 90.0


def test_json_shape_has_no_active_key():
    from longhaul.sides import parse_sides_table

    s = SideRoutes(12.5, Aggressor("same", 180.0, 0.5), Aggressor("static0", 0.0, 0.1))
    assert "active" not in s.to_json()
    assert parse_sides_table(s.to_json()) == s


@pytest.mark.parametrize("sides,field", [
    (SideRoutes(0.0), "sides.period_ns"),
    (SideRoutes(math.inf), "sides.period_ns"),
    (SideRoutes(20.0, Aggressor("same", 181.0)), "sides.left.phase_deg"),
    (SideRoutes(20.0, Aggressor(), Aggressor("same", 0.0, 0.6)), "sides.right.stagger"),
    (SideRoutes(20.0, Aggressor("bogus")), "sides.left.mode"),
])
def test_validation_names_the_field(sides, field):
    with pytest.raises(RouteError, match=rf"^{re.escape(field)}:"):
        validate_sides(sides)


def test_settings_are_always_validated():
    validate_sides(SideRoutes())
    with pytest.raises(RouteError, match=r"^sides\.period_ns:"):
        validate_sides(SideRoutes(-1.0, Aggressor("bogus", 999.0, 9.0)))


def test_sides_table_round_trip():
    import tomllib

    from longhaul.sides import dump_sides_table, parse_sides_table

    for original in (SideRoutes(),
                     SideRoutes(period_ns=5.0,
                                left=Aggressor("same", 30.0, 0.1),
                                right=Aggressor("shield"))):
        doc = tomllib.loads(dump_sides_table(original))
        assert parse_sides_table(doc["sides"]) == original
        assert "active" not in doc["sides"]
    # Every key is optional, with the SideRoutes() defaults.
    assert parse_sides_table({}) == SideRoutes()
    assert parse_sides_table(None) == SideRoutes()
    assert parse_sides_table({"left": {"mode": "static0", "stagger": 0.25}}) == \
        SideRoutes(left=Aggressor("static0", 0.0, 0.25))


def test_sides_table_errors_name_the_key():
    from longhaul.errors import PlanError
    from longhaul.sides import parse_sides_table

    cases = [
        ({"period_ns": "x"}, r"sides\.period_ns"),
        ({"active": "yes"}, r"sides\.active was removed in 0\.10\.0"),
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


@pytest.mark.parametrize("value", [True, False])
def test_the_active_key_is_refused(value):
    from longhaul.errors import PlanError
    from longhaul.sides import parse_sides_table

    with pytest.raises(PlanError, match=r"^sides\.active was removed in 0\.10\.0: "
                                       r"side routes are always simulated; "
                                       r"delete the key$"):
        parse_sides_table({"active": value})


def test_route_carries_the_effective_value(pdk):
    route = replace(default_route(pdk.cfg, pdk.catalog, pdk.stack),
                    sides=SideRoutes(5.0, Aggressor("same")))
    assert route.sides.period_ns == 5.0
    assert route.sides.left == Aggressor("same")


def test_routes_validate_now(pdk):
    route = replace(default_route(pdk.cfg, pdk.catalog, pdk.stack),
                    sides=SideRoutes())
    validate_route(pdk.cfg, pdk.catalog, pdk.stack, route)



def test_timing_defaults_to_launched_and_round_trips():
    from longhaul.errors import PlanError
    from longhaul.sides import TIMING_LABELS, TIMINGS, parse_sides_table

    assert TIMINGS == ("launched", "aligned")
    assert TIMING_LABELS == {"launched": "Launched together",
                             "aligned": "Re-aligned at every stage"}
    assert SideRoutes().timing == "launched"
    # A table's timing is carried as entered and round-trips through JSON.
    entered = parse_sides_table({"timing": "aligned",
                                 "left": {"mode": "opposite"},
                                 "right": {"mode": "same"}})
    assert entered.timing == "aligned"
    assert parse_sides_table(entered.to_json()) == entered
    with pytest.raises(PlanError, match=r"sides\.timing"):
        parse_sides_table({"timing": "whenever"})


def test_effective_drops_timing_without_a_switching_side():
    quiet = SideRoutes(timing="aligned",
                       left=Aggressor("static0"), right=Aggressor("shield"))
    assert quiet.effective().timing == "launched"
    switching = SideRoutes(timing="aligned",
                           left=Aggressor("opposite"), right=Aggressor("shield"))
    assert switching.effective().timing == "aligned"
    assert switching.effective().right == Aggressor("shield")
    # The default sides switch, so aligned timing survives there too.
    assert SideRoutes(timing="aligned").effective().timing == "aligned"


def test_aligned_refuses_phase_and_stagger():
    phased = SideRoutes(timing="aligned",
                        left=Aggressor("opposite", phase_deg=45.0))
    with pytest.raises(RouteError, match=r"sides\.left\.phase_deg"):
        validate_sides(phased)
    staggered = SideRoutes(timing="aligned",
                           left=Aggressor("opposite", stagger=0.5))
    with pytest.raises(RouteError, match=r"sides\.left\.stagger"):
        validate_sides(staggered)
    right = SideRoutes(timing="aligned",
                       right=Aggressor("same", phase_deg=10.0))
    with pytest.raises(RouteError, match=r"sides\.right\.phase_deg"):
        validate_sides(right)
    # A static0 side is untouched by aligned timing: its stagger stays legal.
    validate_sides(SideRoutes(timing="aligned",
                              left=Aggressor("opposite"),
                              right=Aggressor("static0", stagger=0.25)))
    # Launched timing keeps both knobs.
    validate_sides(SideRoutes(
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
