from pathlib import Path

from helpers import fake_tech

from longhaul.ngspice import CancelToken
from longhaul.optimize import (
    Grid,
    Schedule,
    coarsen,
    search,
    seed_candidates,
)
from longhaul.optimize_spec import KnobRange, Problem
from longhaul.probe import ProbeResult
from longhaul.solve import SolveResult

WIDTH = KnobRange(1.0, 4.0, 0.5)


def problem(**kw):
    base = dict(  # noqa: C408  keyword form keeps the long literal readable
        name="t",
        locked={"length_um": 5000.0, "max_tran_ns": 0.5, "spacing_factor": 1.0,
                "ground_plane": "one_below", "over_layer": "top", "family": "buf",
                "end_load": True, "supply_pin_ohms": 50.0, "cap_multiplier": 1.1,
                "via_cuts": 1},
        free={"layer": "all", "drive": [1, 2, 4, 8, 16], "width_factor": WIDTH},
        weights={"delay": 1.0, "energy": 0.0, "area": 0.0}, caps={}, max_tran_ns=0.5,
        budget_sims=200, jobs=2)
    base.update(kw)
    return Problem(**base)


def result(route, limit, delay):
    probe = ProbeResult(
        key=f"k-{route.layer}-{route.width_factor}-{route.drive}", n_stages=3,
        stage_length_um=route.length_um / 3, delay_rise_s=delay, delay_fall_s=delay,
        tran_rise_s=(1e-11,) * 3, tran_fall_s=(1e-11,) * 3,
        run_dir=Path("/nonexistent"), seconds=0.0, ngspice_runs=2, cached=False,
        energy_rise_j=1e-12, energy_fall_j=1e-12)
    return SolveResult(
        route=route, max_tran_s=limit * 1e-9, status="met", n_stages=3, probe=probe,
        best_n=3, best_worst_tran_s=1e-11, probe_keys=(), simulated=1, cached=0,
        ngspice_runs=2, seconds=0.0, cell_count=3, cell_area_um2=100.0, error=None)


def landscape(tech):
    layers = list(tech.stack.names())
    drives = list(tech.catalog.drives(tech.catalog.vths()[0], tech.cfg.default_family))

    def fake(tech_, route, limit, cancel=None, batch=None):
        li = layers.index(route.layer)
        di = drives.index(route.drive)
        wi = round((route.width_factor - 1.0) / 0.5)
        delay = 1e-9 * (1 + (li - 2) ** 2 + (wi - 2) ** 2 + (di - 1) ** 2)
        return result(route, limit, delay)

    return fake


def test_the_seed_wave_is_one_factorial(pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)
    p = problem()
    base = p.base_route(tech.cfg, tech.catalog, tech.stack)
    seeds = seed_candidates(p, tech, base)
    assert len(seeds) >= 5 * 5
    assert seeds[0] == (base, p.max_tran_ns)


def test_pattern_search_finds_the_known_optimum(pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)
    with Schedule(tech, jobs=2) as schedule:
        found = search(schedule, problem(), solve_fn=landscape(tech))
    best = found.best
    assert (best.route.layer, best.route.drive, best.route.width_factor) == (
        "Metal3", 2, 2.0)
    assert found.stopped in ("converged", "budget")
    assert found.simulated >= 20


def test_locked_knobs_never_move(pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)
    p = problem(locked={**problem().locked, "layer": "Metal2"},
                free={"drive": [1, 2, 4], "width_factor": WIDTH})
    with Schedule(tech, jobs=2) as schedule:
        found = search(schedule, p, solve_fn=landscape(tech))
    assert {r.route.layer for r in found.rows} == {"Metal2"}


def test_the_budget_stops_the_run_and_reports_it(pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)
    with Schedule(tech, jobs=2) as schedule:
        found = search(schedule, problem(budget_sims=1), solve_fn=landscape(tech))
    assert found.stopped == "budget"
    assert found.simulated >= 1 and found.best is not None


def test_cancel_keeps_the_finished_rows(pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)
    token = CancelToken()

    def stop(rows):
        token.cancel()

    with Schedule(tech, jobs=2) as schedule:
        found = search(schedule, problem(), cancel=token, on_wave=stop,
                       solve_fn=landscape(tech))
    assert found.stopped == "cancelled"
    assert found.rows and found.best is not None


def test_coarsening_reaches_one_quantum():
    grids = {"w": Grid((1.0, 1.5, 2.0, 2.5), 0.5)}
    steps = {"w": 2.0}
    steps = coarsen(steps, grids)
    assert steps == {"w": 1.0}
    steps = coarsen(steps, grids)
    assert steps == {"w": 0.5}
    assert coarsen(steps, grids) == {"w": 0.5}


def test_everything_locked_still_solves_the_base(pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)
    p = problem(free={})
    with Schedule(tech, jobs=1) as schedule:
        found = search(schedule, p, solve_fn=landscape(tech))
    assert found.best is not None and found.best.route == (
        p.base_route(tech.cfg, tech.catalog, tech.stack))


def test_the_callers_refs_are_filled_so_observers_can_score(pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)
    seen = {}
    with Schedule(tech, jobs=2) as schedule:
        search(schedule, problem(), solve_fn=landscape(tech), refs=seen)
    assert seen.get("delay", 0.0) > 0.0


def a_u_shaped_landscape(tech):
    """Delay is U-shaped in the stage budget: too loose picks too-few stages, too
    tight picks too many. The optimum sits in the middle of the limit grid."""
    def fake(tech_, route, limit, cancel=None, batch=None):
        # A looser limit selects fewer stages: N = 6 at 0.5 ns, 1 at 3 ns.
        n = max(1, min(12, round(3.0 / limit)))
        # Delay is U-shaped in N, so it is U-shaped in the limit: N = 5 is optimal,
        # which puts the optimum in the middle of the [0.2, 1.5] grid.
        delay = 1e-10 * ((n - 5) ** 2 + 2 + abs(route.width_factor - 1.0))
        return result(route, limit, delay).__class__(
            route=route, max_tran_s=limit * 1e-9, status="met", n_stages=n,
            probe=result(route, limit, delay).probe, best_n=n, best_worst_tran_s=1e-11,
            probe_keys=(), simulated=1, cached=0, ngspice_runs=2, seconds=0.0,
            cell_count=n, cell_area_um2=100.0, error=None)

    return fake


def test_a_free_limit_is_searched_to_an_interior_optimum(pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)
    p = problem(locked={k: v for k, v in problem().locked.items() if k != "max_tran_ns"},
                free={"max_tran_ns": [0.2, 0.3, 0.5, 0.75, 1.0, 1.5],
                      "width_factor": KnobRange(1.0, 1.0, 0.5)},
                max_tran_ns=0.2)
    with Schedule(tech, jobs=2) as schedule:
        found = search(schedule, p, solve_fn=a_u_shaped_landscape(tech))
    assert found.best is not None
    limits = {r.max_tran_ns for r in found.rows}
    assert len(limits) > 1, "the limit grid should be explored"
    # The winner is not at either end of the limit grid.
    best_limit = found.best.max_tran_ns
    assert 0.2 < best_limit < 1.5


def test_the_seed_wave_stays_within_seed_max_with_a_free_limit(pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)
    limits = tuple(0.1 * i for i in range(1, 16))  # 15 limits
    p = problem(locked={k: v for k, v in problem().locked.items() if k != "max_tran_ns"},
                free={"max_tran_ns": limits, "layer": "all",
                      "drive": [4, 8, 16], "width_factor": WIDTH},
                max_tran_ns=0.1, seed_max=24)
    base = p.base_route(tech.cfg, tech.catalog, tech.stack)
    seeds = seed_candidates(p, tech, base)
    assert len(seeds) <= 24
    # The thinned limits keep both ends of the grid.
    kept = sorted({limit for _route, limit in seeds})
    assert kept[0] == limits[0] and kept[-1] == limits[-1]
    assert len(kept) > 1
