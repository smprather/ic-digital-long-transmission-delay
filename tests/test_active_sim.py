"""Active (cycle-deck) probes end to end on ngspice: ordering, windows, shields.

The demo PDK route is buf_4 on Metal4 at the default width and spacing,
1000 um unless a test says otherwise, probed at N=2 unless it solves.
"""

import dataclasses

import pytest

from longhaul.model import default_route, end_spec
from longhaul.probe import simulate
from longhaul.sides import Aggressor, SideRoutes
from longhaul.solve import solve

pytestmark = pytest.mark.slow


def _route(tech, sides, length_um=1000.0, **changes):
    route = default_route(tech.cfg, tech.catalog, tech.stack)
    return dataclasses.replace(route, length_um=length_um, sides=sides, **changes)


def _both(mode, period_ns=20.0, **aggressor):
    return SideRoutes(active=True, period_ns=period_ns,
                      left=Aggressor(mode, **aggressor),
                      right=Aggressor(mode, **aggressor))


def test_both_edges_from_one_transient(tech):
    result = simulate(tech, _route(tech, _both("same")), 2)

    assert result.mode == "active" and result.infeasible is None
    assert (result.run_dir / "cycle.sp").exists()
    assert result.delay_rise_s > 0 and result.delay_fall_s > 0
    assert result.ngspice_runs == 1


def test_opposite_switching_is_slower_than_same(tech):
    same = simulate(tech, _route(tech, _both("same")), 2)
    opposite = simulate(tech, _route(tech, _both("opposite")), 2)

    assert opposite.delay_rise_s > same.delay_rise_s
    assert opposite.delay_fall_s > same.delay_fall_s


def test_quiet_neighbors_sit_between(tech):
    same = simulate(tech, _route(tech, _both("same")), 2)
    quiet = simulate(tech, _route(tech, _both("static0")), 2)
    opposite = simulate(tech, _route(tech, _both("opposite")), 2)

    assert same.delay_rise_s < quiet.delay_rise_s < opposite.delay_rise_s
    assert same.delay_fall_s < quiet.delay_fall_s < opposite.delay_fall_s


def test_shield_on_a_route_longer_than_the_tap(tech):
    # 1000 um with the default 50 um shield tap: several ground ties.
    result = simulate(tech, _route(tech, _both("shield")), 2)

    assert result.infeasible is None
    assert result.delay_rise_s > 0 and result.delay_fall_s > 0


def test_shield_on_a_route_shorter_than_the_tap(tech):
    # 30 um: no interior tap, the ends tie the shield down.
    result = simulate(tech, _route(tech, _both("shield"), length_um=30.0), 2)

    assert result.infeasible is None
    assert result.delay_rise_s > 0 and result.delay_fall_s > 0


@pytest.mark.parametrize("phase_deg, stagger", [(0.0, 0.0), (180.0, 0.0),
                                                 (0.0, 0.5), (180.0, 0.5)])
def test_phase_and_stagger_endpoints_run(tech, phase_deg, stagger):
    sides = _both("same", phase_deg=phase_deg, stagger=stagger)
    result = simulate(tech, _route(tech, sides), 2)

    assert result.infeasible is None
    assert result.delay_rise_s > 0 and result.delay_fall_s > 0


def test_short_period_rejects_a_count_without_ending_solve(tech):
    # A 1 ns period admits the 0.2 ns-limit ramp (0.333 ns) in its 0.5 ns half,
    # but no count settles inside the half-period windows.
    limited = dataclasses.replace(
        tech, cfg=dataclasses.replace(tech.cfg, max_stages=4))
    route = _route(tech, _both("same", period_ns=1.0))

    probe = simulate(limited, route, 1, max_tran_ns=0.2)
    assert probe.infeasible is not None

    result = solve(limited, route, 0.2)
    assert result.status == "cannot_meet"
    # The warning names the counts the search actually probed (from probe_keys).
    probed = sorted(k["n"] for k in result.probe_keys)
    assert probed
    warning = "[sides] infeasible at the 1 ns period: N=" + ", ".join(str(n) for n in probed)
    assert warning in result.warnings


def test_odd_inverter_count_restores_in_active_mode(tech):
    # At 4000 um and a 0.3 ns limit the passing counts invert without a fix;
    # the polarity fix must answer in active mode too. (With outer routes the
    # neighbor loads the victim less, so at 0.5 ns the even N=2 already
    # passes and needs no fix.)
    route = _route(tech, _both("same"), length_um=4000.0, family="inv", drive=4)
    result = solve(tech, route, 0.3)

    assert result.status == "met"
    assert result.polarity_fix in ("restorer", "even")
    assert result.probe is not None and result.probe.mode == "active"
    assert result.probe.infeasible is None


def _deck_caps(tech, route, prefix):
    wire = tech.wire(route)
    end = end_spec(tech.cfg, tech.catalog, route)
    netlists = tech.cell_netlists(tech.cells_for(route, end))
    deck = tech.transient_backend.build_deck(
        tech.cfg, tech.pvt, tech.th, tech.catalog, route, wire, 2, "cycle", None,
        end=end, netlists=netlists)
    return [line.split()[-1] for line in deck.text.splitlines()
            if line.startswith(prefix)]


def test_multiplier_moves_only_ground_capacitance(tech):
    sides = _both("same")
    plain = _deck_caps(tech, _route(tech, sides, cap_multiplier=1.0), "Cl")
    scaled = _deck_caps(tech, _route(tech, sides, cap_multiplier=1.5), "Cl")
    assert plain and plain == scaled

    # The multiplier still does its lumped job: ground caps (and the deck) move.
    ground_plain = _deck_caps(tech, _route(tech, sides, cap_multiplier=1.0), "Cg")
    ground_scaled = _deck_caps(tech, _route(tech, sides, cap_multiplier=1.5), "Cg")
    assert ground_plain != ground_scaled


def test_lumped_mode_still_matches(tech):
    plain = _route(tech, SideRoutes(), length_um=1000.0)
    entered = dataclasses.replace(
        plain, sides=SideRoutes(False, 7.0, Aggressor("same", 30.0, 0.2)))
    first = simulate(tech, entered, 2)
    second = simulate(tech, plain, 2)

    assert first.mode == "lumped"
    assert second.cached  # the inactive entered settings canonicalize away
    assert second.delay_rise_s == first.delay_rise_s
    assert second.delay_fall_s == first.delay_fall_s
    assert second.energy_rise_j == first.energy_rise_j
    assert second.worst_tran_s() == first.worst_tran_s()
