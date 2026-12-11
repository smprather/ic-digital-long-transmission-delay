"""Stage-count solve: the smallest passing N, from a Liberty-seeded batched scan."""

import math
import time
from collections.abc import Callable, Iterable
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextlib import nullcontext
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime

from longhaul import outputs, variation
from longhaul.cache import append_jsonl, run_settings
from longhaul.errors import Cancelled, RouteError, SimulationFailed
from longhaul.logging_setup import logger
from longhaul.model import (
    RouteFacts,
    RouteInputs,
    TrackGeometry,
    end_spec,
    route_facts,
    track_geometry,
    validate_route,
    via_stack_ohm,
)
from longhaul.execution import ProbeExecutor
from longhaul.ngspice import CancelToken, raise_if_cancelled
from longhaul.probe import BudgetExhausted, ProbeLedger, ProbeResult, simulate
from longhaul.stage_seed import StageSeed, stage_seed
from longhaul.tech import Tech


@dataclass(frozen=True)
class SolveResult:
    route: RouteInputs
    max_tran_s: float
    status: str  # "met", "cannot_meet", "failed", "cancelled" or "budget"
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
    start_n: int = 1  # where the upward scan started (the Liberty estimate, or 1)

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

    Returns (cancelled, spent, leftover). Nothing new is dispatched once `stop` says
    the answer is decided, once the token is set or once the budget refuses a probe;
    unused probes are cancelled and drained. Only probes a later phase may need
    are handed back, with their cancellation tokens.
    """
    queue = sorted(counts)
    pending: dict[int, tuple[Future, CancelToken]] = {}
    for n, work in (inflight or {}).items():
        # A speculative probe that never started is left in the queue to be probed again.
        if n in queue:
            queue.remove(n)
            pending[n] = work
    cancelled = spent = False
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
            if queue and not pending and not cancelled and not spent:
                first = last = None
                while queue and len(pending) < batch:
                    n = queue.pop(0)
                    extra = {"ledger": ledger} if ledger is not None else {}
                    if max_tran_ns is not None:
                        extra["max_tran_ns"] = max_tran_ns
                    if end is not None:
                        extra["end"] = end
                    token = CancelToken(cancel)
                    future = pool.submit(simulate_fn, tech, route, n, token, **extra)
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
                except BudgetExhausted:
                    spent = True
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
    return cancelled, spent, kept


def _decide(done: dict[int, ProbeResult], failures: dict[int, SimulationFailed],
            max_tran_s: float, max_stages: int, floor: int = 1):
    """The scan's verdict from the outcomes so far, or None while it is still open.

    A count is certified only once every smaller count at or above `floor` has
    an outcome of its own: a count whose probe failed blocks the answer, and a
    count nobody has resolved yet leaves it open. Counts below the floor (the
    seeded scan's admitted shortcut) are the down phase's business.
    """
    for n in range(floor, max_stages + 1):
        if n in failures:
            return "failed", n
        probe = done.get(n)
        if probe is None:
            return None
        if probe.worst_tran_s() <= max_tran_s:
            return "met", n
    return None


def _even_candidate(tech: Tech, route: RouteInputs, first_even: int, max_tran_s: float,
                    cancel: CancelToken | None, say, simulate_fn,
                    done: dict[int, ProbeResult], failures: dict[int, SimulationFailed],
                    ledger: ProbeLedger | None, batch: int, note,
                    inflight: dict[int, Future], max_tran_ns: float | None = None):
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

    cancelled, spent, _left = _dispatch(
        tech, route, missing, cancel, simulate_fn, ledger, batch, done, failures,
        say=say, on_failure=lambda n, e: note(n, e, "even"),
        stop=lambda: decided() is not None, inflight=inflight, max_tran_ns=max_tran_ns)
    if cancelled:
        return None, [], "cancelled"
    chosen = decided()
    if chosen is None:
        return None, [], "budget" if spent else None
    unresolved = [k for k in counts if k < chosen and k in failures]
    return done[chosen], unresolved, None


def _fix_polarity(tech: Tech, route: RouteInputs, odd_probe: ProbeResult, max_tran_s: float,
                  cancel: CancelToken | None, say, simulate_fn,
                  done: dict[int, ProbeResult], failures: dict[int, SimulationFailed],
                  ledger: ProbeLedger | None, batch: int, note,
                  inflight: dict[int, Future], max_tran_ns: float | None = None,
                  sigma_multiplier: float = 0.0):
    """Choose between the restorer and the next even N by late variation delay. Returns the
    fix, the probe to report, both candidate delays, any warnings, the extra probes
    and why the phase stopped early ("cancelled" or "budget") when it did."""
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
            ledger, batch, note, inflight, max_tran_ns=max_tran_ns)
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
        except BudgetExhausted:
            interrupted = "budget"
        except SimulationFailed as e:
            note(n, e, "restorer")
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
          sigma: float | None = None) -> SolveResult:
    """Return the smallest N whose worst stage-end transition is within the limit.

    `batch` is how many N values are probed at once; the default is half the
    machine's workers. The optimizer runs many candidates at once and passes 1,
    so its width goes to the candidate wave instead. A `ledger` charges every new
    probe when it is admitted and shares one launch between concurrent requests for
    the same key."""
    validate_route(tech.cfg, tech.catalog, tech.stack, route,
                   wire_rc_backend=getattr(tech, "wire_rc_backend", None))
    if route.sides.active:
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
    max_stages = tech.cfg.max_stages
    batch = max(1, tech.workers // 2) if batch is None else max(1, batch)
    say = progress or (lambda _msg: None)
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
    scope = ledger.scope() if ledger is not None else None
    cell = tech.catalog.get(route.vth, route.family, route.drive)

    done: dict[int, ProbeResult] = {}
    failures: dict[int, SimulationFailed] = {}
    failed: list[dict] = []
    status = "cannot_meet"
    error: str | None = None
    error_logs: tuple[str, ...] = ()
    chosen: ProbeResult | None = None
    wire = None
    # The extraction runs on this machine even when the probes go to a farm, so
    # concurrent solves share the Tech's preparation slots. A stand-in without
    # them prepares at once.
    slots = getattr(tech, "preparation", None)
    try:
        with slots.hold(cancel) if slots is not None else nullcontext():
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

    if getattr(tech.cfg, "scan_start", "liberty") == "liberty":
        seed = stage_seed(cell, wire, route, max_tran_ns, max_stages)
        say(seed.note)
        log.info(seed.note)
    else:
        seed = StageSeed(1, None, None, "")
    # One count of slack for a wide batch: its first dispatch may still pass
    # below the estimate, and a batch of one probes the estimate itself first.
    floor = seed.n if batch == 1 else max(1, seed.n - 1)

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

    def verdict_now():
        return _decide(done, failures, max_tran_s, max_stages, floor)

    def reuse_for_even(n: int) -> bool:
        if not cell.inverting or tech.cfg.polarity_policy not in ("auto", "even"):
            return False
        kind, chosen_n = verdict_now()
        return kind == "met" and chosen_n % 2 == 1 and n > chosen_n and n % 2 == 0

    cancelled, spent, inflight = _dispatch(
        tech, route, range(floor, max_stages + 1), cancel, simulate_fn, scope, batch,
        done, failures, say=say, on_probe=on_probe,
        on_failure=lambda n, e: note(n, e, "scan"),
        stop=lambda: verdict_now() is not None, reuse=reuse_for_even,
        max_tran_ns=max_tran_ns)
    verdict = verdict_now()
    if cancelled:
        status = "cancelled"
    elif verdict is not None:
        kind, n = verdict
        if kind == "failed":
            status, error = "failed", str(failures[n])
            error_logs = tuple(str(x) for x in failures[n].log_paths)
        else:
            status, chosen = "met", done[n]
    elif spent:
        status = "budget"
    else:
        status = "cannot_meet"

    if status == "met" and chosen is not None and chosen.n_stages == floor and floor > 1:
        # The estimate may have overshot: search downward for the smallest
        # passing count below the floor before certifying anything. Infeasible
        # counts are non-passing here, exactly as in the up phase.
        for future, token in inflight.values():
            token.cancel()
            future.cancel()
        for future, _token in inflight.values():
            if not future.cancelled():
                future.exception()  # reap work before searching downward
        inflight = {}
        lo_fail, hi_pass, first_round = 0, floor, True
        while hi_pass - lo_fail > 1:
            if hi_pass - lo_fail <= batch:
                candidates = list(range(lo_fail + 1, hi_pass))
            elif first_round:
                candidates = list(range(hi_pass - batch, hi_pass))
            else:
                candidates = sorted({lo_fail + round((hi_pass - lo_fail) * (i + 1)
                                                     / (batch + 1))
                                     for i in range(batch)})
            first_round = False
            down_cancelled, down_spent, _left = _dispatch(
                tech, route, candidates, cancel, simulate_fn, scope, batch, done, failures,
                say=say, on_probe=on_probe,
                on_failure=lambda n, e: note(n, e, "scan"), max_tran_ns=max_tran_ns)
            if down_cancelled:
                status, chosen = "cancelled", None
                break
            if down_spent:
                status, chosen = "budget", None
                break
            failed_here = [n for n in candidates if n in failures]
            if failed_here:
                n = min(failed_here)
                status, error = "failed", str(failures[n])
                error_logs = tuple(str(x) for x in failures[n].log_paths)
                chosen = None
                break
            hi_pass = min(n for n in done if done[n].worst_tran_s() <= max_tran_s)
            lo_fail = max([n for n in done
                           if n < hi_pass and done[n].worst_tran_s() > max_tran_s],
                          default=0)
        else:
            chosen = done[hi_pass]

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
    warnings: list[str] = []
    extra_probes: list[ProbeResult] = []
    polarity_fix = polarity_even = polarity_restorer = None
    if chosen is not None and cell.inverting and chosen.n_stages % 2 == 1:
        interrupted = None
        try:
            (polarity_fix, chosen, polarity_even, polarity_restorer, warnings,
             extra_probes, interrupted) = _fix_polarity(
                tech, route, chosen, max_tran_s, cancel, say, simulate_fn, done,
                failures, scope, batch, note, inflight, max_tran_ns=max_tran_ns,
                sigma_multiplier=sigma_multiplier)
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
            if interrupted == "budget":
                warnings = ["[polarity] the polarity fix was not evaluated: the probe "
                            "budget ran out"]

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
        cell_count = chosen.n_stages + (1 if restorer is not None else 0)
        cell_area = chosen.n_stages * cell.width_um * cell.height_um
        if restorer is not None:
            cell_area += restorer.width_um * restorer.height_um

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
                            chosen.n_stages)

    probes = [*(done[n] for n in done), *extra_probes]
    if scope is not None:
        # What this solve spent, counted at admission: a probe that failed still launched.
        simulated, cached, ngspice_runs = scope.launched, scope.hits, scope.runs
    else:
        simulated = sum(not p.cached for p in probes)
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
        sigma_multiplier=sigma_multiplier, geometry=geometry, start_n=seed.n)
    log.info("done: %s, N=%s, %.2f s, %d simulated, %d cached", status,
             result.n_stages, result.seconds, result.simulated, result.cached)
    append_jsonl(tech.cache_dir / "solves.jsonl", result.to_json())
    return result
