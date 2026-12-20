"""Steady-state NSGA-II-style genetic search on the mixed discrete grid.

The population has ``Q = batch_size(slots, [])`` evaluated candidates (the
same slot-derived Q as batch search).  The initial queue is the reference
identity, the seed factorial, and a seeded Latin-hypercube fill to Q.  Each
freed candidate slot receives one child: binary tournament selection on
(weight-free Pareto rank over METRICS, crowding distance), uniform per-knob
crossover, then per-knob mutation.  The scalar weighted score is only the
tournament tie-break and the final winner (selected by the normal search
finalisation).  All random draws come from the same ``problem_seed`` RNG as
batch search, so a run is reproducible given the same completion order.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import replace
from typing import Any, cast

import numpy as np

from longhaul import optimize
from longhaul.batch_search import (
    MAXIMIN_ENUMERATE_LIMIT,
    Encoding,
    _domain_cursor,
    _fresh_candidates,
    _grid_domain,
    _maximin_candidate,
    _SlotTracker,
    batch_size,
    problem_seed,
)
from longhaul.logging_setup import logger
from longhaul.optimize_spec import METRICS, Grid, Problem

MUTATION_STEP_PROB = 0.7
DUPLICATE_TRIES = 20


def _grid_index(encoding: Encoding, knob: str, value) -> int:
    values = encoding.grids[knob].values
    try:
        return list(values).index(value)
    except ValueError:
        if all(isinstance(v, (int, float)) and not isinstance(v, bool)
               for v in values) and isinstance(value, (int, float)) \
                and not isinstance(value, bool):
            return min(range(len(values)),
                       key=lambda i: (abs(float(values[i]) - float(value)), i))
        return 0


def candidate_values(encoding: Encoding, identity) -> dict[str, Any]:
    """The grid values of one candidate as a knob dict."""
    out: dict[str, Any] = {}
    for knob in encoding.knobs:
        values = encoding.grids[knob].values
        current = (identity.max_tran_ns if knob == "max_tran_ns"
                   else getattr(identity.route, knob))
        if current not in values:
            current = values[_grid_index(encoding, knob, current)]
        out[knob] = current
    return out


def crossover(encoding: Encoding, left: dict[str, Any],
              right: dict[str, Any], rng: np.random.Generator) -> dict[str, Any]:
    """Uniform per-knob crossover: each knob comes from either parent (p 0.5)."""
    out: dict[str, Any] = {}
    for knob in encoding.knobs:
        out[knob] = left[knob] if float(rng.random()) < 0.5 else right[knob]
    return out


def mutate(encoding: Encoding, values: dict[str, Any],
           rng: np.random.Generator) -> dict[str, Any]:
    """Mutate each knob with probability 1/dims, staying on its grid.

    Ordinal/numeric knobs take a +/-1 grid step with probability 0.7 or a
    uniform grid redraw with 0.3; categorical knobs always redraw uniformly.
    """
    out = dict(values)
    dims = max(1, len(encoding.knobs))
    probability = 1.0 / dims
    for knob in encoding.knobs:
        if float(rng.random()) >= probability:
            continue
        grid_values = encoding.grids[knob].values
        if not grid_values:
            continue
        kind = encoding.kind[knob]
        if kind == "categorical" or len(grid_values) <= 1:
            out[knob] = grid_values[int(rng.integers(len(grid_values)))]
            continue
        if float(rng.random()) < MUTATION_STEP_PROB:
            index = _grid_index(encoding, knob, out[knob])
            direction = -1 if int(rng.integers(2)) == 0 else 1
            target = min(len(grid_values) - 1, max(0, index + direction))
            out[knob] = grid_values[target]
        else:
            out[knob] = grid_values[int(rng.integers(len(grid_values)))]
    return out


def _dominates(left: tuple[float, ...], right: tuple[float, ...]) -> bool:
    return (all(a <= b for a, b in zip(left, right, strict=True))
            and any(a < b for a, b in zip(left, right, strict=True)))


def _metric_vector(row) -> tuple[float, ...]:
    values = []
    for metric in METRICS:
        value = row.metric(metric)
        values.append(math.inf if value is None else float(value))
    return tuple(values)


def pareto_fronts(vectors: Sequence[tuple[float, ...]]) -> list[list[int]]:
    """NSGA-II non-dominated fronts (rank 0 first) over minimised vectors."""
    n = len(vectors)
    dominated_by: list[list[int]] = [[] for _ in range(n)]
    counts = [0] * n
    for i in range(n):
        for j in range(i + 1, n):
            if _dominates(vectors[i], vectors[j]):
                dominated_by[i].append(j)
                counts[j] += 1
            elif _dominates(vectors[j], vectors[i]):
                dominated_by[j].append(i)
                counts[i] += 1
    fronts: list[list[int]] = []
    current = [i for i in range(n) if counts[i] == 0]
    while current:
        fronts.append(current)
        nxt: list[int] = []
        for i in current:
            for j in dominated_by[i]:
                counts[j] -= 1
                if counts[j] == 0:
                    nxt.append(j)
        current = nxt
    return fronts


def crowding_distances(vectors: Sequence[tuple[float, ...]],
                       fronts: Sequence[Sequence[int]]) -> list[float]:
    """NSGA-II crowding distance (infinity at each objective's boundaries)."""
    n = len(vectors)
    distances = [0.0] * n
    if n == 0:
        return distances
    for front in fronts:
        size = len(front)
        if size <= 1:
            if size == 1:
                distances[front[0]] = math.inf
            continue
        if size == 2:
            distances[front[0]] = math.inf
            distances[front[1]] = math.inf
            continue
        for axis in range(len(vectors[0])):
            order = sorted(front, key=lambda i: (vectors[i][axis], i))
            distances[order[0]] = math.inf
            distances[order[-1]] = math.inf
            low = vectors[order[0]][axis]
            high = vectors[order[-1]][axis]
            if not (math.isfinite(low) and math.isfinite(high)) or high <= low:
                continue
            span = high - low
            for position in range(1, size - 1):
                index = order[position]
                distances[index] += (
                    vectors[order[position + 1]][axis]
                    - vectors[order[position - 1]][axis]) / span
    return distances


class _BoundedSchedule:
    """The shared schedule with candidate concurrency capped at the population."""

    def __init__(self, schedule, jobs: int):
        self._schedule = schedule
        self.tech = schedule.tech
        self.jobs = max(1, int(jobs))

    def submit(self, *args, **kwargs):
        return self._schedule.submit(*args, **kwargs)


class _GeneticSearch:
    def __init__(self, run, problem: Problem, tech, grids: dict[str, Grid],
                 start, reference, rules: dict):
        self.run = run
        self.problem = problem
        self.tech = tech
        self.grids = grids
        self.rules = rules
        self.slots = max(1, int(optimize.simulation_slots(tech, run.executor)))
        self.q = max(1, batch_size(self.slots, []))
        self.encoding = Encoding(problem, tech, grids)
        self.rng = np.random.default_rng(problem_seed(problem))
        self.fallback = _domain_cursor(run, problem, grids, tech, start, rules)
        self.domain_size = math.prod(len(grids[k].values)
                                     for k in problem.free_knobs)
        self.full_domain = (
            _grid_domain(self.encoding, problem)
            if self.domain_size <= MAXIMIN_ENUMERATE_LIMIT else None)
        self.population: list = []
        self.queue: list = []
        self.queued: set = set()
        self.inflight: dict = {}
        self.done = False
        self.finish_seq = 0
        self.reference_done = False
        self._population_version = 0
        self._selection_cache: tuple[int, list[int], list[float]] | None = None
        self.group_rows: list = []
        self.group_count = 0
        self.group_started_at = run.clock()
        self.group_last_integral = 0.0
        self.tracker = _SlotTracker(tech, run.clock)
        initial: list = []
        seen: set = set()

        def add(candidate) -> None:
            if (len(initial) < self.q and candidate is not None
                    and candidate not in seen):
                seen.add(candidate)
                initial.append(candidate)

        add(run.reference_identity or reference)
        for candidate in optimize.seed_candidates(
                problem, tech, self.encoding.base, rules=rules):
            if len(initial) >= self.q:
                break
            add(candidate)
        if len(initial) < self.q:
            extra = _fresh_candidates(
                run, self.encoding, self.rng, self.q - len(initial),
                set(seen), self.fallback)
            for candidate in extra:
                add(candidate)
        self.queue = initial
        self.queued = set(initial)

    # -- selection -------------------------------------------------------------

    def _compute_selection(self, rows: Sequence):
        vectors = [_metric_vector(row) for row in rows]
        feasible = [i for i, row in enumerate(rows) if row.feasible]
        feasible_set = set(feasible)
        infeasible = [i for i in range(len(rows)) if i not in feasible_set]
        ranks = [0] * len(rows)
        crowd = [0.0] * len(rows)
        sub_vectors = [vectors[i] for i in feasible]
        fronts = pareto_fronts(sub_vectors)
        sub_ranks = [0] * len(feasible)
        for rank, front in enumerate(fronts):
            for inner in front:
                sub_ranks[inner] = rank
        sub_crowd = crowding_distances(sub_vectors, fronts)
        for inner, original in enumerate(feasible):
            ranks[original] = sub_ranks[inner]
            crowd[original] = sub_crowd[inner]
        worst_rank = len(fronts)
        for original in infeasible:
            ranks[original] = worst_rank
            crowd[original] = 0.0
        return ranks, crowd

    def _selection_metrics(self):
        cache = self._selection_cache
        if cache is not None and cache[0] == self._population_version:
            return cache[1], cache[2]
        ranks, crowd = self._compute_selection(self.population)
        self._selection_cache = (self._population_version, ranks, crowd)
        return ranks, crowd

    def _scalar_score(self, row) -> float:
        score = optimize.objective(self.run.problem, row, self.run.refs)
        return math.inf if score is None else float(score)

    def _better(self, i: int, j: int, ranks: Sequence[int],
                crowd: Sequence[float], scores: Sequence[float]) -> bool:
        if ranks[i] != ranks[j]:
            return ranks[i] < ranks[j]
        if crowd[i] != crowd[j]:
            return crowd[i] > crowd[j]
        if scores[i] != scores[j]:
            return scores[i] < scores[j]
        return self.population[i].identity.key() < self.population[j].identity.key()

    def _tournament(self, ranks: Sequence[int], crowd: Sequence[float],
                    scores: Sequence[float]):
        count = len(self.population)
        first = int(self.rng.integers(count))
        second = int(self.rng.integers(count))
        chosen = first if self._better(first, second, ranks, crowd, scores) else second
        return self.population[chosen]

    def _trim_population(self) -> None:
        if len(self.population) <= self.q:
            self._population_version += 1
            self._selection_cache = None
            return
        ranks, crowd = self._compute_selection(self.population)
        scores = [self._scalar_score(row) for row in self.population]
        order = sorted(
            range(len(self.population)),
            key=lambda i: (ranks[i], -crowd[i], scores[i],
                           self.population[i].identity.key()))
        self.population = [self.population[i] for i in order[:self.q]]
        self._population_version += 1
        self._selection_cache = None

    # -- offspring -------------------------------------------------------------

    def _next_child(self):
        self.run.sync_weights()
        blocked = (set(self.run.evaluated) | set(self.inflight)
                   | set(self.queued))
        if not self.population:
            fresh = _fresh_candidates(
                self.run, self.encoding, self.rng, 1, blocked, self.fallback)
            return fresh[0] if fresh else None
        ranks, crowd = self._selection_metrics()
        scores = [self._scalar_score(row) for row in self.population]
        parent_a = self._tournament(ranks, crowd, scores)
        parent_b = self._tournament(ranks, crowd, scores)
        left = candidate_values(self.encoding, parent_a.identity)
        right = candidate_values(self.encoding, parent_b.identity)
        values = crossover(self.encoding, left, right, self.rng)
        for _attempt in range(DUPLICATE_TRIES):
            values = mutate(self.encoding, values, self.rng)
            candidate = self.encoding.candidate(values)
            if candidate not in blocked:
                return candidate
        references = []
        for item in [*self.run.rows, *self.inflight]:
            identity = item.identity if hasattr(item, "identity") else item
            if all(
                    (identity.max_tran_ns if knob == "max_tran_ns"
                     else getattr(identity.route, knob))
                    in self.encoding.grids[knob].values
                    for knob in self.encoding.knobs):
                references.append(identity)
        candidate = _maximin_candidate(
            self.encoding, self.run.problem, self.rng, blocked, references,
            full_domain=self.full_domain)
        if candidate is not None and candidate not in blocked:
            return candidate
        fresh = _fresh_candidates(
            self.run, self.encoding, self.rng, 1, blocked, self.fallback)
        return fresh[0] if fresh else None

    def _candidates(self):
        while True:
            if self.run.stop_requested():
                self.done = True
                return
            while self.queue:
                candidate = self.queue.pop(0)
                self.queued.discard(candidate)
                if (candidate in self.run.evaluated
                        or candidate in self.inflight):
                    continue
                self.inflight[candidate] = None
                yield candidate
            if self.done:
                return
            candidate = self._next_child()
            if candidate is None:
                self.done = True
                return
            self.inflight[candidate] = None
            yield candidate

    # -- completion, reporting and population update ---------------------------

    def _progress(self, message: str) -> None:
        if message.startswith("wave 0:"):
            return
        if self.run.progress is not None:
            self.run.progress(message)

    def _close_group(self, *, partial: bool = False) -> None:
        group = self.group_rows
        self.group_rows = []
        self.group_count = 0
        if not group:
            return
        self.run.wave += 1
        wave_no = self.run.wave
        now = self.run.clock()
        elapsed = max(0.0, now - self.group_started_at)
        integral = self.tracker.integral_now()
        slot_integral = max(0.0, integral - self.group_last_integral)
        capacity_seconds = self.slots * elapsed
        slot_pct = (0.0 if capacity_seconds <= 0
                    else 100.0 * slot_integral / capacity_seconds)
        self.group_started_at = now
        self.group_last_integral = integral
        points_word = "point" if len(group) == 1 else "points"
        message = (f"wave {wave_no} (genetic): {len(group)} {points_word}, "
                   f"slots {slot_pct:.0f}% busy of {self.slots}, "
                   f"{elapsed:.1f} s")
        logger("optimize").info("%s", message)
        if self.run.progress is not None:
            self.run.progress(message)
        if self.run.on_wave is not None:
            self.run.on_wave(group)

    def _on_row(self, row) -> None:
        if row.status == "cancelled":
            self.inflight.pop(row.identity, None)
            return
        self.run.sync_weights()
        self.finish_seq += 1
        row = replace(row, wave=self.run.wave + 1,
                      finish_order=self.finish_seq)
        self.inflight.pop(row.identity, None)
        self.run.evaluated[row.identity] = row
        self.run.rows.append(row)
        if (self.run.reference_identity is not None
                and row.identity == self.run.reference_identity):
            self.reference_done = True
            for metric, value in optimize.references(
                    self.run.problem, row,
                    all_metrics=self.run.live_weights).items():
                self.run.refs.setdefault(metric, value)
        if self.reference_done:
            self.run.fill_refs([row])
        if self.run.on_row is not None:
            self.run.on_row(row)
        if (self.run.abort_on_failure and row.status == "failed"
                and self.run.aborted_by is None
                and not (self.run.cancel is not None
                         and self.run.cancel.cancelled)):
            self.run.aborted_by = row
            if self.run.abort_token is not None:
                self.run.abort_token.cancel()
        self.population.append(row)
        self._trim_population()
        self.group_rows.append(row)
        self.group_count += 1
        if self.group_count >= self.q:
            self._close_group()

    def execute(self) -> None:
        if self.run.stop_requested():
            self.tracker.close()
            return
        schedule = _BoundedSchedule(
            self.run.schedule, min(self.run.schedule.jobs, self.slots, self.q))
        base_simulated = self.run.simulated
        base_cached = self.run.cached
        try:
            result = optimize.run_wave(
                cast(optimize.Schedule, schedule), self._candidates(),
                cancel=self.run.run_token, solve_fn=self.run.solve_fn,
                wave=0, ledger=self.run.ledger, on_row=self._on_row,
                stop=self.run.stop_requested, on_progress=self._progress,
                executor=self.run.executor, sigma=self.run.sigma,
                stop_on_failure=self.run.abort_on_failure,
                on_flight=self.run.on_flight, on_fill=self.run.on_fill,
                on_launch=self.run.on_launch, clock=self.run.clock)
        finally:
            self.tracker.close()
        if self.group_rows:
            self._close_group(partial=True)
        self.run.simulated = base_simulated + result.simulated
        self.run.cached = base_cached + result.cached
        self.run.slot_seconds += result.slot_seconds
        self.run.capacity_seconds += result.capacity_seconds
        if self.reference_done or self.run.refs:
            self.run.fill_refs(self.run.rows)


def run_genetic_search(run, problem: Problem, tech, grids: dict[str, Grid],
                       start, reference, rules: dict) -> None:
    """Run the steady-state genetic search on an already constructed `_Run`."""
    _GeneticSearch(run, problem, tech, grids, start, reference, rules).execute()
