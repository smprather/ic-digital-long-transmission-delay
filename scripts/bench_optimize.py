#!/usr/bin/env python3
"""Benchmark pattern vs batch optimization on cached real demo solves.

The script brute-forces one 150-point, four-knob domain of the packaged demo
(drive, width_factor, spacing_factor, shielded) into one probe cache, recording
every point's real solve seconds.  Pattern and batch searches then run against
that cache with `cache_from` and a simulated wall clock: every newly evaluated
point is charged its recorded solve seconds; concurrent wave candidates finish
on the recorded seconds and report slot use through the normal wave accounting.

For four problem seeds and slot budgets 16 and 50, it reports waves, points,
simulated wall time, slot use, and score gaps to the true brute-force optimum,
including gaps at 25%, 50% and 100% of the pattern search's time to exhaust.

Run from the repository root with the demo tools available:

    uv run python scripts/bench_optimize.py --work-dir /tmp/lh-bench-optimize
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import subprocess
import threading
import time
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any, cast

REPO = Path(__file__).resolve().parents[1]
DEMO_CONFIG = REPO / "src/longhaul/demo/demo.toml"
SHIPPED_PROBLEM = REPO / "configs/delay-example.optimize.toml"
DOMAIN = {
    "drive": (1, 2, 4, 8, 16),
    "width_factor": (1.0, 1.5, 2.0, 2.5, 3.0),
    "spacing_factor": (1.0, 1.5, 2.0),
    "shielded": (False, True),
}
DEFAULT_SLOTS = (16, 50)
DEFAULT_SEEDS = 5
POINT_BUDGET = 150


def _identity_key(route, limit: float) -> str:
    doc = asdict(route)
    doc["_max_tran_ns"] = float(limit)
    return json.dumps(doc, sort_keys=True, separators=(",", ":"), default=str)


def _available_gb() -> float:
    try:
        result = subprocess.run(
            ["free", "-g"], capture_output=True, text=True, check=False, timeout=10)
        for line in result.stdout.splitlines():
            if line.startswith("Mem:"):
                parts = line.split()
                if len(parts) >= 7:
                    return float(parts[-1])
    except (OSError, subprocess.TimeoutExpired, ValueError):
        pass
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) / (1024.0 * 1024.0)
    except OSError:
        pass
    return 0.0


def _check_memory(required_gb: float = 8.0) -> None:
    available = _available_gb()
    print(f"memory: free -g available {available:.1f} GiB", flush=True)
    if available < required_gb:
        raise SystemExit(
            f"refusing brute force: free -g available {available:.1f} GiB < {required_gb:g} GiB")


def _base_problem(search: str = "pattern", name: str = "bench-optimize"):
    from longhaul.optimize_spec import load_problem

    base = load_problem(SHIPPED_PROBLEM)
    locked = {key: value for key, value in base.locked.items()
              if key not in DOMAIN}
    free = {key: values for key, values in DOMAIN.items()}
    return replace(base, name=name, locked=locked, free=free, search=search,
                   max_minutes=None, sigma=None)


def _domain_candidates(problem, tech):
    from longhaul.optimize import CandidateIdentity, start_candidate
    from longhaul.optimize import _domain_candidates as domain_candidates

    grids = {knob: problem.grid(tech, knob) for knob in problem.free_knobs}
    rules = problem.rules(tech.cfg)
    base = problem.base_route(tech.cfg, tech.catalog, tech.stack)
    start = start_candidate(problem, grids, tech.stack, base, problem.max_tran_ns,
                            rules=rules)
    candidates = []
    seen = set()
    for candidate in domain_candidates(problem, grids, tech, start, rules):
        if candidate not in seen:
            seen.add(candidate)
            candidates.append(candidate)
    reference = CandidateIdentity(base, problem.max_tran_ns)
    if reference not in seen:
        candidates.append(reference)
    return candidates, reference


def _true_best(problem, rows, reference):
    from longhaul.optimize import (
        METRICS,
        best_of,
        references,
        scored_view,
    )

    ref_row = next((row for row in rows if row.identity == reference), None)
    refs = references(problem, ref_row) if ref_row is not None else {}
    for metric in METRICS:
        if metric in refs or problem.weights.get(metric, 0.0) <= 0:
            continue
        for row in rows:
            value = row.metric(metric)
            if value is not None and value > 0:
                refs[metric] = value
                break
    views = scored_view(problem, rows, refs)
    best = best_of(views)
    if best is None:
        raise SystemExit("brute force found no eligible feasible point")
    return refs, best, views


def _brute_force(problem, tech, local_slots: int, cache_dir: Path):
    from longhaul.execution import simulation_slots
    from longhaul.optimize import Schedule, run_wave
    from longhaul.probe import ProbeLedger
    from longhaul.solve import solve

    slots = min(simulation_slots(tech, None), local_slots)
    candidates, reference = _domain_candidates(problem, tech)
    print(f"brute force: {len(candidates)} points, {slots} local slots, "
          f"cache {cache_dir}", flush=True)
    started = time.monotonic()
    rows = []
    ledger = ProbeLedger()

    def on_row(row) -> None:
        rows.append(row)
        if len(rows) % 10 == 0 or len(rows) == len(candidates):
            elapsed = time.monotonic() - started
            print(f"  brute {len(rows)}/{len(candidates)} points, "
                  f"{elapsed:.1f} s", flush=True)

    with Schedule(tech, jobs=slots) as schedule:
        run_wave(schedule, candidates, solve_fn=solve, wave=1, ledger=ledger,
                 on_row=on_row)
    if len(rows) != len(candidates):
        raise SystemExit(f"brute force returned {len(rows)} of {len(candidates)} rows")
    rows.sort(key=lambda row: row.identity.key())
    refs, best, views = _true_best(problem, rows, reference)
    from longhaul.optimize import find_view

    point_map = {}
    for row in rows:
        view = find_view(views, row)
        key = _identity_key(row.route, row.max_tran_ns)
        probe_count = row.simulated + row.cached
        if probe_count <= 0:
            probe_count = 1 if row.status != "skipped" else 0
        point_map[key] = {
            "seconds": float(row.seconds),
            "probes": int(probe_count),
            "status": row.status,
            "score": None if view is None or not view.eligible else view.score,
        }
    best_key = _identity_key(best.route, best.max_tran_ns)
    print(f"brute force done in {time.monotonic() - started:.1f} s; "
          f"true score {best.score:.6g} at drive={best.route.drive} "
          f"width={best.route.width_factor} spacing={best.route.spacing_factor} "
          f"shielded={best.route.shielded}", flush=True)
    return {
        "domain_points": len(candidates),
        "local_slots": slots,
        "domain": {key: list(values) for key, values in DOMAIN.items()},
        "refs": refs,
        "true_score": best.score,
        "true_key": best_key,
        "points": point_map,
    }


class _Job:
    def __init__(self, key: str, finish: float, weight: int):
        self.key = key
        self.finish = float(finish)
        self.weight = int(weight)
        self.done = threading.Event()


class _VirtualSimClient:
    """The simulation-client interface `run_wave` listens to."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active = 0
        self._listeners: list = []

    def active_simulations(self) -> int:
        with self._lock:
            return self._active

    def add_listener(self, callback) -> None:
        with self._lock:
            if callback not in self._listeners:
                self._listeners.append(callback)

    def remove_listener(self, callback) -> None:
        with self._lock:
            if callback in self._listeners:
                self._listeners.remove(callback)

    def set_active(self, count: int) -> None:
        with self._lock:
            self._active = int(count)
            listeners = tuple(self._listeners)
        for callback in listeners:
            callback(int(count))


class _VirtualClock:
    """Virtual wall clock plus a discrete-event solver for one search run."""

    def __init__(self, slots: int):
        self.slots = int(slots)
        self.now = 0.0
        self.completions: dict[str, float] = {}
        self.client = _VirtualSimClient()
        self._cond = threading.Condition()
        self._jobs: list[_Job] = []
        self._target: int | None = None
        self._state = "idle"  # idle | collecting | active | draining
        self._stop = False
        self._thread = threading.Thread(target=self._run, name="bench-virtual-clock",
                                        daemon=True)
        self._thread.start()

    def clock(self) -> float:
        return self.now

    def on_flight(self, count: int) -> None:
        count = int(count)
        with self._cond:
            if self._state == "draining":
                if count == 0:
                    self._state = "idle"
                    self._jobs = []
                    self._target = None
                    self._cond.notify_all()
                return
            if self._state == "idle":
                if count > 0:
                    self._state = "collecting"
                    self._jobs = []
                    self._target = count
                    self._cond.notify_all()
                return
            if self._state == "collecting":
                if count > 0:
                    if self._target is None:
                        self._target = count
                    if len(self._jobs) >= self._target:
                        self._state = "active"
                        self._cond.notify_all()
                return
            # Wave completions report smaller counts while active; ignore them.

    def schedule(self, key: str, cost: float, weight: int) -> None:
        cost = max(0.0, float(cost))
        with self._cond:
            while self._state == "draining":
                self._cond.wait(0.05)
            if self._state == "idle":
                self._state = "collecting"
                self._jobs = []
                self._target = None
            if self._state != "collecting":
                raise RuntimeError("virtual wave overflow: more candidates than slots")
            job = _Job(key, self.now + cost, max(0, int(weight)))
            self._jobs.append(job)
            if self._target is not None and len(self._jobs) >= self._target:
                self._state = "active"
                self._cond.notify_all()
        job.done.wait()

    def _notify_active(self, count: int) -> None:
        self.client.set_active(count)

    def _run(self) -> None:
        while True:
            with self._cond:
                while not self._stop and not (
                        self._state == "active" and self._jobs):
                    self._cond.wait(0.05)
                if self._stop:
                    return
                jobs = list(self._jobs)
                self._jobs = []
                self._state = "active"
            self._notify_active(sum(job.weight for job in jobs))
            remaining = list(jobs)
            while remaining:
                next_finish = min(job.finish for job in remaining)
                self.now = max(self.now, next_finish)
                finished = [job for job in remaining
                            if job.finish <= self.now + 1e-12]
                remaining = [job for job in remaining
                             if job.finish > self.now + 1e-12]
                self._notify_active(sum(job.weight for job in remaining))
                for job in finished:
                    self.completions[job.key] = self.now
                for job in finished:
                    job.done.set()
            self._notify_active(0)
            with self._cond:
                self._state = "draining"
                self._cond.notify_all()

    def stop(self) -> None:
        with self._cond:
            self._stop = True
            self._cond.notify_all()
        self._thread.join(timeout=5)


@contextlib.contextmanager
def _simulation_client_for(tech, coordinator: _VirtualClock):
    from longhaul import optimize

    original = optimize.simulation_client

    def select(tech_arg):
        if tech_arg is tech:
            return coordinator.client
        return original(tech_arg)

    optimize.simulation_client = cast(Any, select)
    try:
        yield
    finally:
        optimize.simulation_client = original


def _run_search(problem, tech, points: dict[str, dict], slots: int,
                memo: dict[str, Any]):
    from longhaul.optimize import Schedule, search
    from longhaul.solve import solve

    coordinator = _VirtualClock(slots)

    def simulated_solve(tech_arg, route, limit, cancel=None, batch=None,
                        ledger=None, **extra):
        key = _identity_key(route, limit)
        record = points.get(key)
        if record is None:
            coordinator.schedule(key, 0.0, 0)
            raise RuntimeError(
                f"benchmark point not in brute-force domain: {key[:120]}")
        result = memo.get(key)
        if result is None:
            # Brute force ran every route with batch=1, so its cached coarse
            # and configured probe keys come from width max(1, probe_window).
            # Reuse that exact solve path; the wave's allocated batch is only
            # used for the virtual slot occupancy below.
            try:
                result = solve(tech_arg, route, limit, cancel=cancel, batch=1,
                               ledger=ledger, **extra)
            except BaseException:
                coordinator.schedule(key, 0.0, 0)
                raise
            if result.simulated:
                coordinator.schedule(key, 0.0, 0)
                raise RuntimeError(
                    f"brute-force cache miss ({result.simulated} new simulations): "
                    f"{key[:120]}")
            memo[key] = result
        weight = max(1, min(max(1, int(batch or 1)),
                            max(1, int(record.get("probes", 1)))))
        coordinator.schedule(key, record["seconds"], weight)
        return result

    with _simulation_client_for(tech, coordinator), Schedule(tech, jobs=slots) as schedule:
        found = search(
            schedule, problem, solve_fn=simulated_solve,
            clock=coordinator.clock, on_flight=coordinator.on_flight)
    coordinator.stop()
    return found, coordinator.completions


def _row_score(problem, row, refs: dict[str, float]) -> float | None:
    from longhaul.optimize import eligible, objective

    if not eligible(problem, row):
        return None
    return objective(problem, row, refs)


def _best_until(problem, rows, refs, completions, budget: float | None):
    best = None
    for row in rows:
        score = _row_score(problem, row, refs)
        if score is None:
            continue
        if budget is not None:
            finish = completions.get(_identity_key(row.route, row.max_tran_ns))
            if finish is None or finish > budget + 1e-9:
                continue
        if best is None or score < best:
            best = score
    return best


def _gap(score: float | None, true_score: float) -> float | None:
    if score is None:
        return None
    return float(score - true_score)


def _time_to_optimum(problem, rows, refs, completions,
                     true_score: float) -> tuple[float | None, int | None]:
    """Earliest virtual completion time at the true optimum and points seen then."""
    best_time = None
    for row in rows:
        score = _row_score(problem, row, refs)
        if score is None or abs(score - true_score) > 1e-12:
            continue
        key = _identity_key(row.route, row.max_tran_ns)
        finish = completions.get(key)
        if finish is None:
            continue
        if best_time is None or finish < best_time:
            best_time = finish
    if best_time is None:
        return None, None
    points = sum(1 for row in rows
                 if (completions.get(_identity_key(row.route, row.max_tran_ns))
                     is not None
                     and completions[_identity_key(row.route, row.max_tran_ns)]
                     <= best_time + 1e-9))
    return best_time, points


def _format(value, spec: str = ".4g") -> str:
    if value is None:
        return "n/a"
    return f"{value:{spec}}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work-dir", type=Path, default=Path("/tmp/lh-bench-optimize"),
                        help="persistent brute cache and result directory")
    parser.add_argument("--output", type=Path, default=None,
                        help="JSON result file (default: <work-dir>/results.json)")
    parser.add_argument("--slots", type=int, nargs="+", default=list(DEFAULT_SLOTS),
                        help="slot budgets to test (default: 16 50)")
    parser.add_argument("--seeds", type=int, default=DEFAULT_SEEDS,
                        help="number of problem seeds (default: 5)")
    parser.add_argument("--local-slots", type=int, default=None,
                        help="cap local slots used by the brute force")
    parser.add_argument("--force-brute", action="store_true",
                        help="recompute brute force even when brute.json exists")
    args = parser.parse_args(argv)

    work = args.work_dir.resolve()
    work.mkdir(parents=True, exist_ok=True)
    brute_cache = work / "brute-cache"
    brute_json = work / "brute.json"
    output = args.output or (work / "results.json")

    from longhaul.logging_setup import configure

    configure(verbosity="WARNING")

    from longhaul.execution import simulation_slots
    from longhaul.tech import load_tech

    local_cap = args.local_slots or os.cpu_count() or 1
    brute = None
    if brute_json.is_file() and not args.force_brute:
        brute = json.loads(brute_json.read_text())
        if brute.get("domain") != {k: list(v) for k, v in DOMAIN.items()}:
            brute = None
    if brute is None:
        _check_memory(8.0)
        tech_bf = load_tech(DEMO_CONFIG, cache_dir=brute_cache, workers=local_cap)
        local_slots = simulation_slots(tech_bf, None)
        base_problem = _base_problem()
        brute = _brute_force(base_problem, tech_bf, local_slots, brute_cache)
        brute_json.write_text(json.dumps(brute, indent=2, sort_keys=True) + "\n")
        print(f"wrote {brute_json}", flush=True)
    true_score = float(brute["true_score"])
    points = brute["points"]

    tech_by_slots = {}
    for slots in args.slots:
        # The cached solve path keys its seed-probes on the absolute cache path
        # (the deck includes the reduced cell netlists); using the brute-force
        # cache directory itself as the run cache makes the cache_from replay
        # an all-hit, read-only simulation.  cache_from is still attached so
        # any probe lookup that misses the own cache consults it.
        tech = load_tech(DEMO_CONFIG, cache_dir=brute_cache, workers=slots)
        tech.cache_from = (brute_cache,)
        tech_by_slots[slots] = tech

    solve_memo: dict[str, Any] = {}
    results = []
    for slots in args.slots:
        tech = tech_by_slots[slots]
        for seed in range(args.seeds):
            runs: dict[str, dict[str, Any]] = {}
            for mode in ("pattern", "batch"):
                problem = _base_problem(search=mode, name=f"bench-seed-{seed}")
                found, completions = _run_search(problem, tech, points, slots,
                                                 solve_memo)
                final_best = _best_until(problem, found.rows, found.refs,
                                         completions, None)
                runs[mode] = {
                    "problem": problem,
                    "found": found,
                    "completions": completions,
                    "final_gap": _gap(final_best, true_score),
                    "elapsed": float(found.elapsed_s),
                    "slot_use": found.slot_use_pct,
                }
            pattern = runs["pattern"]
            pattern_time = float(pattern["elapsed"])
            budgets = [0.25 * pattern_time, 0.50 * pattern_time, pattern_time]
            for mode, run in runs.items():
                problem = run["problem"]
                found = run["found"]
                gaps = []
                for budget in budgets:
                    score = _best_until(problem, found.rows, found.refs,
                                        run["completions"], budget)
                    gaps.append(_gap(score, true_score))
                elapsed = float(run["elapsed"])
                opt_time, opt_points = _time_to_optimum(
                    problem, found.rows, found.refs, run["completions"],
                    true_score)
                results.append({
                    "slots": slots,
                    "seed": seed,
                    "mode": mode,
                    "waves": found.waves,
                    "points": len(found.rows),
                    "simulated_wall_s": elapsed,
                    "slot_use_pct": run["slot_use"],
                    "final_gap": run["final_gap"],
                    "pattern_exhaust_s": pattern_time,
                    "gap_at_25pct": gaps[0],
                    "gap_at_50pct": gaps[1],
                    "gap_at_100pct": gaps[2],
                    "time_to_optimum_s": opt_time,
                    "points_to_optimum": opt_points,
                    "stopped": found.stopped,
                })
                print(
                    f"slots={slots:2d} seed={seed} {mode:7s} "
                    f"waves={found.waves:3d} points={len(found.rows):3d} "
                    f"wall={elapsed:8.1f}s "
                    f"slots={_format(run['slot_use'], '.0f')}% "
                    f"gap={_format(run['final_gap'])} "
                    f"gap25={_format(gaps[0])} gap50={_format(gaps[1])} "
                    f"gap100={_format(gaps[2])} opt@{_format(opt_time, '.0f')}s/"
                    f"{opt_points}pts ({found.stopped})",
                    flush=True)

    by_key = {}
    for result in results:
        by_key.setdefault((result["slots"], result["mode"]), []).append(result)
    summary = []
    for slots in args.slots:
        for mode in ("pattern", "batch"):
            group = by_key[(slots, mode)]
            summary.append({
                "slots": slots,
                "mode": mode,
                "seeds": len(group),
                "waves_mean": _mean(r["waves"] for r in group),
                "points_mean": _mean(r["points"] for r in group),
                "simulated_wall_s_mean": _mean(r["simulated_wall_s"] for r in group),
                "slot_use_pct_mean": _mean_ignoring_none(r["slot_use_pct"] for r in group),
                "final_gap_max": max((r["final_gap"] for r in group
                                      if r["final_gap"] is not None), default=None),
                "gap_at_25pct_mean": _mean_optional(r["gap_at_25pct"] for r in group),
                "gap_at_50pct_mean": _mean_optional(r["gap_at_50pct"] for r in group),
                "gap_at_100pct_mean": _mean_optional(r["gap_at_100pct"] for r in group),
                "time_to_optimum_s_mean": _mean_optional(
                    r["time_to_optimum_s"] for r in group),
                "points_to_optimum_mean": _mean_optional(
                    r["points_to_optimum"] for r in group),
            })
    document = {
        "domain_points": brute["domain_points"],
        "true_score": true_score,
        "local_slots": brute.get("local_slots"),
        "slots": list(args.slots),
        "seeds": args.seeds,
        "summary": summary,
        "results": results,
    }
    output.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n")
    print("\nsummary (mean over seeds):", flush=True)
    print("slots mode    waves points   wall_s slots%   gap25   gap50  gap100 final   opt_s optpts",
          flush=True)
    for row in summary:
        print(
            f"{row['slots']:5d} {row['mode']:7s} "
            f"{row['waves_mean']:5.1f} {row['points_mean']:6.1f} "
            f"{row['simulated_wall_s_mean']:8.1f} "
            f"{_format(row['slot_use_pct_mean'], '6.1f')} "
            f"{_format(row['gap_at_25pct_mean'], '7.4g')} "
            f"{_format(row['gap_at_50pct_mean'], '7.4g')} "
            f"{_format(row['gap_at_100pct_mean'], '7.4g')} "
            f"{_format(row['final_gap_max'], '7.4g')} "
            f"{_format(row['time_to_optimum_s_mean'], '7.0f')} "
            f"{_format(row['points_to_optimum_mean'], '6.1f')}",
            flush=True)
    print(f"wrote {output}", flush=True)
    return 0


def _mean(values) -> float:
    values = list(values)
    return sum(values) / len(values)


def _mean_ignoring_none(values) -> float | None:
    values = [v for v in values if v is not None]
    return sum(values) / len(values) if values else None


def _mean_optional(values) -> float | None:
    values = [v for v in values if v is not None]
    return sum(values) / len(values) if values else None


if __name__ == "__main__":
    raise SystemExit(main())
