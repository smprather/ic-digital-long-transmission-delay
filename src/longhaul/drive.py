"""Measured cell drive resistance from one tiny local transient deck per cell."""

from __future__ import annotations

import json
import math
import os
import shutil
import threading
import uuid
from collections.abc import Callable, Sequence
from pathlib import Path

from longhaul.cache import _digest, drive_key_parts
from longhaul.config import DEFAULT_DECK_TIMEOUT_MIN, resolve_models
from longhaul.deck import (
    Circuit,
    Deck,
    _cell_lines,
    deck_from_circuit,
    render_ngspice,
)
from longhaul.errors import Cancelled, ConfigError, SimulationFailed
from longhaul.execution import LocalExecutor, ProbeExecutor, ProbeJob
from longhaul.logging_setup import logger
from longhaul.measure import Crossing, Measure, Signal
from longhaul.ngspice import CancelToken, raise_if_cancelled
from longhaul.spectre import refuse_osdi, render_spectre

# One pulse captures both output edges; 1 ps resolves 50% crossings to well
# inside a percent of the measured slopes.
DRIVE_EDGE = "drive"
DRIVE_STEP_PS = 1.0
DRIVE_T0_S = 1.0e-9
DRIVE_T1_S = 10.0e-9
DRIVE_TSTOP_S = 20.0e-9
LOAD_C1_FACTOR = 4.0
LOAD_C2_FACTOR = 16.0

_MEASURE_NAMES = ("in_rise", "in_fall", "o1_rise", "o1_fall", "o2_rise", "o2_fall")
_CROSSINGS = (
    ("in_rise", "in", "rise"),
    ("in_fall", "in", "fall"),
    ("o1_rise", "out1", "rise"),
    ("o1_fall", "out1", "fall"),
    ("o2_rise", "out2", "rise"),
    ("o2_fall", "out2", "fall"),
)

_ATTR_LOCK = threading.Lock()
_LOCKS_GUARD = threading.Lock()
_CELL_LOCKS: dict[tuple[str, str], threading.Lock] = {}


def _memo_for(tech) -> dict[str, float]:
    memo = getattr(tech, "_drive_memo", None)
    if memo is not None:
        return memo
    with _ATTR_LOCK:
        memo = getattr(tech, "_drive_memo", None)
        if memo is None:
            memo = {}
            try:
                tech._drive_memo = memo
            except (AttributeError, TypeError):
                return memo  # an immutable stand-in still memoises within the call
        return memo


def _lock_for(tech, cell_name: str) -> threading.Lock:
    cache = getattr(tech, "cache_dir", "")
    try:
        key = (str(Path(cache).resolve()), cell_name)
    except (TypeError, OSError):
        key = (str(cache), cell_name)
    with _LOCKS_GUARD:
        lock = _CELL_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _CELL_LOCKS[key] = lock
        return lock


def _simulator_args(tech) -> tuple[str, ...]:
    backend = getattr(tech, "transient_backend", None)
    args = tuple(getattr(backend, "simulator_args", ()))
    if args:
        return args
    return tuple(getattr(tech.cfg, "simulator_args", ()))


def _uses_spectre(tech) -> bool:
    if getattr(tech.cfg, "simulator", "ngspice") == "spectre":
        return True
    backend = getattr(tech, "transient_backend", None)
    return getattr(backend, "name", None) == "spectre"


def _deck_timeout_min(tech) -> float:
    return float(getattr(tech.cfg, "deck_timeout_min", DEFAULT_DECK_TIMEOUT_MIN))


def measure_drive_ohms(tech, cell, *, cancel: CancelToken | None = None,
                       executor: ProbeExecutor | None = None,
                       progress: Callable[[str], None] | None = None) -> float:
    """Measure `cell`'s drive resistance through `tech.drive_ohms`, on the
    study's executor so it runs where the study's probes run."""
    return tech.drive_ohms(cell, cancel=cancel, executor=executor, progress=progress)


def _executor_for(tech, executor: ProbeExecutor | None) -> ProbeExecutor:
    if executor is not None:
        return executor
    client_of = getattr(tech, "client", None)
    client = client_of() if callable(client_of) else None
    return LocalExecutor(tech.transient_backend, client=client)


def _drive_job(tech, deck: Deck, key: str, args: Sequence[str]) -> ProbeJob:
    backend = tech.transient_backend
    sim_args = tuple(args)
    identity_for_args = getattr(backend, "identity_for_args", None)
    identity = (identity_for_args(sim_args) if callable(identity_for_args)
                else backend.identity)
    return ProbeJob(
        key=key,
        make_deck=lambda _edge, _tstop: deck,
        retries=0,
        decks=(DRIVE_EDGE,),
        backend_identity=identity,
        simulator_identity=getattr(backend, "simulator_identity", ""),
        simulator_args=sim_args,
        deck_timeout_min=_deck_timeout_min(tech),
    )


def _pwl(points: list[tuple[float, float]]) -> str:
    tokens = []
    for seconds, volts in points:
        tokens.append(f"{seconds:.12g} {volts:.6g}")
    return "PWL(" + " ".join(tokens) + ")"


def _build_deck(tech, cell, netlist: Path) -> Deck:
    """The tiny drive deck: pre-driver -> two cell copies driving 4*Cin, 16*Cin."""
    cfg = tech.cfg
    models = resolve_models(cfg.models, tech.pvt.corner, [cell.vth])
    vdd = tech.pvt.voltage
    cin = cell.input_cap_f
    c1, c2 = LOAD_C1_FACTOR * cin, LOAD_C2_FACTOR * cin
    ramp = cfg.stimulus_ramp_ns * 1e-9
    level = 0.5 * vdd
    title = f"* longhaul drive measurement: {cell.name}"
    header = (
        (f"* One pre-driver copy of {cell.name} drives two copies, loaded with "
         f"{LOAD_C1_FACTOR:g}*Cin and {LOAD_C2_FACTOR:g}*Cin."),
        (f"* Pre-driver input: ideal full-swing ramp of {ramp:.12g} s"
         + ("; the cell is inverting." if cell.inverting else "; non-inverting.")),
        "* Comment lines are documentation only; the drive cache key ignores them.",
    )
    elements = [f"VDD vdd 0 {vdd:.6g}"]
    points = [
        (0.0, 0.0),
        (DRIVE_T0_S, 0.0),
        (DRIVE_T0_S + ramp, vdd),
        (DRIVE_T1_S, vdd),
        (DRIVE_T1_S + ramp, 0.0),
        (DRIVE_TSTOP_S, 0.0),
    ]
    elements.append(f"VIN pre 0 {_pwl(points)}")
    elements += _cell_lines(cell, "P", "pre", "in", 0.0, "vdd")
    elements += _cell_lines(cell, "1", "in", "out1", 0.0, "vdd")
    elements += _cell_lines(cell, "2", "in", "out2", 0.0, "vdd")
    elements.append(f"C1 out1 0 {c1:.12g}")
    elements.append(f"C2 out2 0 {c2:.12g}")
    measures = tuple(
        Measure(name, "when", targ=Crossing(Signal("v", node), level, edge))
        for name, node, edge in _CROSSINGS
    )
    circuit = Circuit(
        title=title,
        temperature_c=tech.pvt.temperature,
        models=models,
        includes=(netlist,),
        elements=tuple(elements),
        nodesets=(),
        step_ps=DRIVE_STEP_PS,
        tstop_s=DRIVE_TSTOP_S,
        measures=measures,
        waveform=(Signal("v", "in"), Signal("v", "out1"), Signal("v", "out2")),
        edge=DRIVE_EDGE,
        n_stages=0,
        names=_MEASURE_NAMES,
        derate=1.0,
        end=None,
        header=header,
        deck_lines=cfg.deck_lines,
    )
    if _uses_spectre(tech):
        refuse_osdi(cfg)
        return deck_from_circuit(circuit, render_spectre(circuit))
    return deck_from_circuit(circuit, render_ngspice(circuit, cfg.osdi))


def _drive_deck_and_key(tech, cell, cancel: CancelToken | None):
    with _pinned(tech):
        netlist = tech.cell_netlists([cell], cancel=cancel)[cell.name]
        raise_if_cancelled(cancel)
        deck = _build_deck(tech, cell, netlist)
    args = _simulator_args(tech)
    parts = drive_key_parts(tech, cell, deck, simulator_args=args)
    return deck, _digest(parts), args


class _pinned:
    def __init__(self, tech):
        self.paths = getattr(tech, "run", None)

    def __enter__(self):
        from longhaul.run_dir import pinned_run_paths

        self._ctx = pinned_run_paths(self.paths)
        return self._ctx.__enter__()

    def __exit__(self, *exc):
        return self._ctx.__exit__(*exc)


def _read_record(path: Path) -> float | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    value = data.get("drive_ohms")
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or not (math.isfinite(value) and value > 0)):
        return None
    return float(value)


def _cached(tech, key: str) -> float | None:
    own = Path(tech.cache_dir) / "drive" / f"{key}.json"
    value = _read_record(own)
    if value is not None:
        return value
    for other in getattr(tech, "cache_from", ()):
        value = _read_record(Path(other) / "drive" / f"{key}.json")
        if value is not None:
            return value
    return None


def _write_record(tech, key: str, record: dict) -> None:
    directory = Path(tech.cache_dir) / "drive"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{key}.json"
    temp = directory / f".{key}.{uuid.uuid4().hex}.tmp"
    temp.write_text(json.dumps(record, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(temp, path)


def _failure(cell, staging: Path, drive_dir: Path, error: Exception) -> ConfigError:
    failed_root = drive_dir / "failed"
    target = failed_root / f"{cell.name}-{uuid.uuid4().hex[:8]}"
    try:
        failed_root.mkdir(parents=True, exist_ok=True)
        os.replace(staging, target)
    except OSError:
        target = staging
    log = target / f"{DRIVE_EDGE}.log"
    return ConfigError(
        f"cell {cell.name}: drive resistance measurement failed: {error}; log {log}")


def cell_drive_ohms(tech, cell, cancel: CancelToken | None = None,
                    executor: ProbeExecutor | None = None,
                    progress: Callable[[str], None] | None = None) -> float:
    """The cell's measured output drive resistance in ohms, lazily cached.

    The deck is one tiny run per cell on the study's executor: a copy of the
    cell (the pre-driver) drives two copies of it loaded with C1 = 4*Cin and
    C2 = 16*Cin. The 50%-50% delays give the larger edge's slope
    (d2-d1)/(C2-C1).
    """
    raise_if_cancelled(cancel)
    lock = _lock_for(tech, cell.name)
    while not lock.acquire(timeout=0.05):
        raise_if_cancelled(cancel)
    try:
        raise_if_cancelled(cancel)
        memo = _memo_for(tech)
        deck, key, args = _drive_deck_and_key(tech, cell, cancel)
        hit = memo.get(key)
        if hit is not None:
            return hit
        hit = _cached(tech, key)
        if hit is not None:
            memo[key] = hit
            return hit
        drive_dir = Path(tech.cache_dir) / "drive"
        drive_dir.mkdir(parents=True, exist_ok=True)
        staging = drive_dir / f".staging-{cell.name}-{uuid.uuid4().hex}"
        staging.mkdir()
        log = logger("drive")
        job = _drive_job(tech, deck, key, args)
        runner = _executor_for(tech, executor)
        try:
            outcome = runner.run_probe(job, staging, progress=progress, cancel=cancel)
        except Cancelled:
            shutil.rmtree(staging, ignore_errors=True)
            raise
        except SimulationFailed as error:
            raise _failure(cell, staging, drive_dir, error) from error
        except BaseException:
            shutil.rmtree(staging, ignore_errors=True)
            raise
        try:
            if outcome.farm is not None:
                log.info("cell %s: %s", cell.name, outcome.farm.text())
            values = outcome.edges[DRIVE_EDGE].output.values
            c1 = LOAD_C1_FACTOR * cell.input_cap_f
            c2 = LOAD_C2_FACTOR * cell.input_cap_f
            in_rise, in_fall = values["in_rise"], values["in_fall"]
            rise_from = in_fall if cell.inverting else in_rise
            fall_from = in_rise if cell.inverting else in_fall
            d1_rise, d2_rise = values["o1_rise"] - rise_from, values["o2_rise"] - rise_from
            d1_fall, d2_fall = values["o1_fall"] - fall_from, values["o2_fall"] - fall_from
            span = c2 - c1
            slope_rise, slope_fall = (d2_rise - d1_rise) / span, (d2_fall - d1_fall) / span
            ohms = max(slope_rise, slope_fall)
            if not (math.isfinite(ohms) and ohms > 0):
                raise SimulationFailed(
                    f"measured drive slope is not positive and finite ({ohms!r})",
                    [staging / f"{DRIVE_EDGE}.log"])
            record = {
                "key_version": 1,
                "cell": cell.name,
                "drive_ohms": ohms,
                "slope_rise_ohm": slope_rise,
                "slope_fall_ohm": slope_fall,
                "c1_f": c1,
                "c2_f": c2,
                "in_rise_s": in_rise,
                "in_fall_s": in_fall,
                "delays_rise_s": [d1_rise, d2_rise],
                "delays_fall_s": [d1_fall, d2_fall],
            }
        except SimulationFailed as error:
            raise _failure(cell, staging, drive_dir, error) from error
        except BaseException:
            shutil.rmtree(staging, ignore_errors=True)
            raise
        shutil.rmtree(staging, ignore_errors=True)
        _write_record(tech, key, record)
        memo[key] = ohms
        log.debug("cell %s: measured drive %.4g ohm (rise %.4g, fall %.4g)",
                  cell.name, ohms, slope_rise, slope_fall)
        return ohms
    finally:
        lock.release()
