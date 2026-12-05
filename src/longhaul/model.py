"""Route inputs and the wire and via electrical model."""

import math
from collections.abc import Callable
from dataclasses import dataclass, fields

from longhaul.catalog import Catalog
from longhaul.config import Config
from longhaul.errors import ConfigError, RouteError
from longhaul.liberty import Pvt
from longhaul.magic_cap import CapGeometry, CapPerUm
from longhaul.magic_rules import MagicRules
from longhaul.techlef import LayerStack


@dataclass(frozen=True)
class RouteInputs:
    vth: str
    family: str
    drive: int
    length_um: float
    layer: str
    ground_plane: str
    over_layer: str
    width_factor: float
    spacing_factor: float
    cap_multiplier: float
    via_cuts: int
    supply_pin_ohms: float
    end_load: bool


@dataclass(frozen=True)
class WireModel:
    width_um: float
    spacing_um: float
    cuts: int
    r_ohm_per_um: float
    c_f_per_um: float
    cap: CapPerUm
    via_up_ohm: float
    via_down_ohm: float
    via_down_end_ohm: float


def resolve_over(stack: LayerStack, layer: str, value: str) -> str:
    """Turn "top" into the top routing layer, or "none" when `layer` is the top."""
    if value != "top":
        return value
    top = stack.top()
    return "none" if layer == top else top


def default_route(cfg: Config, catalog: Catalog, stack: LayerStack) -> RouteInputs:
    vth = catalog.vths()[0]
    return RouteInputs(
        vth=vth,
        family=cfg.default_family,
        drive=catalog.nearest_drive(vth, cfg.default_family, cfg.default_drive),
        length_um=cfg.default_length_um,
        layer=cfg.layer,
        ground_plane=cfg.ground_plane,
        over_layer=resolve_over(stack, cfg.layer, cfg.over_layer),
        width_factor=cfg.width_factor.default,
        spacing_factor=cfg.spacing_factor.default,
        cap_multiplier=cfg.cap_multiplier.default,
        via_cuts=cfg.via_cuts_default,
        supply_pin_ohms=cfg.supply_pin_ohms.default,
        end_load=cfg.end_load_enabled,
    )


def validate_route(cfg: Config, catalog: Catalog, stack: LayerStack, route: RouteInputs) -> None:
    """Raise RouteError, starting with the field name, for an unusable route."""
    try:
        catalog.get(route.vth, route.family, route.drive)
    except ConfigError as e:
        field = "drive" if route.vth in catalog.vths() and route.family in catalog.families(route.vth) \
            else "family" if route.vth in catalog.vths() else "vth"
        raise RouteError(f"{field}: {e}") from None
    if route.end_load:
        try:
            catalog.get(route.vth, cfg.end_load_family, cfg.end_load_drive)
        except ConfigError as e:
            raise RouteError(f"end_load: {e}") from None
    for f in fields(RouteInputs):
        value = getattr(route, f.name)
        if f.type in (float, "float") and not math.isfinite(value):
            raise RouteError(f"{f.name}: must be finite, got {value}")
    if not route.length_um > 0:
        raise RouteError(f"length_um: must be positive, got {route.length_um}")
    for name in ("width_factor", "spacing_factor", "cap_multiplier", "supply_pin_ohms"):
        low = getattr(cfg, name).min
        if getattr(route, name) < low:
            raise RouteError(f"{name}: {getattr(route, name)} is below the minimum {low}")
    if route.via_cuts not in cfg.via_cut_choices:
        raise RouteError(f"via_cuts: {route.via_cuts} is not one of {list(cfg.via_cut_choices)}")
    if route.layer not in stack.names():
        raise RouteError(f"layer: unknown routing layer {route.layer!r}")
    index = stack.index(route.layer)
    if route.ground_plane != "FOX" and (
            route.ground_plane not in stack.names() or stack.index(route.ground_plane) >= index):
        raise RouteError(
            f"ground_plane: {route.ground_plane!r} must be FOX or a layer below {route.layer}")
    if route.over_layer != "none" and (
            route.over_layer not in stack.names() or stack.index(route.over_layer) <= index):
        raise RouteError(
            f"over_layer: {route.over_layer!r} must be none or a layer above {route.layer}")


def _via_stack_ohm(cfg: Config, rules: MagicRules, stack: LayerStack,
                   pin_layer: str, layer: str, cuts: int) -> float:
    total_mohm = sum(rules.contact(cfg.rc_corner, cfg.magic_vias[via])
                     for via in stack.vias_between(pin_layer, layer))
    return total_mohm / 1000.0 / cuts


def wire_model(cfg: Config, pvt: Pvt, catalog: Catalog, stack: LayerStack, rules: MagicRules,
               route: RouteInputs, cap_fn: Callable[[CapGeometry], CapPerUm]) -> WireModel:
    """Electrical model of one route. The route must already be valid."""
    cell = catalog.get(route.vth, route.family, route.drive)
    end_cell = catalog.get(route.vth, cfg.end_load_family, cfg.end_load_drive)
    layer = stack.layer(route.layer)
    width = route.width_factor * layer.min_width_um
    spacing = route.spacing_factor * layer.min_spacing(width)
    cuts = max(route.via_cuts, layer.min_cuts(width))
    sheet_ohm = rules.sheet(cfg.rc_corner, cfg.magic_layers[route.layer]) / 1000.0
    tc = cfg.tc1_ppm_per_k[route.layer] * 1e-6 * (pvt.temperature - cfg.tc_reference_c)
    r_per_um = sheet_ohm * (1.0 + tc) / width
    geometry = CapGeometry(
        cfg.magic_layers[route.layer], width, spacing,
        None if route.ground_plane == "FOX" else cfg.magic_layers[route.ground_plane],
        None if route.over_layer == "none" else cfg.magic_layers[route.over_layer],
        cfg.rc_corner)
    cap = cap_fn(geometry)

    def via(pin_layer: str) -> float:
        return _via_stack_ohm(cfg, rules, stack, pin_layer, route.layer, cuts)

    return WireModel(
        width_um=width, spacing_um=spacing, cuts=cuts,
        r_ohm_per_um=r_per_um, c_f_per_um=cap.total_af * 1e-18 * route.cap_multiplier,
        cap=cap, via_up_ohm=via(cell.pin_layer), via_down_ohm=via(cell.pin_layer),
        via_down_end_ohm=via(end_cell.pin_layer))
