"""The sweep file: what to vary, what to hold fixed and what to plot."""

import json
import math
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from longhaul import outputs as outputs_mod
from longhaul.errors import PlanError
from longhaul.logging_setup import logger
from longhaul.sides import (
    SideRoutes,
    dump_sides_table,
    legacy_sides_warning,
    parse_sides,
)
from longhaul.study_update import study_remedy, warn_obsolete_study_keys

NUMERIC = ("length_um", "width_factor", "spacing_factor",
           "below_density", "above_density", "below_scale", "above_scale",
           "supply_pin_ohms", "vdd_boost_pct", "decap_pin_ohms",
           "max_tran_ns", "sigma")
CATEGORICAL = ("vth", "family", "drive", "layer", "below_layer", "above_layer",
               "via_cuts", "predriver", "decap_cell", "decap_count",
               "shielded")
PARAMS = NUMERIC + CATEGORICAL

MAX_GROUP_BY = 3
DEFAULT_MAX_POINTS = 200
DEFAULT_COUNT = 5

_INT_PARAMS = ("drive", "via_cuts", "decap_count")
_BOOL_PARAMS = ("shielded",)


@dataclass(frozen=True)
class Axis:
    param: str
    values: tuple | None = None
    start: float | None = None
    stop: float | None = None
    count: int | None = None
    step: float | None = None


@dataclass(frozen=True)
class Provenance:
    config: str
    version: str
    sweep_id: str
    settings: dict[str, str]
    x_values: tuple
    curves: tuple[str, ...]
    skipped: tuple[str, ...]


@dataclass(frozen=True)
class HoverSpec:
    """Saved Sweep plot hover configuration (`[hover]`).

    When `auto` is True (the default), the hover readout shows every swept
    parameter and all currently plotted metrics. When `auto` is False, it shows
    the explicit `params` and `metrics` lists.
    """

    auto: bool = True
    params: tuple[str, ...] = ()
    metrics: tuple[str, ...] = ()


@dataclass(frozen=True)
class SweepSpec:
    name: str
    max_points: int
    x: Axis
    group_by: tuple[Axis, ...]
    below: str
    above: str
    outputs: tuple[str, ...]
    fixed: dict[str, Any]
    provenance: Provenance | None = None
    sides: SideRoutes = field(default_factory=SideRoutes)
    hover: HoverSpec = field(default_factory=HoverSpec)


def _kind(param: str) -> str:
    if param in _INT_PARAMS:
        return "an integer"
    if param in _BOOL_PARAMS:
        return "true or false"
    if param in NUMERIC:
        return "a number"
    return "text"


def _coerce(param: str, value: Any, key: str) -> Any:
    """A TOML value as the field type of `param`."""
    if param in _BOOL_PARAMS:
        ok = isinstance(value, bool)
    elif param in _INT_PARAMS:
        ok = isinstance(value, int) and not isinstance(value, bool)
    elif param in NUMERIC:
        ok = isinstance(value, (int, float)) and not isinstance(value, bool)
        if ok:
            value = float(value)
            if not math.isfinite(value):
                raise PlanError(f"{key}: {param} must be finite, not {value!r}")
    else:
        ok = isinstance(value, str)
    if not ok:
        raise PlanError(f"{key}: {param} must be {_kind(param)}, not {value!r}")
    return value


def value_from_text(param: str, text: str, key: str) -> Any:
    """GUI text as a typed value for `param`."""
    if param not in PARAMS:
        raise PlanError(f"{key}: unknown parameter {param!r}")
    text = text.strip()
    try:
        if param in _BOOL_PARAMS:
            if text.lower() not in ("true", "false"):
                raise ValueError(text)
            return text.lower() == "true"
        if param in _INT_PARAMS:
            return int(text)
        if param in NUMERIC:
            value = float(text)
            if not math.isfinite(value):
                raise ValueError(text)
            return value
    except ValueError:
        raise PlanError(f"{key}: {text!r} is not {_kind(param)}") from None
    return text


def _table(value: Any, key: str, allowed: tuple[str, ...]) -> dict:
    if not isinstance(value, dict):
        raise PlanError(f"{key}: must be a table")
    for name in value:
        if name not in allowed:
            raise PlanError(f"{key}.{name}: unknown key")
    return value


def _number(value: Any, key: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise PlanError(f"{key}: must be a number, not {value!r}")
    value = float(value)
    if not math.isfinite(value):
        raise PlanError(f"{key}: must be finite, not {value!r}")
    return value


def _parse_axis(raw: Any, key: str, *, default_count: bool) -> Axis:
    raw = _table(raw, key, ("param", "values", "from", "to", "count", "step"))
    param = raw.get("param")
    if param == "cap_multiplier":
        raise PlanError(
            f"{key}.param: 'cap_multiplier' was removed in 0.10.0: coupling is never "
            f"scaled; use below_scale and above_scale for the layers below and above")
    if param == "ground_plane":
        raise PlanError(f"{key}.param: 'ground_plane' was renamed 'below_layer'")
    if param == "over_layer":
        raise PlanError(f"{key}.param: 'over_layer' was renamed 'above_layer'")
    if param not in PARAMS:
        raise PlanError(f"{key}.param: {param!r} is not one of {', '.join(PARAMS)}")
    has_range = "from" in raw or "to" in raw
    if "values" in raw and (has_range or "count" in raw):
        raise PlanError(f"{key}: give either values or from/to, not both")
    if has_range:
        if param not in NUMERIC:
            raise PlanError(f"{key}: {param} takes values, not a from/to range")
        if "from" not in raw or "to" not in raw:
            raise PlanError(f"{key}: a range needs both from and to")
    if "count" in raw and not has_range:
        raise PlanError(f"{key}.count: count needs a from/to range")
    if "step" in raw and not has_range:
        raise PlanError(f"{key}.step: step needs a from/to range")
    if "step" in raw and "count" in raw:
        raise PlanError(f"{key}: give either count or step, not both")
    if "values" in raw:
        vals = raw["values"]
        if not isinstance(vals, list) or not vals:
            raise PlanError(f"{key}.values: must be a non-empty list")
        return Axis(param, values=tuple(
            _coerce(param, v, f"{key}.values") for v in vals))
    if not has_range:
        return Axis(param)
    start = _number(raw["from"], f"{key}.from")
    stop = _number(raw["to"], f"{key}.to")
    count = None
    step = None
    if "count" in raw:
        count = raw["count"]
        if isinstance(count, bool) or not isinstance(count, int) or count < 2:
            raise PlanError(f"{key}.count: must be an integer of at least 2")
    elif "step" in raw:
        step = _number(raw["step"], f"{key}.step")
        if not step > 0:
            raise PlanError(f"{key}.step: must be above 0")
    elif default_count:
        count = DEFAULT_COUNT
    return Axis(param, start=start, stop=stop, count=count, step=step)


def _parse_provenance(raw: Any) -> Provenance:
    raw = _table(raw, "provenance", ("config", "version", "sweep_id", "settings",
                                     "x_values", "curves", "skipped"))
    for k in ("config", "version", "sweep_id"):
        if not isinstance(raw.get(k), str):
            raise PlanError(f"provenance.{k}: must be text")
    settings = raw.get("settings", {})
    if not isinstance(settings, dict) or not all(
            isinstance(v, str) for v in settings.values()):
        raise PlanError("provenance.settings: must be a table of text")
    lists = {}
    for k in ("x_values", "curves", "skipped"):
        v = raw.get(k, [])
        if not isinstance(v, list):
            raise PlanError(f"provenance.{k}: must be a list")
        lists[k] = tuple(v)
    return Provenance(raw["config"], raw["version"], raw["sweep_id"],
                      dict(settings), lists["x_values"], lists["curves"],
                      lists["skipped"])


def _parse_hover(raw: Any) -> HoverSpec:
    if raw is None:
        return HoverSpec()
    raw = _table(raw, "hover", ("auto", "params", "metrics"))
    auto = raw.get("auto", True)
    if not isinstance(auto, bool):
        raise PlanError("hover.auto: must be true or false")
    raw_params = raw.get("params", [])
    if not isinstance(raw_params, list) or not all(isinstance(p, str) for p in raw_params):
        raise PlanError("hover.params: must be a list of parameter names")
    params = tuple(dict.fromkeys(raw_params))
    bad_params = [p for p in params if p not in PARAMS]
    if bad_params:
        raise PlanError(f"hover.params: unknown parameter(s): {', '.join(bad_params)}")
    raw_metrics = raw.get("metrics", [])
    if not isinstance(raw_metrics, list) or not all(isinstance(m, str) for m in raw_metrics):
        raise PlanError("hover.metrics: must be a list of output names")
    valid_metrics = set(outputs_mod.names())
    metrics = tuple(dict.fromkeys(outputs_mod.canonical_name(m) for m in raw_metrics))
    bad_metrics = [m for m in metrics if m not in valid_metrics]
    if bad_metrics:
        raise PlanError(f"hover.metrics: unknown output(s): {', '.join(bad_metrics)}")
    return HoverSpec(auto=auto, params=params, metrics=metrics)


def parse_sweep(doc: dict, path: Path | None = None) -> SweepSpec:
    doc = _table(doc, "<file>", ("sweep", "provenance", "sides", "hover"))
    if "sweep" not in doc:
        raise PlanError("sweep: the file needs a [sweep] table")
    warn_obsolete_study_keys("sweep", doc, path)
    raw_sw = doc["sweep"]
    if isinstance(raw_sw, dict):
        if "plane" in raw_sw:
            raise PlanError("sweep.plane was renamed sweep.below")
        if "over" in raw_sw:
            raise PlanError("sweep.over was renamed sweep.above")
    sw = _table(raw_sw, "sweep",
                ("name", "max_points", "x", "group_by", "below", "above",
                 "outputs", "fixed"))
    if "x" not in sw:
        raise PlanError("sweep.x: the x axis is required")
    x = _parse_axis(sw["x"], "sweep.x", default_count=False)

    raw_groups = sw.get("group_by", [])
    if not isinstance(raw_groups, list):
        raise PlanError("sweep.group_by: must be a list of axes")
    if len(raw_groups) > MAX_GROUP_BY:
        raise PlanError(f"sweep.group_by: at most {MAX_GROUP_BY} parameters, "
                        f"got {len(raw_groups)}")
    groups = []
    seen = {x.param}
    for i, g in enumerate(raw_groups):
        axis = _parse_axis(g, f"sweep.group_by[{i}]", default_count=True)
        if axis.param in seen:
            raise PlanError(f"sweep.group_by[{i}].param: {axis.param} is already "
                            "the x axis or grouped")
        seen.add(axis.param)
        groups.append(axis)

    name = sw.get("name", "sweep")
    if not isinstance(name, str):
        raise PlanError("sweep.name: must be text")
    max_points = sw.get("max_points", DEFAULT_MAX_POINTS)
    if isinstance(max_points, bool) or not isinstance(max_points, int) or max_points < 1:
        raise PlanError("sweep.max_points: must be a positive integer")
    below = sw.get("below", "one_below")
    above = sw.get("above", "one_above")
    for k, v in (("below", below), ("above", above)):
        if not isinstance(v, str):
            raise PlanError(f"sweep.{k}: must be text")

    plottable = outputs_mod.plottable_names()
    outs = sw.get("outputs", "all")
    if outs == "all":
        outs = plottable
    elif isinstance(outs, list) and all(isinstance(o, str) for o in outs):
        outs = list(dict.fromkeys(outputs_mod.canonical_name(o) for o in outs))
        bad = [o for o in outs if o not in plottable]
        if bad:
            raise PlanError(f"sweep.outputs: not plottable: {', '.join(bad)}")
        if not outs:
            raise PlanError("sweep.outputs: list at least one output, or use \"all\"")
        outs = tuple(outs)
    else:
        raise PlanError('sweep.outputs: must be "all" or a list of output names')

    raw_fixed = sw.get("fixed", {})
    if not isinstance(raw_fixed, dict):
        raise PlanError("sweep.fixed: must be a table")
    fixed = {}
    for k, v in raw_fixed.items():
        if k == "cap_multiplier":
            raise PlanError(
                "sweep.fixed.cap_multiplier was removed in 0.10.0: coupling is never "
                "scaled; use below_scale and above_scale for the layers below and above")
        if k == "ground_plane":
            raise PlanError("sweep.fixed.ground_plane was renamed sweep.fixed.below_layer")
        if k == "over_layer":
            raise PlanError("sweep.fixed.over_layer was renamed sweep.fixed.above_layer")
        if k in ("end_load", "decap_neighbors"):
            continue
        if k not in PARAMS:
            raise PlanError(f"sweep.fixed.{k}: not one of {', '.join(PARAMS)}")
        fixed[k] = _coerce(k, v, f"sweep.fixed.{k}")

    parsed = parse_sides(doc.get("sides"))
    warning = legacy_sides_warning(
        parsed, remedy=study_remedy("sweep", path, "rewrite it"))
    if warning is not None:
        logger("sides").warning("%s", warning)
    if parsed.shielded:
        if fixed.get("shielded") is False:
            raise PlanError(
                "sweep.fixed.shielded = false conflicts with old [sides] left/right "
                "both mode = \"shield\" (shielded = true)")
        fixed["shielded"] = True
    prov = _parse_provenance(doc["provenance"]) if "provenance" in doc else None
    hover = _parse_hover(doc.get("hover"))
    return SweepSpec(name, max_points, x, tuple(groups), below, above,
                     tuple(outs), fixed, prov, sides=parsed.sides, hover=hover)


def load_sweep(path: Path) -> SweepSpec:
    path = Path(path)
    try:
        doc = tomllib.loads(path.read_text())
    except tomllib.TOMLDecodeError as exc:
        raise PlanError(f"{path}: not valid TOML: {exc}") from None
    except OSError as exc:
        raise PlanError(f"{path}: cannot be read: {exc}") from None
    except ValueError as exc:  # not UTF-8 text
        raise PlanError(f"{path}: cannot be decoded: {exc}") from None
    return parse_sweep(doc, path)


def _scalar(v: Any) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, str):
        # Literal Unicode scalar values, not JSON's ASCII surrogate escapes:
        # TOML has no surrogate code points.
        return json.dumps(v, ensure_ascii=False).replace("\x7f", "\\u007F")
    return repr(v)


def _array(vs) -> str:
    return "[" + ", ".join(_scalar(v) for v in vs) + "]"


def _axis(a: Axis) -> str:
    parts = [f"param = {_scalar(a.param)}"]
    if a.values is not None:
        parts.append(f"values = {_array(a.values)}")
    if a.start is not None:
        parts.append(f"from = {_scalar(a.start)}")
    if a.stop is not None:
        parts.append(f"to = {_scalar(a.stop)}")
    if a.count is not None:
        parts.append(f"count = {_scalar(a.count)}")
    if a.step is not None:
        parts.append(f"step = {_scalar(a.step)}")
    return "{ " + ", ".join(parts) + " }"


def dump_sweep(spec: SweepSpec) -> str:
    lines = ["[sweep]",
             f"name = {_scalar(spec.name)}",
             f"max_points = {_scalar(spec.max_points)}",
             f"x = {_axis(spec.x)}"]
    if spec.group_by:
        lines.append("group_by = [")
        lines += [f"  {_axis(a)}," for a in spec.group_by]
        lines.append("]")
    else:
        lines.append("group_by = []")
    lines += [f"below = {_scalar(spec.below)}",
              f"above = {_scalar(spec.above)}",
              f"outputs = {_array(spec.outputs)}",
              "",
              "[sweep.fixed]"]
    lines += [f"{k} = {_scalar(v)}" for k, v in spec.fixed.items()]
    lines += ["", *dump_sides_table(spec.sides).splitlines()]
    if not spec.hover.auto:
        lines += ["", "[hover]",
                  "auto = false",
                  f"params = {_array(spec.hover.params)}",
                  f"metrics = {_array(spec.hover.metrics)}"]
    p = spec.provenance
    if p is not None:
        lines += ["", "[provenance]",
                  f"config = {_scalar(p.config)}",
                  f"version = {_scalar(p.version)}",
                  f"sweep_id = {_scalar(p.sweep_id)}",
                  f"x_values = {_array(p.x_values)}",
                  f"curves = {_array(p.curves)}",
                  f"skipped = {_array(p.skipped)}",
                  "",
                  "[provenance.settings]"]
        lines += [f"{json.dumps(k)} = {_scalar(v)}" for k, v in p.settings.items()]
    return "\n".join(lines) + "\n"
