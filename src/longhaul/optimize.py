"""Simulation-only route optimizer: batched candidate waves and a pattern search."""

import itertools
import math
import time
from collections.abc import Callable, Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, fields, replace

from longhaul import outputs
from longhaul.errors import Cancelled, ConfigError, RouteError, SimulationFailed
from longhaul.logging_setup import logger
from longhaul.model import RouteInputs, validate_route
from longhaul.ngspice import CancelToken
from longhaul.optimize_spec import (
    CATEGORICAL,
    METRICS,
    NUMERIC,
    Grid,
    Problem,
    resolve_rules,
)
from longhaul.solve import SolveResult, solve

METRIC_OUTPUT = {"delay": "delay_worst_s", "energy": "energy_cycle_j", "area": "area_um2"}


@dataclass(frozen=True)
class CandidateRow:
    """One evaluated candidate. `status` is the solve status, or `"skipped"` when the
    route is invalid before any solve."""

    route: RouteInputs
    status: str
    max_tran_ns: float = 0.0  # the limit this candidate was solved at
    wave: int = 0
    seconds: float = 0.0
    n_stages: int | None = None
    delay_worst_s: float | None = None
    worst_tran_s: float | None = None
    energy_cycle_j: float | None = None
    area_um2: float | None = None
    polarity_fix: str | None = None
    reason: str | None = None
    simulated: int = 0
    cached: int = 0

    @property
    def feasible(self) -> bool:
        return self.status == "met"

    def metric(self, name: str) -> float | None:
        return getattr(self, METRIC_OUTPUT[name])


@dataclass(frozen=True)
class WaveResult:
    rows: list[CandidateRow]
    simulated: int
    cached: int
    seconds: float


@dataclass(frozen=True)
class OptimizeResult:
    rows: list[CandidateRow]
    best: CandidateRow | None
    refs: dict[str, float]
    waves: int
    simulated: int
    cached: int
    stopped: str  # "converged", "budget", "cancelled" or "infeasible"


class Schedule:
    """One candidate pool for a run. Each candidate's N scan uses `batch=1`, so a
    probe is the unit of concurrency and the pool bounds the decks."""

    def __init__(self, tech, jobs: int | None = None):
        self.tech = tech
        self.jobs = max(1, jobs if jobs is not None else tech.workers // 2)
        self._pool = ThreadPoolExecutor(max_workers=self.jobs)

    def submit(self, fn, *args, **kwargs):
        return self._pool.submit(fn, *args, **kwargs)

    def shutdown(self, wait: bool = True) -> None:
        self._pool.shutdown(wait=wait)

    def abort(self) -> None:
        """Drop the pool without waiting: used when a run is interrupted, so Ctrl-C
        returns at once instead of blocking on queued probes."""
        self._pool.shutdown(wait=False, cancel_futures=True)

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> None:
        self.shutdown(wait=not any(isinstance(e, KeyboardInterrupt) for e in exc if e))


def _derive(result: SolveResult, name: str) -> float | None:
    return outputs.by_name(name).derive(result)


def _row(route: RouteInputs, result: SolveResult, wave: int,
         max_tran_ns: float) -> CandidateRow:
    return CandidateRow(
        route=route, status=result.status, max_tran_ns=max_tran_ns, wave=wave,
        seconds=result.seconds,
        n_stages=result.n_stages,
        delay_worst_s=_derive(result, "delay_worst_s"),
        worst_tran_s=_derive(result, "worst_tran_s"),
        energy_cycle_j=_derive(result, "energy_cycle_j"),
        area_um2=_derive(result, "area_um2"),
        polarity_fix=result.polarity_fix, reason=result.error,
        simulated=result.simulated, cached=result.cached)


def _skipped(route: RouteInputs, message: str, wave: int,
             max_tran_ns: float) -> CandidateRow:
    return CandidateRow(route=route, status="skipped", max_tran_ns=max_tran_ns, wave=wave,
                        reason=message)


def run_wave(schedule: Schedule, candidates: Iterable[tuple[RouteInputs, float]], *,
             cancel: CancelToken | None = None,
             solve_fn=solve, wave: int = 0,
             budget: int | None = None) -> WaveResult:
    """Evaluate a wave of candidates concurrently, one chunk of `schedule.jobs` at a
    time. A chunk is submitted together and read together, so a budget stops the wave
    within one chunk and overshoot is bounded by the probes of one chunk. Cached
    probes are free."""
    tech = schedule.tech
    start = time.monotonic()
    rows: list[CandidateRow] = []
    simulated = cached = 0
    pending: list[tuple[RouteInputs, float, object]] = []

    def flush() -> None:
        nonlocal simulated, cached
        for route, limit, future in pending:
            try:
                result = future.result()
            except Cancelled:
                rows.append(CandidateRow(route=route, status="cancelled",
                                         max_tran_ns=limit, wave=wave))
            except (ConfigError, RouteError, SimulationFailed) as e:
                rows.append(CandidateRow(route=route, status="failed", max_tran_ns=limit,
                                         wave=wave, reason=str(e)))
            else:
                rows.append(_row(route, result, wave, limit))
                simulated += result.simulated
                cached += result.cached
        pending.clear()

    for route, limit in candidates:
        if cancel is not None and cancel.cancelled:
            break
        if budget is not None and simulated >= budget:
            break  # spent: submit no further chunk
        try:
            validate_route(tech.cfg, tech.catalog, tech.stack, route)
        except RouteError as e:
            rows.append(_skipped(route, str(e), wave, limit))
            continue
        logger("optimize").debug(
            "submit %s/%s %s L=%g w=%g s=%g @ %g ns (wave %d)", route.vth, route.family,
            route.layer, route.length_um, route.width_factor, route.spacing_factor,
            limit, wave)
        pending.append((route, limit,
                        schedule.submit(solve_fn, tech, route, limit,
                                        cancel=cancel, batch=1)))
        if len(pending) >= schedule.jobs:
            flush()
            if budget is not None and simulated >= budget:
                break
    flush()
    return WaveResult(rows, simulated, cached, time.monotonic() - start)


# -- scoring ---------------------------------------------------------------------

def feasible(row: CandidateRow, caps: dict[str, float]) -> bool:
    if not row.feasible:
        return False
    energy_cap = caps.get("max_energy_j", 0.0)
    area_cap = caps.get("max_area_um2", 0.0)
    return not (
        (energy_cap > 0
         and (row.energy_cycle_j is None or row.energy_cycle_j > energy_cap))
        or (area_cap > 0 and (row.area_um2 is None or row.area_um2 > area_cap)))


def references(problem: Problem, row: CandidateRow | None) -> dict[str, float]:
    """The normaliser of each weighted metric, from one reference row."""
    out = {}
    if row is None:
        return out
    for metric in METRICS:
        if problem.weights.get(metric, 0.0) <= 0:
            continue
        value = row.metric(metric)
        if value is not None and value > 0:
            out[metric] = value
    return out


def objective(problem: Problem, row: CandidateRow,
              refs: dict[str, float]) -> float | None:
    """The weighted, reference-normalised score; None when the row is infeasible or
    a weighted metric is missing."""
    if not feasible(row, problem.caps):
        return None
    total = 0.0
    used = False
    for metric, weight in problem.weights.items():
        if weight <= 0:
            continue
        ref = refs.get(metric)
        if ref is None:
            continue  # the reference carries no value for this metric: drop it
        value = row.metric(metric)
        if value is None:
            return None
        total += weight * value / ref
        used = True
    return total if used else None


def _route_key(route: RouteInputs) -> tuple:
    return tuple(getattr(route, f.name) for f in fields(RouteInputs))


def best_row(problem: Problem, rows: Iterable[CandidateRow],
             refs: dict[str, float]) -> CandidateRow | None:
    scored = []
    for row in rows:
        score = objective(problem, row, refs)
        if score is not None:
            scored.append((score, _route_key(row.route), row))
    if not scored:
        return None
    return min(scored, key=lambda item: (item[0], item[1]))[2]


def pareto(rows: Sequence[CandidateRow]) -> list[bool]:
    """Mark the non-dominated rows over the three exact metrics. Non-feasible rows are
    never on the front; a row missing a metric is left off it."""
    chosen = [i for i, r in enumerate(rows)
              if r.feasible and all(r.metric(m) is not None for m in METRICS)]
    values = {i: tuple(rows[i].metric(m) for m in METRICS) for i in chosen}
    flags = [False] * len(rows)
    for i in chosen:
        v = values[i]
        flags[i] = not any(
            j != i
            and all(a <= b for a, b in zip(values[j], v))
            and any(a < b for a, b in zip(values[j], v))
            for j in chosen)
    return flags


# -- the search space ------------------------------------------------------------

def apply(problem: Problem, stack, route: RouteInputs, **changes) -> RouteInputs:
    """Change fields, re-apply locked plane/over rules after a layer move, and
    resolve the rules against the layer."""
    out = replace(route, **changes)
    if "layer" in changes:
        for knob in ("ground_plane", "over_layer"):
            if knob in problem.locked:
                out = replace(out, **{knob: problem.locked[knob]})
    return resolve_rules(out, stack)


Candidate = tuple[RouteInputs, float]  # a route and the transition limit it is solved at


def _limits(problem: Problem, tech) -> tuple[float, ...]:
    """The limits to try: one when locked, the grid when free, loosest first.

    Loosest first is both cheaper and kinder to the budget: a loose limit usually
    passes at a small N, while a tight one may scan every stage count and then
    report `cannot_meet`, spending the whole allowance on the reference."""
    if problem.limit_is_free:
        return tuple(sorted(problem.grid(tech, "max_tran_ns").values, reverse=True))
    return (problem.max_tran_ns,)


def seed_candidates(problem: Problem, tech, base: RouteInputs) -> list[Candidate]:
    """The base plus a factorial of the free categorical knobs (all of them when the
    product fits `seed_max`, else layer x drive when both are free), crossed with the
    limits to try.

    `seed_max` bounds the whole seed wave, limits included: the limit grid can be long,
    and they multiply. When the cross is too big, the limits are thinned to evenly
    spaced values (endpoints kept) so every route still sees the spread of limits."""
    grids = {k: problem.grid(tech, k) for k in problem.free_knobs if k in CATEGORICAL}
    limits = list(_limits(problem, tech))
    if not grids:
        routes = [base]
    else:
        product = 1
        for grid in grids.values():
            product *= len(grid.values)
        keys = list(grids)
        if product <= problem.seed_max:
            combos = itertools.product(*(grids[k].values for k in keys))
            routes = [apply(problem, tech.stack, base,
                            **dict(zip(keys, combo, strict=True)))
                      for combo in combos]
        elif "layer" in grids and "drive" in grids:
            routes = [apply(problem, tech.stack, base, layer=layer, drive=drive)
                      for layer in grids["layer"].values for drive in grids["drive"].values]
        else:
            routes = [base]
    routes = [base, *routes]
    # Keep the wave within seed_max. The limit grid is the cheap dimension to thin:
    # evenly spaced limits (both ends kept) still show the whole spread, while a
    # route the seed drops is a design it never sees.
    if len(limits) > 1 and len(routes) * len(limits) > problem.seed_max:
        keep = max(2, problem.seed_max // max(1, len(routes)))
        if keep < len(limits):
            picks = [round(i * (len(limits) - 1) / (keep - 1)) for i in range(keep)]
            limits = [limits[i] for i in sorted(set(picks))]
    if len(routes) * len(limits) > problem.seed_max:
        keep = max(1, problem.seed_max // max(1, len(limits)))
        picks = [round(i * (len(routes) - 1) / (keep - 1)) for i in range(keep)] \
            if keep > 1 else [0]
        routes = [routes[i] for i in sorted(set(picks))]
    return [(route, limit) for limit in limits for route in routes]


def _near_index(values: Sequence[float], value: float) -> int:
    return min(range(len(values)), key=lambda i: abs(values[i] - value))


def step_value(grid: Grid, value: float, delta: float) -> float | None:
    """The next grid value one `delta` away from `value`, or None at an edge."""
    if grid.quantum <= 0 or not grid.values:
        return None
    index = _near_index(grid.values, value)
    n = max(1, round(abs(delta) / grid.quantum))
    target = index + (n if delta > 0 else -n)
    target = min(max(target, 0), len(grid.values) - 1)
    candidate = grid.values[target]
    return None if candidate == grid.values[index] else candidate


def neighbours(problem: Problem, tech, incumbent: Candidate,
               steps: dict[str, float]) -> list[Candidate]:
    """Every value of each free categorical knob, one step each way on each free
    numeric knob, and one step each way on a free limit, deduped."""
    route, limit = incumbent
    out: list[Candidate] = []
    seen: set[Candidate] = set()

    def add(candidate: Candidate) -> None:
        if candidate not in seen:
            seen.add(candidate)
            out.append(candidate)

    for knob in problem.free_knobs:
        grid = problem.grid(tech, knob)
        if knob == "max_tran_ns":
            for delta in (-steps.get(knob, grid.quantum), steps.get(knob, grid.quantum)):
                moved = step_value(grid, limit, delta)
                if moved is not None:
                    add((route, moved))
        elif knob in CATEGORICAL:
            for value in grid.values:
                if value != getattr(route, knob):
                    add((apply(problem, tech.stack, route, **{knob: value}), limit))
        else:
            value = getattr(route, knob)
            step = steps.get(knob)
            if not step:
                continue  # a single-valued knob has nowhere to move
            for delta in (-step, step):
                moved = step_value(grid, value, delta)
                if moved is not None:
                    add((apply(problem, tech.stack, route, **{knob: moved}), limit))
    return out


def initial_steps(problem: Problem, tech) -> dict[str, float]:
    """Each free numeric knob's first move: about a quarter of its range, rounded to
    the knob's quantum."""
    steps = {}
    for knob in problem.free_knobs:
        if knob not in NUMERIC:
            continue
        grid = problem.grid(tech, knob)
        if len(grid.values) < 2 or grid.quantum <= 0:
            continue
        span = grid.values[-1] - grid.values[0]
        steps[knob] = max(grid.quantum, round(span / 4 / grid.quantum) * grid.quantum)
    return steps


def coarsen(steps: dict[str, float], grids: dict[str, Grid]) -> dict[str, float]:
    out = {}
    for knob, step in steps.items():
        quantum = grids[knob].quantum
        if quantum <= 0:
            out[knob] = step
            continue
        out[knob] = max(quantum, math.floor(step / 2 / quantum + 1e-9) * quantum)
    return out


# -- the run ---------------------------------------------------------------------

@dataclass
class _Run:
    schedule: Schedule
    problem: Problem
    grids: dict[str, Grid]
    cancel: CancelToken | None
    progress: Callable[[str], None] | None
    solve_fn: Callable
    on_wave: Callable[[list[CandidateRow]], None] | None
    refs: dict[str, float] = field(default_factory=dict)
    evaluated: dict[Candidate, CandidateRow] = field(default_factory=dict)
    rows: list[CandidateRow] = field(default_factory=list)
    wave: int = 0
    simulated: int = 0
    cached: int = 0

    @property
    def tech(self):
        return self.schedule.tech

    def exhausted(self) -> bool:
        return self.simulated >= self.problem.budget_sims

    def cancelled(self) -> bool:
        return self.cancel is not None and self.cancel.cancelled

    def wave_run(self, candidates: Iterable[Candidate], label: str) -> list[CandidateRow]:
        if self.exhausted() or self.cancelled():
            return []
        new: list[Candidate] = []
        seen: set[Candidate] = set()
        for candidate in candidates:
            if candidate not in self.evaluated and candidate not in seen:
                seen.add(candidate)
                new.append(candidate)
        if not new:
            return []
        self.wave += 1
        rows: list[CandidateRow] = []
        simulated = cached = 0
        # Evaluate the wave in chunks, stopping once the budget is spent. One
        # candidate can cost many probes, so the check is per chunk, not per wave.
        chunk = max(1, self.schedule.jobs)
        for start in range(0, len(new), chunk):
            if self.exhausted() or self.cancelled():
                break
            result = run_wave(
                self.schedule, new[start:start + chunk], cancel=self.cancel,
                solve_fn=self.solve_fn, wave=self.wave,
                budget=self.problem.budget_sims - self.simulated)
            rows.extend(result.rows)
            simulated += result.simulated
            cached += result.cached
            self.simulated += result.simulated
            self.cached += result.cached
            for row in result.rows:
                self.evaluated[(row.route, row.max_tran_ns)] = row
                self.rows.append(row)
            if self.on_wave is not None:
                self.on_wave(result.rows)
        if not rows:
            return []
        if self.progress is not None:
            best = best_row(self.problem, rows, self.refs)
            suffix = ""
            if best is not None:
                suffix = (f", best {best.delay_worst_s * 1e12:.1f} ps "
                          f"N={best.n_stages} {best.route.layer} "
                          f"{best.route.family}_{best.route.drive} "
                          f"w={best.route.width_factor:g}")
            message = (f"wave {self.wave} ({label}): {len(rows)} candidates, "
                       f"{simulated} new probes, {cached} cached{suffix}")
            logger("optimize").info("%s", message)
            self.progress(message)
        return rows

    def improves(self, candidate: CandidateRow, incumbent: CandidateRow | None) -> bool:
        score = objective(self.problem, candidate, self.refs)
        if score is None:
            return False
        if incumbent is None:
            return True
        current = objective(self.problem, incumbent, self.refs)
        return current is None or score < current * (1.0 - self.problem.tol)


def _expand(run: _Run, incumbent: CandidateRow, previous: CandidateRow,
            steps: dict[str, float]) -> CandidateRow:
    """Continue a numeric move that improved, up to four more steps in the same
    direction. The limit is one of those numerics when it is free."""
    changed = [k for k in run.problem.free_knobs
               if k in NUMERIC and k in run.grids]
    numeric_moves = []
    for knob in changed:
        if knob == "max_tran_ns":
            delta = incumbent.max_tran_ns - previous.max_tran_ns
        else:
            delta = getattr(incumbent.route, knob) - getattr(previous.route, knob)
        if delta:
            numeric_moves.append((knob, delta))
    if not numeric_moves:
        return incumbent
    knob, delta = numeric_moves[0]
    grid = run.grids[knob]
    for _ in range(4):
        if knob == "max_tran_ns":
            moved = step_value(grid, incumbent.max_tran_ns, delta)
            wave = [(incumbent.route, moved)] if moved is not None else []
        else:
            value = getattr(incumbent.route, knob)
            moved = step_value(grid, value, delta)
            wave = ([(apply(run.problem, run.tech.stack, incumbent.route,
                            **{knob: moved}), incumbent.max_tran_ns)]
                    if moved is not None else [])
        if not wave:
            break
        rows = run.wave_run(wave, "expand")
        better = best_row(run.problem, rows, run.refs)
        if better is None or not run.improves(better, incumbent):
            break
        incumbent = better
    return incumbent


def _descend(run: _Run, incumbent: CandidateRow,
             steps: dict[str, float]) -> CandidateRow:
    """Pattern search: neighbourhood waves, expansion on a numeric move, coarsening."""
    while not run.exhausted() and not run.cancelled():
        rows = run.wave_run(
            neighbours(run.problem, run.tech, (incumbent.route, incumbent.max_tran_ns),
                       steps), "neighbour")
        candidate = best_row(run.problem, rows, run.refs)
        if candidate is not None and run.improves(candidate, incumbent):
            previous, incumbent = incumbent, candidate
            incumbent = _expand(run, incumbent, previous, steps)
            continue
        new_steps = coarsen(steps, run.grids)
        if new_steps == steps:
            break
        steps = new_steps
    return incumbent


def search(schedule: Schedule, problem: Problem, *,
           cancel: CancelToken | None = None,
           progress: Callable[[str], None] | None = None,
           solve_fn=solve,
           on_wave: Callable[[list[CandidateRow]], None] | None = None,
           refs: dict[str, float] | None = None) -> OptimizeResult:
    tech = schedule.tech
    grids = {knob: problem.grid(tech, knob) for knob in problem.free_knobs}
    run = _Run(schedule, problem, grids, cancel, progress, solve_fn, on_wave,
               refs if refs is not None else {})
    base = problem.base_route(tech.cfg, tech.catalog, tech.stack)
    base_rows = run.wave_run([(base, problem.max_tran_ns)], "reference")
    base_row = base_rows[0] if base_rows else None
    # `run.refs` is the caller's dict when one is given, so an observer holding it
    # sees the normalisers appear as the reference is solved.
    run.refs.update(references(problem, base_row))

    seed = seed_candidates(problem, tech, base)
    logger("optimize").info(
        "search: %d free knob(s), %d seed candidates, budget %d new probes, %d in flight",
        len(problem.free_knobs), len(seed), problem.budget_sims, schedule.jobs)
    seeds = run.wave_run(seed, "seed")
    # A base that cannot meet (or lacks a weighted metric) leaves refs incomplete;
    # normalise on the best row that carries the missing ones.
    for metric in METRICS:
        if problem.weights.get(metric, 0) <= 0 or metric in run.refs:
            continue
        for row in [base_row, *seeds, *run.rows]:
            value = None if row is None else row.metric(metric)
            if value is not None and value > 0:
                run.refs[metric] = value
                break
    if not any(objective(problem, r, run.refs) is not None for r in run.rows):
        stopped = "cancelled" if run.cancelled() else "budget" if run.exhausted() \
            else "infeasible"
        return OptimizeResult(run.rows, None, run.refs, run.wave, run.simulated,
                              run.cached, stopped)

    # Rank every feasible row, the reference included, so the search starts from the
    # best design the seed wave found.
    pool = [r for r in run.rows if objective(problem, r, run.refs) is not None]
    candidates = sorted(pool,
                        key=lambda r: (objective(problem, r, run.refs) or math.inf,
                                       _route_key(r.route), r.max_tran_ns))
    steps = initial_steps(problem, tech)
    best: CandidateRow | None = None
    tried: set[RouteInputs] = set()
    for start in candidates:
        if len(tried) >= problem.restarts:
            break
        if start.route in tried:
            continue
        tried.add(start.route)
        found = _descend(run, start, dict(steps))
        if best is None or run.improves(found, best):
            best = found
        if run.exhausted() or run.cancelled():
            break
    stopped = "cancelled" if run.cancelled() else "budget" if run.exhausted() else "converged"
    return OptimizeResult(run.rows, best, run.refs, run.wave, run.simulated, run.cached,
                          stopped)
