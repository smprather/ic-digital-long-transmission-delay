"""Calibrate the automatic transient step and wire mesh settings per layer.

For every routing layer, solve representative drives at the configured limit,
then measure the coarse worst stage transition at N and 2N and compare
candidate ``solve.tran_step_divisor`` and ``path.mesh_rc_fraction`` settings
against a fine reference (``divisor=200``, ``fraction=1e-4``).

The verdict is per layer: the smallest divisor and the largest fraction whose
worst deviation over all of that layer's cases and the three verdict metrics
(worst transition, rise delay, fall delay) is within ``tolerance_pct``,
confirmed with both values together.  Smallest stage transition is reported
but not part of the verdict.
"""

from __future__ import annotations

import copy
import inspect
import json
import math
import re
import shutil
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import nullcontext
from dataclasses import dataclass, field, fields, replace
from pathlib import Path
from typing import Any

from longhaul.active_deck import (
    CycleTiming,
    _first_problem,
    check_period,
    cycle_arrivals,
    transition,
)
from longhaul.coarse_search import _partial_worst_s, slew_deck
from longhaul.compute import PREPARATION
from longhaul.config import DEFAULT_DECK_TIMEOUT_MIN, DEFAULT_MESH, LayerSetting
from longhaul.deck import QUIET_S, AccuracyMode, nearest_coarse_tran
from longhaul.errors import (
    Cancelled,
    ConfigError,
    PlanError,
    RouteError,
    SimulationFailed,
)
from longhaul.execution import (
    LocalExecutor,
    ProbeExecutor,
    ProbeJob,
    run_executor,
)
from longhaul.model import (
    RouteInputs,
    default_route,
    end_spec,
    promote_via_cuts,
    resolve_config_planes,
    validate_route,
)
from longhaul.ngspice import CancelToken, raise_if_cancelled
from longhaul.probe import probe_decks, simulate
from longhaul.solve import solve

TOLERANCE_DEFAULT = 0.2
REFERENCE_DIVISOR = 200.0
REFERENCE_FRACTION = 1e-4
DIVISOR_SWEEP = (5.0, 10.0, 20.0, 40.0, 80.0)
FRACTION_SWEEP = (0.1, 0.03, 0.01, 0.003, 0.001)
MAX_CASES_PER_LAYER_DEFAULT = 6
VERDICT_METRICS = ("worst_tran", "rise_delay", "fall_delay")
ALL_METRICS = (*VERDICT_METRICS, "min_stage_tran")


def _clean_text(message: Any) -> str:
    """User-facing wording never says probe; it says simulation."""
    return re.sub(r"(?i)probe", "simulation", str(message))


def _json_num(value: float | None) -> float | None:
    if value is None:
        return None
    value = float(value)
    return value if math.isfinite(value) else None


@dataclass(frozen=True)
class Metrics:
    """One simulation's verdict metrics and timing."""

    worst_tran_s: float | None
    delay_rise_s: float | None
    delay_fall_s: float | None
    min_stage_tran_s: float | None
    wall_s: float
    seconds: float = 0.0
    infeasible: str | None = None
    key: str | None = None
    cached: bool = False
    failed: str | None = None
    log_paths: tuple[str, ...] = ()

    def to_json(self) -> dict:
        return {
            "worst_tran_s": _json_num(self.worst_tran_s),
            "delay_rise_s": _json_num(self.delay_rise_s),
            "delay_fall_s": _json_num(self.delay_fall_s),
            "min_stage_tran_s": _json_num(self.min_stage_tran_s),
            "wall_s": _json_num(self.wall_s),
            "seconds": _json_num(self.seconds),
            "infeasible": self.infeasible,
            "failed": self.failed,
            "log_paths": list(self.log_paths),
            "key": self.key,
            "cached": self.cached,
        }


@dataclass(frozen=True)
class CaseResult:
    index: int
    layer: str
    drive: int
    n_stages: int
    stage_um: float
    rc_per_um2: float | None
    t_worst_s: float
    t_worst_source: str
    reference: Metrics
    chosen: Metrics
    current: Metrics | None
    tran_step_divisor: float
    mesh_rc_fraction: float
    deviations_pct: dict[str, float | None]
    worst_deviation_pct: float | None
    within_tolerance: bool
    divisor_sweep_pct: dict[str, float | None] = field(default_factory=dict)
    fraction_sweep_pct: dict[str, float | None] = field(default_factory=dict)
    confirmation_attempts: list[dict] = field(default_factory=list)

    def to_json(self) -> dict:
        dev = self.deviations_pct
        return {
            "case": self.index,
            "index": self.index,
            "layer": self.layer,
            "drive": self.drive,
            "n_stages": self.n_stages,
            "stage_um": _json_num(self.stage_um),
            "rc_per_um2": _json_num(self.rc_per_um2),
            "t_worst_s": _json_num(self.t_worst_s),
            "t_worst_ns": _json_num(self.t_worst_s * 1e9),
            "t_worst_source": self.t_worst_source,
            "tran_step_divisor": _json_num(self.tran_step_divisor),
            "mesh_rc_fraction": _json_num(self.mesh_rc_fraction),
            "wall_s": _json_num(_duration(self.chosen)),
            "reference_wall_s": _json_num(_duration(self.reference)),
            "current_wall_s": (None if self.current is None
                               else _json_num(_duration(self.current))),
            "speedup_vs_reference": _speedup(self.reference, self.chosen),
            "speedup_vs_current": (None if self.current is None
                                   else _speedup(self.current, self.chosen)),
            "deviations_pct": dev,
            "worst_tran_deviation_pct": dev.get("worst_tran"),
            "rise_delay_deviation_pct": dev.get("rise_delay"),
            "fall_delay_deviation_pct": dev.get("fall_delay"),
            "min_stage_tran_deviation_pct": dev.get("min_stage_tran"),
            "worst_deviation_pct": _json_num(self.worst_deviation_pct),
            "within_tolerance": self.within_tolerance,
            "smallest_stage_transition_s": _json_num(self.chosen.min_stage_tran_s),
            "reference": self.reference.to_json(),
            "chosen": self.chosen.to_json(),
            "current": None if self.current is None else self.current.to_json(),
            "divisor_sweep_pct": self.divisor_sweep_pct,
            "fraction_sweep_pct": self.fraction_sweep_pct,
            "confirmation_attempts": self.confirmation_attempts,
        }


@dataclass(frozen=True)
class LayerCalibration:
    layer: str
    tran_step_divisor: float
    mesh_rc_fraction: float
    worst_deviation_pct: float | None
    deviations_pct: dict[str, float | None]
    within_tolerance: bool
    rc_per_um2: float | None
    t_worst_min_s: float | None
    t_worst_max_s: float | None
    case_count: int
    case_indices: tuple[int, ...]
    speedup_vs_reference: float | None
    speedup_vs_current: float | None
    attempts: list[dict] = field(default_factory=list)

    def to_json(self) -> dict:
        return {
            "layer": self.layer,
            "tran_step_divisor": _json_num(self.tran_step_divisor),
            "mesh_rc_fraction": _json_num(self.mesh_rc_fraction),
            "worst_deviation_pct": _json_num(self.worst_deviation_pct),
            "deviations_pct": self.deviations_pct,
            "within_tolerance": self.within_tolerance,
            "rc_per_um2": _json_num(self.rc_per_um2),
            "t_worst_min_s": _json_num(self.t_worst_min_s),
            "t_worst_max_s": _json_num(self.t_worst_max_s),
            "case_count": self.case_count,
            "cases": self.case_count,
            "case_indices": list(self.case_indices),
            "speedup_vs_reference": _json_num(self.speedup_vs_reference),
            "speedup_vs_current": _json_num(self.speedup_vs_current),
            "confirmation_attempts": self.attempts,
        }


@dataclass(frozen=True)
class Verdict:
    same_values: bool
    tran_step_divisor: float | None
    mesh_rc_fraction: float | None
    default_tran_step_divisor: float | None
    default_mesh_rc_fraction: float | None
    worst_deviation_pct: float | None
    within_tolerance: bool
    speedup_vs_reference: float | None
    speedup_vs_current: float | None
    per_layer: dict[str, dict[str, Any]]
    snippet: str

    def to_json(self) -> dict:
        return {
            "same_values": self.same_values,
            "tran_step_divisor": _json_num(self.tran_step_divisor),
            "mesh_rc_fraction": _json_num(self.mesh_rc_fraction),
            "default_tran_step_divisor": _json_num(self.default_tran_step_divisor),
            "default_mesh_rc_fraction": _json_num(self.default_mesh_rc_fraction),
            "worst_deviation_pct": _json_num(self.worst_deviation_pct),
            "within_tolerance": self.within_tolerance,
            "speedup_vs_reference": _json_num(self.speedup_vs_reference),
            "speedup_vs_current": _json_num(self.speedup_vs_current),
            "per_layer": self.per_layer,
            "snippet": self.snippet,
        }


@dataclass(frozen=True)
class CalibrationResult:
    tolerance_pct: float
    max_tran_ns: float
    cases: tuple[CaseResult, ...]
    layers: tuple[LayerCalibration, ...]
    skipped: tuple[dict[str, Any], ...]
    verdict: Verdict
    snippet: str
    wall_s: float
    solves: int = 0
    simulations: int = 0
    report_dir: Path | None = None
    config: str | None = None
    failed: tuple[dict[str, Any], ...] = ()

    def to_json(self) -> dict:
        doc = {
            "tolerance_pct": _json_num(self.tolerance_pct),
            "max_tran_ns": _json_num(self.max_tran_ns),
            "config": self.config,
            "wall_s": _json_num(self.wall_s),
            "solves": self.solves,
            "simulations": self.simulations,
            "cases": [case.to_json() for case in self.cases],
            "layers": [layer.to_json() for layer in self.layers],
            "skipped": list(self.skipped),
            "failed": list(self.failed),
            "verdict": self.verdict.to_json(),
            "snippet": self.snippet,
            "speedup_vs_reference": _json_num(self.verdict.speedup_vs_reference),
            "speedup_vs_current": _json_num(self.verdict.speedup_vs_current),
        }
        if self.report_dir is not None:
            doc["report_dir"] = str(self.report_dir)
            doc["report"] = {
                "dir": str(self.report_dir),
                "markdown": str(Path(self.report_dir) / "calibration.md"),
                "json": str(Path(self.report_dir) / "calibration.json"),
            }
        return doc

    def markdown(self) -> str:
        lines = [
            "# Tech-node calibration",
            "",
            f"- tolerance: {self.tolerance_pct:g}%",
            f"- max transition: {self.max_tran_ns:g} ns",
            (f"- cases measured: {len(self.cases)} "
             f"(skipped {len(self.skipped)}, failed {len(self.failed)})"),
            f"- solves: {self.solves}, simulations: {self.simulations}",
            f"- wall: {_sec_text(self.wall_s)}",
            "",
            "## Per-case results",
            "",
            ("| Case | Layer | Drive | N | Stage um | R*C/um^2 | t_worst ns | "
            "Wall s | Ref wall s | Current wall s | Worst tran % | Rise delay % | "
            "Fall delay % | Smallest stage tran ns (ref -> chosen) |"),
            "|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|",
        ]
        for case in self.cases:
            dev = case.deviations_pct
            current_wall = ("-" if case.current is None
                            else _num_text(_duration(case.current), ".4g"))
            lines.append(
                f"| {case.index} | {case.layer} | {case.drive} | {case.n_stages} | "
                f"{case.stage_um:.4g} | {_num_text(case.rc_per_um2, '.4g')} | "
                f"{case.t_worst_s * 1e9:.4g} | {_duration(case.chosen):.4g} | "
                f"{_duration(case.reference):.4g} | {current_wall} | "
                f"{_pct_text(dev.get('worst_tran'))} | "
                f"{_pct_text(dev.get('rise_delay'))} | "
                f"{_pct_text(dev.get('fall_delay'))} | "
                f"{_ns_text(case.reference.min_stage_tran_s)} -> "
                f"{_ns_text(case.chosen.min_stage_tran_s)} |")

        lines += [
            "",
            "## Per-layer verdict",
            "",
            ("| Layer | Cases | R*C/um^2 | t_worst ns range | Chosen divisor | "
            "Mesh RC fraction | Worst deviation % | Speedup vs reference | "
            "Speedup vs current | Within tolerance |"),
            "|---|---:|---:|---|---:|---:|---:|---:|---:|---|",
        ]
        for layer in self.layers:
            if layer.t_worst_min_s is not None and layer.t_worst_max_s is not None:
                t_range = (f"{layer.t_worst_min_s * 1e9:.4g}.."
                           f"{layer.t_worst_max_s * 1e9:.4g}")
            else:
                t_range = "-"
            lines.append(
                f"| {layer.layer} | {layer.case_count} | "
                f"{_num_text(layer.rc_per_um2, '.4g')} | {t_range} | "
                f"{layer.tran_step_divisor:g} | {layer.mesh_rc_fraction:g} | "
                f"{_pct_text(layer.worst_deviation_pct)} | "
                f"{_speedup_text(layer.speedup_vs_reference)} | "
                f"{_speedup_text(layer.speedup_vs_current)} | "
                f"{'yes' if layer.within_tolerance else 'no'} |")

        if any(layer.attempts for layer in self.layers):
            lines += [
                "",
                "## Confirmation attempts",
                "",
                ("| Layer | Attempt | Divisor | Mesh RC fraction | "
                "Worst deviation % | Within tolerance |"),
                "|---|---:|---:|---:|---:|---|",
            ]
            for layer in self.layers:
                for number, attempt in enumerate(layer.attempts, 1):
                    divisor = _num_text(attempt.get("tran_step_divisor"), "g")
                    fraction = _num_text(attempt.get("mesh_rc_fraction"), "g")
                    lines.append(
                        f"| {layer.layer} | {number} | {divisor} | {fraction} | "
                        f"{_pct_text(attempt.get('worst_deviation_pct'))} | "
                        f"{'yes' if attempt.get('within_tolerance') else 'no'} |")

        if self.skipped:
            lines += ["", "## Skipped", ""]
            for skip in self.skipped:
                detail = f"- {skip.get('layer')} drive {skip.get('drive')}"
                if skip.get("n_stages") is not None:
                    detail += f" N={skip['n_stages']}"
                detail += f" ({skip.get('phase', 'case')}): {skip.get('reason')}"
                lines.append(detail)

        if self.failed:
            lines += ["", "## Failed cases", ""]
            for failure in self.failed:
                detail = (f"- FAILED case {failure.get('case')} "
                          f"{failure.get('layer')} drive {failure.get('drive')}")
                if failure.get("n_stages") is not None:
                    detail += f" N={failure['n_stages']}"
                detail += (f" ({failure.get('phase', 'reference')}): "
                           f"{failure.get('reason')}")
                logs = failure.get("logs") or []
                if logs:
                    detail += "; logs: " + ", ".join(logs)
                lines.append(detail)

        lines += [
            "",
            "## Verdict",
            "",
            (f"Same values for every layer: "
            f"{'yes' if self.verdict.same_values else 'no'}"),
            (f"Worst deviation: {_pct_text(self.verdict.worst_deviation_pct)} "
            f"(tolerance {self.tolerance_pct:g}%)"),
            f"Within tolerance: {'yes' if self.verdict.within_tolerance else 'no'}",
            "",
            "```toml",
            self.snippet.rstrip(),
            "```",
            "",
        ]
        return "\n".join(lines)


# -- small helpers ---------------------------------------------------------------


def _num_text(value: float | None, spec: str = ".3f") -> str:
    return "-" if value is None or not math.isfinite(value) else format(value, spec)


def _pct_text(value: float | None) -> str:
    return "-" if value is None or not math.isfinite(value) else f"{value:.4g}%"


def _speedup_text(value: float | None) -> str:
    return "-" if value is None or not math.isfinite(value) else f"{value:.3g}x"


def _ns_text(value: float | None) -> str:
    return "-" if value is None or not math.isfinite(value) else f"{value * 1e9:.4g}"


def _sec_text(value: float) -> str:
    return f"{value:.4g} s"


def _num(value: float) -> str:
    return f"{value:g}"


def _toml_number(value: float) -> str:
    return f"{value:.12g}"


def _attr(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _positive_sequence(value: Any) -> tuple[float, ...]:
    if value is None:
        return ()
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        values: Sequence[Any] = (value,)
    elif isinstance(value, (str, bytes)):
        return ()
    else:
        try:
            values = tuple(value)
        except TypeError:
            values = (value,)
    out = []
    for item in values:
        number = _number(item)
        if number is not None and number > 0:
            out.append(number)
    return tuple(out)


def _fast_seed_map(result: Any) -> dict[int, float]:
    fast = _attr(result, "fast_seed", None)
    raw = _attr(fast, "tran_worst_s", ()) if fast is not None else ()
    if raw is None:
        return {}
    out: dict[int, float] = {}
    items = raw.items() if isinstance(raw, Mapping) else raw
    try:
        iterator = list(items)
    except TypeError:
        return out
    for item in iterator:
        try:
            key, value = item
            n = int(key)
            number = float(value)
        except (TypeError, ValueError):
            continue
        if math.isfinite(number) and number > 0:
            out[n] = number
    return out


def _probe_worst_tran(probe: Any) -> float | None:
    if probe is None or _attr(probe, "infeasible") is not None:
        return None
    raw = _attr(probe, "worst_tran_s", None)
    if callable(raw):
        try:
            raw = raw()
        except (TypeError, ValueError, KeyError, AttributeError):
            return None
    number = _number(raw)
    if number is not None and number > 0:
        return number
    rise = _positive_sequence(_attr(probe, "tran_rise_s"))
    fall = _positive_sequence(_attr(probe, "tran_fall_s"))
    trans = (*rise, *fall)
    return max(trans) if trans else None


def _metrics_from_probe(probe: Any, wall_s: float) -> Metrics:
    if probe is None:
        return Metrics(None, None, None, None, wall_s, 0.0,
                       failed="no simulation result")
    seconds = _number(_attr(probe, "seconds", _attr(probe, "wall_s", 0.0))) or 0.0
    infeasible = _attr(probe, "infeasible", None)
    key = _attr(probe, "key", None)
    cached = bool(_attr(probe, "cached", False))
    if infeasible is not None:
        return Metrics(None, None, None, None, wall_s, seconds,
                       _clean_text(infeasible), key, cached)
    rise = _positive_sequence(_attr(probe, "tran_rise_s"))
    fall = _positive_sequence(_attr(probe, "tran_fall_s"))
    trans = (*rise, *fall)
    min_stage = min(trans) if trans else None
    if min_stage is None:
        min_stage = _number(_attr(probe, "min_stage_tran_s"))
    worst = _probe_worst_tran(probe)
    return Metrics(
        worst_tran_s=worst,
        delay_rise_s=_number(_attr(probe, "delay_rise_s")),
        delay_fall_s=_number(_attr(probe, "delay_fall_s")),
        min_stage_tran_s=min_stage,
        wall_s=wall_s,
        seconds=seconds,
        infeasible=None,
        key=key,
        cached=cached,
    )


def _metric_value(metrics: Metrics, metric: str) -> float | None:
    if metric == "worst_tran":
        return metrics.worst_tran_s
    if metric == "rise_delay":
        return metrics.delay_rise_s
    if metric == "fall_delay":
        return metrics.delay_fall_s
    if metric == "min_stage_tran":
        return metrics.min_stage_tran_s
    return None


def _deviations(candidate: Metrics, reference: Metrics) -> dict[str, float]:
    out: dict[str, float] = {}
    for metric in ALL_METRICS:
        cand = _metric_value(candidate, metric)
        ref = _metric_value(reference, metric)
        if cand is None or ref is None or not math.isfinite(cand) \
                or not (math.isfinite(ref) and ref > 0) or cand <= 0:
            out[metric] = math.inf
        else:
            out[metric] = abs(cand / ref - 1.0) * 100.0
    return out


def _worst_deviations(deviations: Mapping[str, float]) -> float:
    return max((deviations.get(metric, math.inf) for metric in VERDICT_METRICS),
               default=math.inf)


def _reference_usable(metrics: Metrics) -> bool:
    return (metrics.infeasible is None and metrics.failed is None
            and all((v := _metric_value(metrics, m)) is not None
                    and math.isfinite(v) and v > 0 for m in VERDICT_METRICS))


def _usable_metrics(metrics: Metrics) -> bool:
    return (metrics.infeasible is None and metrics.failed is None
            and all((v := _metric_value(metrics, m)) is not None
                    and math.isfinite(v) for m in VERDICT_METRICS))


def _duration(metrics: Metrics) -> float:
    """The simulation cost used for wall columns and speedups.

    A probe result's own seconds is the time its settings took to simulate
    and stays meaningful on a cache hit; a fake/standalone result without
    seconds falls back to the elapsed call wall time.
    """
    if math.isfinite(metrics.seconds) and metrics.seconds > 0:
        return metrics.seconds
    if math.isfinite(metrics.wall_s) and metrics.wall_s > 0:
        return metrics.wall_s
    return 0.0


_SPICE_SCALE = {
    "": 1.0, "s": 1.0, "t": 1e12, "g": 1e9, "meg": 1e6, "k": 1e3,
    "m": 1e-3, "u": 1e-6, "n": 1e-9, "p": 1e-12, "f": 1e-15, "a": 1e-18,
}
_SPICE_NUMBER = re.compile(
    r"([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)([a-zA-Z]*)")
_SPECTRE_STOP = re.compile(r"(?:^|\s)stop=(\S+)", re.IGNORECASE)
_SPECTRE_MAXSTEP = re.compile(r"(?:^|\s)maxstep=(\S+)", re.IGNORECASE)


def _spice_number(token: str) -> float | None:
    match = _SPICE_NUMBER.fullmatch(token.strip())
    if match is None:
        return None
    suffix = match.group(2).lower()
    scale = _SPICE_SCALE.get(suffix)
    if scale is None:
        return None
    return float(match.group(1)) * scale


def _deck_node_count(text: str) -> int:
    """Distinct non-ground circuit nodes in a rendered deck's element cards."""
    nodes: set[str] = set()
    in_control = False
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith(("*", "//")):
            continue
        lowered = line.lower()
        if lowered.startswith(".control"):
            in_control = True
            continue
        if lowered.startswith(".endc"):
            in_control = False
            continue
        if in_control or line.startswith("."):
            continue
        tokens = line.split()
        name = tokens[0] if tokens else ""
        if not name or not name[0].isalpha():
            continue
        kind = name[0].upper()
        if kind == "X":
            element_nodes = tokens[1:-1]  # last token is the subcircuit model
        elif kind in ("E", "G", "S", "W", "Q", "M"):
            element_nodes = tokens[1:5]
        elif kind in ("R", "C", "L", "V", "I", "D", "F", "H", "B"):
            element_nodes = tokens[1:3]
        else:
            continue
        for node in element_nodes:
            if node and node != "0":
                nodes.add(node)
    return len(nodes)


def _deck_time_points(text: str) -> float | None:
    """Transient time points = stop / step parsed from the deck analysis card."""
    for raw in text.splitlines():
        line = raw.strip()
        lowered = line.lower()
        if lowered.startswith(".tran"):
            tokens = line.split()
            if len(tokens) < 3:
                continue
            step = _spice_number(tokens[1])
            stop = _spice_number(tokens[2])
            if step is not None and stop is not None and step > 0 and stop > 0:
                return stop / step
        if "timesweep" in lowered and "tran" in lowered:
            stop_match = _SPECTRE_STOP.search(line)
            step_match = _SPECTRE_MAXSTEP.search(line)
            if stop_match is None or step_match is None:
                continue
            stop = _spice_number(stop_match.group(1))
            step = _spice_number(step_match.group(1))
            if step is not None and stop is not None and step > 0 and stop > 0:
                return stop / step
    return None


def _deck_cost(text: str) -> float:
    """Deterministic simulation cost: deck nodes x transient time points."""
    points = _deck_time_points(text)
    if points is None:
        return 0.0
    nodes = _deck_node_count(text)
    return float(nodes) * points


def _candidate_cost(tech: Any, cases: Sequence[_CasePlan], di: int, fi: int) -> float:
    """Sum the deterministic deck cost of one candidate over the layer's cases."""
    variant = _variant_tech(tech, divisor=DIVISOR_SWEEP[di],
                            fraction=FRACTION_SWEEP[fi])
    total = 0.0
    for case in sorted(cases, key=lambda item: item.index):
        end = end_spec(variant.cfg, variant.catalog, case.route)
        built = probe_decks(
            variant, case.route, case.n_stages, end_kind=end.kind,
            max_tran_ns=case.max_tran_ns,
            coarse_tran_s={case.n_stages: case.t_worst_s})
        for deck in built.decks.values():
            total += _deck_cost(deck.text)
    return total


def _speedup(baseline: Metrics, chosen: Metrics) -> float | None:
    chosen_s = _duration(chosen)
    baseline_s = _duration(baseline)
    if chosen_s <= 0 or baseline_s <= 0:
        return None
    return _json_num(baseline_s / chosen_s)


def _json_deviations(deviations: Mapping[str, float]) -> dict[str, float | None]:
    return {key: _json_num(value) for key, value in deviations.items()}


def _call_kwargs(fn: Callable, kwargs: Mapping[str, Any]) -> dict[str, Any]:
    try:
        signature = inspect.signature(fn)
    except (TypeError, ValueError):
        return dict(kwargs)
    if any(p.kind is inspect.Parameter.VAR_KEYWORD
           for p in signature.parameters.values()):
        return dict(kwargs)
    return {key: value for key, value in kwargs.items()
            if key in signature.parameters}


def _slots(tech: Any, executor: ProbeExecutor | None, jobs: int | None) -> int:
    cap = getattr(executor, "max_jobs", None) if executor is not None else None
    if isinstance(cap, int) and not isinstance(cap, bool) and cap > 0:
        base = cap
    else:
        local = getattr(getattr(tech, "cfg", None), "local_max_jobs", 0) or 0
        if isinstance(local, int) and not isinstance(local, bool) and local > 0:
            base = local
        else:
            try:
                base = int(getattr(tech, "workers", 1) or 1)
            except (TypeError, ValueError):
                base = 1
            base = max(1, base)
    if jobs is not None:
        return max(1, min(int(jobs), base))
    return base


def _three_drives(drives: Sequence[int]) -> list[int]:
    values = sorted(dict.fromkeys(int(d) for d in drives))
    if len(values) <= 3:
        return values
    middle = values[(len(values) - 1) // 2]
    return list(dict.fromkeys((values[0], middle, values[-1])))


def _variant_tech(tech: Any, *, divisor: float, fraction: float) -> Any:
    cfg = replace(
        tech.cfg,
        tran_step_auto=True,
        tran_step_ps=None,
        tran_step_scale=1.0,
        tran_step_divisor=LayerSetting(default=float(divisor), layers={}),
        mesh=DEFAULT_MESH,
        mesh_rc_fraction=LayerSetting(default=float(fraction), layers={}),
        accurate_mesh=False,
        mesh_pieces=None,
        deck_timeout_min=0.0,
    )
    variant = copy.copy(tech)
    object.__setattr__(variant, "cfg", cfg)
    return variant


def _configured_plane_rule(stack: Any, cfg_layer: str, value: str, *,
                           below: bool) -> str:
    """Keep universal rules; generalize an adjacent default layer to its rule.

    Configs commonly name the default layer's adjacent planes.  Calibration
    applies the same adjacency rule to every routing layer (so a config whose
    default route names Metal3 below Metal4 calibrates Metal1 with FOX below
    it), while an explicitly non-adjacent plane choice stays concrete.
    """
    if value in ("one_below", "one_above", "FOX", "fox", "none"):
        return value
    names = tuple(stack.names())
    if value not in names or cfg_layer not in names:
        return value
    index = names.index(cfg_layer)
    if below:
        if index > 0 and value == names[index - 1]:
            return "one_below"
    elif index + 1 < len(names) and value == names[index + 1]:
        return "one_above"
    return value


def _make_route(base: RouteInputs, cfg: Any, stack: Any, layer: str, drive: int,
                overrides: Mapping[str, Any], named: set[str],
                plane_cfg: Any | None = None) -> RouteInputs:
    route = replace(base, layer=layer, drive=drive)
    route = resolve_config_planes(route, plane_cfg or cfg, stack, named)
    if "via_cuts" not in overrides:
        route = promote_via_cuts(cfg, stack, route)
    return route


# -- batch scheduling ------------------------------------------------------------


@dataclass
class _CasePlan:
    index: int
    layer: str
    drive: int
    n_stages: int
    route: RouteInputs
    result: Any
    max_tran_ns: float
    t_worst_s: float = 0.0
    t_worst_source: str = ""
    rc_per_um2: float | None = None
    stage_um: float = 0.0
    reference: Metrics | None = None
    current: Metrics | None = None
    divisor_worst: dict[float, float] = field(default_factory=dict)
    fraction_worst: dict[float, float] = field(default_factory=dict)
    divisor_metrics: dict[float, Metrics] = field(default_factory=dict)
    fraction_metrics: dict[float, Metrics] = field(default_factory=dict)
    combined_metrics: dict[tuple[float, float], Metrics] = field(default_factory=dict)
    pending_sim_tasks: int = 0
    cancel: CancelToken | None = None
    closed: bool = False
    chosen: Metrics | None = None
    chosen_divisor: float | None = None
    chosen_fraction: float | None = None
    final_deviations: dict[str, float] = field(default_factory=dict)
    confirmation_attempts: list[dict] = field(default_factory=list)


def _emit(progress: Callable[[str], None] | None, message: str) -> None:
    if progress is not None:
        progress(_clean_text(message))


def _task_runner(fn: Callable[..., Any], label: str,
                 progress: Callable[[str], None] | None,
                 cancel: CancelToken | None) -> Any:
    raise_if_cancelled(cancel)
    if label:
        _emit(progress, label)
    raise_if_cancelled(cancel)
    return fn()


@dataclass
class _Work:
    weight: int
    fn: Callable[..., Any]
    label: str
    handle: Callable[[bool, Any], None]
    priority: int = 10
    case: _CasePlan | None = None


@dataclass
class _LayerState:
    layer: str
    pending_solves: int
    pending_cases: int = 0
    cases: list[_CasePlan] = field(default_factory=list)
    verdict_started: bool = False
    done: bool = False
    d_idx: int = 0
    f_idx: int = 0
    attempts: list[dict] = field(default_factory=list)
    within: bool = False
    candidates: list[_ComboState] | None = None
    candidate_waiting: int = 0


@dataclass
class _ComboState:
    layer_state: _LayerState
    di: int
    fi: int
    kind: str  # "confirm", "both" or "candidate"
    order: int = 0
    pending: int = 0
    metrics: dict[int, Metrics] = field(default_factory=dict)
    deviations: dict[int, dict[str, float]] = field(default_factory=dict)
    attempt: dict | None = None
    worst_all: float = math.inf
    total_wall: float = 0.0
    total_elapsed: float = 0.0


def _run_work(pool: ThreadPoolExecutor, concurrency: int,
              queue: list[_Work], progress: Callable[[str], None] | None,
              cancel: CancelToken | None) -> None:
    """Run the shared work queue without exceeding the slot budget."""
    active: dict[Any, _Work] = {}
    used = 0
    while queue or active:
        if cancel is not None and cancel.cancelled:
            raise Cancelled("cancelled")
        if queue:
            queue[:] = [work for work in queue
                        if work.case is None or not work.case.closed]
            queue.sort(key=lambda work: work.priority)
        index = 0
        while index < len(queue) and used < concurrency:
            work = queue[index]
            if work.weight > concurrency - used:
                index += 1
                continue
            queue.pop(index)
            used += work.weight
            future = pool.submit(_task_runner, work.fn, work.label,
                                 progress, cancel)
            active[future] = work
        if not active:
            if queue:
                raise RuntimeError("calibration work item exceeds the slot budget")
            break
        done, _ = wait(tuple(active), timeout=0.1,
                       return_when=FIRST_COMPLETED)
        if not done:
            if cancel is not None and cancel.cancelled:
                raise Cancelled("cancelled")
            continue
        for future in done:
            work = active.pop(future)
            used -= work.weight
            if cancel is not None and cancel.cancelled:
                raise Cancelled("cancelled")
            if work.case is not None and work.case.closed:
                continue
            try:
                value = future.result()
                ok = True
            except Cancelled:
                if cancel is not None and cancel.cancelled:
                    cancel.cancel()
                    raise
                if work.case is not None and work.case.closed:
                    continue
                raise
            except BaseException as error:  # noqa: BLE001 - re-raised by handler
                ok = False
                value = error
            if cancel is not None and cancel.cancelled:
                raise Cancelled("cancelled")
            try:
                work.handle(ok, value)
            except BaseException:
                if cancel is not None:
                    cancel.cancel()
                raise


# -- simulation plumbing ---------------------------------------------------------


def measure_coarse_tran(tech: Any, route: RouteInputs, n_stages: int,
                        max_tran_ns: float, *,
                        cancel: CancelToken | None = None,
                        executor: ProbeExecutor | None = None,
                        progress: Callable[[str], None] | None = None) -> float:
    """Measure one coarse ``very_low`` deck's worst stage transition at N."""
    raise_if_cancelled(cancel)
    backend = getattr(tech, "transient_backend", None)
    if backend is None:
        raise ConfigError("calibration requires a transient backend for coarse measurement")
    backend.require_search_accuracy(AccuracyMode.VERY_LOW)
    cfg = tech.cfg
    reduced = replace(route, decap_count=0, decap_neighbors=False)
    end = end_spec(cfg, tech.catalog, reduced)
    client_of = getattr(tech, "client", None)
    slot = (client_of().slot(PREPARATION, cancel)
            if callable(client_of) else nullcontext())
    tmp_root = getattr(tech, "tmp_dir", None)
    if tmp_root is None:
        tmp_root = Path(getattr(tech, "cache_dir", Path.cwd())) / "tmp"
    work_dir = Path(tmp_root) / f"calibration-coarse-{uuid.uuid4().hex}"
    try:
        with slot:
            try:
                wire = tech.wire(reduced, cancel=cancel)
            except TypeError:
                wire = tech.wire(reduced)
            cells = tech.cells_for(reduced, end)
            try:
                netlists = tech.cell_netlists(cells, cancel=cancel, ideal_cell=True)
            except TypeError:
                netlists = tech.cell_netlists(cells, cancel=cancel)
        deck = slew_deck(tech, reduced, wire, end, netlists, n_stages,
                         max_tran_ns, mesh_pieces=2, executor=executor,
                         progress=progress, cancel=cancel)
        args = backend.args_for_deck(deck)
        work_dir.mkdir(parents=True, exist_ok=True)
        job = ProbeJob(
            key=f"calibration-{uuid.uuid4().hex}",
            make_deck=lambda _edge, _tstop: deck,
            retries=0,
            decks=(deck.edge,),
            backend_identity=backend.identity_for_args(args),
            simulator_identity=getattr(backend, "simulator_identity", "") or "",
            simulator_args=tuple(args),
            deck_timeout_min=float(getattr(
                cfg, "deck_timeout_min", DEFAULT_DECK_TIMEOUT_MIN)),
        )
        if executor is not None:
            runner = executor
        else:
            client = client_of() if callable(client_of) else None
            runner = LocalExecutor(backend, client=client)
        outcome = runner.run_probe(job, work_dir, progress=None, cancel=cancel)
        values = outcome.edges[deck.edge].output.values
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)
    arrivals = cycle_arrivals(deck.measures)
    timing = CycleTiming(QUIET_S, route.sides.period_ns * 1e-9)
    problem = _first_problem(values, timing, n_stages, restorer=False, arrivals=arrivals)
    if problem is not None:
        partial = _partial_worst_s(values, deck, n_stages)
        if partial is not None and math.isfinite(partial) and partial > 0:
            return float(partial)
        raise RouteError(_clean_text(
            f"calibration coarse simulation at N={n_stages} is infeasible: {problem}"))
    worst = max(transition(values, edge, k, arrivals)
                for edge in ("rise", "fall") for k in range(1, n_stages + 1))
    worst = float(worst) / deck.derate
    if not math.isfinite(worst) or worst <= 0:
        raise RouteError(
            f"calibration coarse simulation at N={n_stages} gave no transition")
    return float(worst)


def _run_simulation(simulate_callable: Callable, tech: Any, route: RouteInputs,
                    n_stages: int, *, max_tran_ns: float, t_worst_s: float,
                    executor: ProbeExecutor | None,
                    cancel: CancelToken | None) -> Metrics:
    raise_if_cancelled(cancel)
    kwargs: dict[str, Any] = {
        "cancel": cancel,
        "max_tran_ns": max_tran_ns,
        "coarse_tran_s": {n_stages: t_worst_s},
    }
    if executor is not None:
        kwargs["executor"] = executor
    accepted = _call_kwargs(simulate_callable, kwargs)
    started = time.monotonic()
    try:
        probe = simulate_callable(tech, route, n_stages, **accepted)
    except Cancelled:
        raise
    except (ConfigError, RouteError, SimulationFailed, OSError) as error:
        elapsed = time.monotonic() - started
        logs = tuple(str(path) for path in getattr(error, "log_paths", ()))
        return replace(_metrics_from_probe(None, elapsed),
                       failed=_clean_text(str(error)), log_paths=logs)
    elapsed = time.monotonic() - started
    if elapsed <= 0:
        elapsed = 1e-9
    return _metrics_from_probe(probe, elapsed)


def _discovery_solve(solve_callable: Callable, tech: Any, route: RouteInputs,
                     max_tran_ns: float, *, batch: int,
                     executor: ProbeExecutor | None,
                     cancel: CancelToken | None,
                     simulate_callable: Callable) -> Any:
    raise_if_cancelled(cancel)
    kwargs: dict[str, Any] = {
        "cancel": cancel,
        "batch": batch,
        "simulate_fn": simulate_callable,
    }
    if executor is not None:
        kwargs["executor"] = executor
    accepted = _call_kwargs(solve_callable, kwargs)
    return solve_callable(tech, route, max_tran_ns, **accepted)


def _snippet(layers: Sequence[LayerCalibration],
             tolerance_pct: float) -> tuple[str, bool, float | None, float | None,
                                              float | None, float | None]:
    if not layers:
        comment = (f"# no calibrated layers; worst deviation: n/a "
                   f"(tolerance {tolerance_pct:g}%)")
        return (f"{comment}\n", True, None, None, None, None)
    same = all(layer.tran_step_divisor == layers[0].tran_step_divisor
               and layer.mesh_rc_fraction == layers[0].mesh_rc_fraction
               for layer in layers)
    finite = [layer.worst_deviation_pct for layer in layers
              if layer.worst_deviation_pct is not None
              and math.isfinite(layer.worst_deviation_pct)]
    worst = max(finite) if finite else None
    if worst is not None:
        over = "" if worst <= tolerance_pct else "; over tolerance"
        comment = (f"# worst deviation: {worst:.4g}% "
                   f"(tolerance {tolerance_pct:g}%{over})")
    else:
        comment = f"# worst deviation: n/a (tolerance {tolerance_pct:g}%)"
    if same:
        divisor = layers[0].tran_step_divisor
        fraction = layers[0].mesh_rc_fraction
        lines = [
            comment,
            "[solve]",
            f"tran_step_divisor = {_toml_number(divisor)}",
            "[path]",
            f"mesh_rc_fraction = {_toml_number(fraction)}",
        ]
        return "\n".join(lines) + "\n", True, divisor, fraction, divisor, fraction
    default_divisor = max(layer.tran_step_divisor for layer in layers)
    default_fraction = min(layer.mesh_rc_fraction for layer in layers)
    lines = [
        comment,
        "[solve.tran_step_divisor]",
        f"default = {_toml_number(default_divisor)}",
    ]
    for layer in layers:
        if layer.tran_step_divisor != default_divisor:
            lines.append(f"{layer.layer} = {_toml_number(layer.tran_step_divisor)}")
    lines += [
        "[path.mesh_rc_fraction]",
        f"default = {_toml_number(default_fraction)}",
    ]
    for layer in layers:
        if layer.mesh_rc_fraction != default_fraction:
            lines.append(f"{layer.layer} = {_toml_number(layer.mesh_rc_fraction)}")
    return ("\n".join(lines) + "\n", False, None, None,
            default_divisor, default_fraction)


# -- public entry point ----------------------------------------------------------


def calibrate(tech: Any, *, tolerance_pct: float = TOLERANCE_DEFAULT,
              max_tran_ns: float | None = None,
              layers: Sequence[str] | None = None,
              overrides: Mapping[str, Any] | None = None,
              max_cases_per_layer: int = MAX_CASES_PER_LAYER_DEFAULT,
              jobs: int | None = None,
              cancel: CancelToken | None = None,
              progress: Callable[[str], None] | None = None,
              report_dir: str | Path | None = None,
              executor: ProbeExecutor | None = None,
              solve_fn: Callable | None = None,
              simulate_fn: Callable | None = None,
              measure_coarse_fn: Callable | None = None) -> CalibrationResult:
    """Calibrate the per-layer automatic transient step divisor and mesh fraction."""
    if (isinstance(tolerance_pct, bool)
            or not isinstance(tolerance_pct, (int, float))
            or not (math.isfinite(tolerance_pct) and tolerance_pct > 0)):
        raise ValueError(
            f"tolerance_pct must be a finite number above 0, got {tolerance_pct!r}")
    if (isinstance(max_cases_per_layer, bool)
            or not isinstance(max_cases_per_layer, int)
            or max_cases_per_layer < 1):
        raise ValueError(
            "max_cases_per_layer must be an integer of at least 1, "
            f"got {max_cases_per_layer!r}")
    if jobs is not None and (isinstance(jobs, bool) or not isinstance(jobs, int)
                             or jobs < 1):
        raise ValueError(f"jobs must be an integer of at least 1, got {jobs!r}")
    tolerance_pct = float(tolerance_pct)
    cfg = tech.cfg
    # Calibration decks never use the per-deck timeout: they may legitimately
    # run long, and the user can still stop the run with Ctrl-C.
    if hasattr(cfg, "deck_timeout_min") and cfg.deck_timeout_min != 0:
        cfg = replace(cfg, deck_timeout_min=0.0)
        tech = copy.copy(tech)
        object.__setattr__(tech, "cfg", cfg)
    limit_ns = cfg.default_max_tran_ns if max_tran_ns is None else max_tran_ns
    if (isinstance(limit_ns, bool) or not isinstance(limit_ns, (int, float))
            or not (math.isfinite(limit_ns) and limit_ns > 0)):
        raise ValueError(
            f"max_tran_ns must be a finite number above 0, got {limit_ns!r}")
    limit_ns = float(limit_ns)

    overrides = dict(overrides or {})
    route_fields = {f.name for f in fields(RouteInputs)}
    for key in overrides:
        if key == "sides":
            raise RouteError("sides cannot be set with --set; neighbor settings "
                             "come from a solve, sweep or optimize file")
        if key not in route_fields:
            raise RouteError(
                f"unknown --set key {key!r}; valid keys: {', '.join(f.name for f in fields(RouteInputs))}")

    solve_callable = solve if solve_fn is None else solve_fn
    simulate_callable = simulate if simulate_fn is None else simulate_fn
    coarse_callable = (measure_coarse_tran if measure_coarse_fn is None
                       else measure_coarse_fn)

    stack = tech.stack
    catalog = tech.catalog
    stack_names = tuple(stack.names())
    if layers is not None:
        selected_layers = list(dict.fromkeys(str(name) for name in layers))
        if not selected_layers:
            raise PlanError("calibration needs at least one layer")
        unknown = [name for name in selected_layers if name not in stack_names]
        if unknown:
            raise PlanError(
                f"calibration layers {unknown} are not in the stack; "
                f"known layers: {', '.join(stack_names)}")
    else:
        selected_layers = list(stack_names)
    override_layer = overrides.get("layer")
    if override_layer is not None:
        if str(override_layer) not in stack_names:
            raise PlanError(
                f"unknown route layer {override_layer!r}; "
                f"known layers: {', '.join(stack_names)}")
        if layers is not None and selected_layers != [str(override_layer)]:
            raise PlanError(
                f"--layers {', '.join(selected_layers)} conflicts with "
                f"--set layer={override_layer}")
        selected_layers = [str(override_layer)]
    if not selected_layers:
        raise PlanError("calibration has no routing layers to measure")

    base = default_route(cfg, catalog, stack)
    pre_changes = {key: value for key, value in overrides.items()
                   if key not in ("layer", "drive")}
    pre = replace(base, **pre_changes) if pre_changes else base
    available_drives = catalog.drives(pre.vth, pre.family)
    if not available_drives:
        raise PlanError(
            f"no catalog drives for vth={pre.vth!r} family={pre.family!r}")
    if "drive" in overrides:
        drive_override = overrides["drive"]
        if (isinstance(drive_override, bool)
                or not isinstance(drive_override, int)):
            raise RouteError(f"drive: must be an integer, got {drive_override!r}")
        if drive_override not in available_drives:
            raise PlanError(
                f"drive={drive_override}: available drives for {pre.vth}/{pre.family}: "
                f"{available_drives}")
        drives = [drive_override]
    else:
        drives = _three_drives(available_drives)

    # Resolve each layer's planes with the config's adjacency rules.  A
    # concrete adjacent name in the config is the default layer's neighbor,
    # generalized so the other layers calibrate with their own neighbors.
    plane_cfg = replace(
        cfg,
        below_layer=_configured_plane_rule(stack, cfg.layer, cfg.below_layer,
                                           below=True),
        above_layer=_configured_plane_rule(stack, cfg.layer, cfg.above_layer,
                                           below=False),
    )
    # Validate every route before any simulation starts.
    named = set(overrides)
    routes: dict[tuple[str, int], RouteInputs] = {}
    for layer in selected_layers:
        for drive in drives:
            route = _make_route(pre, cfg, stack, layer, drive, overrides, named,
                                plane_cfg=plane_cfg)
            validate_route(cfg, catalog, stack, route,
                           wire_rc_backend=getattr(tech, "wire_rc_backend", None))
            check_period(tech, route, limit_ns)
            routes[(layer, drive)] = route

    owned = executor is None
    selected_executor = run_executor(tech) if owned else executor
    concurrency = _slots(tech, selected_executor, jobs)
    start_wall = time.monotonic()
    skipped: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    simulations = 0

    route_items = [(layer, drive, routes[(layer, drive)])
                   for layer in selected_layers for drive in drives]
    solves = len(route_items)
    solve_workers = max(1, min(len(route_items), concurrency))
    solve_batch = max(1, concurrency // solve_workers) if route_items else 1
    solve_batch = min(concurrency, solve_batch)

    # Pre-plan stable case indices for progress and reports.  Cases exist only
    # for drives whose solve met; holes remain where a solve could not meet or
    # a case was capped/skipped.
    slot_plan: dict[tuple[str, int], list[tuple[int, int | None, bool]]] = {}
    next_index = 1
    for layer in selected_layers:
        ordinal = 0
        for drive in drives:
            entries: list[tuple[int, int | None, bool]] = []
            for multiplier in (1, 2):
                kept = ordinal < max_cases_per_layer
                index = next_index if kept else None
                if kept:
                    next_index += 1
                entries.append((multiplier, index, kept))
                ordinal += 1
            slot_plan[(layer, drive)] = entries
    total_cases = next_index - 1
    layer_states = {
        layer: _LayerState(layer=layer, pending_solves=len(drives))
        for layer in selected_layers
    }
    wire_cache: dict[tuple[str, int], float | None] = {}
    queue: list[_Work] = []

    def count_simulations(amount: int = 1) -> None:
        nonlocal simulations
        simulations += amount

    def case_label(case: _CasePlan, what: str) -> str:
        return (f"case {case.index}/{total_cases} {case.layer} "
                f"drive={case.drive} N={case.n_stages}: {what}")

    def wire_rc(case: _CasePlan) -> float | None:
        key = (case.layer, case.drive)
        if key not in wire_cache:
            rc = None
            wire_fn = getattr(tech, "wire", None)
            if callable(wire_fn):
                try:
                    try:
                        wire = wire_fn(case.route, cancel=cancel)
                    except TypeError:
                        wire = wire_fn(case.route)
                    r = _number(getattr(wire, "r_ohm_per_um", None))
                    c = _number(getattr(wire, "c_f_per_um", None))
                    if r is not None and c is not None:
                        candidate = r * c
                        rc = candidate if math.isfinite(candidate) else None
                except (ConfigError, RouteError, SimulationFailed, OSError,
                        TypeError, ValueError):
                    rc = None
            wire_cache[key] = rc
        return wire_cache[key]

    def enqueue_case_sims(case: _CasePlan) -> None:
        specs: list[tuple[str, Any, Callable[..., Any], str]] = []

        def reference_task(case=case):
            variant = _variant_tech(
                tech, divisor=REFERENCE_DIVISOR, fraction=REFERENCE_FRACTION)
            return _run_simulation(
                simulate_callable, variant, case.route, case.n_stages,
                max_tran_ns=case.max_tran_ns, t_worst_s=case.t_worst_s,
                executor=selected_executor, cancel=case.cancel)
        specs.append((
            "reference", None, reference_task,
            case_label(case, f"reference divisor={_num(REFERENCE_DIVISOR)} "
                             f"mesh_rc_fraction={_num(REFERENCE_FRACTION)}")))

        def current_task(case=case):
            return _run_simulation(
                simulate_callable, tech, case.route, case.n_stages,
                max_tran_ns=case.max_tran_ns, t_worst_s=case.t_worst_s,
                executor=selected_executor, cancel=case.cancel)
        specs.append(("current", None, current_task,
                      case_label(case, "current config")))

        for divisor in DIVISOR_SWEEP:
            def divisor_task(case=case, divisor=divisor):
                variant = _variant_tech(
                    tech, divisor=divisor, fraction=REFERENCE_FRACTION)
                return _run_simulation(
                    simulate_callable, variant, case.route, case.n_stages,
                    max_tran_ns=case.max_tran_ns, t_worst_s=case.t_worst_s,
                    executor=selected_executor, cancel=case.cancel)
            specs.append((
                "divisor", divisor, divisor_task,
                case_label(case, f"sweep divisor={_num(divisor)}")))

        for fraction in FRACTION_SWEEP:
            def fraction_task(case=case, fraction=fraction):
                variant = _variant_tech(
                    tech, divisor=REFERENCE_DIVISOR, fraction=fraction)
                return _run_simulation(
                    simulate_callable, variant, case.route, case.n_stages,
                    max_tran_ns=case.max_tran_ns, t_worst_s=case.t_worst_s,
                    executor=selected_executor, cancel=case.cancel)
            specs.append((
                "fraction", fraction, fraction_task,
                case_label(case, f"sweep mesh_rc_fraction={_num(fraction)}")))

        case.pending_sim_tasks = len(specs)
        count_simulations(len(specs))
        for kind, param, fn, label in specs:
            def make_handler(kind=kind, param=param):
                def handle(ok: bool, value: Any) -> None:
                    if case.closed:
                        return
                    if not ok:
                        raise value
                    metrics = (value if isinstance(value, Metrics)
                               else replace(_metrics_from_probe(None, 0.0),
                                            failed="invalid simulation result"))
                    if kind == "reference":
                        case.reference = metrics
                        if not _reference_usable(metrics):
                            if metrics.infeasible is not None:
                                abort_case(case, _clean_text(metrics.infeasible))
                            else:
                                fail_case(
                                    case,
                                    metrics.failed
                                    or "reference simulation did not return usable metrics",
                                    metrics.log_paths)
                            return
                    elif kind == "current":
                        case.current = metrics
                    elif kind == "divisor":
                        case.divisor_metrics[param] = metrics
                    else:
                        case.fraction_metrics[param] = metrics
                    case.pending_sim_tasks -= 1
                    if case.pending_sim_tasks == 0:
                        finalize_case(case)
                return handle
            priority = 1 if kind == "reference" else 2
            queue.append(_Work(1, fn, label, make_handler(),
                               priority=priority, case=case))

    def abort_case(case: _CasePlan, reason: str) -> None:
        if case.closed:
            return
        case.closed = True
        if case.cancel is not None:
            case.cancel.cancel()
        skipped.append({
            "layer": case.layer, "drive": case.drive,
            "n_stages": case.n_stages, "phase": "reference",
            "reason": _clean_text(reason),
        })
        layer_state = layer_states[case.layer]
        layer_state.pending_cases -= 1
        maybe_start_layer(layer_state)

    def fail_case(case: _CasePlan, reason: str,
                  log_paths: Sequence[str] = ()) -> None:
        if case.closed:
            return
        case.closed = True
        if case.cancel is not None:
            case.cancel.cancel()
        logs = [str(path) for path in log_paths]
        failed.append({
            "case": case.index,
            "index": case.index,
            "layer": case.layer,
            "drive": case.drive,
            "n_stages": case.n_stages,
            "phase": "reference",
            "status": "failed",
            "reason": _clean_text(reason),
            "logs": logs,
            "log_paths": logs,
        })
        layer_state = layer_states[case.layer]
        layer_state.pending_cases -= 1
        maybe_start_layer(layer_state)

    def finalize_case(case: _CasePlan) -> None:
        if case.closed:
            return
        layer_state = layer_states[case.layer]
        reference = case.reference
        if reference is None or not _reference_usable(reference):
            if isinstance(reference, Metrics) and reference.infeasible is not None:
                abort_case(case, reference.infeasible)
            elif reference is None:
                fail_case(case, "reference simulation did not return a result")
            else:
                fail_case(
                    case,
                    reference.failed
                    or "reference simulation did not return usable metrics",
                    reference.log_paths)
            return
        else:
            for divisor in DIVISOR_SWEEP:
                metrics = case.divisor_metrics.get(divisor)
                if metrics is None:
                    metrics = replace(
                        _metrics_from_probe(None, 0.0),
                        failed="missing sweep result")
                case.divisor_worst[divisor] = _worst_deviations(
                    _deviations(metrics, reference))
            for fraction in FRACTION_SWEEP:
                metrics = case.fraction_metrics.get(fraction)
                if metrics is None:
                    metrics = replace(
                        _metrics_from_probe(None, 0.0),
                        failed="missing sweep result")
                case.fraction_worst[fraction] = _worst_deviations(
                    _deviations(metrics, reference))
            if case.current is not None and not _usable_metrics(case.current):
                case.current = None
            case.rc_per_um2 = wire_rc(case)
            layer_state.cases.append(case)
        layer_state.pending_cases -= 1
        maybe_start_layer(layer_state)

    def start_combo(layer_state: _LayerState, di: int, fi: int, kind: str,
                    order: int = 0,
                    work_sink: list[_Work] | None = None) -> None:
        ctx = _ComboState(layer_state=layer_state, di=di, fi=fi,
                          kind=kind, order=order)
        if kind == "candidate":
            assert layer_state.candidates is not None
            layer_state.candidates.append(ctx)
        divisor = DIVISOR_SWEEP[di]
        fraction = FRACTION_SWEEP[fi]
        key = (divisor, fraction)
        works: list[_Work] = []
        for case in sorted(layer_state.cases, key=lambda item: item.index):
            cached = case.combined_metrics.get(key)
            if cached is not None:
                ctx.metrics[case.index] = cached
                continue
            ctx.pending += 1

            def confirm_task(case=case, divisor=divisor, fraction=fraction):
                variant = _variant_tech(
                    tech, divisor=divisor, fraction=fraction)
                return _run_simulation(
                    simulate_callable, variant, case.route, case.n_stages,
                    max_tran_ns=case.max_tran_ns, t_worst_s=case.t_worst_s,
                    executor=selected_executor, cancel=case.cancel)

            def make_handler(case=case, key=key, ctx=ctx):
                def handle(ok: bool, value: Any) -> None:
                    if case.closed:
                        return
                    if not ok:
                        raise value
                    metrics = (value if isinstance(value, Metrics)
                               else replace(
                                   _metrics_from_probe(None, 0.0),
                                   failed="invalid simulation result"))
                    case.combined_metrics[key] = metrics
                    ctx.metrics[case.index] = metrics
                    ctx.pending -= 1
                    if ctx.pending == 0:
                        finish_combo(ctx)
                return handle

            works.append(_Work(
                1, confirm_task,
                case_label(case, f"confirmation divisor={_num(divisor)} "
                                 f"mesh_rc_fraction={_num(fraction)}"),
                make_handler(), priority=1, case=case))
        count_simulations(len(works))
        if work_sink is not None:
            work_sink.extend(works)
        elif works:
            queue[0:0] = works
        if ctx.pending == 0:
            finish_combo(ctx)

    def assign_layer(layer_state: _LayerState, ctx: _ComboState,
                     within: bool) -> None:
        divisor = DIVISOR_SWEEP[ctx.di]
        fraction = FRACTION_SWEEP[ctx.fi]
        for case in sorted(layer_state.cases, key=lambda item: item.index):
            assert case.reference is not None
            chosen = ctx.metrics[case.index]
            case.chosen = chosen
            case.chosen_divisor = divisor
            case.chosen_fraction = fraction
            case.final_deviations = (ctx.deviations.get(case.index)
                                     or _deviations(chosen, case.reference))
            case.confirmation_attempts = list(layer_state.attempts)
        layer_state.d_idx = ctx.di
        layer_state.f_idx = ctx.fi
        layer_state.within = within
        layer_state.done = True

    def finish_combo(ctx: _ComboState) -> None:
        layer_state = ctx.layer_state
        group = sorted(layer_state.cases, key=lambda item: item.index)
        metric_max: dict[str, float] = {m: 0.0 for m in VERDICT_METRICS}
        case_worsts: list[float] = []
        total_wall = 0.0
        total_elapsed = 0.0
        for case in group:
            metrics = ctx.metrics[case.index]
            assert case.reference is not None
            deviations = _deviations(metrics, case.reference)
            ctx.deviations[case.index] = deviations
            case_worst = _worst_deviations(deviations)
            case_worsts.append(case_worst)
            total_wall += _duration(metrics)
            total_elapsed += metrics.wall_s
            for metric in VERDICT_METRICS:
                metric_max[metric] = max(metric_max[metric],
                                         deviations.get(metric, math.inf))
        worst_all = max(case_worsts) if case_worsts else math.inf
        ctx.worst_all = worst_all
        ctx.total_wall = total_wall
        ctx.total_elapsed = total_elapsed
        ctx.attempt = {
            "tran_step_divisor": _json_num(DIVISOR_SWEEP[ctx.di]),
            "mesh_rc_fraction": _json_num(FRACTION_SWEEP[ctx.fi]),
            "worst_deviation_pct": _json_num(worst_all),
            "deviations_pct": {m: _json_num(v)
                               for m, v in metric_max.items()},
            "within_tolerance": worst_all <= tolerance_pct,
        }
        if ctx.kind == "candidate":
            layer_state.candidate_waiting -= 1
            if layer_state.candidate_waiting == 0:
                finish_candidate_round(layer_state)
            return
        layer_state.attempts.append(ctx.attempt)
        if worst_all <= tolerance_pct:
            assign_layer(layer_state, ctx, True)
            return
        candidates: list[tuple[int, int]] = []
        if ctx.di + 1 < len(DIVISOR_SWEEP):
            candidates.append((ctx.di + 1, ctx.fi))
        if ctx.fi + 1 < len(FRACTION_SWEEP):
            candidates.append((ctx.di, ctx.fi + 1))
        if not candidates:
            assign_layer(layer_state, ctx, False)
            return
        layer_state.candidates = []
        layer_state.candidate_waiting = len(candidates)
        batches: list[list[_Work]] = [[] for _ in candidates]
        for order, (nd, nf) in enumerate(candidates):
            start_combo(layer_state, nd, nf, "candidate", order,
                        work_sink=batches[order])
        merged: list[_Work] = []
        if len(batches) > 1:
            width = max((len(batch) for batch in batches), default=0)
            for index in range(width):
                for batch in batches:
                    if index < len(batch):
                        merged.append(batch[index])
        elif batches:
            merged.extend(batches[0])
        if merged:
            queue[0:0] = merged

    def finish_candidate_round(layer_state: _LayerState) -> None:
        candidates = sorted(layer_state.candidates or [],
                            key=lambda item: item.order)
        layer_state.candidates = None
        for ctx in candidates:
            if ctx.attempt is not None:
                layer_state.attempts.append(ctx.attempt)
        passing = [ctx for ctx in candidates
                   if ctx.worst_all <= tolerance_pct]
        if passing:
            chosen = min(
                passing,
                key=lambda item: (
                    _candidate_cost(tech, layer_state.cases, item.di, item.fi),
                    -item.fi,
                    item.di,
                    item.order,
                ))
            assign_layer(layer_state, chosen, True)
            return
        if len(candidates) == 2:
            nd = layer_state.d_idx + 1
            nf = layer_state.f_idx + 1
            layer_state.d_idx = nd
            layer_state.f_idx = nf
            start_combo(layer_state, nd, nf, "both")
            return
        if len(candidates) == 1:
            assign_layer(layer_state, candidates[0], False)
            return
        layer_state.done = True
        layer_state.within = False

    def maybe_start_layer(layer_state: _LayerState) -> None:
        if layer_state.done or layer_state.verdict_started:
            return
        if layer_state.pending_solves > 0 or layer_state.pending_cases > 0:
            return
        layer_state.verdict_started = True
        group = sorted(layer_state.cases, key=lambda item: item.index)
        if not group:
            layer_state.done = True
            layer_state.within = False
            return
        d_worst = {d: max(case.divisor_worst.get(d, math.inf) for case in group)
                   for d in DIVISOR_SWEEP}
        f_worst = {f: max(case.fraction_worst.get(f, math.inf)
                          for case in group) for f in FRACTION_SWEEP}
        d_idx = next((i for i, d in enumerate(DIVISOR_SWEEP)
                      if d_worst[d] <= tolerance_pct), len(DIVISOR_SWEEP) - 1)
        f_idx = next((i for i, f in enumerate(FRACTION_SWEEP)
                      if f_worst[f] <= tolerance_pct), len(FRACTION_SWEEP) - 1)
        layer_state.d_idx = d_idx
        layer_state.f_idx = f_idx
        start_combo(layer_state, d_idx, f_idx, "confirm")

    def start_case_coarse(case: _CasePlan) -> None:
        def coarse_task(case=case):
            kwargs: dict[str, Any] = {"cancel": cancel}
            if selected_executor is not None:
                kwargs["executor"] = selected_executor
            accepted = _call_kwargs(coarse_callable, kwargs)
            return coarse_callable(tech, case.route, case.n_stages,
                                   case.max_tran_ns, **accepted)

        def handle(ok: bool, value: Any) -> None:
            layer_state = layer_states[case.layer]
            if not ok and isinstance(value, BaseException)                     and not isinstance(value, (ConfigError, RouteError,
                                               SimulationFailed, OSError)):
                raise value
            measured = _number(value) if ok else None
            if measured is not None and measured > 0:
                case.t_worst_s = measured
                case.t_worst_source = "coarse"
                enqueue_case_sims(case)
                return
            cmap = _fast_seed_map(case.result)
            nearest = nearest_coarse_tran(cmap, case.n_stages) if cmap else None
            if nearest is not None and math.isfinite(nearest) and nearest > 0:
                case.t_worst_s = float(nearest)
                case.t_worst_source = "coarse-nearest"
                enqueue_case_sims(case)
                return
            solve_probe = _attr(case.result, "probe", None)
            worst = _probe_worst_tran(solve_probe)
            if worst is not None:
                case.t_worst_s = worst
                case.t_worst_source = "solve"
                enqueue_case_sims(case)
                return
            reason = str(value) if not ok else "no measured transition"
            skipped.append({
                "layer": case.layer, "drive": case.drive,
                "n_stages": case.n_stages, "phase": "coarse",
                "reason": _clean_text(reason),
            })
            layer_state.pending_cases -= 1
            maybe_start_layer(layer_state)

        count_simulations(1)
        queue.append(_Work(
            1, coarse_task, case_label(case, "coarse simulation"), handle,
            priority=0, case=case))

    def make_solve_handler(layer: str, drive: int):
        def handle(ok: bool, value: Any) -> None:
            layer_state = layer_states[layer]
            layer_state.pending_solves -= 1
            if not ok:
                raise value
            result = value
            raw_simulated = _attr(result, "simulated", 0)
            if isinstance(raw_simulated, int)                     and not isinstance(raw_simulated, bool)                     and raw_simulated > 0:
                count_simulations(raw_simulated)
            status = _attr(result, "status", None)
            if status == "cancelled":
                raise Cancelled("cancelled")
            if status == "cannot_meet":
                skipped.append({
                    "layer": layer, "drive": drive, "n_stages": None,
                    "phase": "solve", "reason": "cannot_meet",
                })
                maybe_start_layer(layer_state)
                return
            if status == "failed":
                error = _attr(result, "error", None) or "solve failed"
                raise SimulationFailed(_clean_text(error))
            n_stages = _attr(result, "n_stages", None)
            if status != "met" or not isinstance(n_stages, int) \
                    or isinstance(n_stages, bool) or n_stages < 1:
                skipped.append({
                    "layer": layer, "drive": drive, "n_stages": None,
                    "phase": "solve", "reason": _clean_text(status),
                })
                maybe_start_layer(layer_state)
                return
            base_n = int(n_stages)
            route = routes[(layer, drive)]
            for multiplier, index, kept in slot_plan[(layer, drive)]:
                n_case = base_n * multiplier
                if not kept:
                    skipped.append({
                        "layer": layer, "drive": drive, "n_stages": n_case,
                        "phase": "cap",
                        "reason": f"max-cases-per-layer={max_cases_per_layer}",
                    })
                    continue
                assert index is not None
                case = _CasePlan(
                    index=index, layer=layer, drive=drive, n_stages=n_case,
                    route=route, result=result, max_tran_ns=limit_ns,
                    stage_um=route.length_um / n_case,
                    cancel=(CancelToken(parent=cancel)
                            if cancel is not None else CancelToken()),
                )
                layer_state.pending_cases += 1
                exact = _fast_seed_map(result).get(n_case)
                if exact is not None:
                    case.t_worst_s = exact
                    case.t_worst_source = "coarse"
                    enqueue_case_sims(case)
                else:
                    start_case_coarse(case)
            maybe_start_layer(layer_state)
        return handle

    for i, (layer, drive, route) in enumerate(route_items, 1):
        def solve_task(layer=layer, drive=drive, route=route):
            return _discovery_solve(
                solve_callable, tech, route, limit_ns,
                batch=solve_batch, executor=selected_executor,
                cancel=cancel, simulate_callable=simulate_callable)
        queue.append(_Work(
            solve_batch, solve_task,
            (f"solve {i}/{len(route_items)}: layer={layer} "
             f"drive={drive} max_tran={limit_ns:g} ns"),
            make_solve_handler(layer, drive), priority=0))

    pool = ThreadPoolExecutor(max_workers=concurrency)
    try:
        _run_work(pool, concurrency, queue, progress, cancel)

        # Assemble case and layer records.
        case_results: list[CaseResult] = []
        layer_results: list[LayerCalibration] = []
        for layer in selected_layers:
            layer_state = layer_states[layer]
            if not layer_state.cases:
                continue
            group = sorted(layer_state.cases, key=lambda item: item.index)
            for case in group:
                chosen = case.chosen or case.reference
                assert chosen is not None and case.reference is not None
                deviations = case.final_deviations or _deviations(
                    chosen, case.reference)
                worst = _worst_deviations(deviations)
                case_results.append(CaseResult(
                    index=case.index,
                    layer=case.layer,
                    drive=case.drive,
                    n_stages=case.n_stages,
                    stage_um=case.stage_um,
                    rc_per_um2=case.rc_per_um2,
                    t_worst_s=case.t_worst_s,
                    t_worst_source=case.t_worst_source,
                    reference=case.reference,
                    chosen=chosen,
                    current=case.current,
                    tran_step_divisor=float(case.chosen_divisor
                                            if case.chosen_divisor is not None
                                            else REFERENCE_DIVISOR),
                    mesh_rc_fraction=float(case.chosen_fraction
                                           if case.chosen_fraction is not None
                                           else REFERENCE_FRACTION),
                    deviations_pct=_json_deviations(deviations),
                    worst_deviation_pct=_json_num(worst),
                    within_tolerance=worst <= tolerance_pct,
                    divisor_sweep_pct={
                        _num(d): _json_num(case.divisor_worst.get(d))
                        for d in DIVISOR_SWEEP},
                    fraction_sweep_pct={
                        _num(f): _json_num(case.fraction_worst.get(f))
                        for f in FRACTION_SWEEP},
                    confirmation_attempts=case.confirmation_attempts,
                ))
            devs = [case.final_deviations for case in group]
            worst_metric = {
                metric: max((dev.get(metric, math.inf) for dev in devs),
                            default=math.inf)
                for metric in VERDICT_METRICS
            }
            worst_all = max(worst_metric.values(), default=math.inf)
            chosen_metrics = [case.chosen or case.reference for case in group]
            refs = [case.reference for case in group]
            ref_time = sum(_duration(m) for m in refs if m is not None)
            chosen_time = sum(_duration(m) for m in chosen_metrics if m is not None)
            currents = [case.current for case in group]
            current_time = (sum(_duration(m) for m in currents if m is not None)
                            if all(m is not None for m in currents) else None)
            rcs = [case.rc_per_um2 for case in group
                   if case.rc_per_um2 is not None]
            tws = [case.t_worst_s for case in group]
            layer_results.append(LayerCalibration(
                layer=layer,
                tran_step_divisor=float(DIVISOR_SWEEP[layer_state.d_idx]),
                mesh_rc_fraction=float(FRACTION_SWEEP[layer_state.f_idx]),
                worst_deviation_pct=_json_num(worst_all),
                deviations_pct={m: _json_num(v)
                                for m, v in worst_metric.items()},
                within_tolerance=worst_all <= tolerance_pct,
                rc_per_um2=_json_num(rcs[0]) if rcs else None,
                t_worst_min_s=_json_num(min(tws)) if tws else None,
                t_worst_max_s=_json_num(max(tws)) if tws else None,
                case_count=len(group),
                case_indices=tuple(case.index for case in group),
                speedup_vs_reference=(_json_num(ref_time / chosen_time)
                                      if chosen_time > 0 else None),
                speedup_vs_current=(_json_num(current_time / chosen_time)
                                    if current_time is not None and current_time > 0
                                    and chosen_time > 0 else None),
                attempts=list(layer_state.attempts),
            ))

        # Keep the first report of each skipped entry, ordered deterministically.
        layer_rank = {name: i for i, name in enumerate(selected_layers)}
        drive_rank = {drive: i for i, drive in enumerate(drives)}
        phase_rank = {"solve": 0, "cap": 1, "coarse": 2, "reference": 3}
        skipped_clean: list[dict[str, Any]] = []
        seen: set[tuple] = set()
        for item in sorted(
                skipped,
                key=lambda entry: (
                    phase_rank.get(entry.get("phase"), 9),
                    layer_rank.get(entry.get("layer"), 1_000_000),
                    drive_rank.get(entry.get("drive"), 1_000_000),
                    -1 if entry.get("n_stages") is None
                    else int(entry["n_stages"]),
                    str(entry.get("reason", "")),
                )):
            key = (item.get("layer"), item.get("drive"), item.get("n_stages"),
                   item.get("phase"), item.get("reason"))
            if key in seen:
                continue
            seen.add(key)
            skipped_clean.append(item)

        failed_clean: list[dict[str, Any]] = []
        seen_failed: set[tuple] = set()
        for item in sorted(
                failed,
                key=lambda entry: (
                    layer_rank.get(entry.get("layer"), 1_000_000),
                    drive_rank.get(entry.get("drive"), 1_000_000),
                    -1 if entry.get("n_stages") is None
                    else int(entry["n_stages"]),
                    str(entry.get("reason", "")),
                    tuple(entry.get("logs", ())),
                )):
            key = (item.get("layer"), item.get("drive"), item.get("n_stages"),
                   item.get("phase"), item.get("reason"),
                   tuple(item.get("logs", ())))
            if key in seen_failed:
                continue
            seen_failed.add(key)
            failed_clean.append(item)

        snippet, same, scalar_d, scalar_f, default_d, default_f = _snippet(
            layer_results, tolerance_pct)
        per_layer = {
            layer.layer: {
                "layer": layer.layer,
                "tran_step_divisor": _json_num(layer.tran_step_divisor),
                "mesh_rc_fraction": _json_num(layer.mesh_rc_fraction),
                "worst_deviation_pct": _json_num(layer.worst_deviation_pct),
                "within_tolerance": layer.within_tolerance,
                "speedup_vs_reference": _json_num(layer.speedup_vs_reference),
                "speedup_vs_current": _json_num(layer.speedup_vs_current),
            } for layer in layer_results
        }
        finite_worsts = [layer.worst_deviation_pct for layer in layer_results
                         if layer.worst_deviation_pct is not None
                         and math.isfinite(layer.worst_deviation_pct)]
        global_worst = max(finite_worsts) if finite_worsts else None
        total_ref = sum(_duration(case.reference) for case in case_results)
        total_chosen = sum(_duration(case.chosen) for case in case_results)
        total_current = (sum(_duration(case.current) for case in case_results
                             if case.current is not None)
                         if case_results
                         and all(case.current is not None for case in case_results)
                         else None)
        speedup_ref = (total_ref / total_chosen
                       if total_chosen > 0 and total_ref > 0 else None)
        speedup_cur = (total_current / total_chosen
                       if total_current is not None and total_current > 0
                       and total_chosen > 0 else None)
        verdict = Verdict(
            same_values=same,
            tran_step_divisor=scalar_d,
            mesh_rc_fraction=scalar_f,
            default_tran_step_divisor=default_d,
            default_mesh_rc_fraction=default_f,
            worst_deviation_pct=global_worst,
            within_tolerance=bool(layer_results)
            and all(layer.within_tolerance for layer in layer_results),
            speedup_vs_reference=_json_num(speedup_ref),
            speedup_vs_current=_json_num(speedup_cur),
            per_layer=per_layer,
            snippet=snippet,
        )
        wall_s = time.monotonic() - start_wall
        result = CalibrationResult(
            tolerance_pct=tolerance_pct,
            max_tran_ns=limit_ns,
            cases=tuple(case_results),
            layers=tuple(layer_results),
            skipped=tuple(skipped_clean),
            failed=tuple(failed_clean),
            verdict=verdict,
            snippet=snippet,
            wall_s=wall_s,
            solves=solves,
            simulations=simulations,
            report_dir=Path(report_dir) if report_dir is not None else None,
            config=str(getattr(cfg, "path", "") or "") or None,
        )
        if report_dir is not None:
            out = Path(report_dir)
            out.mkdir(parents=True, exist_ok=True)
            (out / "calibration.md").write_text(result.markdown(), encoding="utf-8")
            (out / "calibration.json").write_text(
                json.dumps(result.to_json(), indent=2, allow_nan=False) + "\n",
                encoding="utf-8")
        return result
    finally:
        pool.shutdown(wait=True, cancel_futures=True)
        if owned and selected_executor is not None:
            close = getattr(selected_executor, "close", None)
            if callable(close):
                close()


run_calibration = calibrate

__all__ = [
    "DIVISOR_SWEEP",
    "FRACTION_SWEEP",
    "MAX_CASES_PER_LAYER_DEFAULT",
    "REFERENCE_DIVISOR",
    "REFERENCE_FRACTION",
    "TOLERANCE_DEFAULT",
    "CalibrationResult",
    "CaseResult",
    "LayerCalibration",
    "Metrics",
    "Verdict",
    "calibrate",
    "measure_coarse_tran",
    "run_calibration",
]
