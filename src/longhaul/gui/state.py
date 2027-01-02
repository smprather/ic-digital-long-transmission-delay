"""Persist and restore GUI session state inside a run directory (`gui_state.json`).

Enables `longhaul gui --resume <run-directory>` to reopen a previous GUI run
with its Solve, Sweep, and Optimize tabs (including evaluated results, column
filters, scatter-plot choices, selection, and window layout) while reusing the
run directory's probe and extraction cache. Exact package version matching is
enforced so persisted records never decode across schema changes.
"""

from __future__ import annotations

import dataclasses
import json
import math
import os
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import longhaul
from longhaul.errors import ConfigError
from longhaul.gui.table_filter import ColumnFilter, Excluded
from longhaul.gui.table_filter import Range as FilterRange
from longhaul.model import RouteFacts, RouteInputs, TrackGeometry
from longhaul.optimize import CandidateRow, OptimizeResult
from longhaul.optimize_spec import METRICS, WeightChange
from longhaul.probe import ProbeResult
from longhaul.run_dir import resolve_umbrella
from longhaul.sides import parse_sides
from longhaul.solve import FastSeedEvaluation, SolveResult
from longhaul.sweep import Point, PointResult

GUI_STATE_FILENAME = "gui_state.json"
GUI_STATE_VERSION = 1


def state_path(run_dir: Path | str) -> Path:
    return Path(run_dir) / GUI_STATE_FILENAME


def save_gui_state(run_dir: Path | str, payload: dict[str, Any]) -> Path:
    """Atomically write `gui_state.json` inside `run_dir`."""
    directory = Path(run_dir)
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / GUI_STATE_FILENAME
    document = {
        "format_version": GUI_STATE_VERSION,
        "longhaul_version": longhaul.__version__,
        "saved_at": datetime.now(UTC).isoformat(),
        **payload,
    }
    tmp = directory / f".{GUI_STATE_FILENAME}.{os.getpid()}.tmp"
    tmp.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, target)
    return target


def load_gui_state(run_dir: Path | str) -> dict[str, Any]:
    """Read and validate `<run_dir>/gui_state.json` for `--resume`."""
    directory = Path(run_dir).expanduser().resolve()
    if not directory.is_dir():
        raise ConfigError(f"cannot resume {directory}: run directory does not exist")
    path = directory / GUI_STATE_FILENAME
    if not path.is_file():
        raise ConfigError(
            f"cannot resume {directory}: no {GUI_STATE_FILENAME} found "
            "(this session crashed or exited before saving GUI state; "
            f"completed probes in {directory / 'cache'} can still be reused with "
            f"`longhaul gui --config <config.toml> --cache-from {directory}`)"
        )
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ConfigError(f"cannot resume {directory}: unreadable {GUI_STATE_FILENAME}: {exc}") from None
    if not isinstance(data, dict):
        raise ConfigError(f"cannot resume {directory}: {GUI_STATE_FILENAME} must be a JSON object")
    saved_version = data.get("longhaul_version")
    if saved_version != longhaul.__version__:
        raise ConfigError(
            f"cannot resume {directory}: saved by longhaul {saved_version!r}, "
            f"current version is {longhaul.__version__!r}"
        )
    fmt = data.get("format_version")
    if fmt != GUI_STATE_VERSION:
        raise ConfigError(
            f"cannot resume {directory}: unsupported GUI state format {fmt!r} "
            f"(expected {GUI_STATE_VERSION})"
        )
    if not isinstance(data.get("config_path"), str) or not data["config_path"]:
        raise ConfigError(f"cannot resume {directory}: {GUI_STATE_FILENAME} has no config_path")
    return data


def _saved_sort_key(state_file: Path, dir_name: str) -> tuple[float, float, str]:
    """Order resumable sessions by `saved_at` timestamp, falling back to dir date / mtime."""
    saved_ts: float | None = None
    try:
        raw = json.loads(state_file.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and isinstance(raw.get("saved_at"), str):
            dt = datetime.fromisoformat(raw["saved_at"])
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            saved_ts = dt.timestamp()
    except (OSError, ValueError):
        saved_ts = None
    try:
        mtime = state_file.stat().st_mtime
    except OSError:
        mtime = 0.0
    dir_ts = 0.0
    head = "-".join(dir_name.split("-")[:2])
    try:
        # Run folders are named in local time.
        dir_ts = datetime.strptime(head, "%Y%m%d-%H%M%S").timestamp()
    except ValueError:
        dir_ts = 0.0
    primary = saved_ts if saved_ts is not None else max(dir_ts, mtime)
    return (primary, dir_ts, dir_name)


def find_last_resumable_run(root: Path | str | None = None) -> Path:
    """Return the most recently saved resumable GUI run directory under `runs/`."""
    runs_dir = resolve_umbrella(root) / "runs"
    if not runs_dir.is_dir():
        raise ConfigError(f"no resumable GUI session found under {runs_dir}")
    candidates: list[tuple[tuple[float, float, str], Path]] = []
    for entry in runs_dir.iterdir():
        if not entry.is_dir():
            continue
        marker = entry / GUI_STATE_FILENAME
        if marker.is_file():
            candidates.append((_saved_sort_key(marker, entry.name), entry))
    if not candidates:
        raise ConfigError(
            f"no resumable GUI session found under {runs_dir} (no {GUI_STATE_FILENAME})")
    candidates.sort(key=lambda item: item[0])
    return candidates[-1][1]


# -- dataclass codecs ----------------------------------------------------------


def route_to_json(route: RouteInputs) -> dict[str, Any]:
    data = dataclasses.asdict(route)
    data["sides"] = route.sides.to_json()
    return data


def _as_mapping(value: Any, name: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise TypeError(f"{name} must be a mapping, got {type(value).__name__}")
    return value


def route_from_json(data: Mapping[str, Any]) -> RouteInputs:
    data = _as_mapping(data, "route")
    parsed = parse_sides(data.get("sides") or {}, "route.sides")
    if parsed.legacy and parsed.shielded:
        if data.get("shielded") is False:
            raise ValueError("route.shielded = false conflicts with old sides shield")
        shielded = True
    else:
        shielded = bool(data.get("shielded", False))
    return RouteInputs(
        vth=str(data["vth"]),
        family=str(data["family"]),
        drive=int(data["drive"]),
        length_um=float(data["length_um"]),
        layer=str(data["layer"]),
        below_layer=str(data["below_layer"]),
        above_layer=str(data["above_layer"]),
        width_factor=float(data["width_factor"]),
        spacing_factor=float(data["spacing_factor"]),
        via_cuts=int(data["via_cuts"]),
        supply_pin_ohms=float(data["supply_pin_ohms"]),
        end_load=True,
        below_density=float(data.get("below_density", 0.3)),
        above_density=float(data.get("above_density", 0.3)),
        below_scale=float(data.get("below_scale", 1.0)),
        above_scale=float(data.get("above_scale", 1.0)),
        vdd_boost_pct=float(data.get("vdd_boost_pct", 0.0)),
        decap_cell=str(data.get("decap_cell", "")),
        decap_count=int(data.get("decap_count", 0)),
        decap_pin_ohms=float(data.get("decap_pin_ohms", 0.0)),
        shielded=shielded,
        predriver=str(data.get("predriver", "")),
        sides=parsed.sides,
    )


def candidate_row_to_json(row: CandidateRow) -> dict[str, Any]:
    data = {f.name: getattr(row, f.name) for f in dataclasses.fields(CandidateRow)
            if f.name not in ("route", "result")}
    data["route"] = route_to_json(row.route)
    # The full solve result rides along so a resumed session's Solve best is
    # still the instant cache hit it was live (its probe's waveform file is in
    # the run's probe cache, beside the result record).
    data["result"] = solve_result_to_json(row.result) if row.result is not None else None
    return data


def candidate_row_from_json(data: Mapping[str, Any]) -> CandidateRow:
    data = _as_mapping(data, "candidate_row")
    kwargs: dict[str, Any] = {"route": route_from_json(data["route"])}
    for f in dataclasses.fields(CandidateRow):
        if f.name in ("route", "result"):
            continue
        if f.name in data:
            kwargs[f.name] = data[f.name]
    if data.get("result") is not None:
        kwargs["result"] = solve_result_from_json(data["result"])
    return CandidateRow(**kwargs)


def _probe_to_json(probe: ProbeResult) -> dict[str, Any]:
    data = probe.to_json()
    data["run_dir"] = str(probe.run_dir)
    data["cached"] = bool(probe.cached)
    return data


def _probe_from_json(data: Mapping[str, Any]) -> ProbeResult:
    data = _as_mapping(data, "probe")
    return ProbeResult.from_json(
        dict(data),
        run_dir=Path(data["run_dir"]),
        cached=bool(data.get("cached", True)),
    )


def solve_result_to_json(result: SolveResult) -> dict[str, Any]:
    return {
        "route": route_to_json(result.route),
        "max_tran_s": result.max_tran_s,
        "status": result.status,
        "n_stages": result.n_stages,
        "probe": _probe_to_json(result.probe) if result.probe is not None else None,
        "best_n": result.best_n,
        "best_worst_tran_s": result.best_worst_tran_s,
        "probe_keys": list(result.probe_keys),
        "simulated": result.simulated,
        "cached": result.cached,
        "ngspice_runs": result.ngspice_runs,
        "seconds": result.seconds,
        "cell_count": result.cell_count,
        "cell_area_um2": result.cell_area_um2,
        "error": result.error,
        "error_logs": list(result.error_logs),
        "settings": result.settings,
        "facts": dataclasses.asdict(result.facts) if result.facts is not None else None,
        "geometry": dataclasses.asdict(result.geometry) if result.geometry is not None else None,
        "polarity_fix": result.polarity_fix,
        "polarity_delay_even_s": result.polarity_delay_even_s,
        "polarity_delay_restorer_s": result.polarity_delay_restorer_s,
        "warnings": list(result.warnings),
        "sweep_id": result.sweep_id,
        "failed": list(result.failed),
        "sigma_multiplier": result.sigma_multiplier,
        "start_n": result.start_n,
        "fast_seed": dataclasses.asdict(result.fast_seed) if result.fast_seed else None,
    }


def solve_result_from_json(data: Mapping[str, Any]) -> SolveResult:
    data = _as_mapping(data, "solve_result")
    facts_raw = data.get("facts")
    geom_raw = data.get("geometry")
    probe_raw = data.get("probe")
    seed_raw = data.get("fast_seed")
    fast_seed = None
    if seed_raw:
        seed_map = _as_mapping(seed_raw, "fast_seed")
        known = {field.name for field in dataclasses.fields(FastSeedEvaluation)}
        values = {key: value for key, value in seed_map.items() if key in known}
        if "verified_counts" in values:
            values["verified_counts"] = tuple(values["verified_counts"])
        if "tran_worst_s" in values:
            values["tran_worst_s"] = tuple(
                (int(n), float(value)) for n, value in values["tran_worst_s"])
        fast_seed = FastSeedEvaluation(**values)
    return SolveResult(
        route=route_from_json(data["route"]),
        max_tran_s=float(data["max_tran_s"]),
        status=str(data["status"]),
        n_stages=data.get("n_stages"),
        probe=_probe_from_json(probe_raw) if probe_raw is not None else None,
        best_n=data.get("best_n"),
        best_worst_tran_s=data.get("best_worst_tran_s"),
        probe_keys=tuple(data.get("probe_keys", ())),
        simulated=int(data.get("simulated", 0)),
        cached=int(data.get("cached", 0)),
        ngspice_runs=int(data.get("ngspice_runs", 0)),
        seconds=float(data.get("seconds", 0.0)),
        cell_count=data.get("cell_count"),
        cell_area_um2=data.get("cell_area_um2"),
        error=data.get("error"),
        error_logs=tuple(data.get("error_logs", ())),
        settings=data.get("settings"),
        facts=RouteFacts(**_as_mapping(facts_raw, "facts")) if facts_raw is not None else None,
        geometry=TrackGeometry(**_as_mapping(geom_raw, "geometry")) if geom_raw is not None else None,
        polarity_fix=data.get("polarity_fix"),
        polarity_delay_even_s=data.get("polarity_delay_even_s"),
        polarity_delay_restorer_s=data.get("polarity_delay_restorer_s"),
        warnings=tuple(data.get("warnings", ())),
        sweep_id=data.get("sweep_id"),
        failed=tuple(data.get("failed", ())),
        sigma_multiplier=float(data.get("sigma_multiplier", 0.0)),
        start_n=int(data.get("start_n", 1)),
        fast_seed=fast_seed,
    )


def point_result_to_json(pr: PointResult) -> dict[str, Any]:
    return {
        "route": route_to_json(pr.route),
        "point": {
            "max_tran_ns": pr.point.max_tran_ns,
            "x": pr.point.x,
            "curve": [[k, v] for k, v in pr.point.curve],
            "sigma": pr.point.sigma,
        },
        "result": solve_result_to_json(pr.result) if pr.result is not None else None,
        "error": pr.error,
        "aborted": bool(pr.aborted),
    }


def point_result_from_json(data: Mapping[str, Any]) -> PointResult:
    data = _as_mapping(data, "point_result")
    pt = _as_mapping(data["point"], "point_result.point")
    raw_curve = pt.get("curve", ())
    if not isinstance(raw_curve, (list, tuple)):
        raise TypeError("point.curve must be a sequence")
    curve_items = []
    for pair in raw_curve:
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            raise ValueError("point.curve entry must have 2 elements")
        curve_items.append((str(pair[0]), pair[1]))
    curve = tuple(curve_items)
    return PointResult(
        route=route_from_json(data["route"]),
        point=Point(
            max_tran_ns=float(pt["max_tran_ns"]),
            x=pt["x"],
            curve=curve,
            sigma=pt.get("sigma"),
        ),
        result=(solve_result_from_json(data["result"])
                if data.get("result") is not None else None),
        error=data.get("error"),
        aborted=bool(data.get("aborted", False)),
    )


def column_filter_to_json(column_filter: ColumnFilter) -> dict[str, Any]:
    if isinstance(column_filter, Excluded):
        return {"kind": "excluded", "values": sorted(column_filter.values)}
    return {
        "kind": "range",
        "lo": column_filter.lo,
        "hi": column_filter.hi,
        "keep_missing": column_filter.keep_missing,
    }


def column_filter_from_json(data: Mapping[str, Any]) -> ColumnFilter | None:
    kind = data.get("kind")
    if kind == "excluded":
        values = data.get("values")
        if isinstance(values, list):
            return Excluded(frozenset(str(v) for v in values))
        return None
    if kind == "range":
        return FilterRange(
            lo=data.get("lo"),
            hi=data.get("hi"),
            keep_missing=bool(data.get("keep_missing", False)),
        )
    return None


def weight_change_to_json(change: WeightChange) -> dict[str, Any]:
    if change.expression is not None:
        return {"after_points": int(change.after_points),
                "expression": change.expression}
    return {"after_points": int(change.after_points),
            "weights": {metric: float(change.weights.get(metric, 0.0))
                        for metric in METRICS}}


def weight_values_from_json(
    data: Mapping[str, Any], name: str, *, fill: bool = False,
) -> dict[str, float]:
    """Finite, non-negative objective weights from a state mapping.

    Missing metrics are omitted (or 0 when `fill`); a weights set that is
    empty is fine, but one that is all zero or whose sum overflows is refused.
    """
    weights: dict[str, float] = {}
    for metric in METRICS:
        if metric in data:
            weights[metric] = _weight_number(data[metric], f"{name}.{metric}")
        elif fill:
            weights[metric] = 0.0
    if weights and (not any(weights.values())
                    or not math.isfinite(sum(weights.values()))):
        raise ValueError(
            f"{name}: weights must be finite, non-negative, and not all 0")
    return weights


def _weight_number(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a number")
    try:
        number = float(value)
    except (OverflowError, ValueError):
        raise ValueError(f"{name} must be finite") from None
    if not math.isfinite(number) or number < 0:
        raise ValueError(f"{name} must be a finite number at least 0")
    return number


def weight_change_from_json(data: Mapping[str, Any]) -> WeightChange:
    data = _as_mapping(data, "weight_change")
    after = data.get("after_points")
    if isinstance(after, bool) or not isinstance(after, int) or after < 0:
        raise TypeError("weight_change.after_points must be a non-negative int")
    if "expression" in data and data["expression"] is not None:
        from longhaul.cost_expr import compile_expression

        expr = compile_expression(str(data["expression"])).source
        return WeightChange(
            after_points=after,
            weights={metric: 0.0 for metric in METRICS},
            expression=expr,
        )
    raw = _as_mapping(data.get("weights"), "weight_change.weights")
    weights = weight_values_from_json(raw, "weight_change.weights", fill=True)
    return WeightChange(after_points=after, weights=weights)


def optimize_result_to_json(result: OptimizeResult, rows: list[CandidateRow]) -> dict[str, Any]:
    def ref_row(target: CandidateRow | None) -> dict[str, Any] | None:
        if target is None:
            return None
        for idx, row in enumerate(rows):
            if row is target or row == target:
                return {"index": idx}
        return {"row": candidate_row_to_json(target)}

    return {
        "refs": dict(result.refs),
        "waves": result.waves,
        "simulated": result.simulated,
        "cached": result.cached,
        "stopped": result.stopped,
        "elapsed_s": result.elapsed_s,
        "slot_seconds": result.slot_seconds,
        "capacity_seconds": result.capacity_seconds,
        "best": ref_row(result.best),
        "aborted_by": ref_row(result.aborted_by),
        "weights": (None if result.weights is None
                    else {metric: float(result.weights.get(metric, 0.0))
                          for metric in METRICS}),
        "expression": result.expression,
        "weight_changes": [weight_change_to_json(change)
                           for change in result.weight_changes],
    }


def optimize_result_from_json(
    data: Mapping[str, Any], rows: list[CandidateRow],
) -> OptimizeResult:
    data = _as_mapping(data, "optimize_result")

    def resolve(ref: Any) -> CandidateRow | None:
        if not ref:
            return None
        ref_map = _as_mapping(ref, "optimize_result.ref")
        if "index" in ref_map:
            idx = int(ref_map["index"])
            return rows[idx] if 0 <= idx < len(rows) else None
        if "row" in ref_map:
            return candidate_row_from_json(ref_map["row"])
        return None

    raw_expr = data.get("expression")
    expression: str | None = None
    if raw_expr is not None:
        from longhaul.cost_expr import compile_expression

        expression = compile_expression(str(raw_expr)).source
    refs_raw = _as_mapping(data.get("refs") or {}, "optimize_result.refs")
    raw_weights = data.get("weights")
    weights = None
    if expression is not None:
        weights = {metric: 0.0 for metric in METRICS}
    elif raw_weights is not None:
        mapping = _as_mapping(raw_weights, "optimize_result.weights")
        weights = weight_values_from_json(
            mapping, "optimize_result.weights", fill=True)
    raw_changes = data.get("weight_changes") or ()
    if not isinstance(raw_changes, (list, tuple)):
        raise TypeError("optimize_result.weight_changes must be a sequence")
    changes = tuple(weight_change_from_json(item) for item in raw_changes)
    return OptimizeResult(
        rows=list(rows),
        best=resolve(data.get("best")),
        refs={str(k): float(v) for k, v in refs_raw.items()},
        waves=int(data.get("waves", 0)),
        simulated=int(data.get("simulated", 0)),
        cached=int(data.get("cached", 0)),
        stopped=str(data.get("stopped", "exhausted")),
        aborted_by=resolve(data.get("aborted_by")),
        elapsed_s=float(data.get("elapsed_s", 0.0) or 0.0),
        slot_seconds=float(data.get("slot_seconds", 0.0) or 0.0),
        capacity_seconds=float(data.get("capacity_seconds", 0.0) or 0.0),
        weights=weights,
        weight_changes=changes,
        expression=expression,
    )
