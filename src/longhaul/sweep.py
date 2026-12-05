"""Plan a sweep: turn a sweep spec into routes to solve and the points to plot."""

import itertools
import json
import math
import statistics
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass, replace
from typing import Any

from longhaul import grid
from longhaul.cache import run_settings
from longhaul.catalog import Catalog
from longhaul.config import Config
from longhaul.errors import ConfigError, PlanError, RouteError, SimulationFailed
from longhaul.liberty import Thresholds
from longhaul.model import (
    RouteInputs,
    default_route,
    resolve_over,
    tran_bounds_ns,
    validate_route,
)
from longhaul.ngspice import CancelToken
from longhaul.solve import SolveResult, solve
from longhaul.sweep_spec import DEFAULT_COUNT, NUMERIC, Axis, SweepSpec
from longhaul.techlef import LayerStack

MAX_CURVES = 32

_RANGE_PARAMS = ("width_factor", "spacing_factor", "cap_multiplier", "supply_pin_ohms")
_CURVE = tuple[tuple[str, Any], ...]


@dataclass(frozen=True)
class Point:
    max_tran_ns: float
    x: Any
    curve: _CURVE


@dataclass(frozen=True)
class PlannedRoute:
    route: RouteInputs
    points: tuple[Point, ...]


@dataclass(frozen=True)
class SweepPlan:
    spec: SweepSpec
    x_param: str
    x_values: tuple
    curves: tuple[_CURVE, ...]
    routes: tuple[PlannedRoute, ...]
    skipped: tuple[str, ...]
    # (curve, reason, x values) per skipped group, for the human-readable summary
    skip_groups: tuple[tuple[str, str, tuple[str, ...]], ...] = ()

    @property
    def point_count(self) -> int:
        return sum(len(r.points) for r in self.routes)


def _text(v: Any) -> str:
    return f"{v:g}" if isinstance(v, float) else str(v)


def curve_label(curve: _CURVE) -> str:
    if not curve:
        return "all points"
    return ", ".join(f"{k}={_text(v)}" for k, v in curve)


def _grid(cfg: Config, param: str) -> tuple[float, float, float, float]:
    """(anchor, step, low, high) of a numeric parameter's grid."""
    if param == "length_um":
        return 0.0, cfg.length_step_um, cfg.length_step_um, math.inf
    if param == "max_tran_ns":
        return 0.0, cfg.max_tran_step_ns, cfg.max_tran_step_ns, math.inf
    r = getattr(cfg, param)
    return r.min, r.step, r.min, r.max


def _bounds(g: tuple[float, float, float, float]) -> tuple[int, int | None]:
    anchor, step, low, high = g
    first = math.ceil((low - anchor) / step - 1e-9)
    last = math.floor((high - anchor) / step + 1e-9) if math.isfinite(high) else None
    return first, last


def _snap(cfg: Config, param: str, value: float, key: str) -> float:
    if not math.isfinite(value):
        raise PlanError(f"{key}: must be finite, got {value}")
    anchor, step, low, high = _grid(cfg, param)
    try:
        return grid.snap(value, anchor, step, low, high)
    except ValueError as exc:
        raise PlanError(f"{key}: {exc}") from None


def _full_list(param: str, cfg: Config, catalog: Catalog, stack: LayerStack) -> tuple:
    vths = catalog.vths()
    if param == "vth":
        return tuple(vths)
    if param == "family":
        return tuple(sorted({f for v in vths for f in catalog.families(v)}))
    if param == "drive":
        return tuple(sorted({d for v, f, d in catalog.cells}))
    if param == "layer":
        return stack.names()
    if param == "ground_plane":
        return ("FOX", *stack.names())
    if param == "over_layer":
        return (*stack.names(), "none")
    if param == "via_cuts":
        return tuple(cfg.via_cut_choices)
    return (False, True)  # end_load


def _dedupe(values) -> list:
    return list(dict.fromkeys(values))


def _index_range(cfg: Config, axis: Axis, key: str) -> tuple[int, int]:
    """First and last grid index of a numeric axis given as a range or by default."""
    param = axis.param
    anchor, step, *_ = _grid(cfg, param)
    first, last = _bounds(_grid(cfg, param))
    if axis.start is None:
        if last is None:
            raise PlanError(f"{key}: {param} needs from and to")
        return first, last
    for name, v in (("from", axis.start), ("to", axis.stop)):
        if not math.isfinite(v):
            raise PlanError(f"{key}.{name}: must be finite, got {v}")
    if axis.start > axis.stop:
        raise PlanError(f"{key}: from {axis.start:g} is above to {axis.stop:g}")
    i0 = grid.index_of(_snap(cfg, param, axis.start, f"{key}.from"), anchor, step)
    i1 = grid.index_of(_snap(cfg, param, axis.stop, f"{key}.to"), anchor, step)
    return i0, i1


def _explicit(cfg: Config, catalog: Catalog, stack: LayerStack, axis: Axis, key: str) -> list:
    """The listed values of an axis, checked, snapped and de-duplicated."""
    if axis.param in NUMERIC:
        return sorted({_snap(cfg, axis.param, v, f"{key}.values") for v in axis.values})
    full = _full_list(axis.param, cfg, catalog, stack)
    for v in axis.values:
        if v not in full:
            raise PlanError(f"{key}.values: {v!r} is not one of {', '.join(map(str, full))}")
    return _dedupe(axis.values)


def _group_values(cfg, catalog, stack, axis: Axis, key: str) -> list:
    if axis.values is not None:
        return _explicit(cfg, catalog, stack, axis, key)
    if axis.param not in NUMERIC:
        return list(_full_list(axis.param, cfg, catalog, stack))
    i0, i1 = _index_range(cfg, axis, key)
    anchor, step, _, _ = _grid(cfg, axis.param)
    return [grid.value_at(anchor, step, k)
            for k in grid.spaced(i0, i1, axis.count or DEFAULT_COUNT)]


def _plane(rule: str, layer: str, stack: LayerStack) -> str:
    names = stack.names()
    i = stack.index(layer)
    below = names[i - 1] if i > 0 else "FOX"
    if rule == "one_below":
        return below
    if rule == "fox":
        return "FOX"
    return rule if rule in names[:i] else below


def _over(rule: str, layer: str, stack: LayerStack) -> str:
    names = stack.names()
    i = stack.index(layer)
    if rule == "top":
        return resolve_over(stack, layer, "top")
    if rule == "none":
        return "none"
    if rule == "one_above":
        return names[i + 1] if i + 1 < len(names) else "none"
    return rule if rule in names[i + 1:] else resolve_over(stack, layer, "top")


def _check_rules(spec: SweepSpec, stack: LayerStack) -> None:
    names = stack.names()
    if spec.plane not in ("one_below", "fox", *names):
        raise PlanError(f"sweep.plane: {spec.plane!r} is not one_below, fox or a layer name")
    if spec.over not in ("top", "none", "one_above", *names):
        raise PlanError(f"sweep.over: {spec.over!r} is not top, none, one_above or a layer name")


def fixed_defaults(cfg: Config, catalog: Catalog, stack: LayerStack) -> dict:
    """Every fixed value a sweep file may leave out, as plan_sweep fills it."""
    return {**asdict(default_route(cfg, catalog, stack)),
            "max_tran_ns": cfg.default_max_tran_ns}


def plan_sweep(spec: SweepSpec, cfg: Config, catalog: Catalog, stack: LayerStack,
               th: Thresholds) -> SweepPlan:
    x_axis = spec.x
    xp = x_axis.param
    axes = [(a, f"sweep.group_by[{i}]") for i, a in enumerate(spec.group_by)]
    seen = {xp}
    for a, key in axes:
        if a.param in seen:
            raise PlanError(f"{key}.param: {a.param} is already the x axis or grouped")
        seen.add(a.param)
    swept = seen

    if "layer" in swept:
        for p in ("ground_plane", "over_layer"):
            if p in swept:
                raise PlanError(f"sweep.{'x' if xp == p else 'group_by'}: {p} cannot be "
                                "swept together with layer; its value follows the layer "
                                "(see sweep.plane and sweep.over)")
        _check_rules(spec, stack)
        for key, rule, kinds in (("ground_plane", "sweep.plane", "one_below, fox or a layer name"),
                                 ("over_layer", "sweep.over", "top, none, one_above or a layer name")):
            if key in spec.fixed:
                raise PlanError(f"fixed.{key} cannot be used while layer varies: "
                                f"set {rule} ({kinds}) instead")

    group_vals = [(a.param, _group_values(cfg, catalog, stack, a, key)) for a, key in axes]
    curves_budget = math.prod(len(v) for p, v in group_vals if p != "max_tran_ns")
    max_points = spec.max_points
    n_plotted = math.prod(len(v) for _, v in group_vals)
    if curves_budget > max_points:
        raise PlanError(f"{curves_budget} curves exceed max_points = {max_points}: "
                        "raise the budget or group by fewer values")

    # the x values
    if x_axis.values is not None:
        x_values = _explicit(cfg, catalog, stack, x_axis, "sweep.x")
    elif xp not in NUMERIC:
        x_values = list(_full_list(xp, cfg, catalog, stack))
    else:
        i0, i1 = _index_range(cfg, x_axis, "sweep.x")
        anchor, step, _, _ = _grid(cfg, xp)
        size = i1 - i0 + 1
        n_x = size if xp == "max_tran_ns" else min(size, max_points // curves_budget)
        if n_x < min(2, size):
            raise PlanError(
                f"max_points = {max_points} leaves {n_x} x value(s) for each of "
                f"{curves_budget} curves; at least 2 are needed: raise the budget or "
                "group by fewer values")
        x_values = [grid.value_at(anchor, step, k) for k in grid.spaced(i0, i1, n_x)]
    explicit_or_cat = x_axis.values is not None or xp not in NUMERIC
    if explicit_or_cat and xp != "max_tran_ns" and curves_budget * len(x_values) > max_points:
        raise PlanError(
            f"{curves_budget} curves x {len(x_values)} x values = "
            f"{curves_budget * len(x_values)} routes exceed max_points = {max_points}: "
            "raise the budget or group by fewer values")
    if n_plotted > MAX_CURVES:
        raise PlanError(f"{n_plotted} curves exceed the plot limit of {MAX_CURVES}: "
                        "group by fewer values")

    # the fixed route
    defaults = fixed_defaults(cfg, catalog, stack)
    base = default_route(cfg, catalog, stack)
    fixed_tran = defaults["max_tran_ns"]
    for k, v in spec.fixed.items():
        if k == "max_tran_ns":
            fixed_tran = v
        elif k in NUMERIC:
            base = replace(base, **{k: _snap(cfg, k, v, f"sweep.fixed.{k}")})
        else:
            base = replace(base, **{k: v})
    if "max_tran_ns" not in swept:
        fixed_tran = _snap(cfg, "max_tran_ns", fixed_tran, "sweep.fixed.max_tran_ns")

    tran_group = next((v for p, v in group_vals if p == "max_tran_ns"), None)
    route_groups = [(p, v) for p, v in group_vals if p != "max_tran_ns"]
    names = [p for p, _ in group_vals]
    curves = tuple(tuple(zip(names, combo))
                   for combo in itertools.product(*(v for _, v in group_vals)))

    skipped: list[str] = []
    skip_groups: dict[tuple[str, str], list[str]] = {}
    routes: list[PlannedRoute] = []

    def skip(curve, xtext, why, group_why=None):
        skipped.append(f"{curve_label(curve)} | {xp}={xtext}: {why}")
        skip_groups.setdefault((curve_label(curve), group_why or why), []).append(xtext)

    def label_for(limit, assigned):
        return tuple((p, limit if p == "max_tran_ns" else assigned[p]) for p, _ in group_vals)

    for combo in itertools.product(*(v for _, v in route_groups)):
        assigned = dict(zip((p for p, _ in route_groups), combo))
        xs = [None] if xp == "max_tran_ns" else x_values
        for x in xs:
            values = dict(assigned)
            if x is not None:
                values[xp] = x
            route = base
            for k, v in values.items():
                if k == "max_tran_ns":
                    continue
                route = replace(route, **{k: v})
            if "layer" in swept and route.layer in stack.names():
                route = replace(route, **{
                    **({} if "ground_plane" in swept else
                       {"ground_plane": _plane(spec.plane, route.layer, stack)}),
                    **({} if "over_layer" in swept else
                       {"over_layer": _over(spec.over, route.layer, stack)})})
            if xp == "max_tran_ns":
                limits = [(v, v) for v in x_values]
            else:
                limits = [(t, x) for t in (tran_group or [fixed_tran])]
            shown_x = "any" if xp == "max_tran_ns" else _text(x)

            prefix_curve = tuple((p, assigned[p]) for p, _ in route_groups)

            if (route.vth, route.family, route.drive) not in catalog.cells:
                skip(prefix_curve, shown_x, "no such cell")
                continue
            try:
                validate_route(cfg, catalog, stack, route)
            except RouteError as exc:
                skip(prefix_curve, shown_x, str(exc))
                continue
            if "via_cuts" not in swept:
                needed = stack.layer(route.layer).min_cuts(
                    route.width_factor * stack.layer(route.layer).min_width_um)
                if route.via_cuts < needed:
                    fits = [c for c in sorted(cfg.via_cut_choices) if c >= needed]
                    if not fits:
                        skip(prefix_curve, shown_x,
                             f"no via cut choice reaches the {needed} cuts needed")
                        continue
                    route = replace(route, via_cuts=fits[0])
            cell = catalog.get(route.vth, route.family, route.drive)
            lo, hi = tran_bounds_ns(cfg, th, cell)
            points = []
            for limit, px in sorted(limits, key=lambda t: t[0]):
                curve = label_for(limit, assigned) if tran_group is not None else prefix_curve
                if not lo <= limit <= hi:
                    skip(curve, _text(px),
                         f"max_tran_ns={limit:g} outside the {lo:g}..{hi:g} ns span "
                         f"of {cell.name}",
                         (f"max_tran_ns outside the {lo:g}..{hi:g} ns span of {cell.name}"
                          if xp == "max_tran_ns" else None))
                    continue
                points.append(Point(limit, px, curve))
            if points:
                routes.append(PlannedRoute(route, tuple(points)))

    groups = tuple((c, why, tuple(xs)) for (c, why), xs in skip_groups.items())
    plan = SweepPlan(spec, xp, tuple(x_values), curves, tuple(routes), tuple(skipped), groups)
    if plan.point_count == 0:
        raise PlanError(f"no valid points: {skipped[0]}")
    return plan


@dataclass(frozen=True)
class PointResult:
    route: RouteInputs
    point: Point
    result: SolveResult | None  # None when solve raised
    error: str | None = None

    @property
    def status(self) -> str:
        return "failed" if self.result is None else self.result.status


def run_sweep(tech, plan: SweepPlan, sweep_id: str, cancel: CancelToken | None = None,
              progress: Callable[[str], None] | None = None,
              solve_fn=solve) -> Iterator[PointResult]:
    """Solve every point, one route at a time, tightest limit first so the probe cache
    answers the looser limits."""
    for planned in plan.routes:
        for point in planned.points:
            if cancel is not None and cancel.cancelled:
                return
            try:
                result = solve_fn(tech, planned.route, point.max_tran_ns, cancel=cancel,
                                  progress=progress, sweep_id=sweep_id)
            except (ConfigError, RouteError, SimulationFailed) as e:
                yield PointResult(planned.route, point, None, str(e))
                continue
            yield PointResult(planned.route, point, result)
            if result.status == "cancelled":
                return


FALLBACK_SECONDS = 2.0


@dataclass(frozen=True)
class PlanPreview:
    x_count: int
    curves: int
    routes: int
    points: int
    cached: int
    seconds: float
    skipped: tuple[str, ...]


def _records(tech) -> list[dict]:
    path = tech.cache_dir / "solves.jsonl"
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            doc = json.loads(line)
        except ValueError:
            continue
        if isinstance(doc, dict):
            out.append(doc)
    return out


def _is_cached(tech, records: list[dict], settings: dict, planned: PlannedRoute) -> bool:
    """Decision 6: an equal-route, equal-settings record no looser than the tightest
    limit, whose probe directories all still exist."""
    route = json.loads(json.dumps(asdict(planned.route)))
    limit_s = planned.points[0].max_tran_ns * 1e-9
    for rec in records:
        if rec.get("status") not in ("met", "cannot_meet") or rec.get("route") != route:
            continue
        if rec.get("settings") != settings:
            continue
        got = rec.get("max_tran_s")
        if not isinstance(got, (int, float)) or got > limit_s * (1 + 1e-9):
            continue
        keys = rec.get("probe_keys") or []
        if keys and all((tech.cache_dir / "probes" / k["key"]).is_dir() for k in keys):
            return True
    return False


def _median_seconds(records: list[dict], route: RouteInputs | None) -> float | None:
    secs = []
    for rec in records:
        r = rec.get("route") or {}
        if not (rec.get("simulated") or 0) > 0 or not isinstance(rec.get("seconds"), (int, float)):
            continue
        if route is None or (r.get("family"), r.get("drive"), r.get("layer")) == (
                route.family, route.drive, route.layer):
            secs.append(rec["seconds"])
    return statistics.median(secs) if secs else None


def preview(tech, plan: SweepPlan) -> PlanPreview:
    records = _records(tech)
    settings = run_settings(tech)
    overall = _median_seconds(records, None)
    cached, seconds = 0, 0.0
    for planned in plan.routes:
        if _is_cached(tech, records, settings, planned):
            cached += 1
            continue
        est = _median_seconds(records, planned.route)
        if est is None:
            est = overall if overall is not None else FALLBACK_SECONDS
        seconds += est
    return PlanPreview(len(plan.x_values), len(plan.curves), len(plan.routes),
                       plan.point_count, cached, seconds, plan.skipped)


def format_duration(seconds: float) -> str:
    if seconds < 60:
        return f"{seconds:.0f} s"
    if seconds < 3600:
        return f"{seconds / 60:.1f} min"
    return f"{seconds / 3600:.1f} h"


def _x_list(xs: tuple[str, ...]) -> str:
    if len(xs) <= 4:
        return ", ".join(xs)
    return f"{xs[0]}–{xs[-1]} ({len(xs)} values)"


def skip_summary(plan: SweepPlan) -> list[str]:
    """One line per (curve, reason), listing the skipped x values compactly."""
    return [f"{curve} | skipped {plan.x_param} {_x_list(xs)}: {why}"
            for curve, why, xs in plan.skip_groups]


def describe(plan: SweepPlan, pv: PlanPreview, max_skip_lines: int | None = None) -> list[str]:
    values = [f"{v:g}" if isinstance(v, float) else str(v) for v in plan.x_values]
    if len(values) > 12:
        values = [*values[:5], "…", *values[-5:]]
    head = [
        (f"x: {plan.x_param}, {pv.x_count} values · {pv.curves} curves · {pv.routes} routes "
         f"({pv.points} points) · {pv.cached} cached · about {format_duration(pv.seconds)}"),
        "x values: " + ", ".join(values),
    ]
    lines = skip_summary(plan)
    if max_skip_lines is not None and len(lines) > max_skip_lines:
        more = len(lines) - max_skip_lines
        lines = [*lines[:max_skip_lines], f"… and {more} more"]
    return [*head, *lines]
