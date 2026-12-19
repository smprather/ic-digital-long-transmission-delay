"""Simulation-only route optimizer: batched candidate waves and a pattern search."""

import contextvars
import itertools
import math
import time
from collections.abc import Callable, Iterable, Iterator, Sequence
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass, field, fields, replace
from typing import NamedTuple

from longhaul import outputs
from longhaul.errors import Cancelled, ConfigError, RouteError, SimulationFailed
from longhaul.execution import ProbeExecutor, farm_max_jobs, study_executor
from longhaul.grid import spaced
from longhaul.logging_setup import logger
from longhaul.model import RouteInputs, validate_route
from longhaul.ngspice import CancelToken
from longhaul.optimize_spec import (
    CATEGORICAL,
    METRICS,
    NUMERIC,
    Grid,
    KnobRange,
    Problem,
    resolve_rules,
)
from longhaul.probe import ProbeLedger
from longhaul.solve import SolveResult, solve

METRIC_OUTPUT = {"delay": "delay_late_s", "window": "window_s",
                 "energy": "energy_cycle_j", "area": "area_um2"}
# The one unit every view, plot and export shows a metric in, and the scale that
# takes an exact SI value to it.
METRIC_UNITS = {"delay": ("ps", 1e12), "window": ("ps", 1e12),
                "energy": ("pJ", 1e12), "area": ("um2", 1.0)}


class CandidateIdentity(NamedTuple):
    """What makes one candidate distinct from another: its complete route and the
    exact transition limit it was solved at.

    The limit is part of the identity because the same route at another limit is
    another design with its own stage count and its own score. A table row, a
    plot artist and an export key on this (Task 7), and it is the tiebreaker of
    last resort when two scored candidates are otherwise equal."""

    route: RouteInputs
    max_tran_ns: float

    def key(self) -> tuple:
        """A stable, orderable key: the route fields in declaration order, then
        the limit."""
        return (_route_key(self.route), self.max_tran_ns)


Candidate = CandidateIdentity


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
    space_um: float | None = None
    track_pitch_um: float | None = None
    sigma_multiplier: float | None = None
    delay_worst_s: float | None = None  # the larger nominal edge
    delay_base_s: float | None = None  # the late-critical edge's nominal delay
    delay_late_s: float | None = None  # the `delay` objective metric
    window_s: float | None = None  # the `window` objective metric
    sigma_early_s: float | None = None
    sigma_late_s: float | None = None
    worst_tran_s: float | None = None
    energy_cycle_j: float | None = None
    area_um2: float | None = None
    ir_drop_pct: float | None = None
    polarity_fix: str | None = None
    reason: str | None = None
    simulated: int = 0
    cached: int = 0
    # The full result this row was scored from, kept so Solve best/selected can
    # present it (probe, waveform, verdict, N-sigma) as the cache hit it is
    # instead of re-solving the route. Excluded from equality and repr: rows
    # compare by measured identity, and results are bulky.
    result: SolveResult | None = field(default=None, compare=False, repr=False)

    @property
    def feasible(self) -> bool:
        return self.status == "met"

    @property
    def identity(self) -> CandidateIdentity:
        """This row's candidate identity: its complete route and its exact limit."""
        return CandidateIdentity(self.route, self.max_tran_ns)

    def metric(self, name: str) -> float | None:
        value = getattr(self, METRIC_OUTPUT[name])
        if value is None and name == "delay":
            return self.delay_worst_s  # a pre-variation row still scores
        if (value is None and name == "window"
                and self.delay_late_s is None and self.delay_worst_s is not None):
            return 0.0  # a pre-variation row has no variation data, so no window
        return value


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
    simulated: int  # every new probe of the run, the external reference included
    cached: int
    # "converged", "budget", "cancelled", "aborted", "no_feasible" or "infeasible"
    stopped: str
    reference_simulated: int = 0  # the external reference's share of `simulated`
    reference_cached: int = 0
    aborted_by: CandidateRow | None = None  # the failing row that ended an aborting run


class Schedule:
    """One candidate pool for a run. Each candidate's N scan uses `batch=1`, so a
    probe is the unit of concurrency and the pool bounds the decks."""

    def __init__(self, tech, jobs: int | None = None):
        self.tech = tech
        # A farm study defaults to its job cap: one in-flight candidate per
        # farm slot. Local runs default to half the workers. Either way each
        # candidate's local extraction waits for one of the Tech's preparation
        # slots, so a large farm never starts that many Magic runs here.
        if jobs is None:
            jobs = farm_max_jobs(tech) or tech.workers // 2
        self.jobs = max(1, jobs)
        self._pool = ThreadPoolExecutor(max_workers=self.jobs)

    def submit(self, fn, *args, **kwargs):
        return self._pool.submit(contextvars.copy_context().run, fn, *args, **kwargs)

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
        space_um=_derive(result, "space_um"),
        track_pitch_um=_derive(result, "track_pitch_um"),
        sigma_multiplier=result.sigma_multiplier,
        delay_worst_s=_derive(result, "delay_worst_s"),
        delay_base_s=_derive(result, "delay_base_s"),
        delay_late_s=_derive(result, "delay_late_s"),
        window_s=_derive(result, "window_s"),
        sigma_early_s=_derive(result, "sigma_early_s"),
        sigma_late_s=_derive(result, "sigma_late_s"),
        worst_tran_s=_derive(result, "worst_tran_s"),
        energy_cycle_j=_derive(result, "energy_cycle_j"),
        area_um2=_derive(result, "area_um2"),
        ir_drop_pct=_derive(result, "ir_drop_pct"),
        polarity_fix=result.polarity_fix, reason=result.error,
        simulated=result.simulated, cached=result.cached, result=result)


def _skipped(route: RouteInputs, message: str, wave: int,
             max_tran_ns: float) -> CandidateRow:
    return CandidateRow(route=route, status="skipped", max_tran_ns=max_tran_ns, wave=wave,
                        reason=message)


def run_wave(schedule: Schedule, candidates: Iterable[tuple[RouteInputs, float]], *,
             cancel: CancelToken | None = None,
             solve_fn=solve, wave: int = 0,
             budget: int | None = None,
             ledger: ProbeLedger | None = None,
             charge: bool = True,
             on_row: Callable[[CandidateRow], None] | None = None,
             stop: Callable[[], bool] | None = None,
             on_progress: Callable[[str], None] | None = None,
             executor: ProbeExecutor | None = None,
             sigma: float | None = None,
             stop_on_failure: bool = False) -> WaveResult:
    """Evaluate a wave of candidates with a full pool of `schedule.jobs`.

    A finished candidate frees its slot for the next one, and `on_row` receives
    each row the moment it settles, in completion order. The returned rows keep
    submission order, so a search decision sees a deterministic wave. Probe
    admission enforces the cap; after exhaustion, the built-in solver can still
    complete candidates whose probes are already cached. `stop` is polled after
    every completion (a wave-level cutoff), and no further candidates start once
    it is true."""
    tech = schedule.tech
    start = time.monotonic()
    if ledger is None and budget is not None:
        ledger = ProbeLedger(cap=budget)
    scope = ledger.scope(charge=charge) if ledger is not None else None
    by_index: dict[int, CandidateRow] = {}
    pending: dict[object, tuple[int, RouteInputs, float]] = {}
    stream = iter(candidates)
    batch = 1
    farm_cap = farm_max_jobs(tech)
    if farm_cap is not None and executor is not None and solve_fn is solve:
        # Inspect at most the number of candidates that can run together.
        # A long or lazy wave still streams normally.
        prefix = tuple(itertools.islice(stream, schedule.jobs))
        stream = itertools.chain(prefix, stream)
        batch = max(1, farm_cap // max(1, len(prefix)))
    index = 0
    ended = False
    simulated = cached = 0

    def spent() -> bool:
        # Injected solvers may ignore admission and launch their own probes.
        return solve_fn is not solve and scope is not None and charge and scope.exhausted

    def should_stop() -> bool:
        if cancel is not None and cancel.cancelled:
            return True
        return stop is not None and stop()

    def guarded_progress(message: str) -> None:
        # Once cancelled, draining the remaining futures reports nothing,
        # wave ticks and forwarded executor ticks alike: nobody is
        # listening for progress any more, only for the end.
        if on_progress is not None and not (cancel is not None and cancel.cancelled):
            on_progress(message)

    def store(i: int, row: CandidateRow) -> None:
        by_index[i] = row
        if on_row is not None:
            on_row(row)
        guarded_progress(f"wave {wave}: {len(by_index)} done, {len(pending)} running")

    def fill() -> None:
        nonlocal index, ended
        while len(pending) < schedule.jobs and not ended:
            if should_stop() or spent():
                return
            try:
                route, limit = next(stream)
            except StopIteration:
                ended = True
                return
            i = index
            index += 1
            try:
                validate_route(tech.cfg, tech.catalog, tech.stack, route,
                               wire_rc_backend=getattr(tech, "wire_rc_backend", None))
            except RouteError as e:
                store(i, _skipped(route, str(e), wave, limit))
                continue
            refusal = getattr(tech, "rc_refusal", None)
            reason = refusal(route) if refusal is not None else None
            if reason is not None:
                # The plan-time precheck refused this geometry: infeasible
                # before the search, and the backend is not asked again.
                store(i, _skipped(route, reason, wave, limit))
                continue
            logger("optimize").debug(
                "submit %s/%s %s L=%g w=%g s=%g @ %g ns (wave %d)", route.vth,
                route.family, route.layer, route.length_um, route.width_factor,
                route.spacing_factor, limit, wave)
            extra = {}
            if executor is not None:
                extra["executor"] = executor
                if on_progress is not None:
                    extra["progress"] = guarded_progress
            if sigma is not None:
                extra["sigma"] = sigma
            if stop_on_failure:
                extra["stop_on_failure"] = True
            future = schedule.submit(solve_fn, tech, route, limit,
                                     cancel=cancel, batch=batch, ledger=scope, **extra)
            pending[future] = (i, route, limit)

    fill()
    while pending:
        done, _ = wait(tuple(pending), return_when=FIRST_COMPLETED)
        for future in done:
            i, route, limit = pending.pop(future)
            try:
                result = future.result()
            except Cancelled:
                row = CandidateRow(route=route, status="cancelled",
                                   max_tran_ns=limit, wave=wave)
            except (ConfigError, RouteError, SimulationFailed) as e:
                row = CandidateRow(route=route, status="failed", max_tran_ns=limit,
                                   wave=wave, reason=str(e))
            else:
                row = _row(route, result, wave, limit)
                simulated += result.simulated
                cached += result.cached
            store(i, row)
        fill()
    rows = [by_index[i] for i in sorted(by_index)]
    if scope is not None:
        # What the wave spent, counted at admission: a probe that failed still launched,
        # and one that raised out of its solve is not lost. A solve_fn that never charges
        # the ledger can only report what it spent itself.
        simulated = max(scope.launched, simulated)
        cached = max(scope.hits, cached)
    return WaveResult(rows, simulated, cached, time.monotonic() - start)


# -- scoring ---------------------------------------------------------------------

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
    if not row.feasible:
        return None
    total = 0.0
    used = False
    for metric, weight in problem.weights.items():
        if weight <= 0:
            continue
        ref = refs.get(metric)
        value = row.metric(metric)
        if value is None:
            if ref is not None:
                return None
            continue
        if ref is None:
            # A zero arrival window contributes 0 under any positive normaliser,
            # so a pure-window objective at N=0 or without LVF still scores.
            if metric == "window" and value == 0.0:
                used = True
            continue  # no usable normaliser has been measured yet
        total += weight * (value / ref)
        used = True
    return total if used and math.isfinite(total) else None


def _route_key(route: RouteInputs) -> tuple:
    return tuple(getattr(route, f.name) for f in fields(RouteInputs))


def domain_values(problem: Problem, knob: str) -> tuple | None:
    """The values a free knob may take, or None when the study allows the whole
    technology and named no explicit domain."""
    spec = problem.free[knob]
    if spec == "all":
        return None
    if isinstance(spec, KnobRange):
        return spec.values()
    return tuple(spec)


def _domains(problem: Problem) -> dict[str, frozenset | tuple]:
    """Every explicit free-knob domain, materialised once as a frozenset.

    A `KnobRange` domain can hold hundreds of values; expanding it (and
    linearly scanning it) per row per knob is the waste this removes from
    a scored view. Knobs named "all" have no explicit domain and are
    absent from the dict. A hand-built problem with unhashable values
    keeps its tuple domain, scanned linearly as before.
    """
    domains = {}
    for knob in problem.free_knobs:
        vals = domain_values(problem, knob)
        if vals is None:
            continue
        try:
            domains[knob] = frozenset(vals)
        except TypeError:
            domains[knob] = tuple(vals)
    return domains


def _in_domain(problem: Problem, route: RouteInputs, limit: float,
               domains: dict[str, frozenset | tuple]) -> bool:
    for knob, values in domains.items():
        current = limit if knob == "max_tran_ns" else getattr(route, knob)
        try:
            present = current in values
        except TypeError:  # an unhashable current against a frozenset domain
            present = any(current == value for value in values)
        if not present:
            return False
    return True


def in_domain(problem: Problem, route: RouteInputs, limit: float) -> bool:
    """Whether a candidate lies inside the problem's search domain: every free
    knob holds a value the study named.

    This is what keeps a design the user excluded - the config default of a knob
    they listed otherwise - out of the running. Such a design may still be solved
    to normalise the scores; it can never be the answer."""
    return _in_domain(problem, route, limit, _domains(problem))


def eligible(problem: Problem, row: CandidateRow) -> bool:
    """Whether `row` may be reported as the winner: it lies inside the domain and
    meets the transition limit."""
    return in_domain(problem, row.route, row.max_tran_ns) and row.feasible


def _front_naive(entries: Sequence[tuple | None]) -> list[bool]:
    """The all-pairs dominance check `_front` is equivalent to."""
    chosen = [i for i, entry in enumerate(entries) if entry is not None]
    flags = [False] * len(entries)
    for i in chosen:
        v = entries[i]
        flags[i] = not any(
            j != i
            and all(a <= b for a, b in zip(entries[j], v))
            and any(a < b for a, b in zip(entries[j], v))
            for j in chosen)
    return flags


def _front(entries: Sequence[tuple | None]) -> list[bool]:
    """The one non-dominance pass: `None` marks an entry that can never be on the
    front.

    Sorted-skyline form of the naive all-pairs check, exactly equivalent
    to it: processing entries in ascending lexicographic order, an earlier
    frontier tuple `f` that differs from `v` is already strictly smaller
    at the first differing coordinate, so `f <= v` componentwise is
    sufficient for strict dominance; an exact repeat of a frontier tuple
    stays on the front, and no later entry can dominate an earlier one.

    Two shapes fall outside that proof and keep the naive check: mixed
    tuple dimensions (where `zip` truncation changes dominance), in
    practice never produced by `_triple`'s fixed-width entries. Entries
    containing NaN stay on the front and never dominate, exactly as
    every NaN comparison being false makes them behave naively.
    """
    chosen = [i for i, entry in enumerate(entries) if entry is not None]
    if len({len(entries[i]) for i in chosen}) > 1:
        return _front_naive(entries)
    flags = [False] * len(entries)
    finite = []
    for i in chosen:
        if any(isinstance(x, float) and math.isnan(x) for x in entries[i]):
            flags[i] = True
        else:
            finite.append(i)
    finite.sort(key=lambda i: entries[i])
    frontier: list[tuple] = []
    frontier_set: set[tuple] = set()
    for i in finite:
        v = entries[i]
        if v in frontier_set:
            flags[i] = True
            continue
        if not any(all(a <= b for a, b in zip(f, v)) for f in frontier):
            flags[i] = True
            frontier.append(v)
            frontier_set.add(v)
    return flags


def _triple(item) -> tuple | None:
    """The exact metric triple the front is compared over, or None when a metric is
    missing."""
    values = tuple(item.metric(m) for m in METRICS)
    return values if all(v is not None for v in values) else None


def pareto(rows: Sequence[CandidateRow]) -> list[bool]:
    """Mark the non-dominated rows over the exact metrics. A row that did not meet
    its transition limit is never on the front; a row missing a metric is left
    off it."""
    return _front([_triple(r) if r.feasible else None for r in rows])


# -- the scored view ------------------------------------------------------------


def display(metric: str, value: float | None) -> tuple[float | None, str]:
    """`value` in the one unit every view, plot and export shows it in, and that
    unit. An unavailable metric stays unavailable."""
    unit, scale = METRIC_UNITS[metric]
    return (None if value is None else value * scale), unit


def display_text(metric: str, value: float | None, spec: str = ".4g") -> str:
    """The shown text of a metric; empty when the metric is unavailable."""
    shown, _unit = display(metric, value)
    return "" if shown is None else f"{shown:{spec}}"


def score_text(score: float | None) -> str:
    """A score as text: an unavailable score never reads as a zero."""
    return "n/a" if score is None else f"{score:.4g}"


@dataclass(frozen=True)
class ScoredCandidate:
    """One evaluated candidate with its outcomes, its score and its exact metrics.

    The table, the scatter, the winner, the CSV, the PNG and the HTML all read this
    one object, so no two of them can disagree about a candidate. A row that met its
    transition limit and still broke a cap keeps both facts: `transition_met` says
    the solve succeeded and `feasible` says it may be chosen."""

    row: CandidateRow
    transition_met: bool
    feasible: bool
    eligible: bool
    rejections: tuple[str, ...]
    score: float | None
    pareto: bool = False

    @property
    def identity(self) -> CandidateIdentity:
        return self.row.identity

    @property
    def route(self) -> RouteInputs:
        return self.row.route

    @property
    def max_tran_ns(self) -> float:
        return self.row.max_tran_ns

    @property
    def result(self) -> SolveResult | None:
        return self.row.result

    @property
    def status(self) -> str:
        return self.row.status

    @property
    def reason(self) -> str | None:
        return self.row.reason

    @property
    def n_stages(self) -> int | None:
        return self.row.n_stages

    @property
    def sigma_multiplier(self) -> float | None:
        return self.row.sigma_multiplier

    @property
    def delay_worst_s(self) -> float | None:
        return self.row.delay_worst_s

    @property
    def delay_base_s(self) -> float | None:
        return self.row.delay_base_s

    @property
    def delay_late_s(self) -> float | None:
        return self.row.delay_late_s

    @property
    def window_s(self) -> float | None:
        return self.row.window_s

    @property
    def sigma_early_s(self) -> float | None:
        return self.row.sigma_early_s

    @property
    def sigma_late_s(self) -> float | None:
        return self.row.sigma_late_s

    @property
    def worst_tran_s(self) -> float | None:
        return self.row.worst_tran_s

    @property
    def energy_cycle_j(self) -> float | None:
        return self.row.energy_cycle_j

    @property
    def area_um2(self) -> float | None:
        return self.row.area_um2

    @property
    def ir_drop_pct(self) -> float | None:
        return self.row.ir_drop_pct

    @property
    def polarity_fix(self) -> str | None:
        return self.row.polarity_fix

    def metric(self, name: str) -> float | None:
        return self.row.metric(name)

    def plottable(self) -> bool:
        """Whether the candidate has the plotted late variation delay and energy."""
        return self.metric("delay") is not None and self.energy_cycle_j is not None


def _score_one(problem: Problem, row: CandidateRow,
               refs: dict[str, float], *,
               domains: dict[str, frozenset | tuple] | None = None) -> ScoredCandidate:
    transition_met = row.feasible
    rejections = ((row.reason or f"status {row.status}",) if not transition_met else ())
    if domains is None:
        domains = _domains(problem)
    return ScoredCandidate(
        row=row, transition_met=transition_met,
        feasible=transition_met,
        eligible=_in_domain(problem, row.route, row.max_tran_ns, domains)
        and row.feasible,
        rejections=rejections,
        score=objective(problem, row, refs))


def scored_view(problem: Problem, rows: Iterable[CandidateRow],
                refs: dict[str, float]) -> list[ScoredCandidate]:
    """The one scored view of `rows` under the frozen `refs`: every candidate, its
    outcomes, its optional score, its exact metrics and its place on the front."""
    domains = _domains(problem)
    views = [_score_one(problem, row, refs, domains=domains) for row in rows]
    flags = _front([_triple(v) if v.eligible else None for v in views])
    return [replace(view, pareto=flag) for view, flag in zip(views, flags, strict=True)]


def best_of(views: Sequence[ScoredCandidate]) -> ScoredCandidate | None:
    """The winner of a scored view: the best-scoring candidate eligible to win, with
    the full identity as the stable tiebreaker."""
    ranked = [(v.score, v.identity.key(), v) for v in views
              if v.eligible and v.score is not None]
    return min(ranked, key=lambda item: (item[0], item[1]))[2] if ranked else None


def best_candidate(problem: Problem, rows: Iterable[CandidateRow],
                   refs: dict[str, float]) -> ScoredCandidate | None:
    return best_of(scored_view(problem, rows, refs))


def best_row(problem: Problem, rows: Iterable[CandidateRow],
             refs: dict[str, float]) -> CandidateRow | None:
    """The winning row: the best-scoring candidate that is eligible to win, with
    the full candidate identity as the tiebreaker."""
    winner = best_candidate(problem, rows, refs)
    return None if winner is None else winner.row


def find_view(views: Sequence[ScoredCandidate], row: CandidateRow) -> ScoredCandidate | None:
    """The scored view of `row`, matched on the object first and then on identity."""
    for view in views:
        if view.row is row:
            return view
    identity = row.identity
    return next((v for v in views if v.identity == identity), None)


def limits_vary(rows: Iterable[CandidateRow]) -> bool:
    """Whether the candidates were solved at more than one transition limit."""
    return len({row.max_tran_ns for row in rows}) > 1


# -- the search space ------------------------------------------------------------

def apply(problem: Problem, stack, route: RouteInputs, rules: dict | None = None,
          **changes) -> RouteInputs:
    """Change fields, re-apply the plane/over rules after a layer move, and
    resolve them against the resulting layer.

    `rules` is the raw rule set from `Problem.rules(cfg)`: an explicit lock or
    the config's inherited default, whichever applies. Passing it is what keeps
    a rule such as `top` following the layer instead of freezing the value it
    had for the previous layer. Without it only explicit locks are reapplied."""
    out = replace(route, **changes)
    if "layer" in changes:
        source = problem.locked if rules is None else rules
        for knob in ("below_layer", "above_layer"):
            if knob in source:
                out = replace(out, **{knob: source[knob]})
    return resolve_rules(out, stack)


def _limits(problem: Problem, tech) -> tuple[float, ...]:
    """The limits to try: one when locked, the grid when free, loosest first.

    Loosest first is both cheaper and kinder to the budget: a loose limit usually
    passes at a small N, while a tight one may scan every stage count and then
    report `cannot_meet`, spending the whole allowance on the reference."""
    if problem.limit_is_free:
        return tuple(sorted(problem.grid(tech, "max_tran_ns").values, reverse=True))
    return (problem.max_tran_ns,)


def _nearest_value(values: Sequence, current):
    """The grid value nearest `current`, or `current` itself when it is one.
    Numbers are compared numerically; anything else takes the first value, so
    the choice is deterministic whatever the grid holds."""
    if current in values:
        return current
    if all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in values):
        return min(values, key=lambda v: (abs(v - current), v))
    return values[0]


def start_candidate(problem: Problem, grids: dict[str, Grid], stack, base: RouteInputs,
                    limit: float, rules: dict | None = None) -> CandidateIdentity:
    """The deterministic in-domain starting candidate: the base moved onto the
    nearest value of every free knob.

    A search never starts from a design the user's domain excludes, so a knob
    listed as `[1]` is searched at 1 even when the config's default is faster."""
    changes = {}
    for knob, grid in grids.items():
        if knob == "max_tran_ns":
            limit = _nearest_value(grid.values, limit)
            continue
        current = getattr(base, knob)
        moved = _nearest_value(grid.values, current)
        if moved != current:
            changes[knob] = moved
    route = apply(problem, stack, base, rules=rules, **changes) if changes else base
    return CandidateIdentity(route, limit)


def _candidate(problem: Problem, stack, route: RouteInputs, limit: float,
               changes: dict, rules: dict | None = None) -> CandidateIdentity:
    """One in-domain candidate: `changes` applied to an already resolved route."""
    limit = changes.pop("max_tran_ns", limit)
    return CandidateIdentity(
        apply(problem, stack, route, rules=rules, **changes) if changes else route, limit)


def alternatives(problem: Problem, grids: dict[str, Grid], stack,
                 start: CandidateIdentity,
                 rules: dict | None = None) -> Iterator[CandidateIdentity]:
    """In-domain candidates to try when the reference and the seed wave produced
    nothing feasible.

    The numeric alternatives nearest the start come first, because a reference
    that missed its limit is usually fixed by a wider wire or a looser limit;
    the rest of the domain follows, so a small domain is exhausted rather than
    abandoned."""
    knobs = [k for k in problem.free_knobs if k in grids]
    numeric = [k for k in knobs if k not in CATEGORICAL]

    def current(knob: str):
        return start.max_tran_ns if knob == "max_tran_ns" else getattr(start.route, knob)

    if numeric:
        ordered = {k: sorted(grids[k].values, key=lambda v: (abs(v - current(k)), v))
                   for k in numeric}
        for combo in itertools.product(*(ordered[k] for k in numeric)):
            yield _candidate(problem, stack, start.route, start.max_tran_ns,
                             dict(zip(numeric, combo, strict=True)), rules=rules)
    for combo in itertools.product(*(grids[k].values for k in knobs)):
        yield _candidate(problem, stack, start.route, start.max_tran_ns,
                         dict(zip(knobs, combo, strict=True)), rules=rules)


def seed_candidates(problem: Problem, tech, base: RouteInputs,
                    rules: dict | None = None) -> list[Candidate]:
    """The in-domain start plus a factorial of the free categorical knobs, crossed
    with the limits to try, capped at `seed_max` distinct full identities.

    The cap counts unique identities, limit included. Duplicates are removed
    before slots are allocated; the start is kept when routes are thinned and
    both ends of a thinned limit grid are kept when slots permit."""
    rules = problem.rules(tech.cfg) if rules is None else rules
    all_grids = {k: problem.grid(tech, k) for k in problem.free_knobs}
    start = start_candidate(problem, all_grids, tech.stack, base, problem.max_tran_ns,
                            rules=rules)
    categorical = [(knob, g.values) for knob, g in all_grids.items()
                   if knob in CATEGORICAL]
    route_count = math.prod(len(values) for _, values in categorical)
    limits = list(_limits(problem, tech))

    if route_count * len(limits) > problem.seed_max:
        floor = 2 if problem.seed_max >= 2 else 1
        keep_limits = min(len(limits), max(floor, problem.seed_max // route_count))
        limits = [limits[i] for i in spaced(0, len(limits) - 1, keep_limits)]
    keep_routes = min(route_count, problem.seed_max // len(limits))

    # The start already belongs to the factorial. Keep it first, then sample the
    # remaining routes by their product indices so the cap also bounds construction.
    start_index = 0
    for knob, values in categorical:
        start_index = start_index * len(values) + values.index(getattr(start.route, knob))
    routes = [start.route]
    for position in spaced(0, route_count - 1, keep_routes)[1:]:
        index = position - 1
        if index >= start_index:
            index += 1
        changes = {}
        for knob, values in reversed(categorical):
            index, digit = divmod(index, len(values))
            changes[knob] = values[digit]
        routes.append(apply(problem, tech.stack, start.route, rules=rules, **changes))
    return [CandidateIdentity(route, limit) for limit in limits for route in routes]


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
               steps: dict[str, float], rules: dict | None = None) -> list[Candidate]:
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
                    add((apply(problem, tech.stack, route, rules=rules,
                               **{knob: value}), limit))
        else:
            value = getattr(route, knob)
            step = steps.get(knob)
            if not step:
                continue  # a single-valued knob has nowhere to move
            for delta in (-step, step):
                moved = step_value(grid, value, delta)
                if moved is not None:
                    add((apply(problem, tech.stack, route, rules=rules,
                               **{knob: moved}), limit))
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
    ledger: ProbeLedger
    on_row: Callable[[CandidateRow], None] | None = None
    refs: dict[str, float] = field(default_factory=dict)
    rules: dict[str, str] = field(default_factory=dict)
    evaluated: dict[CandidateIdentity, CandidateRow] = field(default_factory=dict)
    rows: list[CandidateRow] = field(default_factory=list)
    wave: int = 0
    simulated: int = 0
    cached: int = 0
    reference_simulated: int = 0
    reference_cached: int = 0
    executor: ProbeExecutor | None = None
    sigma: float | None = None
    abort_on_failure: bool = False
    abort_token: CancelToken | None = None
    aborted_by: CandidateRow | None = None
    _live_simulated: int = 0
    _live_cached: int = 0

    def __post_init__(self) -> None:
        # With abort_on_failure every solve runs under a child of the user's
        # token: cancelling it stops the run without cancelling the user's own.
        self.abort_token = (CancelToken(self.cancel) if self.abort_on_failure
                            else self.cancel)

    @property
    def tech(self):
        return self.schedule.tech

    @property
    def selection_simulated(self) -> int:
        """New probes spent choosing a design, which is what the budget governs;
        an external reference is paid for outside it."""
        return self.simulated - self.reference_simulated

    def exhausted(self) -> bool:
        # The ledger is the gate; the tally keeps a solve_fn that reports its own
        # probes, and never touches the ledger, inside the budget too. Rows that
        # have streamed in during the open wave count immediately.
        spent = self.selection_simulated + self._live_simulated
        return self.ledger.exhausted or spent >= self.problem.budget_sims

    def cancelled(self) -> bool:
        return self.abort_token is not None and self.abort_token.cancelled

    def wave_run(self, candidates: Iterable[Candidate], label: str, *,
                 reference: bool = False,
                 candidate_limit: int | None = None) -> list[CandidateRow]:
        """Evaluate this wave with one full pool, streaming rows to the observer.

        Candidates start as slots free, so a slow candidate never holds back the
        rest of the wave. Rows are published on completion; the returned list and
        `self.rows` are restored to submission order before the wave barrier, so
        a search decision - and the normalisers it freezes - is deterministic.

        The probe ledger is the hard launch cap. The built-in solver can still
        answer from the cache after the cap is spent, so a wave of alternatives
        keeps its cached candidates; an injected solver that cannot prove it
        respects the ledger is stopped at the cap instead."""
        cache_only = self.solve_fn is solve
        if self.cancelled() or (self.exhausted() and not cache_only):
            return []
        stream = iter(candidates)
        seen: set[Candidate] = set()

        def unseen() -> Iterator[Candidate]:
            for candidate in stream:
                if candidate in self.evaluated or candidate in seen:
                    continue
                seen.add(candidate)
                yield candidate

        fresh = itertools.islice(unseen(), candidate_limit)
        first = next(fresh, None)
        if first is None:
            return []

        def wave_candidates() -> Iterator[Candidate]:
            yield first
            yield from fresh

        def stream_row(row: CandidateRow) -> None:
            self._live_simulated += row.simulated
            self._live_cached += row.cached
            self.evaluated[row.identity] = row
            self.rows.append(row)  # completion order until the barrier
            if self.on_row is not None:
                self.on_row(row)
            if (self.abort_on_failure and row.status == "failed"
                    and self.aborted_by is None
                    and not (self.cancel is not None and self.cancel.cancelled)):
                # The first failing row ends the run: cancel work in flight so
                # the rest of the wave and every later wave stop.
                self.aborted_by = row
                if self.abort_token is not None:
                    self.abort_token.cancel()

        def stop() -> bool:
            if self.cancelled():
                return True
            return not cache_only and self.exhausted()

        self.wave += 1
        base_rows = len(self.rows)
        base_simulated, base_cached = self.simulated, self.cached
        base_reference_simulated = self.reference_simulated
        base_reference_cached = self.reference_cached
        result = run_wave(
            self.schedule, wave_candidates(), cancel=self.abort_token,
            solve_fn=self.solve_fn, wave=self.wave, ledger=self.ledger,
            charge=not reference, on_row=stream_row, stop=stop,
            on_progress=self.progress if self.progress is not None else None,
            executor=self.executor, sigma=self.sigma,
            stop_on_failure=self.abort_on_failure)
        # Restore submission order for the barrier; the streamed prefix is replaced.
        self.rows[base_rows:] = result.rows
        for row in result.rows:
            self.evaluated[row.identity] = row
        self.simulated = base_simulated + result.simulated
        self.cached = base_cached + result.cached
        if reference:
            self.reference_simulated = base_reference_simulated + result.simulated
            self.reference_cached = base_reference_cached + result.cached
        self._live_simulated = self._live_cached = 0
        rows = result.rows
        if not rows:
            return []
        self.fill_refs(rows)
        if self.progress is not None:
            best = best_row(self.problem, rows, self.refs)
            suffix = ""
            if best is not None:
                delay = best.metric("delay")
                delay_text = "" if delay is None else f"{delay * 1e12:.1f} ps "
                suffix = (f", best {delay_text}"
                          f"N={best.n_stages} {best.route.layer} "
                          f"{best.route.family}_{best.route.drive} "
                          f"w={best.route.width_factor:g}")
            message = (f"wave {self.wave} ({label}): {len(rows)} candidates, "
                       f"{result.simulated} new probes, {result.cached} cached{suffix}")
            logger("optimize").info("%s", message)
            self.progress(message)
        if self.on_wave is not None:
            self.on_wave(rows)
        return rows

    def fill_refs(self, rows: list[CandidateRow]) -> None:
        """Fill missing normalisers from completed rows in submission order."""
        for metric in METRICS:
            if self.problem.weights.get(metric, 0.0) <= 0 or metric in self.refs:
                continue
            for row in rows:
                value = row.metric(metric)
                if value is not None and value > 0:
                    self.refs[metric] = value
                    break

    def scored(self) -> list[tuple[float, CandidateRow]]:
        """Every eligible, scored row, best first, with the full identity as the
        stable tiebreaker."""
        out = []
        for row in self.rows:
            if not eligible(self.problem, row):
                continue
            score = objective(self.problem, row, self.refs)
            if score is not None:
                out.append((score, row))
        return sorted(out, key=lambda item: (item[0], item[1].identity.key()))

    def improves(self, candidate: CandidateRow, incumbent: CandidateRow | None) -> bool:
        """Whether `candidate` is a move worth taking: eligible, scored, and better
        than the incumbent by more than the search tolerance."""
        if not eligible(self.problem, candidate):
            return False
        score = objective(self.problem, candidate, self.refs)
        if score is None:
            return False
        if incumbent is None:
            return True
        current = objective(self.problem, incumbent, self.refs)
        return current is None or score < current * (1.0 - self.problem.tol)

    def domain_exhausted(self) -> bool:
        """Whether every candidate in the domain has a conclusive outcome."""
        values = {knob: frozenset(grid.values) for knob, grid in self.grids.items()}
        size = math.prod(len(choices) for choices in values.values())
        seen = sum(1 for candidate, row in self.evaluated.items()
                   if row.status in ("met", "cannot_meet", "skipped")
                   and all((candidate.max_tran_ns if knob == "max_tran_ns"
                            else getattr(candidate.route, knob)) in choices
                           for knob, choices in values.items()))
        return seen >= size


def _expand(run: _Run, incumbent: CandidateRow, previous: CandidateRow,
            steps: dict[str, float]) -> CandidateRow:
    """Continue a numeric move that improved, up to four more steps in the same
    direction. The limit is one of those numerics when it is free."""
    changed = [k for k in run.problem.free_knobs
               if k in run.grids and (k in NUMERIC or k == "max_tran_ns")]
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
                            rules=run.rules, **{knob: moved}), incumbent.max_tran_ns)]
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
                       steps, rules=run.rules), "neighbour")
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
           on_row: Callable[[CandidateRow], None] | None = None,
           refs: dict[str, float] | None = None,
           ledger: ProbeLedger | None = None,
           executor: ProbeExecutor | None = None,
           sigma: float | None = None) -> OptimizeResult:
    """Run the search, selecting the study's executor and closing what it created.

    Only Optimize calls this, so an LSF executor configured for the study never
    reaches a standalone Solve.
    """
    owned = executor is None
    selected = study_executor(schedule.tech) if owned else executor
    try:
        return _search(schedule, problem, cancel=cancel, progress=progress,
                       solve_fn=solve_fn, on_wave=on_wave, on_row=on_row, refs=refs,
                       ledger=ledger, executor=selected, sigma=sigma)
    finally:
        if owned and selected is not None:
            selected.close()


def _search(schedule: Schedule, problem: Problem, *,
            cancel: CancelToken | None = None,
            progress: Callable[[str], None] | None = None,
            solve_fn=solve,
            on_wave: Callable[[list[CandidateRow]], None] | None = None,
            on_row: Callable[[CandidateRow], None] | None = None,
            refs: dict[str, float] | None = None,
            ledger: ProbeLedger | None = None,
            executor: ProbeExecutor | None = None,
            sigma: float | None = None) -> OptimizeResult:
    tech = schedule.tech
    grids = {knob: problem.grid(tech, knob) for knob in problem.free_knobs}
    # One run-scoped ledger charges every probe when it is admitted and shares a launch
    # between concurrent requests for the same key. An external reference is paid for
    # outside the selection budget, so its wave does not charge the cap.
    ledger = ledger if ledger is not None else ProbeLedger(cap=problem.budget_sims)
    rules = problem.rules(tech.cfg)
    run = _Run(schedule, problem, grids, cancel, progress, solve_fn, on_wave, ledger,
               on_row, refs if refs is not None else {}, rules, executor=executor,
               sigma=sigma,
               abort_on_failure=bool(getattr(tech.cfg, "abort_on_failure", False)))
    base = problem.base_route(tech.cfg, tech.catalog, tech.stack)
    start = start_candidate(problem, grids, tech.stack, base, problem.max_tran_ns,
                            rules=rules)
    reference = CandidateIdentity(base, problem.max_tran_ns)
    # A design the user's domain excludes is an external reference: it is solved
    # to normalise the scores, it is paid for outside the selection budget, and it
    # is never eligible to win.
    external = not in_domain(problem, reference.route, reference.max_tran_ns)
    run.wave_run([reference], "reference", reference=external)

    seed = seed_candidates(problem, tech, base, rules=rules)
    logger("optimize").info(
        "search: %d free knob(s), %d seed candidates, budget %d new probes, %d in flight",
        len(problem.free_knobs), len(seed), problem.budget_sims, schedule.jobs)
    run.wave_run(seed, "seed")
    if not run.scored():
        # Nothing feasible yet, which is what an infeasible reference leaves
        # behind: sample a bounded wave of alternatives.
        run.wave_run(alternatives(problem, grids, tech.stack, start, rules=rules),
                     "alternative", candidate_limit=max(problem.seed_max, problem.budget_sims))

    # Rank every eligible scored row, so the search starts from the best design
    # the waves so far found, and restart from a distinct candidate identity.
    steps = initial_steps(problem, tech)
    tried: set[CandidateIdentity] = set()
    for _score, first in run.scored():
        if len(tried) >= problem.restarts:
            break
        if first.identity in tried:
            continue
        tried.add(first.identity)
        _descend(run, first, dict(steps))
        if run.exhausted() or run.cancelled():
            break

    # The winner is the best eligible row that was actually evaluated, whether or
    # not the tolerance was large enough to call it a move.
    best = best_row(problem, run.rows, run.refs)
    if cancel is not None and cancel.cancelled:
        stopped = "cancelled"  # the user's own cancel beats an abort
    elif run.aborted_by is not None:
        stopped = "aborted"
    elif best is None:
        stopped = "infeasible" if run.domain_exhausted() else "no_feasible"
    elif run.exhausted():
        stopped = "budget"
    else:
        stopped = "converged"
    # Only met rows are plotted or shown under the default filter, so say how many
    # of the evaluated candidates were rejected, and why the search ended.
    met = sum(1 for row in run.rows if row.feasible)
    logger("optimize").info(
        "search done: %s after %d waves, %d candidates (%d met, %d rejected), "
        "%d new probes, %d cached", stopped, run.wave, len(run.rows), met,
        len(run.rows) - met, run.simulated, run.cached)
    return OptimizeResult(run.rows, best, run.refs, run.wave, run.simulated, run.cached,
                          stopped, reference_simulated=run.reference_simulated,
                          reference_cached=run.reference_cached,
                          aborted_by=run.aborted_by)
