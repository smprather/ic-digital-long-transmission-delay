"""Plan a sweep: turn a sweep spec into routes to solve and the points to plot."""

import contextvars
import inspect
import itertools
import json
import math
import statistics
from collections.abc import Callable, Iterator
from concurrent.futures import CancelledError as FuturesCancelledError
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass, replace
from typing import Any

from longhaul import grid
from longhaul.cache import run_settings
from longhaul.cache_from import cache_dirs
from longhaul.catalog import Catalog
from longhaul.config import Config
from longhaul.errors import (
    Cancelled,
    ConfigError,
    PlanError,
    RouteError,
    SimulationFailed,
)
from longhaul.execution import ProbeExecutor, run_executor, simulation_client
from longhaul.liberty import Thresholds
from longhaul.model import (
    ROUTE_SCALAR_FIELDS,
    RouteInputs,
    concrete_plane_error,
    default_route,
    plane_choices,
    plane_pair_error,
    plane_pair_supported,
    promote_via_cuts,
    rc_geometry,
    required_via_cuts,
    resolve_above,
    resolve_below,
    tran_bounds_ns,
    validate_route,
)
from longhaul.ngspice import CancelToken
from longhaul.solve import SolveResult, solve
from longhaul.sweep_spec import DEFAULT_COUNT, NUMERIC, Axis, SweepSpec
from longhaul.techlef import LayerStack

MAX_CURVES = 32
MAX_TRANSITION_POINTS = 1_000_000

BELOW_RULES = ("one_below", "fox")
ABOVE_RULES = ("one_above", "none")

_RANGE_PARAMS = ("width_factor", "spacing_factor", "below_density", "above_density",
                 "below_scale", "above_scale", "supply_pin_ohms", "vdd_boost_pct",
                 "decap_pin_ohms")
_CURVE = tuple[tuple[str, Any], ...]


@dataclass(frozen=True)
class Point:
    max_tran_ns: float
    x: Any
    curve: _CURVE
    # The sigma this point solves at; None takes the spec's fixed sigma, then
    # the study's, then the config's. Sigma is applied after the probes, so
    # sweeping it reuses cached probes and costs no extra simulations.
    sigma: float | None = None


@dataclass(frozen=True)
class PlannedRoute:
    route: RouteInputs
    points: tuple[Point, ...]


@dataclass(frozen=True)
class LayerRules:
    """How the below-layer and above-layer rules resolved for one swept layer.

    A rule that names a concrete layer either matches the layer's adjacent
    neighbor or does not: `below` and `above` are None when it cannot, and
    `reason` says why the combination is skipped. A relative rule always
    resolves cleanly across the whole stack (clamping to FOX at the bottom
    layer and none at the top layer).
    """

    layer: str
    below_rule: str
    below: str | None
    below_reason: str | None
    above_rule: str
    above: str | None
    above_reason: str | None

    @property
    def usable(self) -> bool:
        return self.below is not None and self.above is not None

    @property
    def reason(self) -> str | None:
        return self.below_reason or self.above_reason

    def text(self) -> str:
        if not self.usable:
            return f"{self.layer}: skipped: {self.reason}"
        return (f"{self.layer}: layer below {self.below} ({self.below_rule}) · "
                f"layer above {self.above} ({self.above_rule})")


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
    # One entry per swept layer, empty when the layer does not vary.
    layer_rules: tuple[LayerRules, ...] = ()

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
    if param == "sigma":
        return 0.0, 0.5, 0.0, math.inf
    r = getattr(cfg, param)
    return r.min, r.step, r.min, r.max


def _bounds(g: tuple[float, float, float, float]) -> tuple[int, int | None]:
    anchor, step, low, high = g
    first = math.ceil((low - anchor) / step - 1e-9)
    last = math.floor((high - anchor) / step + 1e-9) if math.isfinite(high) else None
    return first, last


def _snap(cfg: Config, param: str, value: float, key: str) -> float:
    """`value` on the parameter's step grid, not clamped to the slider bounds.

    A sweep may deliberately leave the range the Solve sliders cover (the supply
    pin resistance bounds, for one, are placeholders), so only the step is
    enforced here; the fixed-value checks still use the configured range."""
    if not math.isfinite(value):
        raise PlanError(f"{key}: must be finite, got {value}")
    anchor, step, _low, _high = _grid(cfg, param)
    try:
        snapped = grid.value_at(anchor, step, grid.index_of(value, anchor, step))
    except OverflowError:
        raise PlanError(f"{key}: {value:g} is outside the range of the sampling grid") from None
    if not math.isfinite(snapped):
        raise PlanError(f"{key}: {value:g} is outside the range of the sampling grid")
    return snapped


def _check_fixed_number(cfg: Config, param: str, value: float) -> None:
    key = f"sweep.fixed.{param}"
    if not math.isfinite(value):
        raise PlanError(f"{key}: must be finite, got {value}")
    if param in ("length_um", "max_tran_ns"):
        if value <= 0:
            raise PlanError(f"{key}: must be above 0, got {value}")
    else:
        _, _, low, high = _grid(cfg, param)
        if not low <= value <= high:
            raise PlanError(f"{key}: {value} lies outside [{low}, {high}]")


def _full_list(param: str, cfg: Config, catalog: Catalog, stack: LayerStack,
               supports_planes: bool = True, wire_rc_backend=None,
               layer: str | None = None) -> tuple:
    vths = catalog.vths()
    if param == "vth":
        return tuple(vths)
    if param == "family":
        return tuple(sorted({f for v in vths for f in catalog.families(v)}))
    if param == "drive":
        return tuple(sorted({d for v, f, d in catalog.cells}))
    if param == "layer":
        return stack.names()
    if param == "below_layer":
        if layer is not None and layer in stack.names() and wire_rc_backend is not None:
            choices, supplied = plane_choices(stack, layer, wire_rc_backend, below=True)
            if supplied:
                return choices
        return ("FOX", *stack.names()) if supports_planes else ("FOX",)
    if param == "above_layer":
        if layer is not None and layer in stack.names() and wire_rc_backend is not None:
            choices, supplied = plane_choices(stack, layer, wire_rc_backend, below=False)
            if supplied:
                return choices
        return (*stack.names(), "none") if supports_planes else ("none",)
    if param == "via_cuts":
        return tuple(cfg.via_cut_choices)
    if param == "predriver":
        return catalog.boundary_names() or ("",)
    if param == "decap_cell":
        return catalog.decap_names() or ("",)
    if param == "decap_count":
        return tuple(range(getattr(cfg, "decap_count_max", 0) + 1))
    return (False, True)  # shielded


def _dedupe(values) -> list:
    return list(dict.fromkeys(values))


def full_values(param: str, cfg: Config, catalog: Catalog, stack: LayerStack,
                wire_rc_backend=None, layer: str | None = None) -> tuple:
    """Every value a categorical parameter may take, in the order the plan uses.

    With a fixed `layer`, a below/above axis takes that layer's choices when
    the backend supplies them; otherwise the global list.
    """
    supports = (wire_rc_backend is None
                or wire_rc_backend.supports_over_under_planes())
    return _full_list(param, cfg, catalog, stack, supports, wire_rc_backend, layer)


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


def _explicit(cfg: Config, catalog: Catalog, stack: LayerStack, axis: Axis, key: str,
              supports_planes: bool = True) -> list:
    """The listed values of an axis, checked, snapped and de-duplicated."""
    if axis.param in NUMERIC:
        return sorted({_snap(cfg, axis.param, v, f"{key}.values") for v in axis.values})
    full = _full_list(axis.param, cfg, catalog, stack, supports_planes)
    for v in axis.values:
        if v not in full:
            raise PlanError(f"{key}.values: {v!r} is not one of {', '.join(map(str, full))}")
    return _dedupe(axis.values)


def _sample_stride(cfg: Config, param: str, step: float, span: int, key: str) -> int:
    if not (math.isfinite(step) and step > 0):
        raise PlanError(f"{key}.step: must be finite and above 0, got {step}")
    _anchor, quantum, _low, _high = _grid(cfg, param)
    quanta = step / quantum
    # Any stride beyond the span gives only the two endpoints. Clamp it before
    # rounding, since finite steps can still overflow when divided by the quantum.
    return span + 1 if quanta > span else max(1, round(quanta))


def _sample_size(cfg: Config, param: str, i0: int, i1: int, *,
                 count: int | None, step: float | None, key: str) -> int:
    """How many indices `_sample_indices` would return, without building them."""
    if step is not None:
        span = i1 - i0
        stride = _sample_stride(cfg, param, step, span, key)
        size = span // stride + 1
        if span % stride:
            size += 1  # the final endpoint `_sample_indices` appends
        return size
    return min(count or DEFAULT_COUNT, i1 - i0 + 1)


def _axis_size(cfg, catalog, stack, axis: Axis, key: str,
               supports_planes: bool = True, wire_rc_backend=None,
               fixed_layer: str | None = None) -> int:
    """The cardinality of a group axis, before its values are materialized."""
    if axis.values is not None:
        return len(_explicit(cfg, catalog, stack, axis, key, supports_planes))
    if axis.param not in NUMERIC:
        return len(_full_list(axis.param, cfg, catalog, stack, supports_planes,
                              wire_rc_backend, fixed_layer))
    i0, i1 = _index_range(cfg, axis, key)
    return _sample_size(cfg, axis.param, i0, i1, count=axis.count,
                        step=axis.step, key=key)


def _group_values(cfg, catalog, stack, axis: Axis, key: str,
                  supports_planes: bool = True, wire_rc_backend=None,
                  fixed_layer: str | None = None) -> list:
    if axis.values is not None:
        return _explicit(cfg, catalog, stack, axis, key, supports_planes)
    if axis.param not in NUMERIC:
        return list(_full_list(axis.param, cfg, catalog, stack, supports_planes,
                               wire_rc_backend, fixed_layer))
    i0, i1 = _index_range(cfg, axis, key)
    anchor, step, _, _ = _grid(cfg, axis.param)
    return [grid.value_at(anchor, step, k)
            for k in _sample_indices(cfg, axis.param, i0, i1, count=axis.count,
                                     step=axis.step, key=key)]


def _check_route_budget(xp: str, axis: Axis, size: int, curves: int,
                        max_points: int) -> None:
    """Refuse explicit sampling that would exceed the documented route budget.

    A transition-limit axis multiplies points, not physical routes, so it never
    consumes another route slot. The message names the request and the budget
    so the user can raise the budget or sample fewer values."""
    if xp == "max_tran_ns" or curves * size <= max_points:
        return
    if axis.count is not None:
        request = f"sweep.x.count = {axis.count}"
    elif axis.step is not None:
        request = f"sweep.x.step = {axis.step:g}"
    else:
        request = f"{size} x values"
    raise PlanError(
        f"{request} samples {size} x values, so {curves} curves x {size} x values "
        f"= {curves * size} routes exceed max_points = {max_points}: raise the "
        "budget or sample fewer values")


def _below(rule: str, layer: str, stack: LayerStack,
           wire_rc_backend=None) -> tuple[str | None, str | None]:
    """(below layer, why it cannot be used) for `layer` under `rule`.

    A relative rule resolves as ever (`one_below` is still the adjacent
    layer, `fox` is still FOX); what changes with a backend supplying
    choices is that the resolved plane must be one of them, and a concrete
    metal below the layer resolves when the backend offers it.
    """
    names = stack.names()
    i = stack.index(layer)
    adj = names[i - 1] if i > 0 else "FOX"
    if rule == "one_below":
        resolved = adj
    elif rule in ("fox", "FOX"):
        resolved = "FOX"
    elif rule in names and stack.index(rule) < i:
        resolved = rule
    else:
        resolved = None
    choices, supplied = plane_choices(stack, layer, wire_rc_backend, below=True)
    if resolved is not None and resolved in choices:
        return resolved, None
    if i == 0:
        return None, f"below_layer: {rule!r} must be FOX for bottom layer {layer}"
    if supplied:
        assert wire_rc_backend is not None  # supplied implies a backend
        shown = resolved if resolved is not None else rule
        return None, (f"below_layer: {shown!r} is not offered below {layer} "
                      f"by the {wire_rc_backend.name} backend; "
                      f"choose one of {', '.join(choices)}")
    return None, f"below_layer: {rule!r} must be FOX or {names[i - 1]} (the layer below {layer})"


def _sample_indices(cfg: Config, param: str, i0: int, i1: int, *,
                    count: int | None, step: float | None,
                    key: str) -> list[int]:
    """Indices from `i0` to `i1` by a point count or a step size.

    Both endpoints are always included. A step is rounded to the parameter's grid
    and the final point is appended even when the step does not divide the range,
    so an integer range never silently loses its top value."""
    if step is not None:
        stride = _sample_stride(cfg, param, step, i1 - i0, key)
        indices = list(range(i0, i1 + 1, stride))
        if indices[-1] != i1:
            indices.append(i1)
        return indices
    return grid.spaced(i0, i1, count or DEFAULT_COUNT)


def _above(rule: str, layer: str, stack: LayerStack,
           wire_rc_backend=None) -> tuple[str | None, str | None]:
    """(above layer, why it cannot be used) for `layer` under `rule`.

    The mirror of `_below`: relative rules resolve unchanged, and the
    resolved plane must be one of the layer's choices when the backend
    supplies them.
    """
    names = stack.names()
    i = stack.index(layer)
    adj = names[i + 1] if i + 1 < len(names) else "none"
    if rule == "one_above":
        resolved = adj
    elif rule == "none":
        resolved = "none"
    elif rule in names and stack.index(rule) > i:
        resolved = rule
    else:
        resolved = None
    choices, supplied = plane_choices(stack, layer, wire_rc_backend, below=False)
    if resolved is not None and resolved in choices:
        return resolved, None
    if i + 1 >= len(names):
        return None, f"above_layer: {rule!r} must be none for top layer {layer}"
    if supplied:
        assert wire_rc_backend is not None  # supplied implies a backend
        shown = resolved if resolved is not None else rule
        return None, (f"above_layer: {shown!r} is not offered above {layer} "
                      f"by the {wire_rc_backend.name} backend; "
                      f"choose one of {', '.join(choices)}")
    return None, f"above_layer: {rule!r} must be none or {names[i + 1]} (the layer above {layer})"


def layer_rules(spec: SweepSpec, layer: str, stack: LayerStack,
                supports_planes: bool = True, wire_rc_backend=None) -> LayerRules:
    """How both rules resolve for one layer, whether or not they can apply."""
    if not supports_planes:
        return LayerRules(layer, spec.below, "FOX", None, spec.above, "none", None)
    below, below_reason = _below(spec.below, layer, stack, wire_rc_backend)
    above, above_reason = _above(spec.above, layer, stack, wire_rc_backend)
    if (below is not None and above is not None
            and not plane_pair_supported(stack, layer, below, above, wire_rc_backend)):
        # Both rules resolve, but the backend models no such pair: the layer is
        # skipped with the same reason validate_route would give the point.
        above_reason = plane_pair_error(stack, layer, below, above, wire_rc_backend)
        above = None
    return LayerRules(layer, spec.below, below, below_reason, spec.above, above, above_reason)


def _check_rules(spec: SweepSpec, stack: LayerStack,
                 supports_planes: bool = True) -> None:
    names = stack.names()
    if spec.below not in (*BELOW_RULES, "FOX", *names):
        raise PlanError(f"sweep.below: {spec.below!r} is not "
                        f"{', '.join(BELOW_RULES)} or a layer name")
    if spec.above not in (*ABOVE_RULES, *names):
        raise PlanError(f"sweep.above: {spec.above!r} is not "
                        f"{', '.join(ABOVE_RULES)} or a layer name")
    if not supports_planes:
        if spec.below not in ("fox", "FOX"):
            raise PlanError("sweep.below: the backend models no metal layer below; "
                            "use below = \"fox\"")
        if spec.above != "none":
            raise PlanError("sweep.above: the backend models no metal layer above; "
                            "use above = \"none\"")


def fixed_defaults(cfg: Config, catalog: Catalog, stack: LayerStack) -> dict:
    """Every fixed value a sweep file may leave out, as plan_sweep fills it."""
    route = default_route(cfg, catalog, stack)
    values = {name: getattr(route, name) for name in ROUTE_SCALAR_FIELDS}
    # default_route normalizes a scale to 1.0 when the config's own plane is
    # FOX/none. A sweep may resolve that plane to a metal, so carry the raw
    # configured default until the route's final plane is known.
    values["below_scale"] = cfg.below_scale.default
    values["above_scale"] = cfg.above_scale.default
    return {**values, "max_tran_ns": cfg.default_max_tran_ns}


def plan_sweep(spec: SweepSpec, cfg: Config, catalog: Catalog, stack: LayerStack,
               th: Thresholds, wire_rc_backend=None, rc_precheck=None) -> SweepPlan:
    """Plan the routes and points, with every reachable wire RC checked.

    `rc_precheck`, when given, takes an iterable of `RcGeometry` and returns
    the refusals by geometry (see `model.rc_precheck`); a refused route is
    skipped at plan time with the run-time reason, so a tool-free backend is
    never asked again during the run. A backend that needs tools is not
    prechecked.
    """
    supports_planes = (wire_rc_backend is None
                       or wire_rc_backend.supports_over_under_planes())
    supports_density = (wire_rc_backend is None
                        or wire_rc_backend.supports_layer_density())
    if not supports_planes:
        if spec.below not in (*BELOW_RULES, "fox", "FOX"):
            raise PlanError(f"sweep.below: the {wire_rc_backend.name} backend models "
                            f"no metal layer below; use below = \"fox\"")
        if spec.above not in (*ABOVE_RULES, "none"):
            raise PlanError(f"sweep.above: the {wire_rc_backend.name} backend models "
                            f"no metal layer above; use above = \"none\"")
        for key, allowed in (("below_layer", ("FOX",)), ("above_layer", ("none",))):
            if key in spec.fixed and spec.fixed[key] not in allowed:
                side = key.split("_")[0]
                raise PlanError(f"fixed.{key}: the {wire_rc_backend.name} backend "
                                f"models no metal layer {side}; use {allowed[0]}")
        spec = replace(spec, below="fox", above="none")
    x_axis = spec.x
    xp = x_axis.param
    axes = [(a, f"sweep.group_by[{i}]") for i, a in enumerate(spec.group_by)]
    seen = {xp}
    for a, key in axes:
        if a.param in seen:
            raise PlanError(f"{key}.param: {a.param} is already the x axis or grouped")
        seen.add(a.param)
    swept = seen

    if not supports_density:
        for p in ("below_density", "above_density"):
            if p in swept:
                where = "sweep.x" if xp == p else "sweep.group_by"
                raise PlanError(
                    f"{where}: the {wire_rc_backend.name} backend does not model "
                    f"layer density; {p} cannot be swept")

    if "layer" in swept:
        for p in ("below_layer", "above_layer"):
            if p in swept:
                raise PlanError(f"sweep.{'x' if xp == p else 'group_by'}: {p} cannot be "
                                "swept together with layer; its value follows the layer "
                                "(see sweep.below and sweep.above)")
        _check_rules(spec, stack, supports_planes)
        for key, rule, kinds in (("below_layer", "sweep.below", ", ".join(BELOW_RULES)),
                                 ("above_layer", "sweep.above", ", ".join(ABOVE_RULES))):
            if key in spec.fixed:
                raise PlanError(f"fixed.{key} cannot be used while layer varies: "
                                f"set {rule} ({kinds}) instead")
        if "below_density" in swept and spec.below in ("fox", "FOX"):
            raise PlanError(
                "sweep: below_density cannot be swept when sweep.below is \"fox\" "
                "(FOX substrate is always 100% solid)")
        if "above_density" in swept and spec.above == "none":
            raise PlanError(
                "sweep: above_density cannot be swept when sweep.above is \"none\"")
        if "below_scale" in swept and spec.below in ("fox", "FOX"):
            raise PlanError(
                "sweep: below_scale cannot be swept when sweep.below is \"fox\" "
                "(FOX substrate is never scaled)")
        if "above_scale" in swept and spec.above == "none":
            raise PlanError(
                "sweep: above_scale cannot be swept when sweep.above is \"none\"")

    # A below/above axis on a fixed layer takes that layer's backend choices
    # when the backend supplies them; with layer swept the axes are refused
    # above, so only the fixed layer matters here.
    fixed_layer = None if "layer" in swept else spec.fixed.get("layer", cfg.layer)

    # Cardinalities first: a range's values are not materialized until its size
    # and every product have passed the route and plot budgets.
    group_sizes = [(a.param, _axis_size(cfg, catalog, stack, a, key, supports_planes,
                                        wire_rc_backend, fixed_layer))
                   for a, key in axes]
    curves_budget = math.prod(size for p, size in group_sizes if p != "max_tran_ns")
    max_points = spec.max_points
    n_plotted = math.prod(size for _p, size in group_sizes)
    if curves_budget > max_points:
        raise PlanError(f"{curves_budget} curves exceed max_points = {max_points}: "
                        "raise the budget or group by fewer values")
    if n_plotted > MAX_CURVES:
        raise PlanError(f"{n_plotted} curves exceed the plot limit of {MAX_CURVES}: "
                        "group by fewer values")
    group_vals = [(a.param, _group_values(cfg, catalog, stack, a, key, supports_planes,
                                           wire_rc_backend, fixed_layer))
                  for a, key in axes]

    def check_sampling(size: int) -> None:
        _check_route_budget(xp, x_axis, size, curves_budget, max_points)
        points = n_plotted * size
        if "max_tran_ns" in swept and points > MAX_TRANSITION_POINTS:
            raise PlanError(
                f"{points:,} transition sweep points exceed the limit of "
                f"{MAX_TRANSITION_POINTS:,} plotted points: sample fewer x values or curves")

    # the x values
    if x_axis.values is not None:
        x_values = _explicit(cfg, catalog, stack, x_axis, "sweep.x", supports_planes)
        check_sampling(len(x_values))
    elif xp not in NUMERIC:
        x_values = list(_full_list(xp, cfg, catalog, stack, supports_planes,
                                   wire_rc_backend, fixed_layer))
        check_sampling(len(x_values))
    else:
        i0, i1 = _index_range(cfg, x_axis, "sweep.x")
        anchor, step, _, _ = _grid(cfg, xp)
        if x_axis.count is not None or x_axis.step is not None:
            # Explicit sampling is the user's ask, so it is never thinned; it
            # must fit the budget, checked from its size before materializing.
            size = _sample_size(cfg, xp, i0, i1, count=x_axis.count,
                                step=x_axis.step, key="sweep.x")
            check_sampling(size)
            indices = _sample_indices(cfg, xp, i0, i1, count=x_axis.count,
                                      step=x_axis.step, key="sweep.x")
        else:
            size = i1 - i0 + 1
            n_x = size if xp == "max_tran_ns" else min(size, max_points // curves_budget)
            if n_x < min(2, size):
                raise PlanError(
                    f"max_points = {max_points} leaves {n_x} x value(s) for each of "
                    f"{curves_budget} curves; at least 2 are needed: raise the budget or "
                    "group by fewer values")
            check_sampling(n_x)
            indices = grid.spaced(i0, i1, n_x)
        x_values = [grid.value_at(anchor, step, k) for k in indices]

    # Fixed inputs keep their precision. Only axes are sampled on the grid.
    fixed = fixed_defaults(cfg, catalog, stack) | spec.fixed
    if "layer" not in swept and fixed["layer"] in stack.names():
        # fixed_defaults resolved the config's plane rules against cfg.layer;
        # a fixed layer override moves them, so resolve them again here. A
        # plane the file names itself (even relatively) is left as written.
        if "below_layer" not in spec.fixed:
            fixed["below_layer"] = resolve_below(stack, fixed["layer"], cfg.below_layer)
        if "above_layer" not in spec.fixed:
            fixed["above_layer"] = resolve_above(stack, fixed["layer"], cfg.above_layer)
    if not supports_planes:
        fixed["below_layer"], fixed["above_layer"] = "FOX", "none"
    if "layer" not in swept:
        if "below_density" in swept and "below_layer" not in swept and fixed["below_layer"] == "FOX":
            raise PlanError(
                "sweep: below_density cannot be swept when below_layer is FOX "
                "(FOX substrate is always 100% solid)")
        if "above_density" in swept and "above_layer" not in swept and fixed["above_layer"] == "none":
            raise PlanError(
                "sweep: above_density cannot be swept when above_layer is none")
        if "below_scale" in swept and "below_layer" not in swept and fixed["below_layer"] == "FOX":
            raise PlanError(
                "sweep: below_scale cannot be swept when below_layer is FOX "
                "(FOX substrate is never scaled)")
        if "above_scale" in swept and "above_layer" not in swept and fixed["above_layer"] == "none":
            raise PlanError(
                "sweep: above_scale cannot be swept when above_layer is none")
    fixed.setdefault("sigma", cfg.variation_sigma)
    for param in NUMERIC:
        if param not in swept:
            _check_fixed_number(cfg, param, fixed[param])
    fixed_tran = fixed.pop("max_tran_ns")
    fixed.pop("sigma")  # not a route field; points carry it (see Point.sigma)
    # Keep the raw fixed values until the per-route layer and plane rules are
    # resolved: constructing a RouteInputs earlier would normalize a scale to
    # 1.0 whenever its temporary plane happened to be FOX/none.
    base_values = fixed

    tran_group = next((v for p, v in group_vals if p == "max_tran_ns"), None)
    sigma_group = next((v for p, v in group_vals if p == "sigma"), None)
    route_groups = [(p, v) for p, v in group_vals if p not in ("max_tran_ns", "sigma")]
    names = [p for p, _ in group_vals]
    curves = tuple(tuple(zip(names, combo))
                   for combo in itertools.product(*(v for _, v in group_vals)))

    # What the plane and over rules resolve to for every swept layer, shown in the
    # plan even for the layers whose combination is skipped.
    swept_layers: list[str] = []
    if "layer" in swept:
        swept_layers = list(x_values if xp == "layer"
                            else next(v for p, v in group_vals if p == "layer"))
    rules = {layer: layer_rules(spec, layer, stack, supports_planes, wire_rc_backend)
             for layer in dict.fromkeys(swept_layers) if layer in stack.names()}
    if "layer" in swept:
        conflict = concrete_plane_error(
            [layer for layer in dict.fromkeys(swept_layers) if layer in stack.names()],
            spec.below, spec.above, stack, wire_rc_backend)
        if conflict is not None:
            raise PlanError(conflict)

    skipped: list[str] = []
    skip_groups: dict[tuple[str, str], list[str]] = {}
    routes: list[PlannedRoute] = []

    def skip(curve, xtext, why, group_why=None):
        skipped.append(f"{curve_label(curve)} | {xp}={xtext}: {why}")
        skip_groups.setdefault((curve_label(curve), group_why or why), []).append(xtext)

    def label_for(limit, assigned, sigma=None):
        return tuple(
            (p, limit if p == "max_tran_ns" else sigma if p == "sigma" else assigned[p])
            for p, _ in group_vals)

    for combo in itertools.product(*(v for _, v in route_groups)):
        assigned = dict(zip((p for p, _ in route_groups), combo))
        xs = [None] if xp in ("max_tran_ns", "sigma") else x_values
        for x in xs:
            values = dict(base_values)
            values.update(assigned)
            if x is not None:
                values[xp] = x
            if xp == "max_tran_ns":
                limits = [(v, v) for v in x_values]
            else:
                limits = [(t, x) for t in (tran_group or [fixed_tran])]
            shown_x = "any" if xp in ("max_tran_ns", "sigma") else _text(x)
            if xp == "sigma":
                sigmas = list(x_values)
            elif sigma_group is not None:
                sigmas = list(sigma_group)
            else:
                sigmas = [None]

            prefix_curve = tuple((p, assigned[p]) for p, _ in route_groups)

            # Resolve the layer rule and every plane axis while the values are
            # still raw dict entries; only then build the route. This keeps an
            # explicit scale when an axis moves its plane (FOX/none included).
            if "layer" in swept and values["layer"] in rules:
                rule = rules[values["layer"]]
                if not rule.usable:
                    skip(prefix_curve, shown_x, rule.reason)
                    continue
                if "below_layer" not in swept:
                    values["below_layer"] = rule.below
                if "above_layer" not in swept:
                    values["above_layer"] = rule.above
            route = RouteInputs(**values, sides=spec.sides)

            if (route.vth, route.family, route.drive) not in catalog.cells:
                skip(prefix_curve, shown_x, "no such cell")
                continue
            if ("via_cuts" not in swept and route.via_cuts in cfg.via_cut_choices
                    and route.layer in stack.names()):
                # An unswept default is a floor, not a choice: take the smallest
                # configured count the LEF allows, before the route is validated
                # and before it becomes a PlannedRoute identity. An unknown layer
                # is left to validate_route, which names the field.
                needed = required_via_cuts(stack, route)
                if route.via_cuts < needed:
                    promoted = promote_via_cuts(cfg, stack, route)
                    if promoted.via_cuts < needed:
                        skip(prefix_curve, shown_x,
                             f"no via cut choice reaches the {needed} cuts needed")
                        continue
                    route = promoted
            try:
                validate_route(cfg, catalog, stack, route,
                               wire_rc_backend=wire_rc_backend)
            except RouteError as exc:
                skip(prefix_curve, shown_x, str(exc))
                continue
            if (rc_precheck is not None and wire_rc_backend is not None
                    and not wire_rc_backend.requires_tools):
                geometry = rc_geometry(stack, route, wire_rc_backend)
                refusal = rc_precheck([geometry]).get(geometry)
                if refusal is not None:
                    skip(prefix_curve, shown_x, refusal)
                    continue
            lo, hi = tran_bounds_ns(cfg)
            points = []
            for limit, px in sorted(limits, key=lambda t: t[0]):
                shown_px = sigmas[0] if xp == "sigma" else px
                curve = (label_for(limit, assigned, sigmas[0])
                         if tran_group is not None or sigma_group is not None
                         else prefix_curve)
                if not lo <= limit <= hi:
                    skip(curve, _text(shown_px),
                         f"max_tran_ns={limit:g} outside the {lo:g}..{hi:g} ns span",
                         (f"max_tran_ns outside the {lo:g}..{hi:g} ns span"
                          if xp == "max_tran_ns" else None))
                    continue
                for sigma_value in sigmas:
                    point_curve = (label_for(limit, assigned, sigma_value)
                                   if tran_group is not None or sigma_group is not None
                                   else prefix_curve)
                    points.append(Point(limit, sigma_value if xp == "sigma" else px,
                                        point_curve, sigma_value))
            if points:
                routes.append(PlannedRoute(route, tuple(points)))

    groups = tuple((c, why, tuple(xs)) for (c, why), xs in skip_groups.items())
    plan = SweepPlan(spec, xp, tuple(x_values), curves, tuple(routes), tuple(skipped),
                     groups, tuple(rules.values()))
    if plan.point_count == 0:
        raise PlanError(f"no valid points: {skipped[0]}")
    return plan


@dataclass(frozen=True)
class PointResult:
    route: RouteInputs
    point: Point
    result: SolveResult | None  # None when solve raised
    error: str | None = None
    aborted: bool = False  # the point whose failure ended an aborting run

    @property
    def status(self) -> str:
        return "failed" if self.result is None else self.result.status


def point_error(point: PointResult) -> str | None:
    """The failure message a PointResult carries, if any."""
    if point.error:
        return point.error
    result = point.result
    if result is None:
        return "the solve failed"
    if result.error:
        return result.error
    if result.failed:
        return str(result.failed[0].get("error"))
    return None


def run_sweep(tech, plan: SweepPlan, sweep_id: str, cancel: CancelToken | None = None,
              progress: Callable[[str], None] | None = None,
              solve_fn=solve,
              executor: ProbeExecutor | None = None,
              sigma: float | None = None,
              on_simulations: Callable[[int], None] | None = None) -> Iterator[PointResult]:
    """Solve every point, tightest limit first.

    Each limit has its own probes (the first stage starts from the limit), so the
    cache never answers a different limit; repeating a route and limit still hits.
    A run selects its executor here - LSF pilots when the config enables it -
    and every solve inside it inherits that one. Closing the generator closes
    an executor the run created.

    A farm executor (`allows_concurrent_points`) or a multi-slot local run
    (`local_max_jobs > 1`, or `local_max_jobs = 0` with `tech.workers > 1`)
    enables concurrent points. The shared compute budget limits the actual
    simulator launches. Single-slot local sweeps (`local_max_jobs = 1` or a
    single worker) visit points one at a time.
    """
    owned = executor is None
    executor = run_executor(tech) if owned else executor
    abort_on_failure = bool(getattr(tech.cfg, "abort_on_failure", False))
    run_token = CancelToken(cancel)

    def route_refusal(route: RouteInputs) -> str | None:
        refuse = getattr(tech, "rc_refusal", None)
        return refuse(route) if refuse is not None else None

    # Before the first simulation, the run checks every planned route itself:
    # a miss is evaluated and memoized, so a plan built without the planner's
    # precheck still cannot raise from a tool-free backend mid-run. A refused
    # route's points become skipped results with the same reason.
    points = [(planned.route, point, route_refusal(planned.route))
              for planned in plan.routes for point in planned.points]

    def point_failed(point_result: PointResult) -> bool:
        if point_result.result is None:
            return point_result.error is not None
        return (point_result.result.status == "failed"
                or bool(point_result.result.failed))

    # Local sweeps run points concurrently up to local_max_jobs (or tech.workers
    # when local_max_jobs == 0); a farm executor supplies its own cap.
    # Concurrent points split the slots in flight while ComputeBudget caps total
    # simultaneous simulator launches.
    if executor is None:
        configured_cap = getattr(tech.cfg, "local_max_jobs", 0) or 0
        local_cap = (configured_cap if configured_cap > 0
                     else max(1, int(getattr(tech, "workers", 1) or 1)))
    else:
        local_cap = 0
    farm_concurrent = getattr(executor, "allows_concurrent_points", False)
    concurrent = len(points) > 1 and (local_cap > 1 or farm_concurrent)
    cap = local_cap or getattr(executor, "max_jobs", None)
    shared_batch: int | None = None
    workers = 1
    if concurrent:
        workers = max(1, min(len(points), cap)) if cap else min(len(points), 8)
        slots = max(1, int(cap or getattr(tech, "workers", 1) or 1))
        runnable = sum(1 for _route, _point, refusal in points if refusal is None)
        prefix = max(1, min(runnable, workers))
        shared_batch = max(1, slots // prefix)

    def accepts_batch(fn) -> bool:
        if fn is solve:
            return True
        try:
            params = list(inspect.signature(fn).parameters.values())
        except (TypeError, ValueError):
            return False
        for param in params:
            if param.name == "batch" and param.kind in (
                    inspect.Parameter.POSITIONAL_OR_KEYWORD,
                    inspect.Parameter.KEYWORD_ONLY):
                return True
        return any(param.kind is inspect.Parameter.VAR_KEYWORD for param in params)

    pass_batch = shared_batch is not None and accepts_batch(solve_fn)

    def solve_point(route, point) -> PointResult:
        extra: dict[str, Any] = {"executor": executor} if executor is not None else {}
        if pass_batch:
            extra["batch"] = shared_batch
        # Precedence: the point's own sigma (swept), then the spec's fixed
        # sigma, then the study sigma this run was asked for.
        point_sigma = point.sigma
        if point_sigma is None:
            point_sigma = plan.spec.fixed.get("sigma")
        if point_sigma is None:
            point_sigma = sigma
        # Omit the kwarg at the config default: solve() falls back to it, and
        # solve functions that predate the sigma parameter never see it.
        if point_sigma is not None and point_sigma != tech.cfg.variation_sigma:
            extra["sigma"] = point_sigma
        if abort_on_failure:
            extra["stop_on_failure"] = True
        try:
            try:
                result = solve_fn(tech, route, point.max_tran_ns, cancel=run_token,
                                  progress=progress, sweep_id=sweep_id, **extra)
            except TypeError as e:
                if "batch" not in extra or (
                        "unexpected keyword argument 'batch'" not in str(e)):
                    raise
                fallback = dict(extra)
                fallback.pop("batch")
                result = solve_fn(tech, route, point.max_tran_ns, cancel=run_token,
                                  progress=progress, sweep_id=sweep_id, **fallback)
        except Cancelled:
            raise
        except (ConfigError, RouteError, SimulationFailed) as e:
            return PointResult(route, point, None, str(e))
        return PointResult(route, point, result)

    sim_client = simulation_client(tech)
    listening = (on_simulations is not None and sim_client is not None
                 and hasattr(sim_client, "add_listener"))
    if listening:
        sim_client.add_listener(on_simulations)
    try:
        if abort_on_failure:
            refused = next(((route, point, why) for route, point, why in points
                            if why is not None), None)
            if refused is not None:
                # Refused before anything is simulated: the run ends at once.
                route, point, why = refused
                yield PointResult(route, point, None, why, aborted=True)
                return
        if not concurrent:
            for route, point, refusal in points:
                if refusal is not None:
                    yield PointResult(route, point, None, refusal)
                    continue
                if cancel is not None and cancel.cancelled:
                    return
                done = solve_point(route, point)
                if (abort_on_failure and point_failed(done)
                        and not (cancel is not None and cancel.cancelled)):
                    yield replace(done, aborted=True)
                    return
                yield done
                if done.result is not None and done.result.status == "cancelled":
                    return
            return
        pool = ThreadPoolExecutor(max_workers=workers)
        try:
            for route, point, refusal in points:
                if refusal is not None:
                    yield PointResult(route, point, None, refusal)
            futures = [pool.submit(contextvars.copy_context().run,
                                   solve_point, route, point)
                       for route, point, refusal in points if refusal is None]
            stopping = False
            cancelling = False
            cancellation: Cancelled | None = None
            for future in as_completed(futures):
                if stopping:
                    try:
                        future.result()
                    except (Cancelled, FuturesCancelledError):
                        pass
                    continue
                try:
                    done = future.result()
                except FuturesCancelledError:
                    continue
                except Cancelled as exc:
                    run_token.cancel()
                    cancelling = True
                    cancellation = exc
                    for other in futures:
                        other.cancel()
                    continue
                if (not cancelling and abort_on_failure and point_failed(done)
                        and not (cancel is not None and cancel.cancelled)):
                    if run_token is not None:
                        run_token.cancel()
                    yield replace(done, aborted=True)
                    stopping = True
                    for other in futures:
                        other.cancel()
                    continue
                if cancelling:
                    # Stop outstanding work, then keep every point that had
                    # already completed successfully instead of discarding it
                    # during the drain.
                    if done.status != "cancelled":
                        yield done
                    continue
                yield done
                if (done.result is not None and done.result.status == "cancelled"
                        or cancel is not None and cancel.cancelled):
                    run_token.cancel()
                    cancelling = True
                    for other in futures:
                        other.cancel()
            if cancellation is not None:
                raise cancellation
        finally:
            pool.shutdown(wait=True, cancel_futures=True)
    finally:
        if listening:
            sim_client.remove_listener(on_simulations)
        if owned and executor is not None:
            executor.close()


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
    # False while the history has not been read, so the cache estimate is unknown.
    known: bool = True


def pending_preview(plan: SweepPlan) -> PlanPreview:
    """The plan's own shape, before any solve history has been read."""
    return PlanPreview(len(plan.x_values), len(plan.curves), len(plan.routes),
                       plan.point_count, 0, 0.0, plan.skipped, known=False)


def _records(tech) -> list[dict]:
    out = []
    for cache_dir in cache_dirs(tech):
        path = cache_dir / "solves.jsonl"
        if not path.exists():
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for line in text.splitlines():
            try:
                doc = json.loads(line)
            except ValueError:
                continue
            if isinstance(doc, dict):
                out.append(doc)
    return out


def _key(value: Any) -> str:
    """A stable key for a settings or route record, so equal values compare equal."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _settings_key(settings: dict) -> str:
    """The key a solve record's settings are matched by: the config's path is
    left out, so a run that used another copy of the same config still counts."""
    return _key({name: value for name, value in settings.items() if name != "config"})


class SolveHistory:
    """The cache's solve records, indexed by settings and route.

    A preview asks the same two questions of every planned route - is it already
    cached, and how long does one like it take - so the records are bucketed once
    instead of rescanned per route.
    """

    def __init__(self, records: list[dict]) -> None:
        self.size = len(records)
        self._by_route: dict[tuple[str, str], list[dict]] = {}
        self._by_cell: dict[tuple, list[float]] = {}
        self._all: list[float] = []
        for rec in records:
            route = rec.get("route")
            if not isinstance(route, dict):
                continue
            seconds = rec.get("seconds")
            if (rec.get("simulated") or 0) > 0 and isinstance(seconds, (int, float)) \
                    and not isinstance(seconds, bool):
                self._all.append(float(seconds))
                self._by_cell.setdefault(
                    (route.get("family"), route.get("drive"), route.get("layer")),
                    []).append(float(seconds))
            if rec.get("status") not in ("met", "cannot_meet"):
                continue
            settings = rec.get("settings")
            if not isinstance(settings, dict):
                continue
            self._by_route.setdefault((_settings_key(settings), _key(route)),
                                      []).append(rec)

    def uncached_limits(self, tech, settings: str, planned: PlannedRoute) -> int:
        """How many of this route's planned limits lack a live solve record.

        A probe starts from the limit, so one limit's record cannot answer another.
        """
        limits = {point.max_tran_ns * 1e-9 for point in planned.points}
        found: set[float] = set()
        roots = cache_dirs(tech)
        for rec in self._by_route.get((settings, _key(asdict(planned.route))), ()):
            got = rec.get("max_tran_s")
            if not isinstance(got, (int, float)) or isinstance(got, bool):
                continue
            keys = rec.get("probe_keys") or []
            if not keys or not all(
                    any((root / "probes" / k["key"]).is_dir() for root in roots)
                    for k in keys):
                continue
            for limit in limits:
                if abs(got - limit) <= max(abs(limit), 1e-30) * 1e-9:
                    found.add(limit)
        return len(limits - found)

    def cached(self, tech, settings: str, planned: PlannedRoute) -> bool:
        """Whether every limit this route is planned at has a live solve record."""
        return self.uncached_limits(tech, settings, planned) == 0

    def median_seconds(self, route: RouteInputs | None) -> float | None:
        if route is None:
            secs = self._all
        else:
            secs = self._by_cell.get((route.family, route.drive, route.layer), ())
        return statistics.median(secs) if secs else None


def load_history(tech) -> SolveHistory:
    """Read and index the cache's solve records, once."""
    return SolveHistory(_records(tech))


def preview(tech, plan: SweepPlan, history: SolveHistory | None = None,
            cancel: CancelToken | None = None) -> PlanPreview:
    history = load_history(tech) if history is None else history
    settings = _settings_key(run_settings(tech))
    overall = history.median_seconds(None)
    cached, seconds = 0, 0.0
    for planned in plan.routes:
        if cancel is not None and cancel.cancelled:
            raise Cancelled("the preview was cancelled")
        missing = history.uncached_limits(tech, settings, planned)
        if missing == 0:
            cached += 1
            continue
        est = history.median_seconds(planned.route)
        if est is None:
            est = overall if overall is not None else FALLBACK_SECONDS
        seconds += est * missing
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


def geometry_summary(plan: SweepPlan) -> list[str]:
    """The plane and over layer every swept layer actually uses, and the ones whose
    combination cannot be used at all."""
    return [rule.text() for rule in plan.layer_rules]


def cached_routes(pv: PlanPreview) -> str:
    """The preview's cache count, with its unit: routes, not points."""
    return f"{pv.cached} of {pv.routes} route{'' if pv.routes == 1 else 's'} cached"


def describe(plan: SweepPlan, pv: PlanPreview, max_skip_lines: int | None = None) -> list[str]:
    values = [f"{v:g}" if isinstance(v, float) else str(v) for v in plan.x_values]
    if len(values) > 12:
        values = [*values[:5], "…", *values[-5:]]
    estimate = (f"{cached_routes(pv)} · about {format_duration(pv.seconds)}" if pv.known
                else "cache estimate pending")
    head = [
        (f"x: {plan.x_param}, {pv.x_count} values · {pv.curves} curves · {pv.routes} routes "
         f"({pv.points} points) · {estimate}"),
        "x values: " + ", ".join(values),
    ]
    lines = skip_summary(plan)
    if max_skip_lines is not None and len(lines) > max_skip_lines:
        more = len(lines) - max_skip_lines
        lines = [*lines[:max_skip_lines], f"… and {more} more"]
    return [*head, *geometry_summary(plan), *lines]
