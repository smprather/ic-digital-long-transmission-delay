"""Simulation-only route optimizer: batched candidate waves and a pattern search."""

import contextvars
import itertools
import math
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field, fields, replace
from typing import NamedTuple

from longhaul import outputs
from longhaul.errors import (
    Cancelled,
    ConfigError,
    PlanError,
    RouteError,
    SimulationFailed,
)
from longhaul.execution import (
    ProbeExecutor,
    farm_max_jobs,
    simulation_client,
    simulation_slots,
    run_executor,
)
from longhaul.grid import spaced
from longhaul.logging_setup import logger
from longhaul.model import PLANE_SCALES, RouteInputs, track_geometry, validate_route
from longhaul.ngspice import CancelToken
from longhaul.optimize_spec import (
    CATEGORICAL,
    METRICS,
    NUMERIC,
    Grid,
    KnobRange,
    Problem,
    WeightChange,
    resolve_rules,
)
from longhaul.probe import ProbeLedger
from longhaul.solve import SolveResult, solve

METRIC_OUTPUT = {"delay": "delay_late_s", "window": "window_s",
                 "energy": "energy_cycle_j", "area": "area_um2",
                 "um_per_bit": "um_per_bit", "worst_tran": "worst_tran_s",
                 "ir_drop": "ir_drop_pct", "tracks_per_bit": "tracks_per_bit"}
# The one unit every view, plot and export shows a metric in, and the scale that
# takes an exact SI value to it.
METRIC_UNITS = {"delay": ("ps", 1e12), "window": ("ps", 1e12),
                "energy": ("pJ", 1e12), "area": ("um2", 1.0),
                "um_per_bit": ("um/bit", 1.0), "worst_tran": ("ps", 1e12),
                "ir_drop": ("%", 1.0), "tracks_per_bit": ("tracks/bit", 1.0)}


def active_metrics(weights: dict[str, float],
                   expression: str | None = None) -> tuple[str, ...]:
    """The metrics in force for scoring and Pareto: expression vars or positive weights."""
    if expression is not None:
        from longhaul.cost_expr import compile_expression

        return compile_expression(expression).metrics
    return tuple(metric for metric in METRICS if weights.get(metric, 0.0) > 0)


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
    um_per_bit: float | None = None
    tracks_per_bit: int | None = None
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
    finish_order: int = field(default=0, compare=False)  # completion sequence in the raw journal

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
    slot_seconds: float = 0.0
    capacity_seconds: float = 0.0
    capacity: int = 0

    @property
    def slot_use_pct(self) -> float | None:
        """Average running simulations as a percentage of the simulation slots."""
        if self.capacity_seconds <= 0:
            return None
        return 100.0 * self.slot_seconds / self.capacity_seconds


@dataclass(frozen=True)
class OptimizeResult:
    rows: list[CandidateRow]
    best: CandidateRow | None
    refs: dict[str, float]
    waves: int
    simulated: int  # every new probe of the run
    cached: int
    # "exhausted", "time_limit", "cancelled", "aborted", "no_feasible" or "infeasible"
    stopped: str
    aborted_by: CandidateRow | None = None  # the failing row that ended an aborting run
    elapsed_s: float = 0.0  # run wall seconds
    slot_seconds: float = 0.0  # integral of running simulations over the run
    capacity_seconds: float = 0.0  # integral of simulation slots over the run
    weights: dict[str, float] | None = None  # weights in force at the end
    weight_changes: tuple[WeightChange, ...] = ()
    expression: str | None = None  # cost expression in force at the end, if any

    @property
    def slot_use_pct(self) -> float | None:
        """Average running simulations as a percentage of the simulation slots."""
        if self.capacity_seconds <= 0:
            return None
        return 100.0 * self.slot_seconds / self.capacity_seconds


def fresh_point(row: CandidateRow) -> bool:
    """Whether a candidate point launched at least one fresh simulation."""
    return row.simulated > 0


def cached_point(row: CandidateRow) -> bool:
    """Whether a point was served wholly from cached probes (not fresh or skipped)."""
    return row.simulated == 0 and row.cached > 0


def point_counts(rows: Sequence[CandidateRow]) -> tuple[int, int, int]:
    """(solved, cached, fresh) point counts for a run's candidate rows."""
    cached = sum(1 for row in rows if cached_point(row))
    fresh = sum(1 for row in rows if fresh_point(row))
    return len(rows), cached, fresh


def default_candidate_jobs(tech) -> int:
    """Candidate concurrency when an optimization has no explicit jobs setting."""
    return max(1, farm_max_jobs(tech) or getattr(tech.cfg, "local_max_jobs", 0)
               or getattr(tech, "workers", 1) // 2)


def _wave_slots(tech, executor=None) -> int:
    """The simulation slots a wave may share across its candidates."""
    return simulation_slots(tech, executor)


class Schedule:
    """One candidate pool for a run. The pool bounds candidates in flight and
    the wave splits its slots between them (`batch = slots // wave prefix`)."""

    def __init__(self, tech, jobs: int | None = None):
        self.tech = tech
        self.jobs = default_candidate_jobs(tech) if jobs is None else max(1, jobs)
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
         max_tran_ns: float, stack=None) -> CandidateRow:
    if result.geometry is None and stack is not None:
        # Fake solvers may return a minimal SolveResult without geometry; the
        # route and stack still define track geometry (space, um_per_bit).
        try:
            geometry = track_geometry(stack, route)
        except Exception:  # noqa: BLE001 - synthetic test stacks may lack LEF data
            geometry = None
        if geometry is not None:
            result = replace(result, geometry=geometry)
    return CandidateRow(
        route=route, status=result.status, max_tran_ns=max_tran_ns, wave=wave,
        seconds=result.seconds,
        n_stages=result.n_stages,
        space_um=_derive(result, "space_um"),
        track_pitch_um=_derive(result, "track_pitch_um"),
        um_per_bit=_derive(result, "um_per_bit"),
        tracks_per_bit=_derive(result, "tracks_per_bit"),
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
             ledger: ProbeLedger | None = None,
             on_row: Callable[[CandidateRow], None] | None = None,
             stop: Callable[[], bool] | None = None,
             on_progress: Callable[[str], None] | None = None,
             executor: ProbeExecutor | None = None,
             sigma: float | None = None,
             stop_on_failure: bool = False,
             on_flight: Callable[[int], None] | None = None,
             on_fill: Callable[[int], None] | None = None,
             on_launch: Callable[[], None] | None = None,
             clock: Callable[[], float] | None = None) -> WaveResult:
    """Evaluate a wave of candidates with a full pool of `schedule.jobs`.

    A finished candidate frees its slot for the next one, and `on_row` receives
    each row the moment it settles, in completion order. The returned rows keep
    submission order, so a search decision sees a deterministic wave. `stop` is
    polled after every completion (a wave-level cutoff), and no further
    candidates start once it is true."""
    tech = schedule.tech
    clock_fn = time.monotonic if clock is None else clock
    start = clock_fn()
    scope = ledger.scope() if ledger is not None else None
    by_index: dict[int, CandidateRow] = {}
    pending: dict[Future[SolveResult], tuple[int, RouteInputs, float]] = {}
    stream = iter(candidates)
    slots = simulation_slots(tech, executor)
    capacity = max(1, int(slots))
    concurrency = max(1, min(schedule.jobs, capacity))
    # Inspect at most the candidates that can run together so the batch share
    # is known before any solve starts; a lazy generator still streams normally.
    prefix = tuple(itertools.islice(stream, concurrency))
    stream = itertools.chain(prefix, stream)
    batch = max(1, capacity // max(1, len(prefix)))
    index = 0
    ended = False
    simulated = cached = 0
    last_notified = 0
    # Slot use is the time integral of running simulations over the integral
    # of the simulation slots this wave may use.
    sim_client = simulation_client(tech)
    sim_lock = threading.Lock()
    sim_active = 0
    sim_last = start
    sim_integral = 0.0
    if sim_client is not None and hasattr(sim_client, "active_simulations"):
        sim_active = int(sim_client.active_simulations())

    def simulation_changed(count: int) -> None:
        nonlocal sim_active, sim_last, sim_integral
        now = clock_fn()
        with sim_lock:
            dt = max(0.0, now - sim_last)
            sim_integral += sim_active * dt
            sim_last = now
            sim_active = int(count)

    if sim_client is not None and hasattr(sim_client, "add_listener"):
        sim_client.add_listener(simulation_changed)

    def report_flight() -> None:
        """Tell the observer when the pending point count changed."""
        nonlocal last_notified
        count = len(pending)
        if count == last_notified:
            return
        last_notified = count
        if on_flight is not None and not (cancel is not None and cancel.cancelled):
            on_flight(count)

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
        while len(pending) < concurrency and not ended:
            if should_stop():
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
            if on_launch is not None:
                on_launch()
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

    def notify_fill() -> None:
        if on_fill is not None:
            on_fill(len(pending))

    fill()
    report_flight()
    notify_fill()
    while pending:
        done, _ = wait(tuple(pending), return_when=FIRST_COMPLETED, timeout=0.05)
        if not done:
            should_stop()
            continue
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
                row = _row(route, result, wave, limit,
                           stack=getattr(tech, "stack", None))
                simulated += result.simulated
                cached += result.cached
            store(i, row)
            report_flight()
        fill()
        report_flight()
        notify_fill()
    rows = [by_index[i] for i in sorted(by_index)]
    if scope is not None:
        # What the wave started, counted at admission: a probe that failed still
        # launched, and one that raised out of its solve is not lost. A solve_fn
        # that never touches the ledger can only report what it started itself.
        simulated = max(scope.launched, simulated)
        cached = max(scope.hits, cached)
    end = clock_fn()
    if sim_client is not None and hasattr(sim_client, "remove_listener"):
        sim_client.remove_listener(simulation_changed)
    with sim_lock:
        sim_integral += sim_active * max(0.0, end - sim_last)
        sim_last = end
    elapsed = max(0.0, end - start)
    return WaveResult(rows, simulated, cached, elapsed,
                      slot_seconds=sim_integral,
                      capacity_seconds=capacity * elapsed,
                      capacity=capacity)


# -- scoring ---------------------------------------------------------------------

def references(problem: Problem, row: CandidateRow | None, *,
               all_metrics: bool = False) -> dict[str, float]:
    """The normaliser of each weighted metric, from one reference row.

    With all_metrics, every metric that has a positive value on the row is kept
    (the normalisers stay frozen if live objective weights later activate a
    metric that started at weight 0).
    """
    out = {}
    if row is None:
        return out
    needed: set[str] | None = None
    if not all_metrics and problem.expression is not None:
        from longhaul.cost_expr import compile_expression

        needed = set(compile_expression(problem.expression).ref_metrics)
    for metric in METRICS:
        if not all_metrics:
            if needed is not None:
                if metric not in needed:
                    continue
            elif problem.weights.get(metric, 0.0) <= 0:
                continue
        value = row.metric(metric)
        if value is not None and value > 0:
            out[metric] = value
    return out


class LiveWeights:
    """Thread-safe live objective (weights or cost expression) with debounced recording.

    `apply` / `apply_expression` switches immediately (the GUI table reflows at
    once) but a change is recorded only when the next solve point is actually
    launched: `note_launch` stamps the pending objective at the number of points
    already launched.  Applying twice before that launch records only the
    latest change; applying the already-recorded objective back before a launch
    records nothing.
    """

    def __init__(self, weights: dict[str, float], *,
                 scheduled: Sequence[WeightChange] = (),
                 expression: str | None = None) -> None:
        self._lock = threading.Lock()
        if expression is not None:
            from longhaul.cost_expr import compile_expression

            self._expression: str | None = compile_expression(expression).source
            self._weights = {metric: 0.0 for metric in METRICS}
        else:
            self._expression = None
            self._weights = self._normalize(weights)
        self._pending: tuple[dict[str, float], str | None] | None = None
        self._last_recorded: tuple[dict[str, float], str | None] = (
            dict(self._weights), self._expression)
        self._recorded: list[WeightChange] = []
        self._scheduled = list(scheduled)
        self._launched = 0
        self._version = 0
        self._listeners: list[Callable[[WeightChange], None]] = []

    @staticmethod
    def _normalize(weights: dict[str, float]) -> dict[str, float]:
        out: dict[str, float] = {}
        for metric in METRICS:
            value = weights.get(metric, 0.0)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise PlanError(f"objective.{metric} must be a number")
            value = float(value)
            if not math.isfinite(value):
                raise PlanError(f"objective.{metric} must be finite")
            if value < 0:
                raise PlanError("objective: weights must be at least 0 and not all 0")
            out[metric] = value
        if not any(value > 0 for value in out.values()):
            raise PlanError("objective: weights must be at least 0 and not all 0")
        return out

    @property
    def version(self) -> int:
        with self._lock:
            return self._version

    @property
    def launched(self) -> int:
        with self._lock:
            return self._launched

    def weights(self) -> dict[str, float]:
        with self._lock:
            return dict(self._weights)

    def expression(self) -> str | None:
        with self._lock:
            return self._expression

    @property
    def recorded_weights(self) -> dict[str, float]:
        """The weights in force for the last recorded change (final for replay)."""
        with self._lock:
            return dict(self._last_recorded[0])

    @property
    def recorded_expression(self) -> str | None:
        """The expression in force for the last recorded change, if any."""
        with self._lock:
            return self._last_recorded[1]

    @property
    def changes(self) -> tuple[WeightChange, ...]:
        with self._lock:
            return tuple(self._recorded)

    def add_listener(self, callback: Callable[[WeightChange], None]) -> None:
        with self._lock:
            if callback not in self._listeners:
                self._listeners.append(callback)

    def remove_listener(self, callback: Callable[[WeightChange], None]) -> None:
        with self._lock:
            if callback in self._listeners:
                self._listeners.remove(callback)

    def apply(self, weights: dict[str, float]) -> bool:
        """Apply new weights now; the record waits for the next launch."""
        new = self._normalize(weights)
        with self._lock:
            if self._expression is None and new == self._weights:
                return False
            self._expression = None
            self._weights = new
            self._pending = (dict(new), None)
            self._version += 1
            return True

    def apply_expression(self, expression: str) -> bool:
        """Apply a new cost expression now; the record waits for the next launch."""
        from longhaul.cost_expr import compile_expression

        source = compile_expression(expression).source
        with self._lock:
            if self._expression == source:
                return False
            self._expression = source
            self._weights = {metric: 0.0 for metric in METRICS}
            self._pending = (dict(self._weights), source)
            self._version += 1
            return True

    def note_launch(self) -> WeightChange | None:
        """Count one launched solve and record a pending change if needed."""
        recorded: list[WeightChange] = []
        listeners: list[Callable[[WeightChange], None]]
        with self._lock:
            while (self._scheduled
                   and self._launched >= self._scheduled[0].after_points):
                planned = self._scheduled.pop(0)
                if planned.expression is not None:
                    from longhaul.cost_expr import compile_expression

                    expr = compile_expression(planned.expression).source
                    weights = {metric: 0.0 for metric in METRICS}
                else:
                    expr = None
                    weights = self._normalize(planned.weights)
                change = WeightChange(planned.after_points, weights, expression=expr)
                self._weights = weights
                self._expression = expr
                self._version += 1
                self._last_recorded = (dict(weights), expr)
                self._pending = None
                self._recorded.append(change)
                recorded.append(change)
            if self._pending is not None:
                pending = self._pending
                self._pending = None
                if pending != self._last_recorded:
                    change = WeightChange(
                        self._launched, pending[0], expression=pending[1])
                    self._recorded.append(change)
                    self._last_recorded = (dict(pending[0]), pending[1])
                    recorded.append(change)
            self._launched += 1
            listeners = list(self._listeners)
        for change in recorded:
            if change.expression is not None:
                logger("optimize").info(
                    "weights changed at point %d: expression=%s",
                    change.after_points, change.expression)
            else:
                logger("optimize").info(
                    "weights changed at point %d: %s", change.after_points,
                    ", ".join(f"{metric}={change.weights[metric]:g}"
                              for metric in METRICS))
            for callback in listeners:
                callback(change)
        return recorded[-1] if recorded else None


def objective(problem: Problem, row: CandidateRow,
              refs: dict[str, float]) -> float | None:
    """The objective score (weighted sum or custom expression); None when the row
    is infeasible, missing a required metric/ref, or non-finite."""
    if not row.feasible:
        return None
    if problem.expression is not None:
        from longhaul.cost_expr import compile_expression

        compiled = compile_expression(problem.expression)
        env: dict[str, float] = {}
        for metric in compiled.metrics:
            value = row.metric(metric)
            if value is None:
                return None
            _unit, scale = METRIC_UNITS[metric]
            env[metric] = float(value) * scale
        for metric in compiled.ref_metrics:
            ref = refs.get(metric)
            if ref is None or ref <= 0:
                return None
            _unit, scale = METRIC_UNITS[metric]
            env[f"{metric}_ref"] = float(ref) * scale
        return compiled.eval_scalar(env)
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


def _triple(item, metrics: Sequence[str] = METRICS) -> tuple | None:
    """The exact metric tuple the front is compared over, or None when any
    requested metric is missing."""
    values = [item.metric(metric) for metric in metrics]
    if not values or any(v is None for v in values):
        return None
    return tuple(values)


def pareto(rows: Sequence[CandidateRow],
           metrics: Sequence[str] | None = None) -> list[bool]:
    """Mark the non-dominated rows over `metrics` (all METRICS if omitted). A row
    that did not meet its transition limit is never on the front; a row missing
    any compared metric is left off it."""
    chosen = METRICS if metrics is None else tuple(metrics)
    return _front([_triple(r, chosen) if r.feasible else None for r in rows])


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
    def track_pitch_um(self) -> float | None:
        return self.row.track_pitch_um

    @property
    def um_per_bit(self) -> float | None:
        return self.row.um_per_bit

    @property
    def tracks_per_bit(self) -> int | None:
        return self.row.tracks_per_bit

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
    front_metrics = active_metrics(problem.weights, problem.expression)
    flags = _front([_triple(v, front_metrics) if v.eligible else None for v in views])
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
    # Shielded candidates retain only the victim period. Reapply the study's
    # switching pattern when a search step moves back to an unshielded bus.
    if route.shielded and changes.get("shielded") is False:
        changes["sides"] = problem.sides
    out = replace(route, **changes)
    source = problem.locked if rules is None else rules
    if "layer" in changes:
        for knob in ("below_layer", "above_layer"):
            if knob in source:
                out = replace(out, **{knob: source[knob]})
    if changes.keys() & {"layer", "below_layer", "above_layer"}:
        # The route before the move may have had no plane, and so no scale.
        out = replace(out, **{knob: source[knob] for knob in PLANE_SCALES
                              if knob in source and knob not in changes
                              and knob not in problem.free})
    return resolve_rules(out, stack)


def _limits(problem: Problem, tech) -> tuple[float, ...]:
    """The limits to try: one when locked, the grid when free, loosest first.

    Loosest first is both cheaper and kinder to the machine: a loose limit usually
    passes at a small N, while a tight one may scan every stage count and then
    report `cannot_meet`."""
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


def _domain_candidates(problem: Problem, grids: dict[str, Grid], tech,
                      start: CandidateIdentity, rules: dict | None = None,
                      ) -> Iterator[CandidateIdentity]:
    """Every in-domain candidate, in deterministic grid order.

    Used to restart from new unevaluated starts until the whole domain has been
    evaluated. The iterator is lazy, so a large domain costs nothing until the
    search walks it."""
    knobs = list(problem.free_knobs)
    combos = itertools.product(*(grids[k].values for k in knobs))
    for combo in combos:
        limit = start.max_tran_ns
        changes = {}
        for knob, value in zip(knobs, combo, strict=True):
            if knob == "max_tran_ns":
                limit = value
            else:
                changes[knob] = value
        yield _candidate(problem, tech.stack, start.route, limit, changes,
                         rules=rules)


# -- the run ---------------------------------------------------------------------


def _sync_live_weights(run) -> bool:
    """Call run.sync_weights when present (synthetic test runs may omit it)."""
    sync = getattr(run, "sync_weights", None)
    return bool(sync()) if callable(sync) else False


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
    executor: ProbeExecutor | None = None
    sigma: float | None = None
    abort_on_failure: bool = False
    abort_token: CancelToken | None = None
    aborted_by: CandidateRow | None = None
    reference_identity: CandidateIdentity | None = None
    deadline: float | None = None
    clock: Callable[[], float] = time.monotonic
    run_token: CancelToken | None = None
    on_flight: Callable[[int], None] | None = None
    on_fill: Callable[[int], None] | None = None
    weights_ctl: LiveWeights | None = None
    live_weights: bool = False
    weights_version: int = 0
    weight_restart: bool = False
    started_at: float = 0.0
    slot_seconds: float = 0.0
    capacity_seconds: float = 0.0

    def __post_init__(self) -> None:
        # With abort_on_failure every solve runs under a child of the user's
        # token: cancelling it stops the run without cancelling the user's own.
        self.abort_token = (CancelToken(self.cancel) if self.abort_on_failure
                            else self.cancel)
        # A time limit cancels only this run token: user cancel and abort keep
        # their own statuses.
        self.run_token = CancelToken(self.abort_token) if self.abort_token is not None else CancelToken()

    @property
    def tech(self):
        return self.schedule.tech

    def cancelled(self) -> bool:
        return self.abort_token is not None and self.abort_token.cancelled

    def timed_out(self) -> bool:
        return self.deadline is not None and self.clock() >= self.deadline

    def stop_requested(self) -> bool:
        """Whether the run should stop now, cancelling in-flight work on a limit."""
        if self.timed_out() and self.run_token is not None and not self.run_token.cancelled:
            self.run_token.cancel()
        return self.cancelled() or self.timed_out()

    def on_launch(self) -> None:
        if self.weights_ctl is not None:
            self.weights_ctl.note_launch()

    def weights_changed(self) -> bool:
        return (self.weights_ctl is not None
                and self.weights_ctl.version != self.weights_version)

    def sync_weights(self) -> bool:
        """Pick up a live weight change; True when the weights moved."""
        if self.weights_ctl is None:
            return False
        version = self.weights_ctl.version
        if version == self.weights_version:
            return False
        self.weights_version = version
        weights = self.weights_ctl.weights()
        expression = self.weights_ctl.expression()
        if weights != self.problem.weights or expression != self.problem.expression:
            self.problem = replace(self.problem, weights=weights, expression=expression)
        return True

    def wave_run(self, candidates: Iterable[Candidate], label: str, *,
                 candidate_limit: int | None = None) -> list[CandidateRow]:
        """Evaluate this wave with one full pool, streaming rows to the observer.

        Candidates start as slots free, so a slow candidate never holds back the
        rest of the wave. Rows are published on completion; the returned list and
        `self.rows` are restored to submission order before the wave barrier, so
        a search decision - and the normalisers it freezes - is deterministic."""
        if self.stop_requested():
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
            if row.status == "cancelled":
                return  # in-flight work at a cancel/time limit is not a result
            self.evaluated[row.identity] = row
            self.rows.append(row)  # completion order until the barrier
            if self.reference_identity is not None and row.identity == self.reference_identity:
                # The reference is the first seed-wave candidate: its positive
                # normalisers are final even before the ordered wave barrier,
                # so seed rows that complete after it can score while running.
                for metric, value in references(
                        self.problem, row,
                        all_metrics=self.live_weights).items():
                    self.refs.setdefault(metric, value)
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
            return self.stop_requested()

        self.wave += 1
        base_rows = len(self.rows)
        base_simulated, base_cached = self.simulated, self.cached
        result = run_wave(
            self.schedule, wave_candidates(), cancel=self.run_token,
            solve_fn=self.solve_fn, wave=self.wave, ledger=self.ledger,
            on_row=stream_row, stop=stop,
            on_progress=self.progress if self.progress is not None else None,
            executor=self.executor, sigma=self.sigma,
            stop_on_failure=self.abort_on_failure,
            on_flight=self.on_flight, on_fill=self.on_fill,
            on_launch=self.on_launch, clock=self.clock)
        rows = [row for row in result.rows if row.status != "cancelled"]
        # Restore submission order for the barrier; the streamed prefix is replaced.
        self.rows[base_rows:] = rows
        for row in rows:
            self.evaluated[row.identity] = row
        self.simulated = base_simulated + result.simulated
        self.cached = base_cached + result.cached
        self.slot_seconds += result.slot_seconds
        self.capacity_seconds += result.capacity_seconds
        if not rows:
            return []
        self.fill_refs(rows)
        slot_pct = result.slot_use_pct
        slot_pct = 0.0 if slot_pct is None else slot_pct
        points_word = "point" if len(rows) == 1 else "points"
        message = (f"wave {self.wave} ({label}): {len(rows)} {points_word}, "
                   f"slots {slot_pct:.0f}% busy of {result.capacity}, "
                   f"{result.seconds:.1f} s")
        logger("optimize").info("%s", message)
        if self.progress is not None:
            self.progress(message)
        if self.on_wave is not None:
            self.on_wave(rows)
        return rows

    def fill_refs(self, rows: list[CandidateRow]) -> None:
        """Fill missing normalisers from completed rows in submission order."""
        for metric in METRICS:
            if (not self.live_weights
                    and self.problem.weights.get(metric, 0.0) <= 0):
                continue
            if metric in self.refs:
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
        than the incumbent."""
        if not eligible(self.problem, candidate):
            return False
        score = objective(self.problem, candidate, self.refs)
        if score is None:
            return False
        if incumbent is None:
            return True
        current = objective(self.problem, incumbent, self.refs)
        return current is None or score < current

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
    direction. The limit is one of those numerics when it is free.

    A live weight change stops the move and marks weight_restart on the run."""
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
        if run.stop_requested():
            break
        if _sync_live_weights(run):
            run.weight_restart = True
            return incumbent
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
        if _sync_live_weights(run):
            run.weight_restart = True
            return incumbent
        better = best_row(run.problem, rows, run.refs)
        if better is None or not run.improves(better, incumbent):
            break
        incumbent = better
    return incumbent


def _descend(run: _Run, incumbent: CandidateRow,
             steps: dict[str, float]) -> CandidateRow:
    """Pattern search: neighbourhood waves, expansion on a numeric move, coarsening.

    A live weight change stops the descent and marks weight_restart on the run;
    the caller rescales all rows, takes the new best as incumbent and calls this
    again. Already-evaluated neighbours are included for free, never re-solved."""
    while not run.stop_requested():
        if _sync_live_weights(run):
            run.weight_restart = True
            return incumbent
        neighbours_now = neighbours(
            run.problem, run.tech, (incumbent.route, incumbent.max_tran_ns),
            steps, rules=run.rules)
        fresh = [candidate for candidate in neighbours_now
                 if candidate not in run.evaluated]
        rows = run.wave_run(fresh, "neighbour")
        changed = _sync_live_weights(run)
        existing = [run.evaluated[candidate] for candidate in neighbours_now
                    if candidate in run.evaluated]
        if changed:
            run.weight_restart = True
            return incumbent
        candidate = best_row(run.problem, rows + existing, run.refs)
        if candidate is not None and run.improves(candidate, incumbent):
            previous, incumbent = incumbent, candidate
            incumbent = _expand(run, incumbent, previous, steps)
            if getattr(run, "weight_restart", False):
                return incumbent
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
           sigma: float | None = None,
           clock: Callable[[], float] | None = None,
           on_flight: Callable[[int], None] | None = None,
           on_simulations: Callable[[int], None] | None = None,
           live_weights: LiveWeights | None = None,
           _batch_variant: str = "async",
           _on_fill: Callable[[int], None] | None = None) -> OptimizeResult:
    """Run the search, selecting the run's executor and closing what it created.

    Solve, Sweep, Optimize and calibrate all select the configured executor;
    when LSF is enabled this search and its probes share the run's farm path.
    """
    owned = executor is None
    selected = run_executor(schedule.tech) if owned else executor
    sim_client = simulation_client(schedule.tech)
    listening = (on_simulations is not None and sim_client is not None
                 and hasattr(sim_client, "add_listener"))
    if listening:
        sim_client.add_listener(on_simulations)
    try:
        return _search(schedule, problem, cancel=cancel, progress=progress,
                       solve_fn=solve_fn, on_wave=on_wave, on_row=on_row, refs=refs,
                       ledger=ledger, executor=selected, sigma=sigma, clock=clock,
                       on_flight=on_flight, live_weights=live_weights,
                       _batch_variant=_batch_variant, _on_fill=_on_fill)
    finally:
        if listening:
            sim_client.remove_listener(on_simulations)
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
            sigma: float | None = None,
            clock: Callable[[], float] | None = None,
            on_flight: Callable[[int], None] | None = None,
            live_weights: LiveWeights | None = None,
            _batch_variant: str = "async",
            _on_fill: Callable[[int], None] | None = None) -> OptimizeResult:
    tech = schedule.tech
    clock_fn = time.monotonic if clock is None else clock
    started_at = clock_fn()
    deadline = (started_at + problem.max_minutes * 60.0
                if problem.max_minutes is not None else None)
    grids = {knob: problem.grid(tech, knob) for knob in problem.free_knobs}
    # One run-scoped ledger shares a launch between concurrent requests for the
    # same key and counts what the run started.
    ledger = ledger if ledger is not None else ProbeLedger()
    rules = problem.rules(tech.cfg)
    if live_weights is None:
        weights_ctl = LiveWeights(problem.weights,
                                  scheduled=problem.weight_changes,
                                  expression=problem.expression)
    else:
        weights_ctl = live_weights
    live_enabled = live_weights is not None or bool(problem.weight_changes)
    run = _Run(schedule, problem, grids, cancel, progress, solve_fn, on_wave, ledger,
               on_row, refs if refs is not None else {}, rules, executor=executor,
               sigma=sigma,
               abort_on_failure=bool(getattr(tech.cfg, "abort_on_failure", False)),
               deadline=deadline, clock=clock_fn, on_flight=on_flight,
               started_at=started_at, on_fill=_on_fill, weights_ctl=weights_ctl,
               live_weights=live_enabled, weights_version=weights_ctl.version)
    base = problem.base_route(tech.cfg, tech.catalog, tech.stack)
    start = start_candidate(problem, grids, tech.stack, base, problem.max_tran_ns,
                            rules=rules)
    reference = CandidateIdentity(base, problem.max_tran_ns)
    run.reference_identity = reference
    # The design the user's domain excludes is an external reference: it is
    # solved first in the seed wave to normalise the scores and is never
    # eligible to win. The wave barrier keeps the seed rows' scores and every
    # search decision ordered by submission, not worker completion.
    if problem.search == "batch":
        from longhaul.batch_search import run_batch_search

        logger("optimize").info(
            "search: %d free knob(s), batch trust-region, %d in flight",
            len(problem.free_knobs), schedule.jobs)
        run_batch_search(run, problem, tech, grids, start, reference, rules,
                         variant=_batch_variant)
    else:
        seed = seed_candidates(problem, tech, base, rules=rules)
        logger("optimize").info(
            "search: %d free knob(s), %d seed candidates, %d in flight",
            len(problem.free_knobs), len(seed), schedule.jobs)
        run.wave_run(itertools.chain((reference,), seed), "seed")
        run.sync_weights()
        if not run.scored():
            # Nothing feasible yet, which is what an infeasible reference leaves
            # behind: sample a bounded wave of alternatives.
            run.wave_run(alternatives(problem, grids, tech.stack, start, rules=rules),
                         "alternative", candidate_limit=problem.seed_max)
            run.sync_weights()
        steps = initial_steps(problem, tech)

        def best_now() -> CandidateRow | None:
            return best_row(run.problem, run.rows, run.refs)

        # The best design the opening waves found anchors the first local search.
        opening = run.scored()
        pending_start = opening[0][1] if opening else None
        # A local search that stops improving restarts from a new unevaluated domain
        # point; the search ends when the whole domain is evaluated or a stop fires.
        # A live weight change rescales every row, picks the new best and restarts
        # the descent from it with fresh initial steps; already-solved neighbours
        # are checked for free.
        domain = _domain_candidates(problem, grids, tech, start, rules)
        while not run.stop_requested():
            if _sync_live_weights(run):
                run.weight_restart = False
                new_best = best_now()
                if new_best is not None:
                    pending_start = new_best
                continue
            if pending_start is not None:
                _descend(run, pending_start, dict(steps))
                pending_start = None
                if (getattr(run, "weight_restart", False)
                        or _sync_live_weights(run)):
                    run.weight_restart = False
                    new_best = best_now()
                    if new_best is not None:
                        pending_start = new_best
                continue
            next_start = next((c for c in domain if c not in run.evaluated), None)
            if next_start is None:
                break
            rows = run.wave_run([next_start], "restart")
            if _sync_live_weights(run):
                run.weight_restart = False
                new_best = best_now()
                pending_start = new_best
                continue
            if rows:
                pending_start = best_row(run.problem, rows, run.refs)

    run.sync_weights()
    weight_changes = weights_ctl.changes
    final_weights = weights_ctl.recorded_weights
    final_expression = weights_ctl.recorded_expression
    # The winner is the best eligible row that was actually evaluated, scored
    # with the objective in force at the end (a pending unlaunched Apply did
    # not enter the record or any solve point).
    final_problem = replace(
        run.problem, weights=final_weights, expression=final_expression)
    best = best_row(final_problem, run.rows, run.refs)
    if cancel is not None and cancel.cancelled:
        stopped = "cancelled"  # the user's own cancel beats an abort
    elif run.aborted_by is not None:
        stopped = "aborted"
    elif run.timed_out():
        stopped = "time_limit"
    elif run.domain_exhausted():
        stopped = "exhausted" if best is not None else "infeasible"
    elif best is None:
        stopped = "no_feasible"
    else:
        stopped = "exhausted"
    # Only met rows are plotted or shown under the default filter, so say how many
    # of the evaluated candidates were rejected, and why the search ended.
    met = sum(1 for row in run.rows if row.feasible)
    logger("optimize").info(
        "search done: %s after %d waves, %d candidates (%d met, %d rejected), "
        "%d new probes, %d cached", stopped, run.wave, len(run.rows), met,
        len(run.rows) - met, run.simulated, run.cached)
    elapsed = max(0.0, clock_fn() - run.started_at)
    return OptimizeResult(run.rows, best, run.refs, run.wave, run.simulated, run.cached,
                          stopped, aborted_by=run.aborted_by, elapsed_s=elapsed,
                          slot_seconds=run.slot_seconds,
                          capacity_seconds=run.capacity_seconds,
                          weights=final_weights,
                          weight_changes=tuple(weight_changes),
                          expression=final_expression)
