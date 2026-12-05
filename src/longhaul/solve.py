"""Stage-count solve: the smallest passing N, found by a batched upward scan."""

import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from datetime import UTC, datetime

from longhaul import outputs
from longhaul.cache import append_jsonl, run_settings
from longhaul.errors import Cancelled, SimulationFailed
from longhaul.model import RouteFacts, RouteInputs, validate_route
from longhaul.ngspice import CancelToken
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
            "timestamp": datetime.now(UTC).isoformat(),
        }
        # The registry names are the JSON field names, so the panel, the CLI, the
        # sweep CSV and the plots all read one vocabulary.
        doc.update(outputs.values(self))
        return doc


def solve(tech: Tech, route: RouteInputs, max_tran_ns: float,
          cancel: CancelToken | None = None,
          progress: Callable[[str], None] | None = None,
          simulate_fn=simulate) -> SolveResult:
    """Return the smallest N whose worst stage-end transition is within the limit."""
    validate_route(tech.cfg, tech.catalog, tech.stack, route)
    # Warm the Magic cache once; otherwise every first-batch probe misses and extracts at once.
    tech.wire(route)
    start = time.monotonic()
    max_tran_s = max_tran_ns * 1e-9
    max_stages = tech.cfg.max_stages
    batch = max(1, tech.workers // 2)
    say = progress or (lambda _msg: None)

    done: dict[int, ProbeResult] = {}
    status = "cannot_meet"
    error: str | None = None
    error_logs: tuple[str, ...] = ()
    chosen: ProbeResult | None = None

    first = 1
    while first <= max_stages:
        if cancel is not None and cancel.cancelled:
            status = "cancelled"
            break
        counts = range(first, min(first + batch - 1, max_stages) + 1)
        say(f"probing N={counts[0]}..{counts[-1]}")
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

    cell_count = cell_area = None
    if chosen is not None:
        cell = tech.catalog.get(route.vth, route.family, route.drive)
        cell_count = chosen.n_stages
        cell_area = chosen.n_stages * cell.width_um * cell.height_um

    result = SolveResult(
        route=route, max_tran_s=max_tran_s, status=status,
        n_stages=chosen.n_stages if chosen else None, probe=chosen,
        best_n=best_n, best_worst_tran_s=best,
        probe_keys=tuple({"n": n, "key": done[n].key, "cached": done[n].cached}
                         for n in ordered),
        simulated=sum(not done[n].cached for n in ordered),
        cached=sum(done[n].cached for n in ordered),
        # A cached probe reports the runs that produced it; count only this solve's.
        ngspice_runs=sum(done[n].ngspice_runs for n in ordered if not done[n].cached),
        seconds=time.monotonic() - start,
        cell_count=cell_count, cell_area_um2=cell_area, error=error,
        error_logs=error_logs, settings=run_settings(tech))
    append_jsonl(tech.cache_dir / "solves.jsonl", result.to_json())
    return result
