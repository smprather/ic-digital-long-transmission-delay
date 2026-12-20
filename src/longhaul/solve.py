"""Stage-count solve: the smallest passing N, from a coarse-aimed batched scan."""

import contextvars
import itertools
import math
import time
import uuid
from collections.abc import Callable, Iterable
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextlib import nullcontext
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from longhaul import outputs, variation
from longhaul.cache import append_jsonl, run_settings
from longhaul.catalog import Cell
from longhaul.compute import PREPARATION
from longhaul.config import check_variation_sigma
from longhaul.errors import Cancelled, RouteError, SimulationFailed
from longhaul.execution import ProbeExecutor
from longhaul.logging_setup import logger
from longhaul.model import (
    RouteFacts,
    RouteInputs,
    TrackGeometry,
    WireModel,
    end_spec,
    route_facts,
    track_geometry,
    validate_route,
    via_stack_ohm,
)
from longhaul.ngspice import CancelToken, raise_if_cancelled
from longhaul.probe import ProbeLedger, ProbeResult, simulate
from longhaul.tech import Tech


@dataclass(frozen=True)
class FastSeedEvaluation:
    seed_n: int | None
    coarse_probes: int
    fallback: str | None
    configured_met: bool | None
    configured_min_n: int | None
    # Which path decided a coarse handover (`coarse_start`,
    # `coarse_cannot_meet`, or `configured_search`), and the configured counts
    # verified for a coarse cannot-meet.
    decision: str | None = None
    verified_counts: tuple[int, ...] = ()
    # Per-N worst stage transitions measured by the coarse pass, in seconds.
    tran_worst_s: tuple[tuple[int, float], ...] = ()


@dataclass(frozen=True)
class SolveResult:
    route: RouteInputs
    max_tran_s: float
    status: str  # "met", "cannot_meet", "failed" or "cancelled"
    n_stages: int | None
    probe: ProbeResult | None
    best_n: int | None
    best_worst_tran_s: float | None
    probe_keys: tuple[dict, ...]  # {"n", "key", "cached"} per probe used, by N
    simulated: int
    cached: int
    ngspice_runs: int
    seconds: float
    cell_count: int | None
    cell_area_um2: float | None
    error: str | None
    error_logs: tuple[str, ...] = ()
    settings: dict | None = None  # run_settings(): config-only inputs, file digest, tools
    facts: RouteFacts | None = None
    polarity_fix: str | None = None  # None when no fix was needed or possible
    polarity_delay_even_s: float | None = None
    polarity_delay_restorer_s: float | None = None
    warnings: tuple[str, ...] = ()
    sweep_id: str | None = None
    # Every count whose probe failed, in both scans: {"n", "phase", "error", "logs"}.
    failed: tuple[dict, ...] = ()
    sigma_multiplier: float = 0.0  # how many sigmas the variation bounds report
    geometry: TrackGeometry | None = None  # the route's track-snapped neighbor geometry
    # Where the configured search started: the coarse search's hi, the
    # smallest verified count after a coarse cannot-meet, or 1 when no coarse
    # pass started the configured search.
    start_n: int = 1
    fast_seed: FastSeedEvaluation | None = None

    def to_json(self) -> dict:
        probe = None
        if self.probe is not None:
            probe = self.probe.to_json()
            probe["run_dir"] = str(self.probe.run_dir)
        doc = {
            "route": asdict(self.route),
            "max_tran_s": self.max_tran_s,
            "status": self.status,
            "n_stages": self.n_stages,
            "probe": probe,
            "best_n": self.best_n,
            "best_worst_tran_s": self.best_worst_tran_s,
            "probe_keys": list(self.probe_keys),
            "simulated": self.simulated,
            "cached": self.cached,
            "ngspice_runs": self.ngspice_runs,
            "seconds": self.seconds,
            "cell_count": self.cell_count,
            "cell_area_um2": self.cell_area_um2,
            "error": self.error,
            "error_logs": list(self.error_logs),
            "settings": self.settings,
            "facts": asdict(self.facts) if self.facts is not None else None,
            "geometry": asdict(self.geometry) if self.geometry is not None else None,
            "polarity_fix": self.polarity_fix,
            "polarity_delay_even_s": self.polarity_delay_even_s,
            "polarity_delay_restorer_s": self.polarity_delay_restorer_s,
            "warnings": list(self.warnings),
            "sweep_id": self.sweep_id,
            "failed": list(self.failed),
            "sigma_multiplier": self.sigma_multiplier,
            "start_n": self.start_n,
            "timestamp": datetime.now(UTC).isoformat(),
        }
        if self.fast_seed is not None:
            doc["fast_seed"] = asdict(self.fast_seed)
        if self.probe is not None:
            summary = variation.summarize_probe(self.probe, self.sigma_multiplier)
            doc["variation"] = {
                "critical_edge": summary.critical_edge,
                "base_s": summary.base_s,
                "early_s": summary.early_s,
                "late_s": summary.late_s,
                "sigma_early_s": summary.sigma_early_s,
                "sigma_late_s": summary.sigma_late_s,
                "window_s": summary.window_s,
                "edges": {e.edge: asdict(e) for e in summary.edges},
                "stages": {
                    "rise": {
                        "sigma_early_s": list(self.probe.stage_sigma_rise_early_s),
                        "sigma_late_s": list(self.probe.stage_sigma_rise_late_s)},
                    "fall": {
                        "sigma_early_s": list(self.probe.stage_sigma_fall_early_s),
                        "sigma_late_s": list(self.probe.stage_sigma_fall_late_s)},
                },
            }
        # The registry names are the JSON field names, so the panel, the CLI, the
        # sweep CSV and the plots all read one vocabulary.
        doc.update(outputs.values(self))
        return doc


def _worst_delay(probe: ProbeResult, sigma_multiplier: float = 0.0) -> float:
    return variation.summarize_probe(probe, sigma_multiplier).late_s


def _dispatch(tech: Tech, route: RouteInputs, counts: Iterable[int],
              cancel: CancelToken | None, simulate_fn, ledger: ProbeLedger | None,
              batch: int, done: dict[int, ProbeResult],
              failures: dict[int, SimulationFailed], *, end=None, say=None,
              on_probe=None, on_failure=None, stop=None, reuse=None,
              inflight: dict[int, tuple[Future, CancelToken]] | None = None,
              max_tran_ns: float | None = None):
    """Probe `counts` in ascending order, at most `batch` at a time.

    Returns (cancelled, leftover). Nothing new is dispatched once `stop` says
    the answer is decided or once the token is set; unused probes are cancelled
    and drained. Only probes a later phase may need are handed back, with their
    cancellation tokens.
    """
    queue = sorted(counts)
    pending: dict[int, tuple[Future, CancelToken]] = {}
    for n, work in (inflight or {}).items():
        # A speculative probe that never started is left in the queue to be probed again.
        if n in queue:
            queue.remove(n)
            pending[n] = work
    cancelled = False
    kept = {}
    pool = ThreadPoolExecutor(max_workers=max(1, batch))
    try:
        while True:
            if cancel is not None and cancel.cancelled:
                cancelled = True
                break
            if stop is not None and stop():
                if reuse is not None:
                    kept = {n: work for n, work in pending.items() if reuse(n)}
                break  # nothing new is dispatched once the answer is decided
            if queue and not pending and not cancelled:
                first = last = None
                while queue and len(pending) < batch:
                    n = queue.pop(0)
                    extra = {"ledger": ledger} if ledger is not None else {}
                    if max_tran_ns is not None:
                        extra["max_tran_ns"] = max_tran_ns
                    if end is not None:
                        extra["end"] = end
                    token = CancelToken(cancel)
                    future = pool.submit(contextvars.copy_context().run,
                                         simulate_fn, tech, route, n, token, **extra)
                    pending[n] = future, token
                    first = n if first is None else first
                    last = n
                if say is not None and first is not None:
                    say(f"probing N={first}" if first == last
                        else f"probing N={first}..{last}")
            if not pending:
                break
            wait([future for future, _ in pending.values()], return_when=FIRST_COMPLETED)
            for n in sorted(k for k, (f, _) in pending.items() if f.done()):
                future, _ = pending.pop(n)
                try:
                    probe = future.result()
                except Cancelled:
                    cancelled = True
                except SimulationFailed as e:
                    failures[n] = e
                    if on_failure is not None:
                        on_failure(n, e)
                else:
                    done[n] = probe
                    if on_probe is not None:
                        on_probe(n, probe)
            if cancel is not None and cancel.cancelled:
                cancelled = True
            if cancelled:
                break
    finally:
        stopped = [work for n, work in pending.items() if n not in kept]
        for future, token in stopped:
            token.cancel()
            future.cancel()
        for future, _ in stopped:
            if not future.cancelled():
                future.exception()  # reap work before releasing this solve's job
        pool.shutdown(wait=not kept)
    return cancelled, kept


def _first_failure(failures: dict[int, SimulationFailed]
                   ) -> tuple[str, tuple[str, ...]]:
    """The lowest-N failure's message and log paths (the first recorded)."""
    failure = failures[min(failures)]
    return str(failure), tuple(str(p) for p in failure.log_paths)


def _aimed_bounds(done: dict[int, ProbeResult], max_tran_s: float):
    """(hi, lo) for the aimed search: the smallest passing count, and the
    largest non-passing count below it (0 when there is none).

    An infeasible probe never passes. While nothing passes, lo is the largest
    non-passing count probed anywhere.
    """
    passing = [n for n, probe in done.items()
               if probe.infeasible is None and probe.worst_tran_s() <= max_tran_s]
    hi = min(passing) if passing else None
    lo = max([n for n, probe in done.items()
              if (probe.infeasible is not None or probe.worst_tran_s() > max_tran_s)
              and (hi is None or n < hi)], default=0)
    return hi, lo


def _aimed_met(done: dict[int, ProbeResult], max_tran_s: float) -> bool:
    hi, lo = _aimed_bounds(done, max_tran_s)
    return hi is not None and (hi == 1 or hi - 1 == lo)


def _aimed_feasibility_gap(done: dict[int, ProbeResult]) -> tuple[int, int] | None:
    """Bracket the high end of the counts that can settle in the period."""
    feasible = max((n for n, probe in done.items() if probe.infeasible is None), default=0)
    infeasible_above = min((n for n in done if n > feasible), default=None)
    if feasible and infeasible_above is not None:
        return feasible, infeasible_above
    return None


def _aimed_candidate(done: dict[int, ProbeResult], lo: int, hi: int | None,
                     max_tran_s: float, max_stages: int) -> int:
    """The next count to probe, aimed from the measured transitions.

    With two or more usable measurements, the secant in (1/N, transition)
    through the two nearest the limit aims the next probe. One measurement
    scales linearly. No usable measurement (or a flat secant) gallops while
    nothing passes and bisects once something does.
    """
    usable = [(n, probe.worst_tran_s()) for n, probe in done.items()
              if probe.infeasible is None and math.isfinite(probe.worst_tran_s())]
    estimate = None
    if len(usable) >= 2:
        usable.sort(key=lambda item: (abs(item[1] - max_tran_s), item[0]))
        (n1, s1), (n2, s2) = usable[0], usable[1]
        if s1 != s2:
            x1, x2 = 1.0 / n1, 1.0 / n2
            x = x1 + (max_tran_s - s1) * (x2 - x1) / (s2 - s1)
            if x > 0:
                estimate = 1.0 / x
    elif len(usable) == 1:
        m, s = usable[0]
        estimate = m * s / max_tran_s
    candidate = None if estimate is None else math.ceil(estimate - 1e-9)
    if estimate is not None and estimate >= lo and candidate == lo:
        # Rounding noise can put the crossing at a count that just missed the
        # limit. Check the adjacent count before paying for a much bigger probe.
        candidate = lo + 1
    if candidate is None or candidate <= lo:
        # A secant aimed at or below the largest non-passing count cannot
        # resolve anything new (every count it names is already probed);
        # gallop instead while nothing passes, bisect once something does.
        if hi is None:
            candidate = min(2 * max(done, default=0), max_stages)
        else:
            candidate = (lo + hi + 1) // 2
    top = hi if hi is not None else max_stages
    return min(top, max(lo + 1, candidate))


def _geometric_counts(max_stages: int, width: int) -> list[int]:
    """Round 1: W counts spread geometrically over [1, max_stages].

    Width 1 probes 1; width 2 includes both ends; wider rounds include both
    ends and place the rest at geometric targets, moving to the nearest unused
    count when rounding collides.
    """
    if max_stages <= 1 or width <= 1:
        return [1]
    if width >= max_stages:
        return list(range(1, max_stages + 1))
    chosen = {1, max_stages}
    interior = list(range(2, max_stages))
    for i in range(1, width - 1):
        target = max_stages ** (i / (width - 1))
        free = [n for n in interior if n not in chosen]
        chosen.add(min(free, key=lambda n: (abs(n - target), n)))
    return sorted(chosen)


def _even_counts(pool: list[int], width: int) -> list[int]:
    """Round 2+: at most W counts spread evenly over the sorted `pool`."""
    if len(pool) <= width:
        return list(pool)
    n = len(pool)
    return [pool[(i * n + width) // (width + 1) - 1]
            for i in range(1, width + 1)]


@dataclass(frozen=True)
class _WaryState:
    hi: int | None
    lo: int
    cap: int
    feasible: tuple[int, ...]
    violations: tuple[int, ...]


def _wary_bracket(done: dict[int, Any], max_tran_s: float,
                  max_stages: int) -> _WaryState:
    """Classify the probes so far for the W-ary bracket.

    Feasible counts are settled probes. An infeasible count below the smallest
    feasible count is too few stages (it acts as a failing count for `lo`); one
    above the largest feasible count is too many stages (it lowers `cap`). An
    infeasible count between two feasible counts violates the monotone
    assumption: it is returned in `violations` and treated as failing.
    """
    passing, failing, infeasible = [], [], []
    feasible_all = []
    for n, probe in done.items():
        if probe.infeasible is not None:
            infeasible.append(n)
        else:
            feasible_all.append(n)
            if probe.worst_tran_s() <= max_tran_s:
                passing.append(n)
            else:
                failing.append(n)
    feasible_all.sort()
    infeasible.sort()
    hi = min(passing) if passing else None
    if feasible_all:
        min_feas, max_feas = feasible_all[0], feasible_all[-1]
        too_few = [n for n in infeasible if n < min_feas]
        between = [n for n in infeasible if min_feas < n < max_feas]
        too_many = [n for n in infeasible if n > max_feas]
        fail_like = failing + too_few + between
        lo = max((n for n in fail_like if hi is None or n < hi), default=0)
        cap = min(too_many) - 1 if too_many else max_stages
        violations = tuple(between)
    else:
        lo, cap, violations = 0, max_stages, ()
        # While nothing settled there are no bounds yet; holes are refined.
        cap = max_stages
    return _WaryState(hi, lo, cap, tuple(feasible_all), violations)


def _met_closed(done: dict[int, Any], max_tran_s: float,
                max_stages: int) -> bool:
    """Whether the measured counts already certify the smallest passing N."""
    state = _wary_bracket(done, max_tran_s, max_stages)
    return state.hi is not None and (state.hi == 1 or state.hi - 1 == state.lo)


def _refine_counts(probed: list[int], max_stages: int,
                   width: int) -> list[int]:
    """Counts to probe while nothing settled: split the largest holes.

    Holes are the unprobed counts between adjacent probed counts, plus the
    tail to max_stages. Each round places up to W counts at the midpoint of
    the largest hole. Returns [] once every hole has at most 4 counts.
    """
    points = sorted(set(probed))
    counts: list[int] = []
    for _ in range(width):
        anchors = sorted(set(points) | set(counts))
        bounds = anchors + [max_stages + 1]
        gaps = [(b - a - 1, a, b) for a, b in itertools.pairwise(bounds)
                if b - a - 1 > 0]
        if not gaps:
            break
        size, a, b = max(gaps, key=lambda gap: (gap[0], -gap[1]))
        if size <= 4:
            break
        counts.append((a + b) // 2)
    return counts


def _wary_search(tech: Tech, route: RouteInputs, max_tran_s: float,
                 max_tran_ns: float, max_stages: int, width: int,
                 cancel: CancelToken | None, simulate_fn, ledger, done,
                 failures, note, on_probe, say, stop_on_failure: bool = False,
                 on_warning=None):
    """The W-ary bracket search for the smallest passing stage count.

    Round 1 probes W counts spread geometrically over [1, max_stages]; later
    rounds spread W counts evenly inside the open bracket. While no probed
    count is feasible the infeasible counts are holes, not bounds, and the
    largest holes are refined until a feasible count appears or every hole is
    at most 4 counts. The search ends when the bracket closes, no feasible
    count remains, or a probe inside it fails. Returns
    (status, chosen, error, error_logs).
    """
    first = True
    warned: set[int] = set()
    while True:
        if cancel is not None and cancel.cancelled:
            return "cancelled", None, None, ()
        state = _wary_bracket(done, max_tran_s, max_stages)
        for n in state.violations:
            if n not in warned:
                warned.add(n)
                message = (f"[search] N={n} did not settle between settled "
                           f"counts; treating it as failing (monotone "
                           f"assumption violated)")
                logger("solve").warning(
                    "N=%d did not settle between settled counts; treating it "
                    "as failing (monotone assumption violated)", n)
                if on_warning is not None:
                    on_warning(message)
        hi, lo, cap = state.hi, state.lo, state.cap
        if hi is not None and (hi == 1 or hi - 1 == lo):
            return "met", done[hi], None, ()
        if state.feasible:
            relevant = sorted(n for n in failures
                              if n > lo
                              and ((hi is None and n <= cap)
                                   or (hi is not None and n < hi))
                              and n <= max_stages)
        else:
            relevant = sorted(n for n in failures if 1 <= n <= max_stages)
        if relevant:
            n = relevant[0]
            return ("failed", None, str(failures[n]),
                    tuple(str(p) for p in failures[n].log_paths))
        if state.feasible:
            if hi is None and cap <= lo:
                return "cannot_meet", None, None, ()
        else:
            if not first:
                counts = _refine_counts(sorted(done), max_stages, width)
                if not counts:
                    return "cannot_meet", None, None, ()
                cancelled, _kept = _dispatch(
                    tech, route, counts, cancel, simulate_fn, ledger, len(counts),
                    done, failures, say=say, on_probe=on_probe,
                    on_failure=lambda n, e: note(n, e, "scan"),
                    stop=lambda: (_met_closed(done, max_tran_s, max_stages)
                                  or (stop_on_failure and bool(failures))),
                    max_tran_ns=max_tran_ns)
                if cancelled:
                    return "cancelled", None, None, ()
                if stop_on_failure and failures:
                    n = min(failures)
                    return ("failed", None, str(failures[n]),
                            tuple(str(p) for p in failures[n].log_paths))
                continue
        if first:
            counts = [n for n in _geometric_counts(max_stages, width)
                      if n not in done and n not in failures]
            first = False
            if not counts:
                continue
        else:
            if hi is not None:
                pool = [n for n in range(lo + 1, hi)
                        if n not in done and n not in failures]
            else:
                pool = [n for n in range(lo + 1, cap + 1)
                        if n not in done and n not in failures]
            counts = _even_counts(pool, width)
        if not counts:
            return "cannot_meet", None, None, ()
        cancelled, _kept = _dispatch(
            tech, route, counts, cancel, simulate_fn, ledger, len(counts),
            done, failures, say=say, on_probe=on_probe,
            on_failure=lambda n, e: note(n, e, "scan"),
            stop=lambda: (_met_closed(done, max_tran_s, max_stages)
                          or (stop_on_failure and bool(failures))),
            max_tran_ns=max_tran_ns)
        if cancelled:
            return "cancelled", None, None, ()
        if stop_on_failure and failures:
            n = min(failures)
            return ("failed", None, str(failures[n]),
                    tuple(str(p) for p in failures[n].log_paths))


def _aimed_search(tech: Tech, route: RouteInputs, seed_n: int, max_tran_s: float,
                  max_tran_ns: float, max_stages: int, width: int,
                  cancel: CancelToken | None, simulate_fn, scope,
                  done: dict[int, ProbeResult], failures: dict[int, SimulationFailed],
                  note, on_probe, say, stop_on_failure: bool = False):
    """The aimed search: narrow rounds re-aimed from the measured transitions.

    Each round probes the candidate and its neighbours within `width`, and
    resolves at least one new count inside (lo, hi], so the search ends.
    Returns (status, chosen, error, error_logs).
    """
    candidate = seed_n
    while True:
        resolved = done.keys() | failures.keys()
        if width == 1:
            counts = [candidate]
        elif width == 2:
            counts = [candidate - 1, candidate]
        else:
            counts = list(range(candidate - width + 2, candidate + 2))
        counts = [n for n in counts if 1 <= n <= max_stages and n not in resolved]
        if not counts:
            hi, lo = _aimed_bounds(done, max_tran_s)
            fallback = hi - 1 if hi is not None else lo + 1
            if 1 <= fallback <= max_stages and fallback not in resolved:
                counts = [fallback]
        if not counts:  # unreachable while (lo, hi] holds an unresolved count
            hi, _lo = _aimed_bounds(done, max_tran_s)
            if hi is not None:
                return "met", done[hi], None, ()
            return "cannot_meet", None, None, ()
        cancelled, _kept = _dispatch(
            tech, route, counts, cancel, simulate_fn, scope, len(counts), done,
            failures, say=say, on_probe=on_probe,
            on_failure=lambda n, e: note(n, e, "scan"),
            stop=lambda: (_aimed_met(done, max_tran_s)
                          or (stop_on_failure and bool(failures))),
            max_tran_ns=max_tran_ns)
        if cancelled:
            return "cancelled", None, None, ()
        if stop_on_failure and failures:
            message, logs = _first_failure(failures)
            return "failed", None, message, logs
        hi, lo = _aimed_bounds(done, max_tran_s)
        if hi is not None and (hi == 1 or hi - 1 == lo):
            return "met", done[hi], None, ()
        upper = hi
        gap = _aimed_feasibility_gap(done) if hi is None else None
        if gap is not None:
            lo, upper = gap
        # A simulation failure inside the remaining bracket can change the answer.
        relevant = [n for n in counts if n in failures and n > lo
                    and (upper is None or n < upper)]
        if relevant:
            n = min(relevant)
            return ("failed", None, str(failures[n]),
                    tuple(str(x) for x in failures[n].log_paths))
        if gap is not None:
            if upper == lo + 1:
                return "cannot_meet", None, None, ()
            # An infeasible high count can miss the period while a smaller,
            # still-unprobed count meets the slew limit and settles in time.
            candidate = (lo + upper) // 2
        elif hi is None and max_stages in done:
            if done[max_stages].infeasible is None:
                return "cannot_meet", None, None, ()
            # We reached the cap before finding a count that settles. A
            # smaller count may settle and pass, and an unresolved error
            # prevents declaring the whole range infeasible.
            if failures:
                message, logs = _first_failure(failures)
                return "failed", None, message, logs
            candidate = next((n for n in range(max_stages - 1, 0, -1) if n not in done), 0)
            if candidate == 0:
                return "cannot_meet", None, None, ()
        else:
            candidate = _aimed_candidate(done, lo, hi, max_tran_s, max_stages)


def _even_candidate(tech: Tech, route: RouteInputs, first_even: int, max_tran_s: float,
                    cancel: CancelToken | None, say, simulate_fn,
                    done: dict[int, ProbeResult], failures: dict[int, SimulationFailed],
                    ledger: ProbeLedger | None, batch: int, note,
                    inflight: dict[int, Future], max_tran_ns: float | None = None,
                    stop_on_failure: bool = False):
    """The smallest passing even N above the odd one, reusing probes already made.

    Returns the probe, the even counts below it whose probe failed - the fix is
    best-effort and says so - and why the scan stopped early when it did.
    """
    counts = [k for k in range(first_even, tech.cfg.max_stages + 1) if k % 2 == 0]
    missing = [k for k in counts if k not in done and k not in failures]

    def decided() -> int | None:
        for k in counts:
            if k in failures:
                continue  # unresolved, reported; the scan still looks above it
            probe = done.get(k)
            if probe is None:
                return None
            if probe.worst_tran_s() <= max_tran_s:
                return k
        return None

    cancelled, _left = _dispatch(
        tech, route, missing, cancel, simulate_fn, ledger, batch, done, failures,
        say=say, on_failure=lambda n, e: note(n, e, "even"),
        stop=lambda: (decided() is not None
                      or (stop_on_failure and bool(failures))),
        inflight=inflight, max_tran_ns=max_tran_ns)
    if cancelled:
        return None, [], "cancelled"
    if stop_on_failure and failures:
        return None, [], "failed"
    chosen = decided()
    if chosen is None:
        return None, [], None
    unresolved = [k for k in counts if k < chosen and k in failures]
    return done[chosen], unresolved, None


def _fix_polarity(tech: Tech, route: RouteInputs, odd_probe: ProbeResult, max_tran_s: float,
                  cancel: CancelToken | None, say, simulate_fn,
                  done: dict[int, ProbeResult], failures: dict[int, SimulationFailed],
                  ledger: ProbeLedger | None, batch: int, note,
                  inflight: dict[int, Future], max_tran_ns: float | None = None,
                  sigma_multiplier: float = 0.0, stop_on_failure: bool = False):
    """Choose between the restorer and the next even N by late variation delay. Returns the
    fix, the probe to report, both candidate delays, any warnings, the extra probes
    and why the phase stopped early ("cancelled" or "failed") when it did."""
    cfg = tech.cfg
    policy = cfg.polarity_policy
    n = odd_probe.n_stages
    warnings: list[str] = []
    extras: list[ProbeResult] = []
    even_probe = restorer_probe = None
    even_delay = restorer_delay = None
    interrupted = None

    if policy in ("auto", "even"):
        even_probe, unresolved, interrupted = _even_candidate(
            tech, route, n + 1, max_tran_s, cancel, say, simulate_fn, done, failures,
            ledger, batch, note, inflight, max_tran_ns=max_tran_ns,
            stop_on_failure=stop_on_failure)
        if even_probe is not None:
            even_delay = _worst_delay(even_probe, sigma_multiplier)
            for k in unresolved:
                warnings.append(
                    f"[polarity] N={k} could not be probed ({failures[k]}), so the even "
                    f"fix at N={even_probe.n_stages} is best-effort")
    if policy in ("auto", "restorer") and interrupted is None:
        end = end_spec(cfg, tech.catalog, route, "restorer")
        try:
            accounting = {"ledger": ledger} if ledger is not None else {}
            if max_tran_ns is not None:
                accounting["max_tran_ns"] = max_tran_ns
            restorer_probe = simulate_fn(tech, route, n, cancel, end=end, **accounting)
        except Cancelled:
            interrupted = "cancelled"
        except SimulationFailed as e:
            note(n, e, "restorer")
            if stop_on_failure:
                interrupted = "failed"
            else:
                warnings.append(f"[polarity] the restorer probe at N={n} failed: {e}")
            restorer_probe = None
        if restorer_probe is not None:
            extras.append(restorer_probe)
            if restorer_probe.infeasible is not None:
                warnings.append(
                    f"[polarity] the restorer probe at N={n} is infeasible at the "
                    f"{route.sides.period_ns:g} ns period ({restorer_probe.infeasible})")
                restorer_probe = None
            # The restorer's own output transition counts too: every transition
            # in the probe, not only the stage ends.
            worst = restorer_probe.worst_tran_s() if restorer_probe is not None else None
            if worst is not None and worst > max_tran_s:
                warnings.append(
                    f"[polarity] the restorer output transition at N={n} is "
                    f"{worst * 1e9:.3f} ns, over the {max_tran_s * 1e9:.3f} ns limit; "
                    f"the restorer fix is not used (check [polarity] in the config)")
                restorer_probe = None

    if restorer_probe is not None:
        restorer_delay = _worst_delay(restorer_probe, sigma_multiplier)
    if restorer_probe is not None and (even_probe is None or restorer_delay <= even_delay):
        return "restorer", restorer_probe, even_delay, restorer_delay, warnings, extras, interrupted
    if even_probe is not None:
        return "even", even_probe, even_delay, restorer_delay, warnings, extras, interrupted
    warnings.append(
        f"[polarity] N={n} inverts the polarity and no fix is available: the restorer "
        f"failed and no even count up to {cfg.max_stages} passes")
    return "none", odd_probe, even_delay, restorer_delay, warnings, extras, interrupted



def solve(tech: Tech, route: RouteInputs, max_tran_ns: float,
          cancel: CancelToken | None = None,
          progress: Callable[[str], None] | None = None,
          simulate_fn=simulate, sweep_id: str | None = None,
          batch: int | None = None,
          ledger: ProbeLedger | None = None,
          executor: ProbeExecutor | None = None,
          sigma: float | None = None,
          stop_on_failure: bool = False, *,
          seed_fn: Callable[[Cell, WireModel, RouteInputs, float, int], Any]
          | None = None) -> SolveResult:
    """Return the smallest N whose worst stage-end transition is within the limit.

    `batch` is how many N values are probed at once; the default is half the
    machine's workers. The optimizer runs many candidates at once and passes 1,
    so its width goes to the candidate wave instead. A `ledger` counts every new
    probe when it is admitted and shares one launch between concurrent requests for
    the same key. With `stop_on_failure`, the first failed probe ends the solve at
    once as `"failed"`, cancelling the probes in flight; a user cancel still
    reports `"cancelled"`. `seed_fn` can supply the starting count for the aimed
    configured search once wire preparation succeeds. Returning None (or no
    seed_fn) runs the W-ary search at configured accuracy instead.
    """
    validate_route(tech.cfg, tech.catalog, tech.stack, route,
                   wire_rc_backend=getattr(tech, "wire_rc_backend", None))
    from longhaul.active_deck import check_period

    check_period(tech, route, max_tran_ns)
    geometry = track_geometry(tech.stack, route)
    start = time.monotonic()
    max_tran_s = max_tran_ns * 1e-9
    sigma_multiplier = tech.cfg.variation_sigma if sigma is None else sigma
    if (isinstance(sigma_multiplier, bool)
            or not isinstance(sigma_multiplier, (int, float))
            or not (math.isfinite(sigma_multiplier) and sigma_multiplier >= 0)):
        raise RouteError(f"sigma: must be finite and at least 0, got {sigma_multiplier}")
    check_variation_sigma(tech.cfg, sigma_multiplier)
    max_stages = tech.cfg.max_stages
    batch = max(1, tech.workers // 2) if batch is None else max(1, batch)
    say = progress or (lambda _msg: None)
    default_simulate = simulate_fn is simulate
    if executor is not None:
        # A study's executor and progress ride along with every probe of this
        # solve. An injected solver sees them only when a study selected one.
        inner = simulate_fn

        def simulate_fn(tech, route, n, cancel=None, **extra):
            return inner(tech, route, n, cancel, executor=executor, progress=say, **extra)

    log = logger("solve")
    log.debug("route %s/%s %s L=%g, limit %g ns, batch %d", route.vth, route.family,
              route.layer, route.length_um, max_tran_ns, batch)
    # A Tech stand-in that predates the keyword still works when nothing can be cancelled.
    cancellable = {"cancel": cancel} if cancel is not None else {}
    use_fast_seed = seed_fn is None and default_simulate
    scope = ledger.scope() if ledger is not None else None
    fast_seed = None
    if use_fast_seed:
        from longhaul.coarse_search import FastStageSeed

        tmp_dir = getattr(tech, "tmp_dir", Path(tech.cache_dir) / "tmp")
        fast_seed = FastStageSeed(tech, tmp_dir / "fast-stage-seed" / uuid.uuid4().hex,
                                  cancel=cancel, batch=batch,
                                  executor=executor, progress=say)
        seed_fn = fast_seed
    cell = tech.catalog.get(route.vth, route.family, route.drive)

    done: dict[int, ProbeResult] = {}
    failures: dict[int, SimulationFailed] = {}
    failed: list[dict] = []
    warnings: list[str] = []
    status = "cannot_meet"
    error: str | None = None
    error_logs: tuple[str, ...] = ()
    chosen: ProbeResult | None = None
    wire = None
    # The extraction runs on this machine even when the probes go to a farm, so
    # concurrent solves share the window's preparation pool through the run's
    # compute client. A stand-in without a client prepares at once.
    client_of = getattr(tech, "client", None)
    try:
        with client_of().slot(PREPARATION, cancel) if client_of is not None else nullcontext():
            # Warm the Magic cache once; otherwise every first-batch probe misses and
            # extracts at once.
            raise_if_cancelled(cancel)
            say("preparing: wire capacitance extraction")
            wire = tech.wire(route, end_cell=None, **cancellable)
            # Likewise extract the cells once; a cold batch would otherwise extract the
            # same cell in every worker at once.
            raise_if_cancelled(cancel)
            say("preparing: cell extraction and reduction")
            tech.cell_netlists(
                tech.cells_for(route, end_spec(tech.cfg, tech.catalog, route)),
                **cancellable)
    except Cancelled:
        pass  # the token is set, so the scan below stops before its first probe

    coarse_n = None
    coarse_verify: tuple[int, ...] = ()
    coarse_all_infeasible = False
    if seed_fn is not None and wire is not None and not (cancel and cancel.cancelled):
        requested = seed_fn(cell, wire, route, max_tran_ns, max_stages)
        if requested is not None:
            if hasattr(requested, "verify"):
                coarse_verify = tuple(int(n) for n in getattr(requested, "verify", ()))
                coarse_all_infeasible = bool(getattr(requested, "all_infeasible", False))
                if not coarse_verify:
                    start_from_coarse = getattr(requested, "start_n", None)
                    if start_from_coarse is not None:
                        coarse_n = max(1, min(max_stages, int(start_from_coarse)))
            else:
                coarse_n = max(1, min(max_stages, int(requested)))
    if fast_seed is not None:
        warnings.extend(getattr(fast_seed, "warnings", ()))
        coarse_map = dict(getattr(fast_seed, "tran_worst_s", {}) or {})
        if coarse_map:
            inner_simulate = simulate_fn

            def simulate_fn(tech, route, n, cancel=None, **extra):
                extra.setdefault("coarse_tran_s", coarse_map)
                return inner_simulate(tech, route, n, cancel, **extra)
    start_n = (coarse_n if coarse_n is not None
               else min(coarse_verify) if coarse_verify else 1)
    if coarse_n is not None:
        seed_note = f"starting at N={coarse_n}: coarse search"
        say(seed_note)
        log.info(seed_note)

    def note(n: int, failure: SimulationFailed, phase: str) -> None:
        failed.append({"n": n, "phase": phase, "error": str(failure),
                       "logs": [str(p) for p in failure.log_paths]})

    def on_probe(n: int, probe: ProbeResult) -> None:
        if probe.infeasible is not None:
            say(f"N={n}: infeasible at {route.sides.period_ns:g} ns ({probe.infeasible})")
            log.info("N=%d: infeasible at %g ns (%s)", n, route.sides.period_ns,
                     probe.infeasible)
            return
        say(f"N={n}: worst {probe.worst_tran_s() * 1e9:.3f} ns")
        log.info("N=%d: worst %.3f ns (limit %.3f) %s", n,
                 probe.worst_tran_s() * 1e9, max_tran_ns,
                 "pass" if probe.worst_tran_s() <= max_tran_s else "over")

    inflight = {}
    width = min(batch, getattr(tech.cfg, "probe_window", 2))
    decision = None
    if coarse_verify:
        to_verify = [n for n in coarse_verify if n not in done and n not in failures]
        cancelled = False
        if to_verify:
            cancelled, _kept = _dispatch(
                tech, route, to_verify, cancel, simulate_fn, scope, len(to_verify),
                done, failures, say=say, on_probe=on_probe,
                on_failure=lambda n, e: note(n, e, "verify"),
                stop=lambda: stop_on_failure and bool(failures),
                max_tran_ns=max_tran_ns)
        if cancelled:
            status, chosen, error, error_logs = "cancelled", None, None, ()
        elif stop_on_failure and failures:
            status, chosen = "failed", None
            error, error_logs = _first_failure(failures)
        else:
            verify_failed = sorted(n for n in coarse_verify if n in failures)
            if verify_failed:
                n0 = verify_failed[0]
                status, chosen = "failed", None
                error = str(failures[n0])
                error_logs = tuple(str(p) for p in failures[n0].log_paths)
            else:
                probes = [done[n] for n in coarse_verify if n in done]
                if coarse_all_infeasible:
                    disagree = any(probe.infeasible is None for probe in probes)
                else:
                    disagree = any(probe.infeasible is None
                                   and probe.worst_tran_s() <= max_tran_s
                                   for probe in probes)
                if disagree:
                    status, chosen, error, error_logs = _wary_search(
                        tech, route, max_tran_s, max_tran_ns, max_stages, width,
                        cancel, simulate_fn, scope, done, failures, note, on_probe,
                        say, stop_on_failure=stop_on_failure,
                        on_warning=warnings.append)
                    decision = "configured_search"
                else:
                    status, chosen, error, error_logs = "cannot_meet", None, None, ()
                    decision = "coarse_cannot_meet"
    elif coarse_n is not None:
        status, chosen, error, error_logs = _aimed_search(
            tech, route, coarse_n, max_tran_s, max_tran_ns, max_stages,
            width, cancel, simulate_fn, scope, done, failures, note, on_probe, say,
            stop_on_failure=stop_on_failure)
        decision = "coarse_start"
    else:
        status, chosen, error, error_logs = _wary_search(
            tech, route, max_tran_s, max_tran_ns, max_stages, width, cancel,
            simulate_fn, scope, done, failures, note, on_probe, say,
            stop_on_failure=stop_on_failure, on_warning=warnings.append)
        if fast_seed is not None:
            decision = "configured_search"

    seed_evaluation = None
    if fast_seed is not None:
        seed_probe = done.get(coarse_n) if coarse_n is not None else None
        seed_evaluation = FastSeedEvaluation(
            seed_n=coarse_n, coarse_probes=len(fast_seed.probes), fallback=fast_seed.fallback,
            configured_met=(seed_probe.worst_tran_s() <= max_tran_s
                            if seed_probe is not None else None),
            configured_min_n=chosen.n_stages if chosen is not None else None,
            decision=decision, verified_counts=coarse_verify,
            tran_worst_s=tuple(sorted(
                (int(n), float(v))
                for n, v in (getattr(fast_seed, "tran_worst_s", {}) or {}).items())))

    ordered = sorted(done)
    best_n = best = None
    if chosen is not None:
        best_n, best = chosen.n_stages, chosen.worst_tran_s()
    elif ordered:
        feasible = [n for n in ordered if done[n].infeasible is None]
        if feasible:
            best_n = min(feasible, key=lambda n: (done[n].worst_tran_s(), n))
            best = done[best_n].worst_tran_s()

    # Polarity. An inverting cell flips the edge once per stage, so an odd N
    # arrives inverted. The fix is either a restorer cell at B or the smallest
    # passing even N above it, whichever has the lower delay.
    extra_probes: list[ProbeResult] = []
    polarity_fix = polarity_even = polarity_restorer = None
    if chosen is not None and cell.inverting and chosen.n_stages % 2 == 1:
        interrupted = None
        try:
            (polarity_fix, chosen, polarity_even, polarity_restorer, warnings,
             extra_probes, interrupted) = _fix_polarity(
                tech, route, chosen, max_tran_s, cancel, say, simulate_fn, done,
                failures, scope, batch, note, inflight, max_tran_ns=max_tran_ns,
                sigma_multiplier=sigma_multiplier, stop_on_failure=stop_on_failure)
        except Cancelled:
            interrupted = "cancelled"
        # A cancel can also land while a cached candidate returns normally, so
        # re-check the token: half a polarity phase is not a "met" result.
        if interrupted is None and cancel is not None and cancel.cancelled:
            interrupted = "cancelled"
        if interrupted is not None:
            status, chosen = interrupted, None
            polarity_fix = polarity_even = polarity_restorer = None
            warnings, extra_probes = [], []
            if interrupted == "failed" and failures:
                error, error_logs = _first_failure(failures)

    if status == "cannot_meet":
        infeasible_ns = [n for n in sorted(done) if done[n].infeasible is not None]
        if infeasible_ns:
            warnings.append(
                f"[sides] infeasible at the {route.sides.period_ns:g} ns period: "
                f"N={', '.join(str(n) for n in infeasible_ns)}")

    cell_count = cell_area = None
    if chosen is not None:
        restorer = tech.catalog.get(route.vth, tech.cfg.restore_family,
                                    tech.cfg.restore_drive) if polarity_fix == "restorer" else None
        driver_count = chosen.n_stages + (1 if restorer is not None else 0)
        cell_count = driver_count
        cell_area = chosen.n_stages * cell.width_um * cell.height_um
        if restorer is not None:
            cell_area += restorer.width_um * restorer.height_um
        if route.decap_count > 0 and tech.catalog.decaps:
            decap = tech.catalog.resolve_decap(route.decap_cell)
            if decap is not None:
                total_decaps = driver_count * route.decap_count
                cell_count += total_decaps
                cell_area += total_decaps * decap.width_um * decap.height_um

    facts = None
    if chosen is not None:
        end = end_spec(tech.cfg, tech.catalog, route, "restorer" if polarity_fix == "restorer"
                       else None)
        fact_wire = wire
        # `wire` was warmed with the default receiver's pin layer. A restorer on a
        # different pin layer changes only the final down-via, so reuse the warm
        # extraction and correct that one resistance rather than extract again.
        if end.cell is not None:
            default_end = end_spec(tech.cfg, tech.catalog, route, "end_load")
            default_pin = None if default_end.cell is None else default_end.cell.pin_layer
            if end.cell.pin_layer != default_pin:
                fact_wire = replace(
                    wire, via_down_end_ohm=via_stack_ohm(
                        tech.via_cut_ohm, tech.stack, end.cell.pin_layer,
                        route.layer, wire.cuts))
        facts = route_facts(tech.cfg, tech.pvt, tech.catalog, route, fact_wire, end,
                            chosen.n_stages, tech.drive_ohms(cell, cancel=cancel))

    probes = [*(done[n] for n in done), *extra_probes]
    if scope is not None:
        # What this solve started, counted at admission: a probe that failed still launched.
        simulated, cached, ngspice_runs = scope.launched, scope.hits, scope.runs
    else:
        simulated = sum(not p.cached for p in probes) + len(failures)
        cached = sum(p.cached for p in probes)
        # A cached probe reports the runs that produced it; count only this solve's.
        ngspice_runs = sum(p.ngspice_runs for p in probes if not p.cached)

    result = SolveResult(
        route=route, max_tran_s=max_tran_s, status=status,
        n_stages=chosen.n_stages if chosen else None, probe=chosen,
        best_n=best_n, best_worst_tran_s=best,
        probe_keys=tuple(
            [{"n": n, "key": done[n].key, "cached": done[n].cached} for n in sorted(done)]
            + [{"n": p.n_stages, "key": p.key, "cached": p.cached} for p in extra_probes]),
        simulated=simulated, cached=cached, ngspice_runs=ngspice_runs,
        seconds=time.monotonic() - start,
        cell_count=cell_count, cell_area_um2=cell_area, error=error,
        error_logs=error_logs, settings=run_settings(tech),
        facts=facts, polarity_fix=polarity_fix,
        polarity_delay_even_s=polarity_even, polarity_delay_restorer_s=polarity_restorer,
        warnings=tuple(warnings), sweep_id=sweep_id, failed=tuple(failed),
        sigma_multiplier=sigma_multiplier, geometry=geometry, start_n=start_n,
        fast_seed=seed_evaluation)
    log.info("done: %s, N=%s, %.2f s, %d simulated, %d cached", status,
             result.n_stages, result.seconds, result.simulated, result.cached)
    append_jsonl(tech.cache_dir / "solves.jsonl", result.to_json())
    return result
