"""The optimizer's problem: objective, constraints, locks, free knobs and grids."""

import itertools
import math
import tomllib
from collections.abc import Iterator
from dataclasses import dataclass, field, fields, replace
from pathlib import Path

from longhaul import grid
from longhaul.config import Range
from longhaul.errors import PlanError, RouteError
from longhaul.logging_setup import logger
from longhaul.model import (
    PLANE_SCALES,
    ROUTE_SCALAR_FIELDS,
    RcGeometry,
    RouteInputs,
    above_choices,
    below_choices,
    concrete_plane_error,
    default_route,
    plane_pair_error,
    plane_pair_supported,
    rc_geometry,
    rc_precheck,
    resolve_above,
    resolve_below,
    validate_route,
)
from longhaul.sides import (
    SideRoutes,
    dump_sides_table,
    legacy_sides_warning,
    parse_sides,
)
from longhaul.study_update import study_remedy, warn_obsolete_study_keys

# The fields a search may *move*. The rest are anchored: they can be set in [lock]
# but not freed, because every weighted criterion is monotone in them (or they are
# the problem statement), so the optimum is always at a bound:
#   length_um        the route is the question, not a knob
#   via_cuts         more cuts is less resistance, so always better
#   supply_pin_ohms  more pin resistance is always more delay and energy
#   vdd_boost_pct    supply voltage is part of the problem statement, not a knob
#   below_scale      a larger scale is always more capacitance
#   above_scale      a larger scale is always more capacitance
#   end_load         always enabled (removed)
#   predriver        user-selected fixed pre-driver cell (non-searchable)
#   below_layer      removing the adjacent metal below only lowers capacitance
#   above_layer      removing the adjacent metal above only lowers capacitance
#   below_density    lower metal density below only lowers capacitance
#   above_density    lower metal density above only lowers capacitance
FIXED_FIELDS = ("length_um", "via_cuts", "supply_pin_ohms",
                "vdd_boost_pct", "decap_cell", "decap_count", "decap_pin_ohms",
                "below_scale", "above_scale", "predriver",
                "below_layer", "above_layer", "below_density", "above_density")
KNOBS = tuple(name for name in ROUTE_SCALAR_FIELDS if name not in FIXED_FIELDS) \
    + ("max_tran_ns",)
# Every field a [lock] may name: the searched knobs plus the anchored geometry.
LOCKABLE = KNOBS + FIXED_FIELDS
NUMERIC = ("width_factor", "spacing_factor")
CATEGORICAL = ("vth", "family", "drive", "layer", "shielded")
METRICS = ("delay", "window", "energy", "area", "um_per_bit", "worst_tran",
           "ir_drop", "tracks_per_bit")
SEARCH_MODES = ("pattern", "batch")
_SEARCH_KEYS = ("seed_max",)
_LEGACY_SEARCH_KEYS = ("tol", "restarts")
_LEGACY_LOCK_KEYS = ("end_load", "decap_neighbors")
# Range grids are materialized and sorted repeatedly during search.
_MAX_RANGE_POINTS = 1_000_000


def _range_steps(low: float, high: float, step: float, where: str) -> int:
    steps = (high - low) / step
    if not math.isfinite(steps) or steps >= _MAX_RANGE_POINTS:
        raise PlanError(f"{where}: step {step:g} produces more than "
                        f"{_MAX_RANGE_POINTS:,} grid values; increase the step")
    nearest = round(steps)
    if abs(steps - nearest) <= 1e-9 * max(1.0, abs(steps)):
        steps = nearest  # 0.4:0.5:0.1 is one step, not 0.9999999999999998
    if steps >= _MAX_RANGE_POINTS:
        raise PlanError(f"{where}: step {step:g} produces more than "
                        f"{_MAX_RANGE_POINTS:,} grid values; increase the step")
    return math.floor(steps)


@dataclass(frozen=True)
class KnobRange:
    min: float
    max: float
    step: float

    def values(self, where: str = "range") -> tuple[float, ...]:
        if self.step <= 0 or self.max < self.min:
            return ()
        n = _range_steps(self.min, self.max, self.step, where)
        return tuple(grid.value_at(self.min, self.step, i) for i in range(n + 1))


@dataclass(frozen=True)
class Grid:
    """A knob's ordered candidate values. `rule` means plane/over rules that
    resolve against the layer."""

    values: tuple
    quantum: float = 0.0
    rule: bool = False


@dataclass(frozen=True)
class Provenance:
    config: str
    version: str
    settings: dict[str, str]
    candidates: int = 0


@dataclass(frozen=True)
class WeightChange:
    """One live objective change (weights or cost expression), recorded after
    `after_points` launches."""
    after_points: int
    weights: dict[str, float] = field(default_factory=dict)
    expression: str | None = None


@dataclass(frozen=True)
class TableFilterSpec:
    """One saved column filter in `[view.table.filters.<column>]`."""

    kind: str  # "excluded" or "range"
    values: tuple[str, ...] = ()
    lo: float | None = None
    hi: float | None = None
    keep_missing: bool = False


@dataclass(frozen=True)
class TableViewSpec:
    """Saved Optimize results table configuration (`[view.table]`)."""

    show: str | None = None
    column_order: tuple[str, ...] | None = None
    hidden_columns: tuple[str, ...] | None = None
    sort_column: str | None = None
    sort_order: str | None = None  # "asc" or "desc"
    filters: dict[str, TableFilterSpec] = field(default_factory=dict)

    def is_empty(self) -> bool:
        return (self.show is None and self.column_order is None
                and self.hidden_columns is None and self.sort_column is None
                and self.sort_order is None and not self.filters)


@dataclass(frozen=True)
class GraphViewSpec:
    """Saved Optimize scatter graph configuration (`[view.graph]`)."""

    x: str | None = None
    y: str | None = None
    color: str | None = None
    size: str | None = None
    symbol: str | None = None
    log_x: bool | None = None
    log_y: bool | None = None
    reverse_x: bool | None = None
    reverse_y: bool | None = None

    def is_empty(self) -> bool:
        return (self.x is None and self.y is None and self.color is None
                and self.size is None and self.symbol is None
                and self.log_x is None and self.log_y is None
                and self.reverse_x is None and self.reverse_y is None)


@dataclass(frozen=True)
class ViewSpec:
    """Saved GUI table and graph view configuration (`[view]`)."""

    table: TableViewSpec = field(default_factory=TableViewSpec)
    graph: GraphViewSpec = field(default_factory=GraphViewSpec)

    def is_empty(self) -> bool:
        return self.table.is_empty() and self.graph.is_empty()


@dataclass(frozen=True)
class Problem:
    name: str
    locked: dict
    free: dict
    weights: dict[str, float]
    max_tran_ns: float  # the locked limit, or the grid's starting value when free
    jobs: int | None = None
    seed_max: int = 64
    sigma: float | None = None  # N-sigma override; None uses the config's
    max_minutes: float | None = None
    provenance: Provenance | None = None
    sides: SideRoutes = field(default_factory=SideRoutes)
    search: str = "batch"
    explore_fraction: float = 0.1
    weight_changes: tuple[WeightChange, ...] = ()
    view: ViewSpec | None = None
    expression: str | None = None

    @property
    def final_weights(self) -> dict[str, float]:
        """The weights in force at the end: the last recorded change, if any."""
        if self.weight_changes:
            return dict(self.weight_changes[-1].weights)
        return dict(self.weights)

    @property
    def final_expression(self) -> str | None:
        """The cost expression in force at the end, or None if using weights."""
        if self.weight_changes:
            return self.weight_changes[-1].expression
        return self.expression

    @property
    def free_knobs(self) -> tuple[str, ...]:
        return tuple(k for k in KNOBS if k in self.free)

    @property
    def limit_is_free(self) -> bool:
        return "max_tran_ns" in self.free

    def rules(self, cfg) -> dict[str, str]:
        """The effective below and above layer rules, still unresolved.

        An explicit lock wins over the config's raw default. Keeping the rule
        (rather than a layer resolved against today's layer) is what lets it
        follow every candidate layer the search tries. The scales travel with
        them: a candidate on a layer without a plane holds no scale for it."""
        rules = {knob: self.locked.get(knob, getattr(cfg, knob))
                 for knob in ("below_layer", "above_layer")}
        for knob in PLANE_SCALES:
            rules[knob] = self.locked.get(knob, getattr(cfg, knob).default)
        return rules

    def base_route(self, cfg, catalog, stack) -> RouteInputs:
        route = default_route(cfg, catalog, stack)
        route = replace(route, **{k: v for k, v in self.locked.items()
                                  if k != "max_tran_ns"})
        # default_route may already have resolved the config's below/above rule
        # against the config's layer; put the raw rule back before resolving it here.
        rules = self.rules(cfg)
        scales = {knob: rules.pop(knob) for knob in PLANE_SCALES}
        route = replace(route, **rules)
        route = replace(route, sides=self.sides)
        return replace(resolve_rules(route, stack), **scales)

    @property
    def fixed(self) -> dict:
        """The anchored geometry, which a search never moves."""
        return {k: v for k, v in self.locked.items() if k in FIXED_FIELDS}

    def grid(self, tech, knob: str) -> Grid:
        """`knob`'s ordered candidate values. Raises PlanError when the knob is
        not a knob, is not free, has an empty grid, or names a value the
        technology does not offer."""
        if knob not in KNOBS:
            raise PlanError(f"free.{knob}: unknown knob")
        if knob not in self.free:
            raise PlanError(f"{knob} is not free")
        grid = _grid(tech, knob, self.free[knob], f"free.{knob}")
        if knob == "layer":
            grid = self._layers_matching_neighbors(tech, grid)
        if not grid.values:
            raise PlanError(f"free.{knob}: the grid is empty")
        return grid

    def _layers_matching_neighbors(self, tech, grid: Grid) -> Grid:
        """Keep only layers whose resolved planes are offered and pair.

        Every rule is resolved per candidate layer, the way the route builder
        resolves it: `one_below`/`fox` clamp to FOX at the bottom,
        `one_above`/`none` to none at the top, and a concrete metal is used as
        is. A concrete below/above layer that cannot serve every freed layer is
        refused rather than silently dropping layers from the search. A layer
        survives only when its resolved below and above are both among the
        layer's choices and the backend models that pair, so a sparse backend
        drops the layers a relative rule would otherwise nominate."""
        stack = tech.stack
        rules = self.rules(tech.cfg)
        below_rule, above_rule = rules["below_layer"], rules["above_layer"]
        backend = getattr(tech, "wire_rc_backend", None)
        conflict = concrete_plane_error(grid.values, below_rule, above_rule,
                                        stack, backend)
        if conflict is not None:
            raise PlanError(conflict)
        kept, dropped = [], []
        for name in grid.values:
            below = resolve_below(stack, name, below_rule)
            above = resolve_above(stack, name, above_rule)
            belows = below_choices(stack, name, backend)
            aboves = above_choices(stack, name, backend)
            if below not in belows:
                dropped.append((name, _not_offered("below", below, name, belows,
                                                   backend)))
            elif above not in aboves:
                dropped.append((name, _not_offered("above", above, name, aboves,
                                                   backend)))
            elif not plane_pair_supported(stack, name, below, above, backend):
                dropped.append((name, plane_pair_error(stack, name, below, above,
                                                       backend)))
            else:
                kept.append((name, below, above))
        if (kept and backend is not None
                and not getattr(backend, "requires_tools", False)):
            # A layer whose every reachable geometry the backend refuses is
            # no more usable than one whose planes do not pair.
            usable = []
            for name, below, above in kept:
                geometries = list(self._rc_geometries(tech, name, below, above,
                                                      backend))
                refusals = rc_precheck(tech, geometries) if geometries else {}
                if geometries and len(refusals) == len(geometries):
                    dropped.append((name, next(iter(refusals.values()))))
                else:
                    usable.append(name)
            kept = [(name, None, None) for name in usable]
        if not kept:
            reasons = "; ".join(f"{name}: {why}" for name, why in dropped[:2])
            raise PlanError(
                f"free.layer: no layer matches below_layer {below_rule!r} and "
                f"above_layer {above_rule!r}: {reasons}")
        return Grid(tuple(name for name, _below, _above in kept), grid.quantum,
                    grid.rule)

    def _rc_geometries(self, tech, layer: str, below: str, above: str,
                       backend) -> Iterator[RcGeometry]:
        """Every distinct wire geometry a search on `layer` can ask the backend.

        Width, spacing and shielding are the knobs this codebase lets a search
        move; both densities are anchored, so their locked (or config-default)
        values are used. Densities still vary when the backend models them and
        the plane is a metal.
        """
        base = self.base_route(tech.cfg, tech.catalog, tech.stack)

        def values(knob: str) -> tuple:
            if knob in self.free:
                return self.grid(tech, knob).values
            return (self.locked.get(knob, getattr(base, knob)),)

        combos = itertools.product(values("width_factor"), values("spacing_factor"),
                                   values("shielded"), values("below_density"),
                                   values("above_density"))
        for width, spacing, shielded, below_density, above_density in combos:
            route = replace(base, layer=layer, below_layer=below, above_layer=above,
                            width_factor=width, spacing_factor=spacing,
                            shielded=shielded,
                            below_density=below_density, above_density=above_density)
            try:
                yield rc_geometry(tech.stack, route, backend)
            except RouteError:
                continue  # a width the LEF cannot track; validate_route skips it too


def resolve_rules(route: RouteInputs, stack) -> RouteInputs:
    """Resolve relative below/above layer rules against the route's layer.

    Relative rules follow every candidate layer across the full stack and clamp
    cleanly at the ends:
      below_layer   one_below (clamps to FOX at bottom layer), fox/FOX, or layer name
      above_layer   one_above (clamps to none at top layer), none, or layer name
    """
    names = stack.names()
    if route.layer not in names:
        raise RouteError(f"layer: unknown routing layer {route.layer!r}")
    below = resolve_below(stack, route.layer, route.below_layer)
    above = resolve_above(stack, route.layer, route.above_layer)
    return replace(route, below_layer=below, above_layer=above)


def _precheck_rc(problem: Problem, tech) -> None:
    """Warm the RC memo for every reachable geometry; refuse an all-dead problem.

    The free layer grid has already dropped layers whose every geometry is
    refused. A locked layer has no such escape hatch, so when nothing it can
    reach is usable the problem is refused with the first reasons.
    """
    backend = getattr(tech, "wire_rc_backend", None)
    if backend is None or getattr(backend, "requires_tools", False):
        return
    rules = problem.rules(tech.cfg)
    if "layer" in problem.free:
        layers = problem.grid(tech, "layer").values
    else:
        base = problem.base_route(tech.cfg, tech.catalog, tech.stack)
        layers = (base.layer,)
    reasons = []
    for layer in layers:
        below = resolve_below(tech.stack, layer, rules["below_layer"])
        above = resolve_above(tech.stack, layer, rules["above_layer"])
        geometries = list(problem._rc_geometries(tech, layer, below, above, backend))
        refusals = rc_precheck(tech, geometries)
        if geometries and len(refusals) == len(geometries):
            reasons.append((layer, next(iter(refusals.values()))))
    if len(reasons) == len(layers) and layers:
        shown = "; ".join(f"{layer}: {why}" for layer, why in reasons[:2])
        raise PlanError(f"no reachable geometry has usable wire RC: {shown}")


def _not_offered(side: str, value: str, layer: str, choices: tuple[str, ...],
                 backend) -> str:
    """Why `value` is not one of `layer`'s choices on one side."""
    word = "below" if side == "below" else "above"
    by = (f" by the {backend.name} backend"
          if backend is not None and backend.supports_over_under_planes() else "")
    return (f"{side}_layer: {value!r} is not offered {word} {layer}{by}; "
            f"choose one of {', '.join(choices)}")


def _values_quantum(values: tuple) -> float:
    nums = sorted(set(values))
    gaps = [b - a for a, b in itertools.pairwise(nums) if b > a]
    return min(gaps) if gaps else 0.0


def _limit_values(spec) -> tuple[float, ...]:
    """The limit grid's values. Its spec needs no Tech, so this works before a load."""
    if isinstance(spec, KnobRange):
        return spec.values("free.max_tran_ns")
    if spec == "all":
        raise PlanError('free.max_tran_ns: give a range or a list, not "all"')
    return tuple(spec)


def reference_limit(locked: dict, free: dict) -> float:
    """The single reference limit: a locked one, or the loosest in a free grid.

    The loosest limit is the reference because it is the one most likely to be
    feasible, and it costs the fewest stage-count probes. Every entry point that
    builds a Problem uses this rule, so a file and the GUI agree on what the
    reference row of a search is."""
    if "max_tran_ns" in locked:
        return locked["max_tran_ns"]
    values = _limit_values(free["max_tran_ns"])
    if not values:
        raise PlanError("free.max_tran_ns: the grid is empty")
    return max(values)


def _domain_check(tech, knob: str, value, where: str) -> None:
    """Refuse one explicitly named value the technology does not offer, naming
    the field and the offending value. Every value of a study passes through
    here before any layer rule is resolved against it."""
    cfg, catalog, stack = tech.cfg, tech.catalog, tech.stack
    if knob == "layer":
        if value not in stack.names():
            raise PlanError(f"{where}: unknown routing layer {value!r}")
        return
    if knob == "vth":
        if value not in catalog.vths():
            raise PlanError(f"{where}: unknown vth {value!r}, "
                            f"expected one of {catalog.vths()}")
        return
    if knob == "family":
        known = sorted({f for v in catalog.vths() for f in catalog.families(v)})
        if value not in known:
            raise PlanError(f"{where}: unknown family {value!r}, expected one of {known}")
        return
    if knob == "drive":
        known = sorted({d for v in catalog.vths() for f in catalog.families(v)
                        for d in catalog.drives(v, f)})
        if value not in known:
            raise PlanError(f"{where}: unknown drive {value!r}, expected one of {known}")
        return
    if knob in ("below_layer", "above_layer"):
        if knob == "below_layer":
            allowed = (*stack.names(), "FOX", "fox", "one_below")
            hint = "a layer, FOX or one_below"
        else:
            allowed = (*stack.names(), "none", "one_above")
            hint = "a layer, none or one_above"
        if value not in allowed:
            raise PlanError(f"{where}: {value!r} is not {hint}")
        backend = getattr(tech, "wire_rc_backend", None)
        if backend is not None and not backend.supports_over_under_planes():
            no_layer = ("FOX", "fox") if knob == "below_layer" else ("none",)
            if value not in no_layer:
                raise PlanError(
                    f"{where}: the {backend.name} backend models no metal layers "
                    f"above or below; use {no_layer[0]}")
        return
    if knob == "shielded":
        if not isinstance(value, bool):
            raise PlanError(f"{where}: must be true or false, got {value!r}")
        return
    if knob == "via_cuts":
        if value not in cfg.via_cut_choices:
            raise PlanError(f"{where}: {value} is not one of {list(cfg.via_cut_choices)}")
        return
    if knob == "decap_count":
        decap_max = getattr(cfg, "decap_count_max", 0)
        if not 0 <= value <= decap_max:
            raise PlanError(f"{where}: {value} lies outside [0, {decap_max}]")
        if value > 0 and not catalog.decaps:
            raise PlanError(f"{where}: no decap cells configured in [decap]")
        return
    if knob == "decap_cell":
        if value in ("", "auto", "no_preference"):
            return
        if value not in catalog.decaps:
            raise PlanError(
                f"{where}: unknown decap cell {value!r}, "
                f"expected one of {list(catalog.decap_names())}")
        return
    if knob == "max_tran_ns":
        if value <= 0:
            raise PlanError(f"{where}: must be above 0, got {value}")
        return
    rng = getattr(cfg, knob, None)
    if isinstance(rng, Range) and not (rng.min <= value <= rng.max):
        raise PlanError(f"{where}: {value} lies outside [{rng.min}, {rng.max}]")


def _explicit(tech, knob: str, spec, where: str) -> tuple:
    """The values a free categorical knob names, each one checked against the
    technology and deduplicated in the order the study named them. A range is
    refused: a categorical knob takes a list."""
    if isinstance(spec, KnobRange):
        raise PlanError(f"{where}: {knob} takes a list of values, not a range")
    values = tuple(dict.fromkeys(spec))
    for value in values:
        _domain_check(tech, knob, value, where)
    return values


def knob_choices(tech, knob: str) -> tuple:
    """Every value a categorical knob can take with this technology, in grid
    order: what "all" means for it."""
    if knob not in CATEGORICAL:
        raise PlanError(f"{knob}: not a categorical knob")
    return _grid(tech, knob, "all", f"free.{knob}").values


def _grid(tech, knob: str, spec, where: str) -> Grid:
    cfg, catalog, stack = tech.cfg, tech.catalog, tech.stack
    if knob in CATEGORICAL:
        if knob == "layer":
            return Grid(tuple(stack.names())) if spec == "all" \
                else Grid(_explicit(tech, knob, spec, where))
        if knob == "below_layer":
            supports = (getattr(tech, "wire_rc_backend", None) is None
                        or tech.wire_rc_backend.supports_over_under_planes())
            if spec == "all":
                return Grid(("FOX", "one_below") if supports else ("FOX",), rule=True)
            return Grid(_explicit(tech, knob, spec, where), rule=True)
        if knob == "above_layer":
            supports = (getattr(tech, "wire_rc_backend", None) is None
                        or tech.wire_rc_backend.supports_over_under_planes())
            if spec == "all":
                return (Grid(("none", "one_above"), rule=True) if supports
                        else Grid(("none",), rule=True))
            return Grid(_explicit(tech, knob, spec, where), rule=True)
        if knob == "vth":
            return Grid(tuple(catalog.vths())) if spec == "all" \
                else Grid(_explicit(tech, knob, spec, where))
        if knob == "family":
            return Grid(tuple(sorted({f for v in catalog.vths()
                                      for f in catalog.families(v)}))) if spec == "all" \
                else Grid(_explicit(tech, knob, spec, where))
        if knob == "drive":
            if spec == "all":
                return Grid(tuple(sorted({d for v in catalog.vths()
                                          for f in catalog.families(v)
                                          for d in catalog.drives(v, f)})))
            return Grid(_explicit(tech, knob, spec, where))
        if knob == "shielded":
            return Grid((False, True)) if spec == "all" \
                else Grid(_explicit(tech, knob, spec, where))
        if knob == "via_cuts":
            return Grid(tuple(cfg.via_cut_choices)) if spec == "all" \
                else Grid(_explicit(tech, knob, spec, where))
        raise PlanError(f"{where}: {knob} is not a knob")
    # numeric
    if spec == "all":
        if knob == "length_um":
            raise PlanError(f"{where}: give a range or a list, not \"all\"")
        if knob == "max_tran_ns":
            # Sweeps and the GUI bound limits to solve.max_tran_range_ns, but a
            # study's free domain is given explicitly rather than expanded here.
            raise PlanError(f"{where}: give a range or a list, not \"all\"")
        rng = getattr(cfg, knob)
        return Grid(KnobRange(rng.min, rng.max, rng.step).values(where), rng.step)
    if isinstance(spec, KnobRange):
        values = spec.values(where)
    else:
        # A list is a set of candidates, so it is ordered and deduplicated here:
        # every step and quantum below assumes an ascending grid.
        values = tuple(sorted(set(spec)))
    for value in values:
        _domain_check(tech, knob, value, where)
    return Grid(values, spec.step if isinstance(spec, KnobRange)
                else _values_quantum(values))


# -- typed values from text ------------------------------------------------------

_BOOL_WORDS = {"true": True, "false": False, "1": True, "0": False, "yes": True, "no": False}
_FIELD_KINDS = {f.name: f.type for f in fields(RouteInputs) if f.name in ROUTE_SCALAR_FIELDS}


def parse_number(text: str, where: str, number=float) -> float:
    """One finite number from `text`, named by `where` in any complaint.

    `number` is the caller's reader, so the GUI can pass a locale-aware one while
    the command line keeps the built-in `float`."""
    try:
        value = float(number(text.strip()))
    except (TypeError, ValueError):
        raise PlanError(f"{where}: {text!r} is not a number") from None
    if not math.isfinite(value):
        raise PlanError(f"{where}: {text!r} is not a finite number")
    return value


def parse_value(name: str, text: str, *, where: str | None = None, number=float):
    """One typed value for a knob or an anchored field, from the text a user typed."""
    where = where or name
    text = text.strip()
    if not text:
        raise PlanError(f"{where}: a value is required")
    if name == "max_tran_ns":
        value = parse_number(text, where, number)
        if value <= 0:
            raise PlanError(f"{where}: must be above 0, got {value}")
        return value
    kind = _FIELD_KINDS.get(name)
    if kind is None:
        raise PlanError(f"{where}: unknown field")
    if kind in (bool, "bool"):
        try:
            return _BOOL_WORDS[text.lower()]
        except KeyError:
            raise PlanError(f"{where}: {text!r} is not true or false") from None
    if kind in (int, "int"):
        try:
            return int(text)
        except ValueError:
            raise PlanError(f"{where}: {text!r} is not an integer") from None
    if kind in (float, "float"):
        return parse_number(text, where, number)
    return text


def _entries(text: str, where: str) -> list[tuple[str, bool]]:
    """The entries of a cell, each with whether it was written in double quotes.

    A comma always ends an entry, so a stray comma leaves an empty slot to
    report; blanks only end an entry that has something in it. A quoted entry is
    one literal value whatever it contains, which is what lets a value that
    holds a comma or a colon survive the cell."""
    out: list[tuple[str, bool]] = []
    buf: list[str] = []
    quoted = in_quotes = escaped = after_comma = False

    def push() -> None:
        nonlocal buf, quoted
        out.append(("".join(buf), quoted))
        buf, quoted = [], False

    for ch in text:
        if in_quotes:
            if escaped:
                buf.append(ch)
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_quotes = False
            else:
                buf.append(ch)
            continue
        if ch == '"':
            in_quotes, quoted, after_comma = True, True, False
            continue
        if ch == ",":
            if buf or quoted or after_comma or not out:
                push()
            after_comma = True
            continue
        if ch in " \t":
            if buf or quoted:
                push()
            continue
        buf.append(ch)
        after_comma = False
    if in_quotes:
        raise PlanError(f"{where}: unbalanced quote in {text!r}")
    if buf or quoted or after_comma:
        push()
    return out


def _check_range(low: float, high: float, step: float, where: str) -> None:
    if not (low < high) or step <= 0:
        raise PlanError(f"{where}: need min < max and step > 0")
    if _range_steps(low, high, step, where) < 1:
        # A step wider than the span keeps one value, which is what a three-value
        # list written with colons silently becomes. Refuse it instead. A step
        # that equals the span is exactly one step, endpoints included.
        raise PlanError(f"{where}: {low}:{high}:{step} has a step wider than its span, "
                        f"so it is not a range; separate the values of a list with commas")


def parse_free_spec(name: str, text: str, *, where: str | None = None, number=float):
    """A knob's free grid from text: "all", a comma list, or `min:max:step`.

    A range is written with colons, so a list of exactly three values stays a
    list instead of being read back as a range; a colon form that could only be
    a list is refused rather than read as a degenerate range. A value that holds
    a comma or a colon is written in double quotes."""
    where = where or name
    text = text.strip()
    if text.lower() == "all":
        return "all"
    entries = _entries(text, where)
    for piece, was_quoted in entries:
        if not was_quoted and ":" in piece:
            if name in CATEGORICAL:
                raise PlanError(f"{where}: {piece!r} looks like a range; "
                                f"{name} takes a list of values")
            if len(entries) > 1:
                raise PlanError(f"{where}: {piece!r} mixes a range into a list; "
                                f"separate list values with commas")
    if name in CATEGORICAL:
        if not entries:
            raise PlanError(f"{where}: give a list of values or all")
        if not all(piece for piece, _ in entries):
            raise PlanError(f"{where}: empty entry in {text!r}")
        return tuple(parse_value(name, piece, where=where, number=number)
                     for piece, _ in entries)
    if len(entries) == 1 and not entries[0][1] and ":" in entries[0][0]:
        pieces = [p.strip() for p in entries[0][0].split(":")]
        if len(pieces) != 3:
            raise PlanError(f"{where}: a range is min:max:step, got {text!r}")
        low, high, step = (parse_number(p, where, number) for p in pieces)
        _check_range(low, high, step, where)
        return KnobRange(low, high, step)
    if not entries:
        raise PlanError(f"{where}: give a range, a list, or all")
    if not all(piece for piece, _ in entries):
        raise PlanError(f"{where}: empty entry in {text!r}")
    return tuple(parse_number(piece, where, number) for piece, _ in entries)


def format_value(value) -> str:
    """The text for a typed value, keeping every digit a float carries."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        return repr(value)
    return str(value)


def _entry_text(value) -> str:
    """One list entry, quoted when the cell would otherwise split or re-read it."""
    text = format_value(value)
    if isinstance(value, str) and (not text or text != text.strip()
                                   or any(c in text for c in ',":\\ \t')):
        return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return text


def format_spec(spec) -> str:
    """The text for a free grid, in the shape `parse_free_spec` reads back."""
    if spec == "all":
        return "all"
    if isinstance(spec, KnobRange):
        return ":".join(format_value(v) for v in (spec.min, spec.max, spec.step))
    return ", ".join(_entry_text(v) for v in spec)


# -- reading and writing ----------------------------------------------------------

def _table(doc: dict, name: str) -> dict:
    value = doc.get(name, {})
    if not isinstance(value, dict):
        raise PlanError(f"{name} must be a table")
    return value


def _only(table: dict, allowed: tuple[str, ...], prefix: str) -> None:
    for key in table:
        if key not in allowed:
            raise PlanError(f"unknown key {prefix}.{key}")


def _number(value, where: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise PlanError(f"{where} must be a number")
    try:
        value = float(value)
    except OverflowError:
        raise PlanError(f"{where} must be finite") from None
    if not math.isfinite(value):
        raise PlanError(f"{where} must be finite")
    return value


def _check_weights(weights: dict[str, float]) -> None:
    values = [_number(w, f"objective.{metric}") for metric, w in weights.items()]
    if any(w < 0 for w in values) or not any(values):
        raise PlanError("objective: weights must be at least 0 and not all 0")
    if not math.isfinite(sum(values)):
        raise PlanError("objective: the sum of the weights must be finite")


def _typed(name: str, value, where: str):
    if name == "max_tran_ns":
        v = _number(value, where)
        if v <= 0:
            raise PlanError(f"{where} must be above 0")
        return v
    kind = {f.name: f.type for f in fields(RouteInputs)}[name]
    if kind in (bool, "bool"):
        if not isinstance(value, bool):
            raise PlanError(f"{where} must be true or false")
        return value
    if kind in (int, "int"):
        if isinstance(value, bool) or not isinstance(value, int):
            raise PlanError(f"{where} must be an integer")
        return value
    if kind in (float, "float"):
        return _number(value, where)
    if not isinstance(value, str):
        raise PlanError(f"{where} must be a string")
    return value


def _free_spec(name: str, value, where: str):
    if value == "all":
        if name == "length_um":
            raise PlanError(f"{where}: give a range or a list, not \"all\"")
        return "all"
    if isinstance(value, list):
        if not value:
            raise PlanError(f"{where} must not be empty")
        return tuple(_typed(name, v, where) for v in value)
    if isinstance(value, dict):
        if name in CATEGORICAL:
            raise PlanError(f"{where}: {name} takes a list of values, not a range")
        _only(value, ("min", "max", "step"), where)
        for key in ("min", "max", "step"):
            if key not in value:
                raise PlanError(f"{where}.{key} is required")
        rng = KnobRange(_number(value["min"], f"{where}.min"),
                        _number(value["max"], f"{where}.max"),
                        _number(value["step"], f"{where}.step"))
        _check_range(rng.min, rng.max, rng.step, where)
        return rng
    raise PlanError(f"{where} must be \"all\", a list, or a {{min, max, step}} table")


def load_problem(path: Path) -> Problem:
    """Parse and validate the file's shape. `check_problem` validates it against a Tech."""
    path = Path(path)
    try:
        doc = tomllib.loads(path.read_text(encoding="utf-8"))
    except UnicodeDecodeError:
        raise PlanError(f"{path}: optimizer problem must be UTF-8") from None
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise PlanError(f"{path}: {e}") from None
    return parse_problem(doc, path)


def parse_problem(doc: dict, path: Path | None = None) -> Problem:
    """Parse and validate a decoded TOML optimizer problem table."""
    if "constraints" in doc:
        raise PlanError(
            "the [constraints] table was removed; energy and area caps are no longer "
            "supported")
    for key in doc:
        if key not in ("optimize", "objective", "lock", "free", "search", "provenance",
                       "sides", "view"):
            raise PlanError(f"unknown table {key!r}")

    opt = _table(doc, "optimize")
    _only(opt, ("name", "budget_sims", "jobs", "sigma", "max_minutes",
                "tol", "restarts", "search", "explore_fraction",
                "weight_changes"), "optimize")
    warn_obsolete_study_keys("optimize", doc, path)
    name = opt.get("name", "optimize")
    if not isinstance(name, str) or not name:
        raise PlanError("optimize.name must be a non-empty string")
    jobs = opt.get("jobs")
    if jobs is not None and (isinstance(jobs, bool) or not isinstance(jobs, int) or jobs < 1):
        raise PlanError("optimize.jobs must be an integer of at least 1")
    sigma = opt.get("sigma")
    if sigma is not None:
        if (isinstance(sigma, bool) or not isinstance(sigma, (int, float))
                or not math.isfinite(sigma) or sigma < 0):
            raise PlanError("optimize.sigma must be a finite number at least 0")
        sigma = float(sigma)
    max_minutes = opt.get("max_minutes")
    if max_minutes is not None:
        max_minutes = _number(max_minutes, "optimize.max_minutes")
        if max_minutes <= 0:
            raise PlanError("optimize.max_minutes must be above 0")
    search_mode = opt.get("search", "batch")
    if not isinstance(search_mode, str) or search_mode not in SEARCH_MODES:
        raise PlanError('optimize.search must be "pattern" or "batch"')
    explore_fraction = _number(opt.get("explore_fraction", 0.1),
                               "optimize.explore_fraction")
    if not 0.0 <= explore_fraction <= 1.0:
        raise PlanError("optimize.explore_fraction must be in [0, 1]")
    weight_changes = _parse_weight_changes(opt.get("weight_changes", []))

    obj = _table(doc, "objective")
    expression: str | None = None
    if "expression" in obj:
        from longhaul.cost_expr import compile_expression

        extra = sorted(set(obj) - {"expression"})
        if extra:
            raise PlanError(
                "objective: specify either weights or expression, not both "
                f"(unexpected: {', '.join(extra)})")
        expression = compile_expression(obj["expression"]).source
        weights = {m: 0.0 for m in METRICS}
    else:
        _only(obj, METRICS, "objective")
        weights = {m: _number(obj.get(m, 0.0), f"objective.{m}") for m in METRICS}
        _check_weights(weights)

    lock = _table(doc, "lock")
    if "cap_multiplier" in lock:
        raise PlanError(
            "lock.cap_multiplier was removed in 0.10.0: coupling is never scaled; "
            "use below_scale and above_scale for the layers below and above")
    if "ground_plane" in lock:
        raise PlanError("lock.ground_plane was renamed lock.below_layer")
    if "over_layer" in lock:
        raise PlanError("lock.over_layer was renamed lock.above_layer")
    _only(lock, (*LOCKABLE, *_LEGACY_LOCK_KEYS), "lock")
    locked = {k: _typed(k, v, f"lock.{k}") for k, v in lock.items()
              if k not in _LEGACY_LOCK_KEYS}

    free = _table(doc, "free")
    if "cap_multiplier" in free:
        raise PlanError(
            "free.cap_multiplier was removed in 0.10.0: coupling is never scaled; "
            "use below_scale and above_scale for the layers below and above")
    if "ground_plane" in free:
        raise PlanError("free.ground_plane was renamed below_layer (and is always locked)")
    if "over_layer" in free:
        raise PlanError("free.over_layer was renamed above_layer (and is always locked)")
    for density_knob in ("below_density", "above_density"):
        if density_knob in free:
            raise PlanError(
                f"free.{density_knob}: density is always locked; lower metal density "
                "monotonically lowers capacitance")
    for scale_knob in ("below_scale", "above_scale"):
        if scale_knob in free:
            raise PlanError(
                f"free.{scale_knob}: a larger scale is always more capacitance")
    if "vdd_boost_pct" in free:
        raise PlanError(
            "free.vdd_boost_pct: supply voltage is always locked; it is part "
            "of the problem statement, not a search knob")
    for decap_knob in ("decap_cell", "decap_count", "decap_pin_ohms"):
        if decap_knob in free:
            raise PlanError(
                f"free.{decap_knob}: decap selection is always locked; it is part "
                "of the problem statement, not a search knob")
    _only(free, KNOBS, "free")
    both = sorted(set(lock) & set(free))
    if both:
        raise PlanError(f"{both[0]} is in both lock and free")
    free_specs = {k: _free_spec(k, v, f"free.{k}") for k, v in free.items()}
    # The transition limit is always a knob: either locked or searched, never absent.
    if "max_tran_ns" not in locked and "max_tran_ns" not in free_specs:
        raise PlanError("max_tran_ns must be in lock or in free")

    search = _table(doc, "search")
    _only(search, (*_SEARCH_KEYS, *_LEGACY_SEARCH_KEYS), "search")
    seed_max = search.get("seed_max", 64)
    if isinstance(seed_max, bool) or not isinstance(seed_max, int) or seed_max < 1:
        raise PlanError("search.seed_max must be an integer of at least 1")

    prov = doc.get("provenance")
    provenance = None
    if prov is not None:
        if not isinstance(prov, dict):
            raise PlanError("provenance must be a table")
        _only(prov, ("config", "version", "settings", "candidates"), "provenance")
        for key in ("config", "version"):
            if key in prov and not isinstance(prov[key], str):
                raise PlanError(f"provenance.{key} must be a string")
        candidates = prov.get("candidates", 0)
        if isinstance(candidates, bool) or not isinstance(candidates, int) or candidates < 0:
            raise PlanError("provenance.candidates must be an integer of at least 0")
        settings = prov.get("settings", {})
        if not isinstance(settings, dict):
            raise PlanError("provenance.settings must be a table")
        for key, value in settings.items():
            if isinstance(value, (dict, list)):
                raise PlanError(f"provenance.settings.{key} must be a string, "
                                f"a number or a boolean")
        provenance = Provenance(
            config=prov.get("config", ""), version=prov.get("version", ""),
            settings={str(k): str(v) for k, v in settings.items()},
            candidates=candidates)

    parsed_sides = parse_sides(doc.get("sides"))
    warning = legacy_sides_warning(
        parsed_sides, remedy=study_remedy("optimize", path, "rewrite it"))
    if warning is not None:
        logger("sides").warning("%s", warning)
    if parsed_sides.shielded:
        if "shielded" in free_specs:
            raise PlanError(
                "free.shielded conflicts with old [sides] left/right both "
                "mode = \"shield\" (shielded = true)")
        if locked.get("shielded") is False:
            raise PlanError(
                "lock.shielded = false conflicts with old [sides] left/right "
                "both mode = \"shield\" (shielded = true)")
        locked["shielded"] = True
    view = _parse_view(doc.get("view"))
    # A locked limit is the single limit; a free one starts at the loosest in its
    # grid, and every candidate carries its own.
    return Problem(name=name, locked=locked, free=free_specs, weights=weights,
                   max_tran_ns=reference_limit(locked, free_specs), jobs=jobs,
                   seed_max=seed_max, sigma=sigma, max_minutes=max_minutes,
                   provenance=provenance, sides=parsed_sides.sides,
                   search=search_mode, explore_fraction=explore_fraction,
                   weight_changes=weight_changes, view=view,
                   expression=expression)


def _parse_str_list(raw, where: str) -> tuple[str, ...]:
    if not isinstance(raw, list) or not all(isinstance(v, str) and v for v in raw):
        raise PlanError(f"{where} must be a list of non-empty strings")
    return tuple(raw)


def _parse_view(raw) -> ViewSpec | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise PlanError("view must be a table")
    _only(raw, ("table", "graph"), "view")

    raw_table = raw.get("table")
    table_spec = TableViewSpec()
    if raw_table is not None:
        if not isinstance(raw_table, dict):
            raise PlanError("view.table must be a table")
        _only(raw_table, ("show", "column_order", "hidden_columns",
                          "sort_column", "sort_order", "filters"), "view.table")
        show = raw_table.get("show")
        if show is not None and (not isinstance(show, str) or not show):
            raise PlanError("view.table.show must be a non-empty string")
        column_order = (
            _parse_str_list(raw_table["column_order"], "view.table.column_order")
            if "column_order" in raw_table else None
        )
        hidden_columns = (
            _parse_str_list(raw_table["hidden_columns"], "view.table.hidden_columns")
            if "hidden_columns" in raw_table else None
        )
        sort_column = raw_table.get("sort_column")
        if sort_column is not None and (not isinstance(sort_column, str) or not sort_column):
            raise PlanError("view.table.sort_column must be a non-empty string")
        sort_order = raw_table.get("sort_order")
        if sort_order is not None and sort_order not in ("asc", "desc"):
            raise PlanError('view.table.sort_order must be "asc" or "desc"')
        filters: dict[str, TableFilterSpec] = {}
        raw_filters = raw_table.get("filters")
        if raw_filters is not None:
            if not isinstance(raw_filters, dict):
                raise PlanError("view.table.filters must be a table")
            for header, raw_f in raw_filters.items():
                where = f"view.table.filters.{header}"
                if not isinstance(raw_f, dict):
                    raise PlanError(f"{where} must be a table")
                kind = raw_f.get("kind")
                if kind == "excluded":
                    _only(raw_f, ("kind", "values"), where)
                    vals = raw_f.get("values", [])
                    if not isinstance(vals, list) or not all(isinstance(v, str) for v in vals):
                        raise PlanError(f"{where}.values must be a list of strings")
                    filters[str(header)] = TableFilterSpec(kind="excluded", values=tuple(vals))
                elif kind == "range":
                    _only(raw_f, ("kind", "lo", "hi", "keep_missing"), where)
                    lo = _number(raw_f["lo"], f"{where}.lo") if "lo" in raw_f else None
                    hi = _number(raw_f["hi"], f"{where}.hi") if "hi" in raw_f else None
                    keep_missing = raw_f.get("keep_missing", False)
                    if not isinstance(keep_missing, bool):
                        raise PlanError(f"{where}.keep_missing must be a boolean")
                    filters[str(header)] = TableFilterSpec(
                        kind="range", lo=lo, hi=hi, keep_missing=keep_missing)
                else:
                    raise PlanError(f'{where}.kind must be "excluded" or "range"')
        table_spec = TableViewSpec(
            show=show,
            column_order=column_order,
            hidden_columns=hidden_columns,
            sort_column=sort_column,
            sort_order=sort_order,
            filters=filters,
        )

    raw_graph = raw.get("graph")
    graph_spec = GraphViewSpec()
    if raw_graph is not None:
        if not isinstance(raw_graph, dict):
            raise PlanError("view.graph must be a table")
        _only(raw_graph, ("x", "y", "color", "size", "symbol",
                          "log_x", "log_y", "reverse_x", "reverse_y"), "view.graph")
        graph_strs: dict[str, str | None] = {}
        for key in ("x", "y", "color", "size", "symbol"):
            val = raw_graph.get(key)
            if val is not None and not isinstance(val, str):
                raise PlanError(f"view.graph.{key} must be a string")
            graph_strs[key] = val
        graph_bools: dict[str, bool | None] = {}
        for key in ("log_x", "log_y", "reverse_x", "reverse_y"):
            val = raw_graph.get(key)
            if val is not None and not isinstance(val, bool):
                raise PlanError(f"view.graph.{key} must be a boolean")
            graph_bools[key] = val
        graph_spec = GraphViewSpec(
            x=graph_strs["x"],
            y=graph_strs["y"],
            color=graph_strs["color"],
            size=graph_strs["size"],
            symbol=graph_strs["symbol"],
            log_x=graph_bools["log_x"],
            log_y=graph_bools["log_y"],
            reverse_x=graph_bools["reverse_x"],
            reverse_y=graph_bools["reverse_y"],
        )

    spec = ViewSpec(table=table_spec, graph=graph_spec)
    return None if spec.is_empty() else spec


def _parse_weight_changes(raw) -> tuple[WeightChange, ...]:
    if not isinstance(raw, list):
        raise PlanError("optimize.weight_changes must be an array of tables")
    out: list[WeightChange] = []
    previous = -1
    for index, item in enumerate(raw):
        where = f"optimize.weight_changes[{index}]"
        if not isinstance(item, dict):
            raise PlanError(f"{where} must be a table")
        _only(item, ("after_points", "weights", "expression"), where)
        if "after_points" not in item:
            raise PlanError(f"{where} requires after_points")
        has_weights = "weights" in item
        has_expr = "expression" in item
        if has_weights == has_expr:
            raise PlanError(
                f"{where} requires exactly one of weights or expression")
        after_points = item["after_points"]
        if (isinstance(after_points, bool)
                or not isinstance(after_points, int) or after_points < 0):
            raise PlanError(f"{where}.after_points must be a non-negative integer")
        if after_points < previous:
            raise PlanError(f"{where}.after_points must be in launch order")
        previous = after_points
        if has_expr:
            from longhaul.cost_expr import compile_expression

            compiled = compile_expression(item["expression"])
            out.append(WeightChange(
                after_points=after_points,
                weights={m: 0.0 for m in METRICS},
                expression=compiled.source,
            ))
            continue
        raw_weights = item["weights"]
        if not isinstance(raw_weights, dict):
            raise PlanError(f"{where}.weights must be a table")
        _only(raw_weights, METRICS, f"{where}.weights")
        weights = {m: _number(raw_weights.get(m, 0.0),
                              f"{where}.weights.{m}") for m in METRICS}
        _check_weights(weights)
        out.append(WeightChange(after_points=after_points, weights=weights))
    return tuple(out)


# Which free knob can change the outcome of a route error, by the field the error
# names. A combination a free knob could avoid is a candidate-level skip.
_ROUTE_FIELD_KNOBS = {"family": ("vth",), "drive": ("vth", "family"),
                      "below_layer": ("layer",), "above_layer": ("layer",),
                      "predriver": ("vth",)}


def check_problem(problem: Problem, tech) -> None:
    """Validate every value the study names against the technology, and the base
    route against the stack.

    A combination of individually valid values that only some free values can
    serve is not a bad study: the search skips those candidates."""
    if problem.expression is not None:
        from longhaul.cost_expr import compile_expression

        compile_expression(problem.expression)
    else:
        _check_weights(problem.weights)
    if problem.search not in SEARCH_MODES:
        raise PlanError('optimize.search must be "pattern" or "batch"')
    if (isinstance(problem.explore_fraction, bool)
            or not isinstance(problem.explore_fraction, (int, float))
            or not math.isfinite(problem.explore_fraction)
            or not 0.0 <= problem.explore_fraction <= 1.0):
        raise PlanError("optimize.explore_fraction must be a number in [0, 1]")
    if problem.sigma is not None and not (
            math.isfinite(problem.sigma) and problem.sigma >= 0):
        raise PlanError("optimize.sigma must be a finite number at least 0")
    previous_points = -1
    for index, change in enumerate(problem.weight_changes):
        where = f"optimize.weight_changes[{index}]"
        if (isinstance(change.after_points, bool)
                or not isinstance(change.after_points, int)
                or change.after_points < 0):
            raise PlanError(f"{where}.after_points must be a non-negative integer")
        if change.after_points < previous_points:
            raise PlanError(f"{where}.after_points must be in launch order")
        previous_points = change.after_points
        if change.expression is not None:
            from longhaul.cost_expr import compile_expression

            compile_expression(change.expression)
        else:
            if set(change.weights) - set(METRICS):
                raise PlanError(f"{where}.weights has an unknown metric")
            normalized = {m: _number(change.weights.get(m, 0.0),
                                     f"{where}.weights.{m}") for m in METRICS}
            _check_weights(normalized)
    if problem.max_minutes is not None and not (
            math.isfinite(problem.max_minutes) and problem.max_minutes > 0):
        raise PlanError("optimize.max_minutes must be above 0")
    for name, value in problem.locked.items():
        _domain_check(tech, name, value, f"lock.{name}")
    for knob in problem.free:
        problem.grid(tech, knob)
    _precheck_rc(problem, tech)
    try:
        validate_route(tech.cfg, tech.catalog, tech.stack,
                       problem.base_route(tech.cfg, tech.catalog, tech.stack),
                       wire_rc_backend=getattr(tech, "wire_rc_backend", None))
    except RouteError as e:
        field = str(e).split(":", 1)[0].strip()
        if field not in problem.free and not any(
                knob in problem.free for knob in _ROUTE_FIELD_KNOBS.get(field, ())):
            raise


# -- writing ---------------------------------------------------------------------

def _toml_string(value: str) -> str:
    """A TOML basic string, escaped so any text survives the file unchanged."""
    out = []
    for ch in value:
        if ch in '\\"':
            out.append("\\" + ch)
        elif ch in "\n\r\t":
            out.append({"\n": "\\n", "\r": "\\r", "\t": "\\t"}[ch])
        elif ord(ch) < 0x20 or ord(ch) == 0x7F:
            out.append(f"\\u{ord(ch):04X}")
        else:
            out.append(ch)
    return '"' + "".join(out) + '"'


def _toml_value(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return _toml_string(value)
    if isinstance(value, float):
        return repr(value)
    if isinstance(value, int):
        return str(value)
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_toml_value(v) for v in value) + "]"
    raise TypeError(f"cannot write {value!r}")


def _free_value(spec) -> str:
    if spec == "all":
        return '"all"'
    if isinstance(spec, KnobRange):
        return (f"{{ min = {_toml_value(spec.min)}, max = {_toml_value(spec.max)}, "
                f"step = {_toml_value(spec.step)} }}")
    return _toml_value(spec)


def dump_problem(problem: Problem) -> str:
    lines = ["[optimize]", f"name = {_toml_value(problem.name)}",
             f"search = {_toml_value(problem.search)}",
             f"explore_fraction = {_toml_value(problem.explore_fraction)}"]
    if problem.jobs is not None:
        lines.append(f"jobs = {problem.jobs}")
    if problem.sigma is not None:
        lines.append(f"sigma = {_toml_value(problem.sigma)}")
    if problem.max_minutes is not None:
        lines.append(f"max_minutes = {_toml_value(problem.max_minutes)}")
    lines += ["", "[objective]"]
    if problem.expression is not None:
        lines.append(f"expression = {_toml_value(problem.expression)}")
    else:
        lines += [f"{m} = {_toml_value(problem.weights.get(m, 0.0))}" for m in METRICS]
    lines += ["", "[lock]"]
    lines += [f"{k} = {_toml_value(v)}" for k, v in problem.locked.items()]
    lines += ["", "[free]"]
    if problem.free:
        lines += [f"{k} = {_free_value(v)}" for k, v in problem.free.items()]
    lines += ["", "[search]",
              f"seed_max = {problem.seed_max}"]
    for change in problem.weight_changes:
        lines += ["", "[[optimize.weight_changes]]",
                  f"after_points = {change.after_points}"]
        if change.expression is not None:
            lines.append(f"expression = {_toml_value(change.expression)}")
        else:
            weight_text = ", ".join(
                f"{m} = {_toml_value(change.weights.get(m, 0.0))}" for m in METRICS)
            lines.append(f"weights = {{ {weight_text} }}")
    lines += ["", *dump_sides_table(problem.sides).splitlines()]
    if problem.view is not None and not problem.view.is_empty():
        table = problem.view.table
        if not table.is_empty():
            lines += ["", "[view.table]"]
            if table.show is not None:
                lines.append(f"show = {_toml_value(table.show)}")
            if table.sort_column is not None:
                lines.append(f"sort_column = {_toml_value(table.sort_column)}")
            if table.sort_order is not None:
                lines.append(f"sort_order = {_toml_value(table.sort_order)}")
            if table.column_order is not None:
                lines.append(f"column_order = {_toml_value(list(table.column_order))}")
            if table.hidden_columns is not None:
                lines.append(f"hidden_columns = {_toml_value(list(table.hidden_columns))}")
            for header, flt in sorted(table.filters.items()):
                lines += ["", f"[view.table.filters.{_toml_string(header)}]",
                          f"kind = {_toml_value(flt.kind)}"]
                if flt.kind == "excluded":
                    lines.append(f"values = {_toml_value(list(flt.values))}")
                else:
                    if flt.lo is not None:
                        lines.append(f"lo = {_toml_value(flt.lo)}")
                    if flt.hi is not None:
                        lines.append(f"hi = {_toml_value(flt.hi)}")
                    lines.append(f"keep_missing = {_toml_value(flt.keep_missing)}")
        graph = problem.view.graph
        if not graph.is_empty():
            lines += ["", "[view.graph]"]
            for key in ("x", "y", "color", "size", "symbol",
                        "log_x", "log_y", "reverse_x", "reverse_y"):
                val = getattr(graph, key)
                if val is not None:
                    lines.append(f"{key} = {_toml_value(val)}")
    if problem.provenance is not None:
        prov = problem.provenance
        lines += ["", "[provenance]",
                  f"config = {_toml_value(prov.config)}",
                  f"version = {_toml_value(prov.version)}",
                  f"candidates = {prov.candidates}",
                  "", "[provenance.settings]"]
        lines += [f"{k} = {_toml_value(v)}" for k, v in sorted(prov.settings.items())]
    return "\n".join(lines) + "\n"
