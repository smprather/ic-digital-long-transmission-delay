"""Stage-count solve: the smallest passing N, found by a batched upward scan."""

import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from datetime import UTC, datetime

from longhaul import outputs
from longhaul.cache import append_jsonl, run_settings
from longhaul.errors import Cancelled, SimulationFailed
from longhaul.logging_setup import logger
from longhaul.model import (
    RouteFacts, RouteInputs, end_spec, route_facts, validate_route,
)
from longhaul.ngspice import CancelToken, raise_if_cancelled
from longhaul.probe import ProbeResult, simulate
from longhaul.tech import Tech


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
            "polarity_fix": self.polarity_fix,
            "polarity_delay_even_s": self.polarity_delay_even_s,
            "polarity_delay_restorer_s": self.polarity_delay_restorer_s,
            "warnings": list(self.warnings),
            "sweep_id": self.sweep_id,
            "timestamp": datetime.now(UTC).isoformat(),
        }
        # The registry names are the JSON field names, so the panel, the CLI, the
        # sweep CSV and the plots all read one vocabulary.
        doc.update(outputs.values(self))
        return doc


def _worst_delay(probe: ProbeResult) -> float:
    return max(probe.delay_rise_s, probe.delay_fall_s)


def _even_candidate(tech: Tech, route: RouteInputs, first_even: int, max_tran_s: float,
                    cancel: CancelToken | None, say, simulate_fn, done: dict[int, ProbeResult],
                    batch: int) -> ProbeResult | None:
    """The smallest passing even N above the odd one, reusing probes already made."""
    if first_even in done and done[first_even].worst_tran_s() <= max_tran_s:
        return done[first_even]
    n = first_even
    while n <= tech.cfg.max_stages:
        # A window that always covers at least two even counts, so no even N is
        # skipped between windows.
        window = [k for k in range(n, min(n + 2 * batch, tech.cfg.max_stages + 1))
                  if k % 2 == 0]
        if not window:
            break
        if cancel is not None and cancel.cancelled:
            raise Cancelled("cancelled")
        # A count the base scan already probed (and failed) is reused, not re-run.
        counts = [k for k in window if k not in done]
        if counts:
            say(f"probing even N={counts[0]}..{counts[-1]}")
            with ThreadPoolExecutor(len(counts)) as pool:
                futures = [(k, pool.submit(simulate_fn, tech, route, k, cancel))
                           for k in counts]
            for k, future in futures:
                try:
                    probe = future.result()
                except Cancelled:
                    raise
                except SimulationFailed:
                    continue
                done[k] = probe
                say(f"N={k}: worst {probe.worst_tran_s() * 1e9:.3f} ns")
        for k in window:
            if k in done and done[k].worst_tran_s() <= max_tran_s:
                return done[k]
        n = window[-1] + 2
    return None


def _fix_polarity(tech: Tech, route: RouteInputs, odd_probe: ProbeResult, max_tran_s: float,
                  cancel: CancelToken | None, say, simulate_fn,
                  done: dict[int, ProbeResult],
                  batch: int) -> tuple[str, ProbeResult, float | None,
                                      float | None, list[str], list[ProbeResult]]:
    """Choose between the restorer and the next even N. Returns the fix, the probe to report,
    both candidate delays and any warnings."""
    cfg = tech.cfg
    policy = cfg.polarity_policy
    n = odd_probe.n_stages
    warnings: list[str] = []
    extras: list[ProbeResult] = []
    even_probe = restorer_probe = None
    even_delay = restorer_delay = None

    if policy in ("auto", "even"):
        even_probe = _even_candidate(tech, route, n + 1, max_tran_s, cancel, say, simulate_fn,
                                     done, batch)
        if even_probe is not None:
            even_delay = _worst_delay(even_probe)
    if policy in ("auto", "restorer"):
        end = end_spec(cfg, tech.catalog, route, "restorer")
        try:
            restorer_probe = simulate_fn(tech, route, n, cancel, end=end)
        except Cancelled:
            raise
        except SimulationFailed as e:
            warnings.append(f"[polarity] the restorer probe at N={n} failed: {e}")
            restorer_probe = None
        if restorer_probe is not None:
            extras.append(restorer_probe)
            # The restorer's own output transition counts too: every transition
            # in the probe, not only the stage ends.
            worst = restorer_probe.worst_tran_s()
            if worst > max_tran_s:
                warnings.append(
                    f"[polarity] the restorer output transition at N={n} is "
                    f"{worst * 1e9:.3f} ns, over the {max_tran_s * 1e9:.3f} ns limit; "
                    f"the restorer fix is not used (check [polarity] in the config)")
                restorer_probe = None

    if restorer_probe is not None:
        restorer_delay = _worst_delay(restorer_probe)
    if restorer_probe is not None and (even_probe is None or restorer_delay <= even_delay):
        return "restorer", restorer_probe, even_delay, restorer_delay, warnings, extras
    if even_probe is not None:
        return "even", even_probe, even_delay, restorer_delay, warnings, extras
    warnings.append(
        f"[polarity] N={n} inverts the polarity and no fix is available: the restorer "
        f"failed and no even count up to {cfg.max_stages} passes")
    return "none", odd_probe, even_delay, restorer_delay, warnings, extras


def solve(tech: Tech, route: RouteInputs, max_tran_ns: float,
          cancel: CancelToken | None = None,
          progress: Callable[[str], None] | None = None,
          simulate_fn=simulate, sweep_id: str | None = None,
          batch: int | None = None) -> SolveResult:
    """Return the smallest N whose worst stage-end transition is within the limit.

    `batch` is how many N values are probed at once; the default is half the
    machine's workers. The optimizer runs many candidates at once and passes 1,
    so its width goes to the candidate wave instead."""
    validate_route(tech.cfg, tech.catalog, tech.stack, route)
    start = time.monotonic()
    max_tran_s = max_tran_ns * 1e-9
    max_stages = tech.cfg.max_stages
    batch = max(1, tech.workers // 2) if batch is None else max(1, batch)
    say = progress or (lambda _msg: None)
    log = logger("solve")
    log.debug("route %s/%s %s L=%g, limit %g ns, batch %d", route.vth, route.family,
              route.layer, route.length_um, max_tran_ns, batch)
    # A Tech stand-in that predates the keyword still works when nothing can be cancelled.
    cancellable = {"cancel": cancel} if cancel is not None else {}

    done: dict[int, ProbeResult] = {}
    status = "cannot_meet"
    error: str | None = None
    error_logs: tuple[str, ...] = ()
    chosen: ProbeResult | None = None
    wire = None
    try:
        # Warm the Magic cache once; otherwise every first-batch probe misses and extracts
        # at once.
        raise_if_cancelled(cancel)
        say("preparing: wire capacitance extraction")
        wire = tech.wire(route, end_cell=None, **cancellable)
        # Likewise extract the cells once; a cold batch would otherwise extract the same
        # cell in every worker at once.
        raise_if_cancelled(cancel)
        say("preparing: cell extraction and reduction")
        tech.cell_netlists(tech.cells_for(route, end_spec(tech.cfg, tech.catalog, route)),
                           **cancellable)
    except Cancelled:
        pass  # the token is set, so the scan below stops before its first probe

    first = 1
    while first <= max_stages:
        if cancel is not None and cancel.cancelled:
            status = "cancelled"
            break
        counts = range(first, min(first + batch - 1, max_stages) + 1)
        say(f"probing N={counts[0]}..{counts[-1]}")
        log.debug("probing N=%d..%d of at most %d", counts[0], counts[-1], max_stages)
        with ThreadPoolExecutor(len(counts)) as pool:
            futures = [(n, pool.submit(simulate_fn, tech, route, n, cancel)) for n in counts]
        failures: dict[int, SimulationFailed] = {}
        cancelled = False
        for n, future in futures:
            try:
                probe = future.result()
            except Cancelled:
                cancelled = True
                continue
            except SimulationFailed as e:
                failures[n] = e
                continue
            done[n] = probe
            say(f"N={n}: worst {probe.worst_tran_s() * 1e9:.3f} ns")
            log.info("N=%d: worst %.3f ns (limit %.3f) %s", n,
                     probe.worst_tran_s() * 1e9, max_tran_ns,
                     "pass" if probe.worst_tran_s() <= max_tran_s else "over")
        if cancelled or (cancel is not None and cancel.cancelled):
            status = "cancelled"
            break
        passing = [n for n in counts if n in done and done[n].worst_tran_s() <= max_tran_s]
        # A failure only matters below the first pass: the answer is the smallest passing N.
        blocking = [n for n in counts if n in failures and (not passing or n < passing[0])]
        if blocking:
            status, error = "failed", str(failures[blocking[0]])
            error_logs = tuple(str(x) for x in failures[blocking[0]].log_paths)
            break
        if passing:
            status, chosen = "met", done[passing[0]]
            break
        first += batch

    ordered = sorted(done)
    best_n = best = None
    if chosen is not None:
        best_n, best = chosen.n_stages, chosen.worst_tran_s()
    elif ordered:
        best_n = min(ordered, key=lambda n: (done[n].worst_tran_s(), n))
        best = done[best_n].worst_tran_s()

    # Polarity. An inverting cell flips the edge once per stage, so an odd N
    # arrives inverted. The fix is either a restorer cell at B or the smallest
    # passing even N above it, whichever has the lower delay.
    cell = tech.catalog.get(route.vth, route.family, route.drive)
    warnings: list[str] = []
    extra_probes: list[ProbeResult] = []
    polarity_fix = polarity_even = polarity_restorer = None
    if chosen is not None and cell.inverting and chosen.n_stages % 2 == 1:
        interrupted = False
        try:
            (polarity_fix, chosen, polarity_even, polarity_restorer, warnings,
             extra_probes) = _fix_polarity(
                tech, route, chosen, max_tran_s, cancel, say, simulate_fn, done, batch)
        except Cancelled:
            interrupted = True
        # A cancel can also land while a cached candidate returns normally, so
        # re-check the token: half a polarity phase is not a "met" result.
        if interrupted or (cancel is not None and cancel.cancelled):
            status, chosen = "cancelled", None
            polarity_fix = polarity_even = polarity_restorer = None
            warnings, extra_probes = [], []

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
        facts = route_facts(tech.cfg, tech.pvt, tech.catalog, route, wire, end,
                            chosen.n_stages)

    result = SolveResult(
        route=route, max_tran_s=max_tran_s, status=status,
        n_stages=chosen.n_stages if chosen else None, probe=chosen,
        best_n=best_n, best_worst_tran_s=best,
        probe_keys=tuple(
            [{"n": n, "key": done[n].key, "cached": done[n].cached} for n in sorted(done)]
            + [{"n": p.n_stages, "key": p.key, "cached": p.cached} for p in extra_probes]),
        simulated=sum(not p.cached for p in [*(done[n] for n in done), *extra_probes]),
        cached=sum(p.cached for p in [*(done[n] for n in done), *extra_probes]),
        # A cached probe reports the runs that produced it; count only this solve's.
        ngspice_runs=sum(p.ngspice_runs for p in [*(done[n] for n in done), *extra_probes]
                         if not p.cached),
        seconds=time.monotonic() - start,
        cell_count=cell_count, cell_area_um2=cell_area, error=error,
        error_logs=error_logs, settings=run_settings(tech),
        facts=facts, polarity_fix=polarity_fix,
        polarity_delay_even_s=polarity_even, polarity_delay_restorer_s=polarity_restorer,
        warnings=tuple(warnings), sweep_id=sweep_id)
    log.info("done: %s, N=%s, %.2f s, %d simulated, %d cached", status,
             result.n_stages, result.seconds, result.simulated, result.cached)
    append_jsonl(tech.cache_dir / "solves.jsonl", result.to_json())
    return result
