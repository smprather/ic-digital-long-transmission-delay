"""Active (cycle-deck) probes end to end on ngspice: ordering, windows, shields.

The demo PDK route is buf_4 on Metal4 at the default width and spacing,
1000 um unless a test says otherwise, probed at N=2 unless it solves.
"""

import dataclasses
import itertools

import pytest

from longhaul.model import default_route, end_spec
from longhaul.probe import simulate
from longhaul.sides import SideRoutes
from longhaul.solve import solve

pytestmark = pytest.mark.slow


def _route(tech, sides, length_um=1000.0, **changes):
    route = default_route(tech.cfg, tech.catalog, tech.stack)
    return dataclasses.replace(route, length_um=length_um, sides=sides, **changes)


def _both(mode, period_ns=20.0, **aggressor):
    return SideRoutes(period_ns=period_ns, mode=mode, **aggressor)


def test_both_edges_from_one_transient(tech):
    result = simulate(tech, _route(tech, _both("same")), 2)

    assert result.infeasible is None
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
    result = simulate(tech, _route(tech, SideRoutes(), shielded=True), 2)

    assert result.infeasible is None
    assert result.delay_rise_s > 0 and result.delay_fall_s > 0


def test_shield_on_a_route_shorter_than_the_tap(tech):
    # 30 um: no interior tap, the ends tie the shield down.
    result = simulate(tech, _route(tech, SideRoutes(), shielded=True, length_um=30.0), 2)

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
    assert result.probe is not None
    assert result.probe.infeasible is None


def test_slow_shielded_metal2_route_is_infeasible_not_failed(tech):
    # Without the step cap this N=64 probe's 987 ps step aborted the ngspice
    # transient ("Timestep too small") and failed the probe; capping at the
    # 0.4 ns stage-1 input ramp gives 20 ps and the normal slow-deck result.
    route = _route(
        tech, SideRoutes(), length_um=5000.0, family="buf", drive=1,
        layer="Metal2", below_layer="Metal1", above_layer="Metal3",
        width_factor=1.0, spacing_factor=1.0, shielded=True)
    result = simulate(tech, route, 64, max_tran_ns=0.4,
                      coarse_tran_s={64: 19.7428e-9})
    assert result.infeasible is not None
    assert "does not reach the slew band by 30.1 ns" in result.infeasible
    assert result.tran_step_ps == pytest.approx(20.0)
    assert result.stage_ir_out_rise_v == ()
    assert result.stage_ir_out_fall_v == ()


def _deck_caps(tech, route, prefix):
    wire = tech.wire(route)
    end = end_spec(tech.cfg, tech.catalog, route)
    netlists = tech.cell_netlists(tech.cells_for(route, end))
    deck = tech.transient_backend.build_deck(
        tech.cfg, tech.pvt, tech.th, tech.catalog, route, wire, 2, "cycle", None,
        end=end, netlists=netlists, drive_ohms=1000.0)
    return [line.split()[-1] for line in deck.text.splitlines()
            if line.startswith(prefix)]


def test_below_scale_moves_only_ground_capacitance(tech):
    sides = _both("same")
    plain = _deck_caps(tech, _route(tech, sides, below_scale=1.0), "Cl")
    scaled = _deck_caps(tech, _route(tech, sides, below_scale=1.5), "Cl")
    assert plain and plain == scaled

    # The scale still does its job: ground caps (and the deck) move.
    ground_plain = _deck_caps(tech, _route(tech, sides, below_scale=1.0), "Cg")
    ground_scaled = _deck_caps(tech, _route(tech, sides, below_scale=1.5), "Cg")
    assert ground_plain != ground_scaled


def test_aligned_neighbors_stay_with_the_victim(tech):
    from longhaul.active_deck import CycleTiming
    from longhaul.deck import QUIET_S

    # 2 mm at a 12 ns period with mesh=1e6 (the solved delay is
    # ~4.6 ns, so a 6 ns half-window settles; one pi per span preserves the
    # alignment construction and only widens the transition tolerance).
    # Launched neighbors drift about
    # 0.83 ns from the victim at the far end at this length (measured by hand
    # at the same N=8), over three times the ~0.25 ns end-of-line transition;
    # aligned neighbors stay within one transition. (At 5 mm the aligned
    # delay misses the 20 ns windows entirely, and the solve takes minutes.)
    tech = dataclasses.replace(tech, cfg=dataclasses.replace(tech.cfg, mesh=1e6))
    sides = SideRoutes(period_ns=12.0, timing="aligned", mode="opposite")
    result = solve(tech, _route(tech, sides, length_um=2000.0), 0.5, batch=2)

    assert result.status == "met"
    probe = result.probe
    assert probe is not None and probe.infeasible is None
    rows = []
    for line in (probe.run_dir / "cycle_wave.dat").read_text().splitlines():
        parts = line.split()
        if len(parts) != 9:
            continue
        try:
            rows.append(tuple(float(part) for part in parts))
        except ValueError:
            continue
    assert rows

    def crossing(column, window):
        level = tech.pvt.voltage / 2
        inside = [(row[0], row[column]) for row in rows
                  if window[0] <= row[0] <= window[1]]
        for (t0, v0), (t1, v1) in itertools.pairwise(inside):
            if v0 == v1 or (v0 - level) * (v1 - level) > 0:
                continue
            return t0 + (level - v0) * (t1 - t0) / (v1 - v0)
        return None

    timing = CycleTiming(QUIET_S, result.route.sides.period_ns * 1e-9)
    # Columns: 2 victim end of line, 4 left far end, 6 right far end.
    for edge, tran in (("rise", probe.tran_rise_s[-1]),
                       ("fall", probe.tran_fall_s[-1])):
        window = timing.window(edge)
        victim = crossing(2, window)
        assert victim is not None
        for column in (4, 6):
            neighbor = crossing(column, window)
            assert neighbor is not None
            assert abs(neighbor - victim) <= tran


def test_entered_side_settings_are_simulated(tech, tmp_path):
    fresh = dataclasses.replace(tech, cache_dir=tmp_path)
    plain = _route(fresh, SideRoutes(), length_um=1000.0)
    entered = dataclasses.replace(
        plain, sides=SideRoutes(7.0, mode="same", phase_deg=30.0, stagger=0.2))
    first = simulate(fresh, entered, 2)
    second = simulate(fresh, plain, 2)

    # Side routes are always simulated: entered settings answer a different
    # probe instead of canonicalizing away.
    assert not second.cached
    assert second.key != first.key
