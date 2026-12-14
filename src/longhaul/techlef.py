"""Tech-LEF routing stack, read through lef_tools.

`read_tech_lef` wraps the lef_tools layer objects in the small interface the
rest of longhaul uses. Spacing and minimum-cut lookups live in lef_tools.
"""

import math
from dataclasses import dataclass, field
from pathlib import Path

import lef_tools


@dataclass(frozen=True)
class RoutingLayer:
    name: str
    min_width_um: float
    spacing_um: float | None
    direction: str | None
    pitch_x_um: float | None
    pitch_y_um: float | None
    offset_x_um: float | None
    offset_y_um: float | None
    lef_layer: object = field(compare=False, repr=False)

    def min_spacing(self, width_um: float, parallel_run_um: float = math.inf) -> float:
        spacing = self.lef_layer.min_spacing(width_um, parallel_run_um)
        if spacing is None:
            raise ValueError(f"layer {self.name} has no spacing rule")
        return spacing

    def min_cuts(self, width_um: float) -> int:
        return self.lef_layer.min_cuts(width_um)


@dataclass(frozen=True)
class LayerStack:
    routing: tuple[RoutingLayer, ...]
    cuts: tuple[str, ...]
    cut_ohms: tuple[float | None, ...] = ()  # per-cut RESISTANCE from the LEF, parallel to cuts

    def layer(self, name: str) -> RoutingLayer:
        return self.routing[self.index(name)]

    def index(self, name: str) -> int:
        for i, layer in enumerate(self.routing):
            if layer.name == name:
                return i
        raise KeyError(f"unknown routing layer {name!r}")

    def names(self) -> tuple[str, ...]:
        return tuple(layer.name for layer in self.routing)

    def top(self) -> str:
        return self.routing[-1].name

    def vias_between(self, a: str, b: str) -> tuple[str, ...]:
        lo, hi = sorted((self.index(a), self.index(b)))
        return self.cuts[lo:hi]

    def cut_ohm(self, cut: str) -> float | None:
        """One cut layer's LEF RESISTANCE in ohms, or None when the LEF gives none."""
        try:
            at = self.cuts.index(cut)
        except ValueError:
            return None
        return self.cut_ohms[at] if at < len(self.cut_ohms) else None


def _routing_layer(lef_layer) -> RoutingLayer:
    min_width = lef_layer.min_width_um
    if min_width is None:
        min_width = lef_layer.width_um
    return RoutingLayer(lef_layer.name, min_width, lef_layer.spacing_um,
                        lef_layer.direction, lef_layer.pitch_x_um, lef_layer.pitch_y_um,
                        lef_layer.offset_x_um, lef_layer.offset_y_um, lef_layer)


def layer_stack(library: lef_tools.LefLibrary) -> LayerStack:
    layers = list(library.layers())
    lef_routing = sorted(
        (layer for layer in layers if layer.kind == "ROUTING"),
        key=lambda layer: layer.routing_order,
    )
    cuts: list[str] = []
    cut_ohms: list[float | None] = []
    for lower, upper in zip(lef_routing, lef_routing[1:]):
        between = [
            layer
            for layer in layers
            if layer.kind == "CUT" and lower.stack_index < layer.stack_index < upper.stack_index
        ]
        if len(between) != 1:
            raise ValueError(
                f"expected one cut layer between {lower.name} and {upper.name}, "
                f"found {[layer.name for layer in between]}"
            )
        cuts.append(between[0].name)
        cut_ohms.append(between[0].cut_resistance)
    return LayerStack(tuple(_routing_layer(layer) for layer in lef_routing), tuple(cuts),
                      tuple(cut_ohms))


def read_tech_lef(path: Path) -> LayerStack:
    return layer_stack(lef_tools.parse_lef([Path(path)], macros=[]))
