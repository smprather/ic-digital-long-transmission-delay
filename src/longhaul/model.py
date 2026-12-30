"""Route inputs and the wire and via electrical model."""

import math
import threading
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, fields, replace
from typing import Any

from longhaul import grid
from longhaul.catalog import Catalog, Cell
from longhaul.config import Config
from longhaul.errors import ConfigError, RouteError
from longhaul.liberty import Pvt, Thresholds
from longhaul.magic_cap import CapGeometry, CapPerUm
from longhaul.magic_rules import MagicRules
from longhaul.sides import SideRoutes, validate_sides
from longhaul.techlef import LayerStack
from longhaul.wire_rc import RCPerUm, layer_track_dims, magic_via_cut_ohm


@dataclass(frozen=True)
class RouteInputs:
    vth: str
    family: str
    drive: int
    length_um: float
    layer: str
    below_layer: str
    above_layer: str
    width_factor: float
    spacing_factor: float
    via_cuts: int
    supply_pin_ohms: float
    end_load: bool = True
    below_density: float = 0.3
    above_density: float = 0.3
    below_scale: float = 1.0
    above_scale: float = 1.0
    vdd_boost_pct: float = 0.0
    decap_cell: str = ""
    decap_count: int = 0
    decap_pin_ohms: float = 0.0
    decap_neighbors: bool = False
    shielded: bool = False
    predriver: str = ""
    sides: SideRoutes = field(default_factory=SideRoutes)

    def __post_init__(self) -> None:
        # The end load is always enabled; keep the field only for older callers.
        object.__setattr__(self, "end_load", True)
        if self.below_layer in ("FOX", "fox"):
            object.__setattr__(self, "below_scale", 1.0)
        if self.above_layer == "none":
            object.__setattr__(self, "above_scale", 1.0)
        if self.shielded:
            # A shielded bus ignores the neighbor-switching settings; keep only
            # the period, which sets the victim's cycle windows.
            object.__setattr__(self, "sides",
                               SideRoutes(period_ns=self.sides.period_ns))
        else:
            object.__setattr__(self, "sides", self.sides.effective())


# Every scalar route field, for the derived field lists (knobs, columns, --set
# keys) that must not treat the nested side-routes value as a scalar.
ROUTE_SCALAR_FIELDS: tuple[str, ...] = tuple(
    f.name for f in fields(RouteInputs) if f.name not in ("sides", "end_load"))


@dataclass(frozen=True)
class WireModel:
    width_um: float
    spacing_um: float
    cuts: int
    r_ohm_per_um: float
    c_f_per_um: float
    c_ground_f_per_um: float
    c_couple_f_per_um: float
    cap: CapPerUm | None  # None when using wire RC backend
    via_up_ohm: float
    via_down_ohm: float
    via_down_end_ohm: float
    c_below_f_per_um: float | None = None
    c_above_f_per_um: float | None = None
    c_sub_f_per_um: float | None = None
    below_scale: float = 1.0
    above_scale: float = 1.0
    c_ground_raw_f_per_um: float = 0.0
    neighbor_width_um: float = 0.0
    neighbor_r_ohm_per_um: float | None = None


@dataclass(frozen=True)
class EndSpec:
    """What sits at point B: nothing, the end-load cell, or a restorer cell."""

    kind: str  # "open", "end_load" or "restorer"
    cell: Cell | None = None
    fanout: int = 1  # restorer load copies (expanded as explicit parallel instances)


@dataclass(frozen=True)
class RouteFacts:
    """The electrical facts the output registry needs, gathered where they are known."""

    vdd: float
    r_ohm_per_um: float
    c_f_per_um: float
    c_ground_f_per_um: float
    c_couple_f_per_um: float
    r_total_ohm: float
    c_total_f: float
    c_sw_f: float
    drive_ohms: float
    via_up_ohm: float
    via_down_end_ohm: float
    end_input_cap_f: float
    cell_name: str
    cell_width_um: float
    cell_height_um: float
    restorer_cell: str | None
    below_scale: float = 1.0
    above_scale: float = 1.0
    c_couple_raw_f_per_um: float = 0.0
    c_ground_raw_f_per_um: float = 0.0
    c_below_raw_f_per_um: float | None = None
    c_above_raw_f_per_um: float | None = None
    c_sub_raw_f_per_um: float | None = None
    via_down_ohm: float = 0.0
    n_stages: int = 0
    stage_input_cap_f: float = 0.0
    end_kind: str = ""
    temperature_c: float | None = None
    liberty_vdd: float | None = None
    decap_cell: str = ""
    decap_count: int = 0
    decap_pin_ohms: float = 0.0
    decap_neighbors: bool = False
    decap_area_um2: float = 0.0


def applied_vdd(liberty_voltage: float, vdd_boost_pct: float) -> float:
    """The applied supply voltage: Liberty voltage raised by `vdd_boost_pct`%."""
    return liberty_voltage * (1.0 + vdd_boost_pct / 100.0)


def end_spec(cfg: Config, catalog: Catalog, route: RouteInputs,
             kind: str | None = None) -> EndSpec:
    """The end structure for `route`. `kind=None` always uses the end load."""
    if kind is None:
        kind = "end_load"
    if kind == "open":
        return EndSpec("open")
    if kind == "end_load":
        return EndSpec(
            "end_load",
            catalog.boundary_cell(route.vth, cfg.end_load_family, cfg.end_load_drive))
    if kind == "restorer":
        return EndSpec("restorer",
                       catalog.get(route.vth, cfg.restore_family, cfg.restore_drive),
                       cfg.restore_fanout)
    raise ValueError(f"unknown end kind {kind!r}")


def route_facts(cfg: Config, pvt: Pvt, catalog: Catalog, route: RouteInputs,
                wire: WireModel, end: EndSpec, n_stages: int,
                drive_ohms: float) -> RouteFacts:
    """Wire totals, the switched capacitance and the cell facts for `n_stages` stages."""
    cell = catalog.get(route.vth, route.family, route.drive)
    r_total = wire.r_ohm_per_um * route.length_um
    c_total = wire.c_f_per_um * route.length_um
    restorer_cell = None
    if end.kind == "restorer":
        # The restorer drives its own input and `fanout` copies of it; the route
        # supply charges all of them.
        end_input_cap = end.cell.input_cap_f * (1 + end.fanout)
        restorer_cell = end.cell.name
    elif end.kind == "end_load":
        end_input_cap = end.cell.input_cap_f
    else:
        end_input_cap = 0.0
    c_sw = c_total + (n_stages - 1) * cell.input_cap_f + end_input_cap
    decap = (catalog.resolve_decap(route.decap_cell)
             if route.decap_count > 0 and catalog.decaps else None)
    driver_count = n_stages + (1 if end.kind == "restorer" else 0)
    decap_area = (driver_count * route.decap_count * decap.width_um * decap.height_um
                  if decap is not None else 0.0)
    return RouteFacts(
        vdd=applied_vdd(pvt.voltage, route.vdd_boost_pct),
        liberty_vdd=pvt.voltage,
        r_ohm_per_um=wire.r_ohm_per_um,
        c_f_per_um=wire.c_f_per_um,
        c_ground_f_per_um=wire.c_ground_f_per_um,
        c_couple_f_per_um=wire.c_couple_f_per_um,
        r_total_ohm=r_total,
        c_total_f=c_total,
        c_sw_f=c_sw,
        drive_ohms=drive_ohms,
        via_up_ohm=wire.via_up_ohm,
        # An open end has no final via: the deck stops at the last wire node.
        via_down_end_ohm=0.0 if end.kind == "open" else wire.via_down_end_ohm,
        end_input_cap_f=end_input_cap,
        cell_name=cell.name,
        cell_width_um=cell.width_um,
        cell_height_um=cell.height_um,
        restorer_cell=restorer_cell,
        below_scale=wire.below_scale,
        above_scale=wire.above_scale,
        c_couple_raw_f_per_um=wire.c_couple_f_per_um,
        c_ground_raw_f_per_um=wire.c_ground_raw_f_per_um,
        c_below_raw_f_per_um=wire.c_below_f_per_um,
        c_above_raw_f_per_um=wire.c_above_f_per_um,
        c_sub_raw_f_per_um=wire.c_sub_f_per_um,
        via_down_ohm=wire.via_down_ohm,
        n_stages=n_stages,
        stage_input_cap_f=cell.input_cap_f,
        end_kind=end.kind,
        temperature_c=pvt.temperature,
        decap_cell=decap.name if decap is not None else "",
        decap_count=route.decap_count if decap is not None else 0,
        decap_pin_ohms=route.decap_pin_ohms if decap is not None else 0.0,
        decap_neighbors=route.decap_neighbors if decap is not None else False,
        decap_area_um2=decap_area,
    )


def tran_bounds_ns(cfg: Config) -> tuple[float, float]:
    """The max-transition slider/check range (ns), snapped to max_tran_step_ns."""
    step = cfg.max_tran_step_ns
    low, high = cfg.max_tran_range_ns
    return (grid.value_at(0.0, step, math.ceil(low / step - 1e-9)),
            grid.value_at(0.0, step, math.floor(high / step + 1e-9)))


def plane_choices(stack: LayerStack, layer: str, wire_rc_backend,
                   below: bool) -> tuple[tuple[str, ...], bool]:
    """(choices for `layer` on one side, whether a backend supplied them).

    Without a supplying backend the choices are the adjacent ones: FOX plus
    the layer below, or the layer above plus none. A backend tuple is
    normalized into stack order — below: FOX first, then metals lowest to
    highest; above: metals lowest to highest, then none — so the nearest
    plane is always last below and first above. An empty tuple, a name
    outside the stack or on the wrong side of `layer`, or a misspelled
    FOX/none is a ConfigError naming the backend.
    """
    names = stack.names()
    index = stack.index(layer)
    if below:
        default = ("FOX", names[index - 1]) if index > 0 else ("FOX",)
    else:
        default = (names[index + 1], "none") if index + 1 < len(names) else ("none",)
    if (wire_rc_backend is None
            or not wire_rc_backend.supports_over_under_planes()):
        return default, False
    hook = (wire_rc_backend.below_layer_choices if below
            else wire_rc_backend.above_layer_choices)
    offered = hook(stack, layer)
    if offered is None:
        return default, False
    side = "below_layer_choices" if below else "above_layer_choices"
    sentinel = "FOX" if below else "none"
    metals = []
    for value in offered:
        if value == sentinel:
            continue
        invalid = (value not in names
                   or (below and stack.index(value) >= index)
                   or (not below and stack.index(value) <= index))
        if invalid:
            raise ConfigError(
                f"the {wire_rc_backend.name} backend's {side} for {layer} offers "
                f"{value!r}, which is not {sentinel} or a metal "
                f"{'below' if below else 'above'} {layer}")
        metals.append(value)
    metals = sorted(set(metals), key=names.index)
    present = any(value == sentinel for value in offered)
    if below:
        choices = (("FOX",) if present else ()) + tuple(metals)
    else:
        choices = tuple(metals) + (("none",) if present else ())
    if not choices:
        raise ConfigError(
            f"the {wire_rc_backend.name} backend's {side} for {layer} is empty: "
            f"offer {sentinel} or a metal {'below' if below else 'above'} {layer}")
    return choices, True


def below_choices(stack: LayerStack, layer: str,
                  wire_rc_backend=None) -> tuple[str, ...]:
    """Valid below_layer choices for `layer`: FOX, plus the adjacent layer below if any.

    A backend that supplies below_layer_choices for the layer replaces that
    set (normalized into stack order); see `plane_choices`.
    """
    return plane_choices(stack, layer, wire_rc_backend, below=True)[0]


def above_choices(stack: LayerStack, layer: str,
                  wire_rc_backend=None) -> tuple[str, ...]:
    """Valid above_layer choices for `layer`: the adjacent layer above if any, plus none.

    A backend that supplies above_layer_choices for the layer replaces that
    set (normalized into stack order); see `plane_choices`.
    """
    return plane_choices(stack, layer, wire_rc_backend, below=False)[0]


def plane_pair_supported(stack: LayerStack, layer: str, below: str, above: str,
                         wire_rc_backend=None) -> bool:
    """Whether the backend models `below_layer` together with `above_layer`.

    True without a backend, for a backend without plane hooks, and for a
    backend whose hook table names no restriction for the layer.
    """
    if wire_rc_backend is None or not wire_rc_backend.supports_over_under_planes():
        return True
    return bool(wire_rc_backend.supports_plane_pair(stack, layer, below, above))


def paired_above_choices(stack: LayerStack, layer: str, below: str,
                         wire_rc_backend=None) -> tuple[str, ...]:
    """The layer's above choices that pair with `below`, in `above_choices` order."""
    return tuple(above for above in above_choices(stack, layer, wire_rc_backend)
                 if plane_pair_supported(stack, layer, below, above, wire_rc_backend))


def paired_below_choices(stack: LayerStack, layer: str,
                         wire_rc_backend=None) -> tuple[str, ...]:
    """The below choices that pair with at least one above choice, in order."""
    aboves = above_choices(stack, layer, wire_rc_backend)
    return tuple(below for below in below_choices(stack, layer, wire_rc_backend)
                 if any(plane_pair_supported(stack, layer, below, above,
                                             wire_rc_backend)
                        for above in aboves))


def plane_pair_error(stack: LayerStack, layer: str, below: str, above: str,
                     wire_rc_backend) -> str | None:
    """Why the backend cannot model `below` with `above` on `layer`, or None."""
    if plane_pair_supported(stack, layer, below, above, wire_rc_backend):
        return None
    paired = paired_above_choices(stack, layer, below, wire_rc_backend)
    if not paired:
        return (f"below_layer: {below!r} pairs with no above plane on {layer} "
                f"in the {wire_rc_backend.name} backend")
    return (f"above_layer: {above!r} does not pair with below_layer {below!r} "
            f"on {layer} in the {wire_rc_backend.name} backend; with {below} "
            f"below it offers {', '.join(paired)}")


def resolve_below(stack: LayerStack, layer: str, value: str) -> str:
    """Resolve a relative below_layer value ("one_below", "fox") against `layer`."""
    if value in ("fox", "FOX"):
        return "FOX"
    if value == "one_below":
        names = stack.names()
        index = stack.index(layer)
        return names[index - 1] if index > 0 else "FOX"
    return value


def resolve_above(stack: LayerStack, layer: str, value: str) -> str:
    """Resolve a relative above_layer value ("one_above", "none") against `layer`."""
    if value == "none":
        return "none"
    if value == "one_above":
        names = stack.names()
        index = stack.index(layer)
        return names[index + 1] if index + 1 < len(names) else "none"
    return value


def concrete_plane_error(layers: Iterable[str], below_rule: str, above_rule: str,
                         stack: LayerStack, wire_rc_backend=None) -> str | None:
    """Why a concrete below/above layer cannot serve every freed layer, or None.

    `layers` are the routing layers a free or swept layer axis offers. A
    relative rule (`one_below`, `fox`, `one_above`, `none`) always accepts the
    whole stack; a concrete layer name is accepted only when every freed layer
    can use it. If any layer is dropped, the message names the layers that
    could use it, the dropped layers, and how to fix the rule.
    """
    names = tuple(layers)
    for side, rule, label, hint, verb, choices in (
        ("below", below_rule, "Metal below", "one below, fox", "sit on",
         below_choices),
        ("above", above_rule, "Metal above", "one above, none", "sit under",
         above_choices),
    ):
        if rule not in stack.names():
            continue
        compatible = [name for name in names
                      if rule in choices(stack, name, wire_rc_backend)]
        dropped = [name for name in names if name not in compatible]
        if not dropped:
            continue
        if compatible:
            which = f"which only {', '.join(compatible)} can {verb}"
        else:
            which = f"which no freed layer can {verb}"
        return (f"Routing layer is free but {label} is fixed to {rule}, {which} "
                f"({', '.join(dropped)} dropped). Set {label} to a rule ({hint}) "
                "or lock the layer.")
    return None


# The scale of each plane; meaningless, and held at 1.0, on a route without it.
PLANE_SCALES = ("below_scale", "above_scale")


def default_route(cfg: Config, catalog: Catalog, stack: LayerStack) -> RouteInputs:
    vth = catalog.vths()[0]
    default_decap = catalog.resolve_decap(getattr(cfg, "decap_default_cell", "auto"))
    default_predriver = catalog.resolve_predriver(
        getattr(cfg, "predriver", ""), vth, cfg.end_load_family, cfg.end_load_drive)
    route = RouteInputs(
        vth=vth,
        family=cfg.default_family,
        drive=catalog.nearest_drive(vth, cfg.default_family, cfg.default_drive),
        length_um=cfg.default_length_um,
        layer=cfg.layer,
        below_layer=resolve_below(stack, cfg.layer, cfg.below_layer),
        above_layer=resolve_above(stack, cfg.layer, cfg.above_layer),
        width_factor=cfg.width_factor.default,
        spacing_factor=cfg.spacing_factor.default,
        via_cuts=cfg.via_cuts_default,
        supply_pin_ohms=cfg.supply_pin_ohms.default,
        end_load=True,
        below_density=cfg.below_density.default,
        above_density=cfg.above_density.default,
        below_scale=cfg.below_scale.default,
        above_scale=cfg.above_scale.default,
        vdd_boost_pct=cfg.vdd_boost_pct.default,
        decap_cell=default_decap.name if default_decap is not None else "",
        decap_count=getattr(cfg, "decap_count_default", 0),
        decap_pin_ohms=getattr(getattr(cfg, "decap_pin_ohms", None), "default", 0.0),
        decap_neighbors=getattr(cfg, "decap_neighbors_default", False),
        predriver=default_predriver.name,
    )
    # The config's default width is an automatic choice, so its LEF floor is
    # promoted here; an explicit route value is still validated, not promoted.
    return promote_via_cuts(cfg, stack, route)


def resolve_config_planes(route: RouteInputs, cfg: Config, stack: LayerStack,
                          given: Mapping[str, Any] | None = None) -> RouteInputs:
    """`route` with its planes resolved against its own layer, last.

    `given` holds the fields the caller set, with their values. A plane not in
    it goes back to the config's rule first: `default_route` resolved that rule
    against the config's layer, which is wrong once a Solve file or `--set`
    moved the route to another layer. A given plane keeps its value, resolved
    only when it is itself relative (`one_below` / `one_above`); an explicit
    layer name is never re-resolved. An unknown layer keeps the restored
    rules, for validation to refuse downstream.

    The below and above scales are applied once the planes are final, from
    `given` or else the config: a `RouteInputs` without a plane holds no scale
    for it, so an earlier step may have dropped the value.
    """
    given = {} if given is None else given
    restored = replace(route, **{
        name: getattr(cfg, name)
        for name in ("below_layer", "above_layer") if name not in given})
    if restored.layer not in stack.names():
        return restored
    scales = {name: given[name] if name in given else getattr(cfg, name).default
              for name in PLANE_SCALES}
    return replace(restored,
                   below_layer=resolve_below(stack, restored.layer, restored.below_layer),
                   above_layer=resolve_above(stack, restored.layer, restored.above_layer),
                   **scales)


def promote_via_cuts(cfg: Config, stack: LayerStack,
                     route: RouteInputs) -> RouteInputs:
    """`route` with the smallest configured cut count its width and layer allow.

    Use this only where the count is automatic (a config default or an unswept
    sweep axis). An explicit route value that is too low stays invalid."""
    if route.layer not in stack.names():
        return route
    needed = required_via_cuts(stack, route)
    if route.via_cuts >= needed:
        return route
    fits = [count for count in cfg.via_cut_choices if count >= needed]
    return route if not fits else replace(route, via_cuts=min(fits))


def required_via_cuts(stack: LayerStack, route: RouteInputs) -> int:
    """The LEF minimum number of via cuts for the route's width on its layer."""
    layer = stack.layer(route.layer)
    return layer.min_cuts(route.width_factor * layer.min_width_um)


# The grid the track search compares on: far below any LEF manufacturing grid,
# so floating-point noise at an exact fit cannot skip a track.
GRID_UM = 1e-6
# Grid steps per micron. Dividing an integer count by it gives the nearest float
# to the decimal value (0.28, not 0.27999999999999997 from multiplying by 1e-6).
GRID_PER_UM = 1_000_000


@dataclass(frozen=True)
class TrackGeometry:
    """Where the same-layer neighbors sit: the snapped space on routing tracks."""

    layer: str
    direction: str
    pitch_um: float
    offset_um: float | None
    width_um: float
    min_space_um: float
    tracks: int
    space_um: float
    neighbor_width_um: float | None = None
    um_per_bit: float | None = None
    shielded: bool = False

    @property
    def skipped(self) -> int:
        """Tracks between the victim and each neighbor that carry no wire."""
        return self.tracks - 1

    @property
    def exact(self) -> bool:
        """Whether the snapped space meets the requested minimum exactly, on the grid."""
        two_space = round(2 * self.space_um / GRID_UM)
        return two_space == round(2 * self.min_space_um / GRID_UM)


def track_geometry(stack: LayerStack, route: RouteInputs) -> TrackGeometry:
    """The track-snapped neighbor geometry for `route`.

    The victim is centered on a track of its layer. Each neighbor sits on the
    nearest track on its side whose edge-to-edge space meets the requested
    minimum (`spacing_factor` times the width-dependent LEF minimum spacing,
    long parallel run). The search runs on integers of `GRID_UM`, so an exact
    fit counts as meeting the minimum. A layer with no preferred direction,
    or no positive pitch across its routes, is a `RouteError` naming it.
    """
    layer = stack.layer(route.layer)
    direction = layer.direction
    if direction not in ("HORIZONTAL", "VERTICAL"):
        raise RouteError(
            f"layer: {route.layer} has no preferred routing direction in the tech LEF")
    if direction == "HORIZONTAL":
        pitch, offset = layer.pitch_y_um, layer.offset_y_um
    else:
        pitch, offset = layer.pitch_x_um, layer.offset_x_um
    pitch_error = RouteError(
        f"layer: {route.layer} has no track pitch across its "
        f"{direction.lower()} routes in the tech LEF")
    if pitch is None or not math.isfinite(pitch) or pitch <= 0:
        raise pitch_error
    width = route.width_factor * layer.min_width_um
    neighbor_width = layer.min_width_um if route.shielded else width
    spacing_width = max(width, neighbor_width)
    min_space = route.spacing_factor * layer.min_spacing(spacing_width)
    P, V, N, S = (round(x / GRID_UM)
                 for x in (pitch, width, neighbor_width, min_space))
    if P <= 0:
        raise pitch_error
    # k*P - (W_victim + W_neighbor)/2 >= S, in doubled grid units.
    k = max(1, -(-(2 * S + V + N) // (2 * P)))
    space_um = (k * P - (V + N) / 2.0) / GRID_PER_UM
    return TrackGeometry(
        layer=route.layer, direction=direction, pitch_um=pitch, offset_um=offset,
        width_um=width, min_space_um=min_space, tracks=k,
        space_um=space_um, neighbor_width_um=neighbor_width,
        um_per_bit=(2.0 if route.shielded else 1.0) * k * pitch,
        shielded=route.shielded)


def validate_route(cfg: Config, catalog: Catalog, stack: LayerStack, route: RouteInputs,
                   wire_rc_backend=None) -> None:
    """Raise RouteError, starting with the field name, for an unusable route.

    `wire_rc_backend`, when given, also refuses a plane the backend cannot model.
    """
    try:
        catalog.get(route.vth, route.family, route.drive)
    except ConfigError as e:
        field = "drive" if route.vth in catalog.vths() and route.family in catalog.families(route.vth) \
            else "family" if route.vth in catalog.vths() else "vth"
        raise RouteError(f"{field}: {e}") from None
    if route.end_load:
        try:
            catalog.boundary_cell(route.vth, cfg.end_load_family, cfg.end_load_drive)
        except ConfigError as e:
            raise RouteError(f"end_load: {e}") from None
    for f in fields(RouteInputs):
        value = getattr(route, f.name)
        if f.type in (float, "float") and not math.isfinite(value):
            raise RouteError(f"{f.name}: must be finite, got {value}")
    validate_sides(route.sides)
    if not isinstance(route.shielded, bool):
        raise RouteError(f"shielded: must be a boolean, got {route.shielded!r}")
    if not route.length_um > 0:
        raise RouteError(f"length_um: must be positive, got {route.length_um}")
    for name in ("width_factor", "spacing_factor", "below_scale", "above_scale",
                 "supply_pin_ohms"):
        low = getattr(cfg, name).min
        if getattr(route, name) < low:
            raise RouteError(f"{name}: {getattr(route, name)} is below the minimum {low}")
    decap_pin_min = getattr(getattr(cfg, "decap_pin_ohms", None), "min", 0.0)
    if route.decap_pin_ohms < decap_pin_min:
        raise RouteError(
            f"decap_pin_ohms: {route.decap_pin_ohms} is below the minimum {decap_pin_min}")
    for name in ("below_density", "above_density", "vdd_boost_pct"):
        rng = getattr(cfg, name)
        val = getattr(route, name)
        if not (rng.min <= val <= rng.max):
            raise RouteError(f"{name}: {val} lies outside [{rng.min}, {rng.max}]")
    if route.via_cuts not in cfg.via_cut_choices:
        raise RouteError(f"via_cuts: {route.via_cuts} is not one of {list(cfg.via_cut_choices)}")
    if isinstance(route.decap_count, bool) or not isinstance(route.decap_count, int):
        raise RouteError(f"decap_count: must be an integer, got {route.decap_count!r}")
    decap_max = getattr(cfg, "decap_count_max", 0)
    if not 0 <= route.decap_count <= decap_max:
        raise RouteError(
            f"decap_count: {route.decap_count} lies outside [0, {decap_max}]")
    if route.decap_count > 0:
        if not catalog.decaps:
            raise RouteError("decap_count: no decap cells configured in [decap]")
        catalog.resolve_decap(route.decap_cell)
    elif route.decap_cell and route.decap_cell not in ("auto", "no_preference"):
        if not catalog.decaps:
            raise RouteError(f"decap_cell: no decap cells configured in [decap]")
        catalog.resolve_decap(route.decap_cell)
    if route.layer not in stack.names():
        raise RouteError(f"layer: unknown routing layer {route.layer!r}")
    track_geometry(stack, route)
    index = stack.index(route.layer)
    needed = required_via_cuts(stack, route)
    if route.via_cuts < needed:
        width = route.width_factor * stack.layer(route.layer).min_width_um
        raise RouteError(
            f"via_cuts: {route.via_cuts} is below the {needed} needed for a "
            f"{width:g} um wire on {route.layer}")
    names = stack.names()
    belows, below_supplied = plane_choices(stack, route.layer, wire_rc_backend, below=True)
    if route.below_layer not in belows:
        if index == 0:
            raise RouteError(
                f"below_layer: {route.below_layer!r} must be FOX for bottom layer {route.layer}")
        if below_supplied:
            assert wire_rc_backend is not None  # supplied implies a backend
            raise RouteError(
                f"below_layer: {route.below_layer!r} is not offered below {route.layer} "
                f"by the {wire_rc_backend.name} backend; "
                f"choose one of {', '.join(belows)}")
        raise RouteError(
            f"below_layer: {route.below_layer!r} must be FOX or {names[index - 1]} "
            f"(the layer below {route.layer})")
    aboves, above_supplied = plane_choices(stack, route.layer, wire_rc_backend, below=False)
    if route.above_layer not in aboves:
        if index + 1 >= len(names):
            raise RouteError(
                f"above_layer: {route.above_layer!r} must be none for top layer {route.layer}")
        if above_supplied:
            assert wire_rc_backend is not None  # supplied implies a backend
            raise RouteError(
                f"above_layer: {route.above_layer!r} is not offered above {route.layer} "
                f"by the {wire_rc_backend.name} backend; "
                f"choose one of {', '.join(aboves)}")
        raise RouteError(
            f"above_layer: {route.above_layer!r} must be none or {names[index + 1]} "
            f"(the layer above {route.layer})")
    if (wire_rc_backend is not None
            and not wire_rc_backend.supports_over_under_planes()):
        if route.below_layer != "FOX":
            raise RouteError(
                f"below_layer: the {wire_rc_backend.name} backend models no metal layer "
                f"below; select FOX")
        if route.above_layer != "none":
            raise RouteError(
                f"above_layer: the {wire_rc_backend.name} backend models no metal layer "
                f"above; select none")
    if wire_rc_backend is not None:
        pair_error = plane_pair_error(stack, route.layer, route.below_layer,
                                      route.above_layer, wire_rc_backend)
        if pair_error is not None:
            raise RouteError(pair_error)


def wire_geometry(stack: LayerStack, route: RouteInputs) -> tuple[float, float, int]:
    """The wire's width, spacing and via cuts, from the LEF rules alone.

    The spacing is the track-snapped space from `track_geometry`: the space the
    routing tracks actually give, which may exceed the requested minimum.
    The physical geometry of a route needs no extraction, so a presentation can show
    it without running Magic; `wire_model` builds the electrical model on top of it.
    """
    geometry = track_geometry(stack, route)
    return (geometry.width_um, geometry.space_um,
            max(route.via_cuts, required_via_cuts(stack, route)))


def neighbor_width_um(stack: LayerStack, route: RouteInputs) -> float:
    """The width of each same-layer neighbor: the victim's width, or a
    shield's minimum-width wire."""
    if route.shielded:
        return stack.layer(route.layer).min_width_um
    return route.width_factor * stack.layer(route.layer).min_width_um


def via_stack_ohm(cut_ohm: Callable[[str], float], stack: LayerStack,
                  pin_layer: str, layer: str, cuts: int) -> float:
    """The resistance of the vias between a cell's pin layer and `layer`, per cut."""
    return sum(cut_ohm(via) for via in stack.vias_between(pin_layer, layer)) / cuts


def wire_model(cfg: Config, pvt: Pvt, catalog: Catalog, stack: LayerStack, rules: MagicRules,
               route: RouteInputs, cap_fn: Callable[[CapGeometry], CapPerUm],
               end_cell: Cell | None = None) -> WireModel:
    """Electrical model of one route. The route must already be valid.

    `end_cell` overrides which cell's pin layer the last stage's down-via uses,
    for a restorer end; it defaults to the configured end-load cell.
    """
    if cfg.rc_corner is None:
        raise ConfigError("rc.corner is required for the Magic wire model")
    if cfg.tc_reference_c is None:
        raise ConfigError("rc.tc_reference_c is required for the Magic wire model")
    cell = catalog.get(route.vth, route.family, route.drive)
    end_cell = end_cell or catalog.boundary_cell(route.vth, cfg.end_load_family, cfg.end_load_drive)
    width, spacing, cuts = wire_geometry(stack, route)
    neighbor_width = neighbor_width_um(stack, route)
    sheet_ohm = rules.sheet(cfg.rc_corner, cfg.magic_layers[route.layer]) / 1000.0
    tc = cfg.tc1_ppm_per_k[route.layer] * 1e-6 * (pvt.temperature - cfg.tc_reference_c)
    r_per_um = sheet_ohm * (1.0 + tc) / width
    below_name = None if route.below_layer == "FOX" else route.below_layer
    above_name = None if route.above_layer == "none" else route.above_layer
    below_w, below_p = layer_track_dims(stack, below_name)
    above_w, above_p = layer_track_dims(stack, above_name)
    geometry = CapGeometry(
        cfg.magic_layers[route.layer], width, spacing,
        None if below_name is None else cfg.magic_layers[below_name],
        None if above_name is None else cfg.magic_layers[above_name],
        cfg.rc_corner,
        below_width_um=below_w, below_pitch_um=below_p,
        below_density=1.0 if below_name is None else route.below_density,
        above_width_um=above_w, above_pitch_um=above_p,
        above_density=1.0 if above_name is None else route.above_density,
        neighbor_width_um=neighbor_width)
    cap = cap_fn(geometry)

    def via(pin_layer: str) -> float:
        return via_stack_ohm(lambda cut: magic_via_cut_ohm(cfg, cut, rules), stack,
                             pin_layer, route.layer, cuts)

    below = cap.down_af * 1e-18
    above = cap.up_af * 1e-18
    sub = cap.sub_af * 1e-18
    couple = cap.couple_af * 1e-18
    ground_raw = below + above + sub
    ground = below * route.below_scale + above * route.above_scale + sub
    return WireModel(
        width_um=width, spacing_um=spacing, cuts=cuts,
        r_ohm_per_um=r_per_um, c_f_per_um=ground + couple,
        c_ground_f_per_um=ground,
        c_couple_f_per_um=couple,
        c_below_f_per_um=below,
        c_above_f_per_um=above,
        c_sub_f_per_um=sub,
        below_scale=route.below_scale,
        above_scale=route.above_scale,
        c_ground_raw_f_per_um=ground_raw, neighbor_width_um=neighbor_width,
        neighbor_r_ohm_per_um=sheet_ohm * (1.0 + tc) / neighbor_width,
        cap=cap, via_up_ohm=via(cell.pin_layer), via_down_ohm=via(cell.pin_layer),
        via_down_end_ohm=via(end_cell.pin_layer))


@dataclass(frozen=True)
class RcGeometry:
    """Everything a wire-RC backend's per-micron RC depends on.

    PVT and the config are fixed for one Tech, so this is the whole key: the
    layer, the wire's width and track-snapped spacing, the resolved reference
    planes (None for FOX/none), and the densities the backend models (1.0
    where the plane is absent or the backend has no density model).
    """

    layer: str
    width_um: float
    spacing_um: float
    below_layer: str | None
    above_layer: str | None
    below_density: float = 1.0
    above_density: float = 1.0
    neighbor_width_um: float | None = None


class RcMemo:
    """Thread-safe geometry → `RCPerUm` or plan-time refusal message."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._items: dict[RcGeometry, RCPerUm | str] = {}

    def get(self, geometry: RcGeometry) -> RCPerUm | str | None:
        with self._lock:
            return self._items.get(geometry)

    def put(self, geometry: RcGeometry, value: RCPerUm | str) -> None:
        with self._lock:
            self._items[geometry] = value

    def clear(self) -> None:
        with self._lock:
            self._items.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._items)


class RcMemoStore:
    """One `RcMemo` per technology revision, shared by every run copy of a Tech.

    A copy reads and fills the memo of its own revision, so a tab whose run
    moved the revision starts empty without wiping the answers another tab's
    in-flight search still relies on. The oldest revisions are dropped once
    more than `keep` are held."""

    def __init__(self, keep: int = 8) -> None:
        self._lock = threading.Lock()
        self._keep = keep
        self._memos: dict[str, RcMemo] = {}

    def for_revision(self, revision: str) -> RcMemo:
        with self._lock:
            memo = self._memos.pop(revision, None) or RcMemo()
            self._memos[revision] = memo  # most recently used last
            while len(self._memos) > self._keep:
                del self._memos[next(iter(self._memos))]
            return memo


def rc_geometry(stack: LayerStack, route: RouteInputs,
                wire_rc_backend=None) -> RcGeometry:
    """The backend-relevant key for `route`'s wire RC."""
    width, spacing, _cuts = wire_geometry(stack, route)
    below = None if route.below_layer in ("FOX", "none") else route.below_layer
    above = None if route.above_layer == "none" else route.above_layer
    density = (wire_rc_backend is not None
               and wire_rc_backend.supports_layer_density())
    return RcGeometry(
        layer=route.layer, width_um=width, spacing_um=spacing,
        below_layer=below, above_layer=above,
        below_density=route.below_density if density and below is not None else 1.0,
        above_density=route.above_density if density and above is not None else 1.0,
        neighbor_width_um=neighbor_width_um(stack, route))


def _split_parts(rc: RCPerUm, name: str) -> tuple[float, float, float] | None:
    split = (rc.c_below_f_per_um, rc.c_above_f_per_um, rc.c_sub_f_per_um)
    if all(value is None for value in split):
        return None
    message = (f"wire RC backend {name}: under + over + substrate cap must "
               f"equal the ground cap")
    if any(value is None for value in split):
        raise ConfigError(message)
    below, above, sub = split
    assert below is not None and above is not None and sub is not None
    if not math.isclose(below + above + sub, rc.c_ground_f_per_um,
                        rel_tol=1e-6, abs_tol=0.0):
        raise ConfigError(message)
    return below, above, sub


def scale_refusal(rc: RCPerUm, route: RouteInputs, backend_name: str) -> str | None:
    """Why `route`'s scales cannot be applied to a backend with no plane split."""
    split = (rc.c_below_f_per_um, rc.c_above_f_per_um, rc.c_sub_f_per_um)
    if (all(value is None for value in split)
            and (route.below_scale != 1.0 or route.above_scale != 1.0)):
        return (f"wire RC: {backend_name}: reports no below/above/substrate split, "
                f"so below_scale and above_scale must be 1")
    return None


def _accepts_kwarg(fn, keyword: str) -> bool:
    import inspect

    try:
        parameters = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    if keyword in parameters:
        return parameters[keyword].kind is not inspect.Parameter.POSITIONAL_ONLY
    return any(p.kind is inspect.Parameter.VAR_KEYWORD for p in parameters.values())


def _checked_rc(cfg: Config, pvt: Pvt, wire_rc_backend, stack: LayerStack,
                rules: MagicRules | None, geometry: RcGeometry,
                cancel=None) -> RCPerUm:
    """Resolve both resistances together so planning and simulation share a memo."""
    rc = _evaluate_rc(cfg, pvt, wire_rc_backend, stack, rules, geometry, cancel)
    width = geometry.neighbor_width_um
    if width is None or width == geometry.width_um:
        return rc
    if rc.neighbor_r_ohm_per_um is None:
        # Custom backends need not follow the built-in sheet resistance law.
        other = replace(geometry, width_um=width, neighbor_width_um=geometry.width_um)
        neighbor = _evaluate_rc(cfg, pvt, wire_rc_backend, stack, rules, other, cancel)
        rc = replace(rc, neighbor_r_ohm_per_um=neighbor.r_ohm_per_um)
    return rc


def _evaluate_rc(cfg: Config, pvt: Pvt, wire_rc_backend, stack: LayerStack,
                 rules: MagicRules | None, geometry: RcGeometry,
                 cancel=None) -> RCPerUm:
    """One backend evaluation, with the value checks every caller relies on."""
    density_kwargs: dict[str, float] = {}
    if wire_rc_backend.supports_layer_density():
        density_kwargs = {
            "below_density": geometry.below_density,
            "above_density": geometry.above_density,
        }
    kwargs = dict(
        cfg=cfg, pvt=pvt, layer=geometry.layer, width_um=geometry.width_um,
        spacing_um=geometry.spacing_um, below_layer=geometry.below_layer,
        above_layer=geometry.above_layer, rules=rules,
        stack=stack, cancel=cancel, **density_kwargs)
    if geometry.neighbor_width_um is not None and _accepts_kwarg(
            wire_rc_backend.rc_per_um, "neighbor_width_um"):
        kwargs["neighbor_width_um"] = geometry.neighbor_width_um
    try:
        rc = wire_rc_backend.rc_per_um(**kwargs)
    except TypeError as exc:
        # A backend with **kwargs that forwards to an old-style implementation
        # raises exactly this; retry without the field so it still works.
        if ("neighbor_width_um" in kwargs
                and "neighbor_width_um" in str(exc)
                and "unexpected keyword argument" in str(exc)):
            kwargs.pop("neighbor_width_um")
            rc = wire_rc_backend.rc_per_um(**kwargs)
        else:
            raise
    bad = []
    if not (math.isfinite(rc.r_ohm_per_um) and rc.r_ohm_per_um > 0):
        bad.append(f"r={rc.r_ohm_per_um!r}")
    neighbor_r = rc.neighbor_r_ohm_per_um
    if neighbor_r is not None and not (math.isfinite(neighbor_r) and neighbor_r > 0):
        bad.append(f"neighbor_r={neighbor_r!r}")
    if not (math.isfinite(rc.c_f_per_um) and rc.c_f_per_um > 0):
        bad.append(f"c={rc.c_f_per_um!r}")
    for label, value in (("c_ground", rc.c_ground_f_per_um),
                         ("c_couple", rc.c_couple_f_per_um)):
        if not (math.isfinite(value) and value >= 0):
            bad.append(f"{label}={value!r}")
    if bad:
        raise ConfigError(
            f"wire RC backend {wire_rc_backend.name} returned unusable RC per um "
            f"for {geometry.layer} w={geometry.width_um:g}um "
            f"s={geometry.spacing_um:g}um below={geometry.below_layer} "
            f"above={geometry.above_layer}: {', '.join(bad)}")
    _split_parts(rc, wire_rc_backend.name)
    return rc


def rc_precheck(tech, geometries: Iterable[RcGeometry]) -> dict[RcGeometry, str]:
    """Evaluate every geometry on a tool-free backend, memoized on `tech`.

    Returns the refusals by geometry, each as the run-time reason
    (`wire RC: <backend>: <exception type>: <message>`). A backend that needs
    tools is not evaluated: Magic models any geometry that passed the LEF and
    plane checks, and a check there would be an extraction.
    """
    backend = getattr(tech, "wire_rc_backend", None)
    if backend is None or getattr(backend, "requires_tools", False):
        return {}
    refusals: dict[RcGeometry, str] = {}
    for geometry in geometries:
        outcome = tech.rc_memo.get(geometry)
        if outcome is None:
            try:
                outcome = _checked_rc(tech.cfg, tech.pvt, backend, tech.stack,
                                      getattr(tech, "rules", None), geometry)
            except Exception as exc:  # noqa: BLE001 - any refusal is the backend's
                # KeyError's str() wraps its argument in quotes; a skip list
                # reads better with the bare message.
                detail = (exc.args[0]
                          if isinstance(exc, KeyError) and len(exc.args) == 1
                          and isinstance(exc.args[0], str) else str(exc))
                outcome = (f"wire RC: {backend.name}: {type(exc).__name__}: {detail}")
            tech.rc_memo.put(geometry, outcome)
        if isinstance(outcome, str):
            refusals[geometry] = outcome
    return refusals


def wire_from_backend(cfg: Config, pvt: Pvt, catalog: Catalog, stack: LayerStack,
                      rules: MagicRules | None, wire_rc_backend, route: RouteInputs,
                      end_cell: Cell | None = None,
                      cancel=None, rc_memo: RcMemo | None = None) -> WireModel:
    """Electrical model of one route through a wire-RC backend.

    The geometry is shared with `wire_model`; the per-micron RC and the via
    resistances come from the backend. With `rc_memo`, the per-micron RC is
    the plan-time answer for this geometry (or its refusal), so a run never
    calls a tool-free backend for a geometry the plan already checked.
    """
    from longhaul.ngspice import raise_if_cancelled

    raise_if_cancelled(cancel)
    cell = catalog.get(route.vth, route.family, route.drive)
    end_cell = end_cell or catalog.boundary_cell(route.vth, cfg.end_load_family, cfg.end_load_drive)
    width, spacing, cuts = wire_geometry(stack, route)
    # The backend sees no multiplier; this function scales ground and coupling
    # itself, so an active side route can scale only the ground-referenced part.
    geometry = rc_geometry(stack, route, wire_rc_backend)
    rc = None
    if rc_memo is not None:
        cached = rc_memo.get(geometry)
        if isinstance(cached, str):
            raise ConfigError(cached)
        rc = cached
    if rc is None:
        rc = _checked_rc(cfg, pvt, wire_rc_backend, stack, rules, geometry,
                         cancel=cancel)
        if rc_memo is not None:
            rc_memo.put(geometry, rc)
    raise_if_cancelled(cancel)

    def via(pin_layer: str) -> float:
        return via_stack_ohm(
            lambda cut: wire_rc_backend.via_cut_ohm(cfg, pvt, cut, stack, rules),
            stack, pin_layer, route.layer, cuts)

    split = _split_parts(rc, wire_rc_backend.name)
    refusal = scale_refusal(rc, route, wire_rc_backend.name)
    if refusal is not None:
        raise ConfigError(refusal)
    below = above = sub = None
    if split is not None:
        below, above, sub = split
    ground_raw = rc.c_ground_f_per_um
    ground = ground_raw
    if below is not None and above is not None and sub is not None:
        ground = below * route.below_scale + above * route.above_scale + sub
    couple = rc.c_couple_f_per_um
    return WireModel(
        width_um=width, spacing_um=spacing, cuts=cuts,
        r_ohm_per_um=rc.r_ohm_per_um, c_f_per_um=ground + couple,
        c_ground_f_per_um=ground,
        c_couple_f_per_um=couple,
        c_below_f_per_um=below,
        c_above_f_per_um=above,
        c_sub_f_per_um=sub,
        below_scale=route.below_scale,
        above_scale=route.above_scale,
        c_ground_raw_f_per_um=ground_raw,
        neighbor_width_um=neighbor_width_um(stack, route),
        neighbor_r_ohm_per_um=rc.neighbor_r_ohm_per_um,
        cap=None,
        via_up_ohm=via(cell.pin_layer), via_down_ohm=via(cell.pin_layer),
        via_down_end_ohm=via(end_cell.pin_layer))
