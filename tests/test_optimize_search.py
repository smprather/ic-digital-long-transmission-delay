import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from helpers import fake_tech, patch_runner

from longhaul import probe
from longhaul.errors import Cancelled, PlanError, SimulationFailed
from longhaul.ngspice import CancelToken, RunOutput
from longhaul.optimize import (
    Grid,
    Schedule,
    coarsen,
    neighbours,
    search,
    seed_candidates,
)
from longhaul.optimize_spec import KnobRange, Problem
from longhaul.probe import ProbeResult
from longhaul.solve import SolveResult

WIDTH = KnobRange(1.0, 4.0, 0.5)


def problem(**kw):
    base: dict[str, Any] = dict(  # noqa: C408  keyword form keeps the long literal readable
        name="t",
        locked={"length_um": 5000.0, "max_tran_ns": 0.5, "spacing_factor": 1.0,
                "below_layer": "one_below", "above_layer": "one_above", "family": "buf",
                "end_load": True, "supply_pin_ohms": 50.0,
                "below_scale": 1.0, "above_scale": 1.0, "via_cuts": 1},
        free={"layer": "all", "drive": [1, 2, 4, 8, 16], "width_factor": WIDTH},
        weights={"delay": 1.0, "energy": 0.0, "area": 0.0}, max_tran_ns=0.5,
        jobs=2, search="pattern")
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


def unmet(route, limit):
    """A solve that scanned every stage count and still missed the limit."""
    return SolveResult(
        route=route, max_tran_s=limit * 1e-9, status="cannot_meet", n_stages=None,
        probe=None, best_n=8, best_worst_tran_s=9e-10, probe_keys=(), simulated=1,
        cached=0, ngspice_runs=2, seconds=0.0, cell_count=None, cell_area_um2=None,
        error=None)


def landscape(tech):
    layers = list(tech.stack.names())
    drives = list(tech.catalog.drives(tech.catalog.vths()[0], tech.cfg.default_family))

    def fake(tech_, route, limit, cancel=None, batch=None, ledger=None):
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


def test_search_selects_and_closes_the_study_executor(pdk, tmp_path, monkeypatch):
    from types import SimpleNamespace

    closed = []
    sentinel = SimpleNamespace(close=lambda: closed.append(True))
    monkeypatch.setattr("longhaul.optimize.run_executor", lambda tech: sentinel)
    tech = fake_tech(pdk, tmp_path)
    base = landscape(tech)
    seen = []

    def solve_fn(tech_, route, limit, cancel=None, batch=None, ledger=None,
                 executor=None, progress=None):
        seen.append(executor)
        return base(tech_, route, limit, cancel=cancel, batch=batch, ledger=ledger)

    with Schedule(tech, jobs=2) as schedule:
        search(schedule, problem(), solve_fn=solve_fn)
    assert seen and all(e is sentinel for e in seen)
    assert closed == [True]


def test_pattern_search_finds_the_known_optimum(pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)
    with Schedule(tech, jobs=2) as schedule:
        found = search(schedule, problem(), solve_fn=landscape(tech))
    best = found.best
    assert (best.route.layer, best.route.drive, best.route.width_factor) == (
        "Metal3", 2, 2.0)
    assert found.stopped == "exhausted"
    assert found.simulated >= 20


def test_locked_knobs_never_move(pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)
    p = problem(locked={**problem().locked, "layer": "Metal2"},
                free={"drive": [1, 2, 4], "width_factor": WIDTH})
    with Schedule(tech, jobs=2) as schedule:
        found = search(schedule, p, solve_fn=landscape(tech))
    assert {r.route.layer for r in found.rows} == {"Metal2"}


def test_a_search_with_every_knob_free_converges_on_its_own(pdk, tmp_path):
    from longhaul.optimize_spec import KNOBS

    tech = fake_tech(pdk, tmp_path)
    locked = {k: v for k, v in problem().locked.items() if k not in KNOBS}
    p = problem(locked=locked, free={
        "vth": ["std"], "family": ["buf"], "drive": [1, 2],
        "layer": ["Metal2", "Metal3"], "width_factor": (1.0, 1.5),
        "spacing_factor": (1.0,), "shielded": (False,),
        "max_tran_ns": (0.4, 0.5)})
    assert set(p.free_knobs) == set(KNOBS)
    with Schedule(tech, jobs=2) as schedule:
        found = search(schedule, p, solve_fn=landscape(tech))
    assert found.stopped == "exhausted"
    assert found.best is not None and found.simulated > 0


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
    def fake(tech_, route, limit, cancel=None, batch=None, ledger=None):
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


# --- Task 6: the reference normalises, it never decides who may win -----------


def test_singleton_free_drive_never_returns_the_default(pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)
    p = problem(free={"drive": [1]})

    def fake(tech_, route, limit, cancel=None, batch=None, ledger=None):
        # A stronger driver is faster, so the config's default drive 4 beats the
        # only drive this study allows.
        return result(route, limit, 1e-9 / route.drive)

    with Schedule(tech, jobs=2) as schedule:
        found = search(schedule, p, solve_fn=fake)
    assert found.best is not None and found.best.route.drive == 1
    # The excluded default is still solved, as the normaliser, but cannot win.
    assert any(r.route.drive == 4 for r in found.rows)
    assert found.refs["delay"] > 0


def test_search_probes_an_alternate_width_after_infeasible_reference(pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)
    p = problem(free={"width_factor": (1.0, 2.0)})

    def fake(tech_, route, limit, cancel=None, batch=None, ledger=None):
        if route.width_factor == 1.0:
            return unmet(route, limit)
        return result(route, limit, 1e-9)

    with Schedule(tech, jobs=2) as schedule:
        found = search(schedule, p, solve_fn=fake)
    assert found.best is not None and found.best.route.width_factor == 2.0
    assert {r.route.width_factor for r in found.rows} == {1.0, 2.0}


def test_removed_tolerance_does_not_stop_a_5_percent_improvement(pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)
    p = problem(free={"width_factor": KnobRange(1.0, 2.0, 0.5)})
    assert not hasattr(p, "tol") and not hasattr(p, "restarts")
    delays = {1.0: 1.0e-9, 1.5: 0.95e-9, 2.0: 0.94e-9}

    def fake(tech_, route, limit, cancel=None, batch=None, ledger=None):
        return result(route, limit, delays[route.width_factor])

    with Schedule(tech, jobs=2) as schedule:
        found = search(schedule, p, solve_fn=fake)
    # A 5% improvement keeps descending; the search exhausts the whole grid.
    assert found.best.route.width_factor == 2.0
    assert found.stopped == "exhausted"


def test_a_concrete_plane_keeps_only_the_layers_it_can_serve(pdk, tmp_path):
    from longhaul.optimize_spec import check_problem

    tech = fake_tech(pdk, tmp_path)
    # A concrete over layer is allowed when every freed layer can use it.
    p = problem(locked={**problem().locked, "above_layer": "Metal2"},
                free={"layer": ("Metal1",)})
    check_problem(p, tech)
    assert p.grid(tech, "layer").values == ("Metal1",)
    with Schedule(tech, jobs=2) as schedule:
        found = search(schedule, p, solve_fn=landscape(tech))
    usable = set(p.grid(tech, "layer").values)
    # Every searched layer is one the neighbor serves; only the raw reference route
    # (the default Metal4, outside the domain) may be skipped.
    assert all(r.status != "skipped" for r in found.rows if r.route.layer in usable)
    assert found.best is not None and found.best.route.layer == "Metal1"
    assert found.best.route.above_layer == "Metal2"


def test_all_layers_reapplies_inherited_relative_rules(pdk, tmp_path):
    locked = {k: v for k, v in problem().locked.items()
              if k not in ("below_layer", "above_layer")}

    def recorder(seen):
        def fake(tech_, route, limit, cancel=None, batch=None, ledger=None):
            seen.add((route.layer, route.below_layer, route.above_layer))
            return result(route, limit, 1e-9)
        return fake

    # Start at the top layer with relative below/above rules and search across
    # every layer, including bottom-most (FOX) and top-most (none).
    top_tech = fake_tech(pdk, tmp_path)
    top_tech.cfg = replace(top_tech.cfg, layer="TopMetal1",
                           below_layer="one_below", above_layer="one_above")
    seen = set()
    p = problem(locked=locked, free={"layer": "all"})
    with Schedule(top_tech, jobs=2) as schedule:
        search(schedule, p, solve_fn=recorder(seen))
    assert ("TopMetal1", "Metal4", "none") in seen
    assert ("Metal4", "Metal3", "TopMetal1") in seen
    assert ("Metal1", "FOX", "Metal2") in seen

    # An explicit `one_above` lock clamps to `none` at the top layer and
    # `one_below` clamps to `FOX` at the bottom layer.
    explicit = problem(locked={**locked, "below_layer": "one_below", "above_layer": "one_above"},
                       free={"layer": "all"})
    base = explicit.base_route(top_tech.cfg, top_tech.catalog, top_tech.stack)
    seeds = seed_candidates(explicit, top_tech, base, rules=explicit.rules(top_tech.cfg))
    top = next(c for c in seeds if c.route.layer == "TopMetal1")
    bottom = next(c for c in seeds if c.route.layer == "Metal1")
    assert (top.route.below_layer, top.route.above_layer) == ("Metal4", "none")
    assert (bottom.route.below_layer, bottom.route.above_layer) == ("FOX", "Metal2")


def _plane_tech(pdk, tmp_path, **hooks):
    from helpers import PlaneChoiceBackend

    tech = fake_tech(pdk, tmp_path)
    tech.wire_rc_backend = PlaneChoiceBackend(**hooks)
    return tech


def _recorder(seen):
    def fake(tech_, route, limit, cancel=None, batch=None, ledger=None):
        seen.add((route.layer, route.below_layer, route.above_layer))
        return result(route, limit, 1e-9)
    return fake


def _width_limit_tech(pdk, tmp_path, limit_layer, allowed):
    """A fake Tech whose backend refuses widths above the narrowest `allowed`."""
    from helpers import WidthLimitBackend
    from helpers import route as make_route

    from longhaul.model import wire_geometry

    narrow = wire_geometry(pdk.stack,
                           make_route(pdk, layer="Metal4", width_factor=allowed[0]))[0]
    wide = wire_geometry(pdk.stack,
                         make_route(pdk, layer="Metal4", width_factor=allowed[1]))[0]
    return fake_tech(pdk, tmp_path,
                     wire_rc_backend=WidthLimitBackend(limit_layer, (narrow + wide) / 2))


def test_optimizer_prechecks_widths_before_the_search(pdk, tmp_path):
    from longhaul.optimize_spec import check_problem

    tech = _width_limit_tech(pdk, tmp_path, "Metal4", (1.0, 4.0))
    backend = tech.wire_rc_backend
    p = problem(locked={**problem().locked, "layer": "Metal4"},
                free={"width_factor": [1.0, 4.0], "drive": [4]})
    check_problem(p, tech)
    before = backend.calls
    seen = set()

    def fake(tech_, route_, limit, cancel=None, batch=None, ledger=None):
        tech_.wire(route_)  # production path: the memo must answer
        seen.add(route_.width_factor)
        return result(route_, limit, 1e-9)

    with Schedule(tech, jobs=2) as schedule:
        found = search(schedule, p, solve_fn=fake)
    assert found.best is not None
    assert 4.0 not in seen
    assert backend.calls == before
    refused = [row for row in found.rows
               if row.status == "skipped" and "wire RC:" in (row.reason or "")]
    assert refused and all(row.route.width_factor == 4.0 for row in refused)


@pytest.mark.parametrize("mode", ["never", "cleared"])
def test_a_run_without_a_warm_memo_still_skips_a_refused_geometry(
        pdk, tmp_path, mode):
    from longhaul.optimize_spec import check_problem

    tech = _width_limit_tech(pdk, tmp_path, "Metal4", (1.0, 4.0))
    backend = tech.wire_rc_backend
    p = problem(locked={**problem().locked, "layer": "Metal4"},
                free={"width_factor": [1.0, 4.0], "drive": [4]})
    if mode == "cleared":
        check_problem(p, tech)  # warm, as a preview would
        tech.rc_memo.clear()    # then a revision move empties it
    assert len(tech.rc_memo) == 0
    seen = set()
    before = backend.calls

    def fake(tech_, route_, limit, cancel=None, batch=None, ledger=None):
        tech_.wire(route_)
        seen.add(route_.width_factor)
        return result(route_, limit, 1e-9)

    with Schedule(tech, jobs=2) as schedule:
        found = search(schedule, p, solve_fn=fake)
    assert found.best is not None
    assert 4.0 not in seen
    # The run itself evaluated each distinct geometry once; the solve used the memo.
    assert backend.calls - before == 2
    refused = [row for row in found.rows
               if row.status == "skipped" and "wire RC:" in (row.reason or "")]
    assert refused and all(row.route.width_factor == 4.0 for row in refused)


def test_a_layer_with_no_usable_rc_is_dropped_from_the_layer_grid(pdk, tmp_path):
    from longhaul.optimize_spec import check_problem

    tech = _width_limit_tech(pdk, tmp_path, "Metal4", (1.0, 4.0))
    tech.wire_rc_backend.limit_um = 0.0  # every width on Metal4 is refused
    p = problem(free={"layer": "all", "drive": [4], "width_factor": [1.0]})
    check_problem(p, tech)
    kept = p.grid(tech, "layer").values
    assert "Metal4" not in kept and kept


def test_a_locked_layer_with_no_usable_rc_is_refused(pdk, tmp_path):
    from longhaul.optimize_spec import check_problem

    tech = _width_limit_tech(pdk, tmp_path, None, (1.0, 4.0))
    tech.wire_rc_backend.limit_um = 0.0  # every width on every layer is refused
    p = problem(locked={**problem().locked, "layer": "Metal4"},
                free={"width_factor": [1.0], "drive": [4]})
    with pytest.raises(PlanError) as caught:
        check_problem(p, tech)
    message = str(caught.value)
    assert "no reachable geometry has usable wire RC" in message
    assert "wire RC: planes: KeyError" in message


def test_a_tool_needing_backend_is_not_prechecked(pdk, tmp_path):
    from pathlib import Path as _Path

    from longhaul.model import RcGeometry, rc_precheck
    from longhaul.wire_rc import MagicWireRCBackend

    tech = fake_tech(pdk, tmp_path)
    tech.wire_rc_backend = MagicWireRCBackend(
        _Path("/nonexistent/magicrc"), "style", "magic-id", _Path("/nonexistent/cache"))
    geometry = RcGeometry("Metal4", 0.2, 0.4, "Metal3", "TopMetal1")
    assert rc_precheck(tech, [geometry]) == {}
    assert len(tech.rc_memo) == 0


def test_a_sparse_pair_drops_a_relative_rule_layer(pdk, tmp_path):
    from longhaul.optimize_spec import check_problem

    tech = _plane_tech(pdk, tmp_path,
                      below={"Metal3": ("Metal2",)},
                      above={"Metal3": ("Metal4", "TopMetal1")},
                      pairs={"Metal3": {("Metal2", "TopMetal1")}})
    p = problem()
    check_problem(p, tech)
    assert p.grid(tech, "layer").values == ("Metal1", "Metal2", "Metal4", "TopMetal1")

    seen = set()
    with Schedule(tech, jobs=2) as schedule:
        search(schedule, p, solve_fn=_recorder(seen))
    assert "Metal3" not in {layer for layer, _below, _above in seen}


def test_an_all_dropped_layer_grid_names_the_rules_and_reasons(pdk, tmp_path):
    from longhaul.optimize_spec import check_problem

    tech = _plane_tech(pdk, tmp_path,
                      below={"Metal3": ("Metal2",)},
                      above={"Metal3": ("Metal4", "TopMetal1")},
                      pairs={"Metal3": {("Metal2", "TopMetal1"), ("FOX", "Metal4")}})
    p = problem(locked={**problem().locked, "below_layer": "Metal2",
                        "above_layer": "Metal4"},
                free={"layer": ["Metal3"], "drive": [4]})
    with pytest.raises(PlanError) as caught:
        check_problem(p, tech)
    message = str(caught.value)
    assert "free.layer" in message and "'Metal2'" in message and "'Metal4'" in message
    assert "Metal3" in message and "does not pair" in message


def test_fox_rule_is_infeasible_on_layers_without_it(pdk, tmp_path):
    # below_layer is an anchored rule, not a free knob: a locked FOX rule over
    # a free layer grid goes infeasible (skipped) on the layers the backend
    # does not offer it on, and the search goes on.
    from longhaul.optimize_spec import check_problem

    tech = _plane_tech(pdk, tmp_path, below={"TopMetal1": ("Metal4",)})
    p = problem(locked={**problem().locked, "below_layer": "fox"},
                free={"layer": "all", "drive": [4]})
    check_problem(p, tech)
    seen = set()
    with Schedule(tech, jobs=2) as schedule:
        found = search(schedule, p, solve_fn=_recorder(seen))
    searched = {(layer, below) for layer, below, _a in seen}
    assert ("TopMetal1", "FOX") not in searched
    assert ("Metal4", "FOX") in searched
    assert found.best is not None and found.best.route.layer != "TopMetal1"


def test_concrete_below_plane_matches_every_layer_offering_it(pdk, tmp_path):
    from longhaul.optimize_spec import check_problem

    tech = _plane_tech(pdk, tmp_path, below={"Metal3": ("Metal1",)})
    p = problem(locked={**problem().locked, "below_layer": "Metal1"},
                free={"layer": ("Metal2", "Metal3"), "drive": [4]})
    check_problem(p, tech)
    # Metal1 sits directly below Metal2 (the default) and is offered below
    # Metal3 by the backend: both freed layers stay in the grid.
    assert p.grid(tech, "layer").values == ("Metal2", "Metal3")


def test_concrete_below_plane_on_a_fixed_layer_is_refused(pdk, tmp_path):
    # Neither layer nor below_layer free: the study itself is refused with
    # the plane named, the way an invalid base route is today.
    from longhaul.errors import RouteError
    from longhaul.optimize_spec import check_problem

    tech = _plane_tech(pdk, tmp_path, below={"Metal4": ("Metal2",)})
    p = problem(locked={**problem().locked, "layer": "Metal4", "below_layer": "Metal1"},
                free={"drive": [4]})
    with pytest.raises(RouteError, match=r"below_layer: 'Metal1' is not offered below "
                                         r"Metal4 by the planes backend"):
        check_problem(p, tech)


def test_restarts_that_differ_only_in_the_transition_limit(pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)
    locked = {k: v for k, v in problem().locked.items() if k != "max_tran_ns"}
    p = problem(locked=locked, free={"max_tran_ns": (0.2, 0.4, 0.6, 0.8)},
                max_tran_ns=0.8, seed_max=2)
    delays = {0.2: 1.0e-9, 0.4: 1.2e-9, 0.6: 0.9e-9, 0.8: 1.5e-9}

    def fake(tech_, route, limit, cancel=None, batch=None, ledger=None):
        return result(route, limit, delays[limit])

    with Schedule(tech, jobs=2) as schedule:
        found = search(schedule, p, solve_fn=fake)
    # The second restart starts from the same route at another limit, and only its
    # neighbourhood reaches the best design.
    assert found.best.max_tran_ns == 0.6


def test_an_exhausted_domain_without_a_feasible_design_reports_infeasible(
        pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)

    def never(tech_, route, limit, cancel=None, batch=None, ledger=None):
        return unmet(route, limit)

    # The whole two-point domain is evaluated and nothing in it is feasible.
    with Schedule(tech, jobs=2) as schedule:
        exhausted = search(schedule, problem(free={"width_factor": (1.0, 2.0)}),
                           solve_fn=never)
    assert exhausted.best is None and exhausted.stopped == "infeasible"


def test_a_simulator_failure_leaves_candidate_feasibility_unknown(pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)

    def evaluate(tech_, route, limit, cancel=None, batch=None, ledger=None):
        if route.width_factor == 2.0:
            raise SimulationFailed("deck timed out")
        return unmet(route, limit)

    with Schedule(tech, jobs=2) as schedule:
        found = search(schedule, problem(free={"width_factor": (1.0, 2.0)}),
                       solve_fn=evaluate)
    assert {row.status for row in found.rows} == {"failed", "cannot_meet"}
    assert found.best is None and found.stopped == "no_feasible"


# --- Review follow-up: unique seeds and domain exhaustion ---------------------


def test_seed_cap_counts_unique_candidate_identities(pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)
    p = problem(free={"drive": [1, 2, 4]}, seed_max=3)
    base = p.base_route(tech.cfg, tech.catalog, tech.stack)
    seeds = seed_candidates(p, tech, base)
    # The start is drive 4; the domain contains every drive exactly once.
    assert [c.route.drive for c in seeds] == [4, 1, 2]
    assert len({c for c in seeds}) == 3

    # Two limits with room for one seed: exactly one deterministic identity.
    locked = {k: v for k, v in problem().locked.items() if k != "max_tran_ns"}
    p = problem(locked=locked, free={"drive": [1, 2, 4],
                                     "max_tran_ns": [0.4, 0.5]},
                max_tran_ns=0.5, seed_max=1)
    base = p.base_route(tech.cfg, tech.catalog, tech.stack)
    seeds = seed_candidates(p, tech, base)
    assert [(c.route.drive, c.max_tran_ns) for c in seeds] == [(4, 0.5)]

    # The cap forces thinning but keeps the start and distinct identities.
    p = problem(free={"drive": [1, 2, 4]}, seed_max=2)
    seeds = seed_candidates(p, tech, p.base_route(tech.cfg, tech.catalog, tech.stack))
    assert [c.route.drive for c in seeds] == [4, 2]
    assert len({c for c in seeds}) == 2


def test_seed_thins_the_factorial_before_constructing_routes(pdk, tmp_path, monkeypatch):
    from longhaul import optimize

    tech = fake_tech(pdk, tmp_path)
    p = problem(free={"drive": "all", "layer": "all"}, seed_max=3)
    base = p.base_route(tech.cfg, tech.catalog, tech.stack)
    original_apply = optimize.apply
    calls = []

    def apply(*args, **kwargs):
        calls.append(kwargs)
        return original_apply(*args, **kwargs)

    monkeypatch.setattr(optimize, "apply", apply)
    seeds = seed_candidates(p, tech, base)
    assert seeds[0].route == base
    assert len(seeds) == len(set(seeds)) == p.seed_max
    assert len(calls) == p.seed_max - 1


def test_duplicate_values_do_not_hide_exhausted_domain(pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)
    p = problem(free={"drive": [4, 4]})

    def never(tech_, route, limit, cancel=None, batch=None, ledger=None):
        return unmet(route, limit)

    with Schedule(tech, jobs=1) as schedule:
        found = search(schedule, p, solve_fn=never)
    assert found.best is None and found.stopped == "infeasible"


def test_a_reference_outside_the_filtered_grid_does_not_count_toward_exhaustion(
        pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)
    p = problem(locked={**problem().locked, "above_layer": "Metal2"}, free={"layer": ("Metal1",)})
    assert p.grid(tech, "layer").values == ("Metal1",)

    def fail(*args, **kwargs):
        raise SimulationFailed("test failure")

    with Schedule(tech, jobs=1) as schedule:
        found = search(schedule, p, solve_fn=fail)
    assert [(r.route.layer, r.status) for r in found.rows] == [
        ("Metal4", "skipped"), ("Metal1", "failed")]
    assert found.stopped == "no_feasible"


def test_expansion_can_continue_a_free_transition_limit_move(pdk, tmp_path):
    from types import SimpleNamespace

    from longhaul.optimize import CandidateRow, _expand

    tech = fake_tech(pdk, tmp_path)
    locked = {k: v for k, v in problem().locked.items() if k != "max_tran_ns"}
    p = problem(locked=locked, free={"max_tran_ns": (0.2, 0.4, 0.6, 0.8)},
                max_tran_ns=0.8)
    base = p.base_route(tech.cfg, tech.catalog, tech.stack)
    delays = {0.2: 1e-10, 0.4: 2e-10, 0.6: 3e-10, 0.8: 4e-10}

    class Run:
        def __init__(self):
            self.problem = p
            self.tech = SimpleNamespace(stack=tech.stack)
            self.grids = {"max_tran_ns": p.grid(tech, "max_tran_ns")}
            self.refs = {"delay": 1e-9}
            self.rows = []

        def wave_run(self, candidates, label):
            route, limit = next(iter(candidates))
            row = CandidateRow(route=route, status="met", max_tran_ns=limit,
                               delay_worst_s=delays[limit], delay_late_s=delays[limit],
                               window_s=0.0, energy_cycle_j=1e-12, n_stages=3)
            self.rows.append(row)
            return [row]

        def improves(self, candidate, incumbent):
            return candidate.delay_worst_s < incumbent.delay_worst_s

        def stop_requested(self):
            return False

    def row(limit):
        return CandidateRow(route=base, status="met", max_tran_ns=limit,
                            delay_worst_s=delays[limit], delay_late_s=delays[limit],
                            window_s=0.0, energy_cycle_j=1e-12, n_stages=3)

    run = Run()
    final = _expand(run, row(0.6), row(0.8), {})
    # The limit is a numeric move too: 0.6 continues through 0.4 to 0.2.
    assert final.max_tran_ns == 0.2
    assert [r.max_tran_ns for r in run.rows] == [0.4, 0.2]


# --- Review follow-up: references freeze at an ordered wave boundary ----------


def measured(route, limit, delay, energy_cycle):
    """A met result with a chosen delay and cycle energy."""
    base = result(route, limit, delay)
    probe = replace(base.probe, energy_rise_j=energy_cycle / 2,
                    energy_fall_j=energy_cycle / 2)
    return replace(base, probe=probe)


def _reference_order_solver(first_completed):
    """Width 1 is infeasible; width 2 or 3 reports first, as `first_completed` says."""
    gate = threading.Event()
    measurements = {2.0: (1e-9, 4e-12), 3.0: (4e-9, 1e-12)}

    def fake(tech_, route, limit, cancel=None, batch=None, ledger=None):
        width = route.width_factor
        if width == 1.0:
            return unmet(route, limit)
        if width == first_completed:
            gate.set()
        else:
            assert gate.wait(5), "the other alternative never completed"
        delay, energy = measurements[width]
        return measured(route, limit, delay, energy)

    return fake


def test_alternative_reference_is_independent_of_worker_completion_order(pdk, tmp_path):
    from longhaul.optimize import best_candidate

    tech = fake_tech(pdk, tmp_path)
    p = problem(free={"width_factor": (1.0, 2.0, 3.0)},
                weights={"delay": 1.0, "energy": 1.0, "area": 0.0})
    found = {}
    for first in (2.0, 3.0):
        with Schedule(tech, jobs=2) as schedule:
            found[first] = search(schedule, p,
                                  solve_fn=_reference_order_solver(first))

    two_first, three_first = found[2.0], found[3.0]
    # The first positive measurement in submission order freezes both metrics.
    assert two_first.refs == three_first.refs == {"delay": 1e-9, "energy": 4e-12}
    assert two_first.best.identity == three_first.best.identity
    assert two_first.best.route.width_factor == 2.0
    first_score = best_candidate(p, two_first.rows, two_first.refs).score
    second_score = best_candidate(p, three_first.rows, three_first.refs).score
    assert first_score == second_score
    # Every candidate is present in both runs, so the ranking covers the same set.
    assert {row.identity for row in two_first.rows} == {
        row.identity for row in three_first.rows}


def test_a_supplied_reference_normalizer_is_preserved(pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)
    p = problem(free={"width_factor": (1.0, 2.0)},
                weights={"delay": 1.0, "energy": 1.0, "area": 0.0})
    refs = {"delay": 2e-9}

    def fake(tech_, route, limit, cancel=None, batch=None, ledger=None):
        if route.width_factor == 1.0:
            return unmet(route, limit)
        return measured(route, limit, 1e-9, 4e-12)

    with Schedule(tech, jobs=2) as schedule:
        found = search(schedule, p, solve_fn=fake, refs=refs)
    assert found.refs["delay"] == 2e-9
    assert found.refs["energy"] == 4e-12


def test_a_later_neighbour_wave_completes_the_weighted_objective(pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)
    p = problem(free={"width_factor": (1.0, 2.0)},
                weights={"delay": 1.0, "energy": 1.0})
    refs = {}
    waves = []

    def fake(tech_, route, limit, cancel=None, batch=None, ledger=None):
        if route.width_factor == 1.0:
            return measured(route, limit, 2e-9, 0.0)
        return measured(route, limit, 1e-9, 1e-12)

    def capture_wave(rows):
        waves.append(([row.route.width_factor for row in rows], dict(refs)))

    with Schedule(tech, jobs=2) as schedule:
        found = search(schedule, p, solve_fn=fake, on_wave=capture_wave, refs=refs)

    assert waves == [([1.0], {"delay": 2e-9}),
                     ([2.0], {"delay": 2e-9, "energy": 1e-12})]
    assert found.refs == {"delay": 2e-9, "energy": 1e-12}
    # The narrower wire wins once its energy advantage is included.
    assert found.best.route.width_factor == 1.0


def test_a_cached_alternative_can_win(pdk, tmp_path, monkeypatch):
    import re

    from longhaul.magic_cap import CapPerUm
    from longhaul.ngspice import RunOutput
    from longhaul.probe import simulate

    tech = fake_tech(
        pdk, tmp_path,
        cap_fn=lambda g: CapPerUm(g.width_um * 1000.0, 40.0, 0.0, 0.0))
    tech.cfg = replace(tech.cfg, max_stages=1)

    def width_aware_runner(make_deck, workdir, cancel, retries=3):
        deck = make_deck(None)
        (workdir / f"{deck.edge}.sp").write_text(deck.text)
        (workdir / f"{deck.edge}.log").write_text("ok")
        values = _deck_values(deck)
        cap = sum(float(line.split()[-1]) for line in deck.text.splitlines()
                  if re.match(r"^Cl[lr]w\d+[ab] ", line))
        # The narrow width: its transition misses the limit. Its total lateral
        # mesh cap is half the wide width's, so one threshold separates them.
        if cap < 1.5e-12:
            _widen(values, deck)
        return deck, RunOutput(values, "ok", 0.1, runs=1)

    patch_runner(monkeypatch, tech, width_aware_runner)
    base = problem().base_route(tech.cfg, tech.catalog, tech.stack)
    wide = replace(base, width_factor=2.0)
    simulate(tech, wide, 1, max_tran_ns=0.5)  # the normal probe path published this one

    p = problem(free={"width_factor": (1.0, 2.0)})
    with Schedule(tech, jobs=2) as schedule:
        found = search(schedule, p)
    assert found.best is not None and found.best.route.width_factor == 2.0
    assert found.best.delay_worst_s == pytest.approx(80e-12, rel=1e-9, abs=0.0)
    assert found.stopped == "exhausted"
    # Width 2's N=1 probe was pre-simulated, so every wide row serves it from
    # cache. A wave that gives the route two slots may also start a speculative
    # N=64 probe before the cached N=1 answers; whether it launches is a race.
    wide_rows = [r for r in found.rows if r.route.width_factor == 2.0]
    assert wide_rows and all(r.cached >= 1 and r.simulated <= 1 for r in wide_rows)


# --- Task 8: the run's counts are the probes it admitted ----------------------


def _deck_values(deck):
    from longhaul.deck import QUIET_S

    period = (deck.tstop_s - QUIET_S) / 2
    measured = deck.n_stages + (1 if deck.end is not None
                                 and deck.end.kind == "restorer" else 0)
    values = {"q_rise": 2e-13, "q_fall": 1.8e-13, "i_init": 1e-6}
    for edge, base in (("rise", QUIET_S + period), ("fall", QUIET_S + 1.5 * period)):
        values[f"a_{edge}"] = base + 40e-12
        for k in range(1, measured + 1):
            at = base + 40e-12 + k * 80e-12
            values[f"lo{k}_{edge}"] = at - 8e-12
            values[f"hi{k}_{edge}"] = at + 8e-12
            values[f"at{k}_{edge}"] = at
            values[f"irs_{k}_{edge}"] = base + 20e-12
            values[f"ire_{k}_{edge}"] = base + 120e-12
            values[f"irp_{k}_{edge}"] = 1.07
            values[f"irg_{k}_{edge}"] = 0.005
    from helpers import orient_cycle_values

    return orient_cycle_values(deck, values)


def _widen(values, deck):
    # Every count misses the limit: widen each slew band to 0.9 ns / derate.
    for name in list(values):
        if name.startswith("at") and "_" in name:
            k, edge = name[2:].split("_")
            values[f"lo{k}_{edge}"] = values[name] - 450e-12 * deck.derate
            values[f"hi{k}_{edge}"] = values[name] + 450e-12 * deck.derate
    from helpers import orient_cycle_values

    return orient_cycle_values(deck, values)


def counting_runner(calls, lock):
    def run(make_deck, workdir, cancel, retries=3):
        deck = make_deck(None)
        with lock:
            calls.append(deck.edge)
        (workdir / f"{deck.edge}.sp").write_text(deck.text)
        (workdir / f"{deck.edge}.log").write_text("ok")
        return deck, RunOutput(_deck_values(deck), "ok", 0.1, runs=1)
    return run


@pytest.mark.parametrize("jobs", [1, 2, 4])
def test_a_run_reports_the_probes_it_admitted(pdk, tmp_path, monkeypatch, jobs):
    tech = fake_tech(pdk, tmp_path)
    calls, lock = [], threading.Lock()
    patch_runner(monkeypatch, tech, counting_runner(calls, lock))
    ledger = probe.ProbeLedger()
    p = problem(free={"width_factor": (1.0, 2.0)})
    with Schedule(tech, jobs=jobs) as schedule:
        found = search(schedule, p, ledger=ledger)
    # Every probe is the one cycle deck; the report is the launches, not the
    # rows that happened to finish.
    assert len(calls) == ledger.launched
    assert found.simulated == ledger.launched
    assert found.simulated + found.cached == ledger.launched + ledger.hits
    assert found.stopped == "exhausted"
    assert all(r.status == "met" for r in found.rows)
    assert found.best is not None


def test_a_run_keeps_every_candidate_it_finished(pdk, tmp_path, monkeypatch):
    tech = fake_tech(pdk, tmp_path)
    calls, lock = [], threading.Lock()
    patch_runner(monkeypatch, tech, counting_runner(calls, lock))
    ledger = probe.ProbeLedger()
    p = problem(free={"width_factor": (1.0, 2.0, 3.0, 4.0)})
    with Schedule(tech, jobs=2) as schedule:
        found = search(schedule, p, ledger=ledger)
    assert ledger.launched == len(calls)
    assert found.simulated == ledger.launched
    finished = [r for r in found.rows if r.status == "met"]
    assert finished and found.best is not None
    assert found.stopped == "exhausted"



def _three_routes(pdk):
    from dataclasses import replace

    from helpers import route as make_route

    return [replace(make_route(pdk), length_um=length)
            for length in (1000.0, 2000.0, 3000.0)]


def _gated_solver(release, started, blocked=1000.0):
    def fake(tech, route, limit, cancel=None, batch=None, ledger=None):
        if route.length_um == blocked:
            started.set()
            assert release.wait(5), "the blocked solver was never released"
        return result(route, limit, 1e-9)
    return fake


def test_completed_candidates_reach_the_observer_before_a_blocked_one(pdk, tmp_path):
    from longhaul.optimize import run_wave

    tech = fake_tech(pdk, tmp_path)
    release, started, done = threading.Event(), threading.Event(), threading.Event()
    third_done = threading.Event()
    seen, lock = [], threading.Lock()
    routes = _three_routes(pdk)

    def record(row):
        with lock:
            seen.append(row.route.length_um)
            if row.route.length_um == 3000.0:
                third_done.set()
            done.set()

    def run():
        with Schedule(tech, jobs=2) as schedule:
            run_wave(schedule, [(r, 0.5) for r in routes],
                     solve_fn=_gated_solver(release, started),
                     on_row=record)

    worker = threading.Thread(target=run)
    worker.start()
    try:
        assert started.wait(5), "the first candidate never started"
        assert done.wait(5), "no later candidate finished while the first was blocked"
        # The first slot is held by 1000: 2000 finishes and frees the slot for
        # 3000, which must also complete before the blocked candidate is let go.
        assert third_done.wait(5), "the third candidate never finished"
        with lock:
            # The blocked first candidate has not reported; the others have.
            assert seen == [2000.0, 3000.0]
    finally:
        release.set()
        worker.join(10)
    assert not worker.is_alive()
    with lock:
        assert seen == [2000.0, 3000.0, 1000.0]


def test_a_freed_slot_starts_the_next_candidate(pdk, tmp_path):
    from longhaul.optimize import run_wave

    tech = fake_tech(pdk, tmp_path)
    release, started, third = threading.Event(), threading.Event(), threading.Event()
    routes = _three_routes(pdk)

    def fake(tech_, route, limit, cancel=None, batch=None, ledger=None):
        if route.length_um == 1000.0:
            started.set()
            assert release.wait(5), "the blocked solver was never released"
        elif route.length_um == 3000.0:
            third.set()
        return result(route, limit, 1e-9)

    def run():
        with Schedule(tech, jobs=2) as schedule:
            run_wave(schedule, [(r, 0.5) for r in routes], solve_fn=fake)

    worker = threading.Thread(target=run)
    worker.start()
    try:
        assert started.wait(5)
        # 2000 finishes and frees a slot; 3000 must start before 1000 is released.
        assert third.wait(5), "the third candidate waited for the blocked one"
        assert not release.is_set()
    finally:
        release.set()
        worker.join(10)
    assert not worker.is_alive()


def test_a_streamed_wave_keeps_submission_order_and_cancellation(pdk, tmp_path):

    from longhaul.errors import Cancelled
    from longhaul.optimize import run_wave

    tech = fake_tech(pdk, tmp_path)
    release, started, cancelled = threading.Event(), threading.Event(), threading.Event()
    token = CancelToken()
    routes = _three_routes(pdk)
    seen = []
    first_seen = threading.Event()

    def record(row):
        seen.append(row)
        if row.route.length_um == 2000.0:
            first_seen.set()

    def fake(tech_, route, limit, cancel=None, batch=None, ledger=None):
        if route.length_um == 1000.0:
            started.set()
            release.wait(5)
            if cancel is not None and cancel.cancelled:
                raise Cancelled("cancelled")
        else:
            token.cancel()
            cancelled.set()
        return result(route, limit, 1e-9)

    holder = {}

    def run():
        with Schedule(tech, jobs=2) as schedule:
            holder["wave"] = run_wave(schedule, [(r, 0.5) for r in routes],
                                      solve_fn=fake, cancel=token,
                                      on_row=record)

    worker = threading.Thread(target=run)
    worker.start()
    assert started.wait(5)
    assert cancelled.wait(5), "the finishing candidate never cancelled the run"
    # Hold the blocked candidate until its peer's row has actually streamed:
    # releasing earlier makes the observer order itself a thread race.
    assert first_seen.wait(5), "the finished candidate never reached the observer"
    release.set()
    worker.join(10)
    assert not worker.is_alive()
    wave = holder["wave"]
    # Final rows are in submission order, not completion order.
    assert [r.route.length_um for r in wave.rows] == [1000.0, 2000.0]
    assert wave.rows[0].status == "cancelled"
    assert wave.rows[1].status == "met"
    # The observer saw the completed row before the cancelled one.
    assert [r.route.length_um for r in seen] == [2000.0, 1000.0]


def test_the_log_ends_with_why_the_search_stopped_and_what_it_rejected(pdk, tmp_path):
    import logging

    tech = fake_tech(pdk, tmp_path)
    smooth = landscape(tech)

    def fake(tech_, route, limit, cancel=None, batch=None, ledger=None):
        return unmet(route, limit) if route.drive == 1 else smooth(tech_, route, limit)

    messages = []
    handler = logging.Handler()
    handler.emit = lambda record: messages.append(record.getMessage())
    log = logging.getLogger("longhaul.optimize")
    level = log.level
    log.addHandler(handler)
    log.setLevel(logging.INFO)
    try:
        with Schedule(tech, jobs=2) as schedule:
            found = search(schedule, problem(), solve_fn=fake)
    finally:
        log.removeHandler(handler)
        log.setLevel(level)
    rejected = sum(1 for row in found.rows if not row.feasible)
    assert rejected and found.stopped == "exhausted"
    assert messages[-1] == (
        f"search done: exhausted after {found.waves} waves, {len(found.rows)} candidates"
        f" ({len(found.rows) - rejected} met, {rejected} rejected),"
        f" {found.simulated} new probes, {found.cached} cached")


def test_each_wave_logs_points_slot_use_and_wall_seconds(pdk, tmp_path):
    import logging
    import re

    tech = fake_tech(pdk, tmp_path)
    messages = []
    handler = logging.Handler()
    handler.emit = lambda record: messages.append(record.getMessage())
    log = logging.getLogger("longhaul.optimize")
    level = log.level
    log.addHandler(handler)
    log.setLevel(logging.INFO)
    try:
        with Schedule(tech, jobs=2) as schedule:
            found = search(schedule, problem(), solve_fn=landscape(tech))
    finally:
        log.removeHandler(handler)
        log.setLevel(level)
    wave_lines = [m for m in messages if m.startswith("wave ")]
    assert wave_lines
    for line in wave_lines:
        assert re.fullmatch(
            r"wave \d+ \([^)]+\): \d+ points?, slots \d+% busy of \d+, \d+\.\d s",
            line), line
    assert found.slot_use_pct is not None
    assert found.capacity_seconds > 0
    assert found.elapsed_s >= 0.0


def test_search_reports_bounded_active_simulations_from_the_client(pdk, tmp_path):
    from longhaul.compute import LOCAL, ComputeBudget

    tech = fake_tech(pdk, tmp_path)
    tech.workers = 2
    budget = ComputeBudget(local=2)
    client = budget.client("study", interactive=False)
    tech.client = lambda: client
    base = landscape(tech)
    active = []

    def fake(tech_, route, limit, cancel=None, batch=None, ledger=None):
        with tech_.client().slot(LOCAL, cancel):
            return base(tech_, route, limit, cancel=cancel, batch=batch, ledger=ledger)

    with Schedule(tech, jobs=2) as schedule:
        found = search(schedule, problem(free={"drive": [1]}), solve_fn=fake,
                       on_simulations=active.append)
    assert found.stopped == "exhausted"
    assert active and max(active) >= 1
    assert max(active) <= 2
    assert active[-1] == 0
    assert client.active_simulations() == 0


# --- abort on failure ---------------------------------------------------------


def _abort_tech(pdk, tmp_path):
    from dataclasses import replace as dc_replace

    tech = fake_tech(pdk, tmp_path)
    tech.cfg = dc_replace(tech.cfg, abort_on_failure=True)
    return tech


def test_abort_on_failure_stops_the_search(pdk, tmp_path):
    import itertools

    from longhaul.errors import SimulationFailed

    tech = _abort_tech(pdk, tmp_path)
    p = problem()
    lock = threading.Lock()
    counter, extras, waves = itertools.count(), [], []

    def fake(tech_, route_, limit, cancel=None, batch=None, ledger=None, **extra):
        with lock:
            index = next(counter)
            extras.append((cancel, extra))
        if index == 1:  # the reference is call 0; fail one seed candidate
            raise SimulationFailed("boom")
        return result(route_, limit, 1e-9)

    with Schedule(tech, jobs=2) as schedule:
        found = search(schedule, p, solve_fn=fake,
                       on_wave=lambda rows: waves.append(rows))
    assert found.stopped == "aborted"
    assert found.aborted_by is not None
    assert found.aborted_by.status == "failed"
    assert found.aborted_by.reason == "boom"
    assert found.waves == 1 and len(waves) == 1  # reference and seed share wave 1
    assert all(extra.get("stop_on_failure") is True for _cancel, extra in extras)
    assert extras[0][0] is not None  # solves ran under the run-local token
    assert extras[0][0].cancelled  # the first failure cancelled it


def test_a_failed_reference_aborts_before_the_first_wave(pdk, tmp_path):
    from longhaul.errors import SimulationFailed

    tech = _abort_tech(pdk, tmp_path)
    waves = []

    def fake(tech_, route_, limit, cancel=None, batch=None, ledger=None, **extra):
        raise SimulationFailed("ref boom")

    with Schedule(tech, jobs=2) as schedule:
        found = search(schedule, problem(), solve_fn=fake,
                       on_wave=lambda rows: waves.append(rows))
    assert found.stopped == "aborted"
    assert found.aborted_by is not None and found.aborted_by.reason == "ref boom"
    assert found.waves == 1 and len(waves) == 1
    assert any(row.status == "failed" and row.reason == "ref boom" for row in found.rows)


@pytest.mark.parametrize("outcome", ["cancelled", "failed"])
def test_a_user_cancel_is_not_an_abort(pdk, tmp_path, outcome):
    from longhaul.errors import SimulationFailed

    tech = _abort_tech(pdk, tmp_path)
    token = CancelToken()

    def fake(tech_, route_, limit, cancel=None, batch=None, ledger=None, **extra):
        token.cancel()
        if outcome == "cancelled":
            raise Cancelled("cancelled")
        raise SimulationFailed("boom")

    with Schedule(tech, jobs=2) as schedule:
        found = search(schedule, problem(), cancel=token, solve_fn=fake)
    assert found.stopped == "cancelled"
    if outcome == "cancelled":
        assert found.aborted_by is None


# --- reference shares the seed wave ---------------------------------------------

def test_reference_runs_inside_the_seed_wave(pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)
    # drive 1 is the only in-domain drive; the default drive 4 is the external
    # reference. Both must run in the same seed wave.
    p = problem(free={"drive": [1]})
    waves = []

    with Schedule(tech, jobs=2) as schedule:
        found = search(schedule, p, solve_fn=landscape(tech),
                       on_wave=lambda rows: waves.append(rows))
    assert waves
    seed_wave = waves[0]
    assert {row.route.drive for row in seed_wave} == {1, 4}
    assert all(row.wave == 1 for row in seed_wave)
    assert found.rows[0].route.drive == 4
    assert found.rows[0].max_tran_ns == p.max_tran_ns
    assert any(row.route.drive == 1 for row in found.rows[1:])


def test_reference_normalisers_land_before_the_seed_wave_barrier(pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)
    p = problem(free={"drive": [1]}, weights={"delay": 1.0, "energy": 1.0, "area": 0.0})
    refs = {}
    gate = threading.Event()
    seen = {}

    def fake(tech_, route, limit, cancel=None, batch=None, ledger=None):
        if route.drive == 4:  # the excluded default reference
            return measured(route, limit, 2e-9, 4e-12)
        assert gate.wait(5), "the reference row never landed"
        seen["refs"] = dict(refs)
        return measured(route, limit, 1e-9, 1e-12)

    def on_row(row):
        if row.route.drive == 4:
            gate.set()

    with Schedule(tech, jobs=2) as schedule:
        found = search(schedule, p, solve_fn=fake, refs=refs, on_row=on_row)
    assert seen["refs"].get("delay") == 2e-9
    assert found.refs == {"delay": 2e-9, "energy": 4e-12}


# --- spread/shielded search, time limit and um_per_bit charging ----------------


def _geometric_result(tech_, route, limit, delay):
    from longhaul.model import track_geometry

    return replace(result(route, limit, delay),
                   geometry=track_geometry(tech_.stack, route))


def test_unshielded_neighbour_matches_the_seed_with_switching_settings(pdk, tmp_path):
    from longhaul.sides import SideRoutes

    tech = fake_tech(pdk, tmp_path)
    sides = SideRoutes(period_ns=5, mode="same", phase_deg=15, stagger=0.25)
    study = problem(free={"shielded": (True, False)}, sides=sides)
    base = study.base_route(tech.cfg, tech.catalog, tech.stack)
    seeds = seed_candidates(study, tech, base)
    shielded = next(c for c in seeds if c.route.shielded)
    plain = next(c for c in seeds if not c.route.shielded)
    (unshielded, limit), = neighbours(study, tech, shielded, {})
    assert unshielded == plain.route
    assert unshielded.sides == sides
    assert limit == plain.max_tran_ns


def test_spacing_and_shielded_free_exhausts_the_domain(pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)
    p = problem(free={"spacing_factor": (1.0, 2.0), "shielded": (False, True)})
    seen = []

    def fake(tech_, route, limit, cancel=None, batch=None, ledger=None):
        seen.append((route.spacing_factor, route.shielded))
        return _geometric_result(tech_, route, limit, 1e-9)

    with Schedule(tech, jobs=2) as schedule:
        found = search(schedule, p, solve_fn=fake)
    assert found.stopped == "exhausted"
    assert set(seen) == {(1.0, False), (1.0, True), (2.0, False), (2.0, True)}
    assert len(found.rows) == 4
    assert all(row.um_per_bit is not None for row in found.rows)
    shielded = next(row for row in found.rows
                    if row.route.shielded and row.route.spacing_factor == 2.0)
    assert shielded.track_pitch_um is not None
    assert shielded.um_per_bit == pytest.approx(2 * shielded.track_pitch_um * 2)


def test_max_minutes_with_a_fake_clock_ends_time_limit_and_drops_in_flight(pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)
    p = problem(free={"shielded": (False, True)}, max_minutes=1.0)
    clock = [0.0]
    other_started = threading.Event()

    def fake(tech_, route, limit, cancel=None, batch=None, ledger=None):
        if route.shielded:
            other_started.set()
            assert cancel is not None and cancel.wait(5), (
                "the time limit never cancelled the shielded probe")
            raise Cancelled("cancelled")
        assert other_started.wait(5), "the other candidate never started"
        clock[0] = 120.0  # jump past the 60 s deadline
        return _geometric_result(tech_, route, limit, 1e-9)

    observed = []
    start = time.monotonic()
    with Schedule(tech, jobs=2) as schedule:
        found = search(schedule, p, solve_fn=fake, clock=lambda: clock[0],
                       on_row=observed.append)
    assert time.monotonic() - start < 5
    assert found.stopped == "time_limit"
    assert [row.status for row in found.rows] == ["met"]
    assert [row.status for row in observed] == ["met"]
    assert found.best is not None


def test_um_per_bit_is_charged_in_the_objective(pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)
    delays = {"Metal1": 2e-9, "Metal4": 1.5e-9, "TopMetal1": 1e-9}

    def fake(tech_, route, limit, cancel=None, batch=None, ledger=None):
        return _geometric_result(tech_, route, limit, delays[route.layer])

    delay_only = problem(free={"layer": ("Metal1", "TopMetal1")},
                         weights={"delay": 1.0, "energy": 0.0, "area": 0.0})
    with Schedule(tech, jobs=2) as schedule:
        fast = search(schedule, delay_only, solve_fn=fake)
    assert fast.stopped == "exhausted"
    assert fast.best is not None
    assert fast.best.route.layer == "TopMetal1"

    weighted = problem(free={"layer": ("Metal1", "TopMetal1")},
                       weights={"delay": 1.0, "energy": 0.0, "area": 0.0,
                                "um_per_bit": 1.0})
    with Schedule(tech, jobs=2) as schedule:
        dense = search(schedule, weighted, solve_fn=fake)
    assert dense.stopped == "exhausted"
    assert dense.best is not None
    assert dense.best.route.layer == "Metal1"
    assert dense.refs["um_per_bit"] > 0
