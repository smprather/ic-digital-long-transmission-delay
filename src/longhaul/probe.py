"""One probe: both input edges simulated in parallel, cached by key."""

import dataclasses
import json
import os
import shutil
import time
import uuid
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from longhaul.cache import append_jsonl, probe_key, publish_atomic, run_settings
from longhaul.deck import build_deck
from longhaul.errors import Cancelled, SimulationFailed
from longhaul.model import EndSpec, RouteInputs
from longhaul.ngspice import CancelToken, run_with_retry
from longhaul.tech import Tech


@dataclass(frozen=True)
class ProbeResult:
    """Raw measurements of one probe. Transition times are in Liberty table units."""

    key: str
    n_stages: int
    stage_length_um: float
    delay_rise_s: float  # rising-input deck
    delay_fall_s: float  # falling-input deck
    tran_rise_s: tuple[float, ...]  # stage-end transitions, rising-input deck
    tran_fall_s: tuple[float, ...]
    run_dir: Path
    seconds: float
    ngspice_runs: int
    cached: bool
    end_kind: str = "end_load"  # "open", "end_load" or "restorer"
    end_cell: str | None = None
    end_fanout: int = 1
    energy_rise_j: float | None = None
    energy_fall_j: float | None = None
    i_init_rise_a: float | None = None  # mean route-rail current before the edge
    i_init_fall_a: float | None = None
    t_settle_rise_s: float | None = None  # end-of-line node at 99% of its swing
    t_settle_fall_s: float | None = None
    tran_step_ps: float | None = None  # the step the decks actually ran with

    def worst_tran_s(self) -> float:
        return max(*self.tran_rise_s, *self.tran_fall_s)

    def to_json(self) -> dict:
        d = {f.name: getattr(self, f.name) for f in dataclasses.fields(self)
             if f.name not in ("run_dir", "cached")}
        d["tran_rise_s"] = list(self.tran_rise_s)
        d["tran_fall_s"] = list(self.tran_fall_s)
        return d

    @classmethod
    def from_json(cls, d: dict, run_dir: Path, cached: bool = True) -> "ProbeResult":
        """Every field is required: a record from an older version raises KeyError,
        which the cache treats as a miss."""
        return cls(
            key=d["key"], n_stages=d["n_stages"], stage_length_um=d["stage_length_um"],
            delay_rise_s=d["delay_rise_s"], delay_fall_s=d["delay_fall_s"],
            tran_rise_s=tuple(d["tran_rise_s"]), tran_fall_s=tuple(d["tran_fall_s"]),
            run_dir=run_dir, seconds=d["seconds"], ngspice_runs=d["ngspice_runs"],
            cached=cached,
            end_kind=d["end_kind"], end_cell=d["end_cell"], end_fanout=d["end_fanout"],
            energy_rise_j=d["energy_rise_j"], energy_fall_j=d["energy_fall_j"],
            i_init_rise_a=d["i_init_rise_a"], i_init_fall_a=d["i_init_fall_a"],
            t_settle_rise_s=d["t_settle_rise_s"], t_settle_fall_s=d["t_settle_fall_s"],
            tran_step_ps=d["tran_step_ps"])


def _read_cached(final: Path) -> ProbeResult | None:
    """The published probe in `final`, or None when it is missing or unreadable."""
    try:
        record = json.loads((final / "result.json").read_text())
        return ProbeResult.from_json(record, final, cached=True)
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _write_synced(path: Path, text: str) -> None:
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())


def _move_to_failed(src: Path, probes: Path, name: str) -> Path:
    dest = probes / "failed" / f"{name}-{uuid.uuid4().hex}"
    dest.parent.mkdir(exist_ok=True)
    os.rename(src, dest)
    return dest


def simulate(tech: Tech, route: RouteInputs, n_stages: int,
             cancel: CancelToken | None = None,
             end: EndSpec | None = None,
             netlists: Mapping[str, Path] | None = None) -> ProbeResult:
    """Simulate the route as `n_stages` stages, or return the cached probe."""
    wire = tech.wire(route)
    key = probe_key(tech, route, n_stages, wire, end=end, netlists=netlists)
    probes = tech.cache_dir / "probes"
    final = probes / key
    cached = _read_cached(final)
    if cached is not None:
        return cached

    probes.mkdir(parents=True, exist_ok=True)
    staging = probes / f".staging-{key}-{uuid.uuid4().hex}"
    staging.mkdir()
    start = time.monotonic()

    def run(edge: str):
        def make_deck(tstop_s):
            return build_deck(tech.cfg, tech.pvt, tech.th, tech.catalog, route, wire,
                              n_stages, edge, tstop_s, end=end, netlists=netlists)
        return run_with_retry(make_deck, staging, cancel)

    outcomes, errors = {}, {}
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = {edge: pool.submit(run, edge) for edge in ("rise", "fall")}
        # The pool context waited for both futures.
        for edge, future in futures.items():
            try:
                outcomes[edge] = future.result()
            except SimulationFailed as e:
                errors[edge] = e
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    if errors:
        if (cancel is not None and cancel.cancelled) or any(
                isinstance(e, Cancelled) for e in errors.values()):
            shutil.rmtree(staging, ignore_errors=True)
            raise Cancelled("cancelled")
        edge, error = next(iter(errors.items()))  # the rise deck's, when both failed
        failed = _move_to_failed(staging, probes, key)
        logs = sorted(failed.glob("*.log"), key=lambda p: (p.name != f"{edge}.log", p.name))
        raise SimulationFailed(f"{edge}-input deck: {error}", logs)
    (rise_deck, rise), (fall_deck, fall) = outcomes["rise"], outcomes["fall"]

    def trans(deck, out):
        return tuple(out.values[f"tr_{k}"] / deck.derate for k in range(1, n_stages + 1))

    result = ProbeResult(
        key=key, n_stages=n_stages, stage_length_um=route.length_um / n_stages,
        delay_rise_s=rise.values["delay"], delay_fall_s=fall.values["delay"],
        tran_rise_s=trans(rise_deck, rise), tran_fall_s=trans(fall_deck, fall),
        run_dir=final, seconds=time.monotonic() - start,
        ngspice_runs=rise.runs + fall.runs, cached=False)
    record = {**result.to_json(), "route": dataclasses.asdict(route),
              "settings": run_settings(tech), "timestamp": datetime.now(UTC).isoformat()}
    _write_synced(staging / "result.json", json.dumps(record, indent=2, sort_keys=True))
    if final.exists() and _read_cached(final) is None:
        # A published probe that cannot be read: set it aside so this one takes its place.
        try:
            _move_to_failed(final, probes, f"{key}-unreadable")
        except FileNotFoundError:
            pass  # another process moved it first
    if publish_atomic(staging, final):
        append_jsonl(tech.cache_dir / "probes.jsonl", record)
    return result
