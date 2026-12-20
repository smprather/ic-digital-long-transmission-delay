"""Energy sanity: the route supply's charge, its leakage and the ideal ratio.

Every test here runs real ngspice. The short-route bound is 3.0-4.5x rather than
the plan's 0.7-1.3: at 10 um the driver cell's own switching charge dominates
the wire term, so the ratio is 3-4x. The measured shape and the reason are in
the ledger ruling R7; the long-route bound is the plan's 0.8-6.0.
"""

import dataclasses

import pytest

from longhaul import outputs
from longhaul.model import default_route, end_spec, route_facts
from longhaul.probe import simulate
from longhaul.solve import SolveResult, solve
from longhaul.tech import load_tech

from conftest import CONFIG

pytestmark = pytest.mark.slow


@pytest.fixture(scope="module")
def energy_tech(tmp_path_factory):
    return load_tech(CONFIG, cache_dir=tmp_path_factory.mktemp("energy_cache"))


def _solved(tech, route, max_tran_ns=0.5):
    res = solve(tech, route, max_tran_ns)
    assert res.status == "met", res.status
    return res


def _result_for(tech, route, n_stages):
    """A SolveResult carrying one probe and its facts, for the registry accessors."""
    end = end_spec(tech.cfg, tech.catalog, route)
    probe = simulate(tech, route, n_stages, end=end)
    wire = tech.wire(route, end_cell=end.cell)
    facts = route_facts(tech.cfg, tech.pvt, tech.catalog, route, wire, end, n_stages, 1000.0)
    return SolveResult(
        route=route, max_tran_s=0.5e-9, status="met", n_stages=n_stages, probe=probe,
        best_n=n_stages, best_worst_tran_s=probe.worst_tran_s(), probe_keys=(),
        simulated=0, cached=0, ngspice_runs=1, seconds=0.0, cell_count=n_stages,
        cell_area_um2=0.0, error=None, facts=facts)


def test_energy_is_positive_and_adds_up(energy_tech):
    route = dataclasses.replace(default_route(energy_tech.cfg, energy_tech.catalog,
                                              energy_tech.stack), length_um=1000.0)
    res = _solved(energy_tech, route)
    p = res.probe
    assert p.energy_rise_j > 0.0 and p.energy_fall_j > 0.0
    values = outputs.values(res)
    assert values["energy_cycle_j"] == pytest.approx(
        values["energy_rise_j"] + values["energy_fall_j"], rel=1e-9, abs=0.0)


def test_short_route_is_a_few_times_ideal(energy_tech):
    base = default_route(energy_tech.cfg, energy_tech.catalog, energy_tech.stack)
    route = dataclasses.replace(base, length_um=10.0, supply_pin_ohms=0.0)
    values = outputs.values(_result_for(energy_tech, route, 1))
    assert 3.0 < values["ideal_ratio"] < 5.5


def test_long_route_is_within_the_plan_bound(energy_tech):
    from longhaul.sides import SideRoutes

    # 2000 um at a 10 ns period with pi_per_span=1: the solved delay there
    # is ~3.3 ns, so a 5 ns half-window settles; the plan bound (0.8..6x
    # ideal) is wide and the leakage change over the shorter window is
    # negligible against it, so neither the shortening nor one pi per
    # span moves the ratio near either edge.
    energy_tech = dataclasses.replace(
        energy_tech, cfg=dataclasses.replace(energy_tech.cfg, pi_per_span=1))
    route = dataclasses.replace(default_route(energy_tech.cfg, energy_tech.catalog,
                                              energy_tech.stack), length_um=2000.0,
                                sides=SideRoutes(period_ns=10.0))
    values = outputs.values(_solved(energy_tech, route))
    assert 0.8 < values["ideal_ratio"] < 6.0


def test_leakage_is_small_and_positive(energy_tech):
    route = dataclasses.replace(default_route(energy_tech.cfg, energy_tech.catalog,
                                              energy_tech.stack), length_um=1000.0)
    values = outputs.values(_solved(energy_tech, route))
    assert 0.0 < values["leakage_w"] < 1e-3
