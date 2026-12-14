"""Tech-LEF routing stack, read through lef_tools.

`read_tech_lef` wraps the lef_tools layer objects in the small interface the
rest of longhaul uses. Spacing and minimum-cut lookups live in lef_tools.
"""

import math
from dataclasses import dataclass, field
from pathlib import Path

import lef_tools

from longhaul.errors import ConfigError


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
    cut_sizes: tuple[tuple[float, float] | None, ...] = ()  # per-cut (width, length) um, parallel to cuts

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

    def cut_size(self, cut: str) -> tuple[float, float] | None:
        """One cut layer's smallest LEF cut size (width, length) in microns, or
        None when the LEF gives it no cut class and no WIDTH."""
        try:
            at = self.cuts.index(cut)
        except ValueError:
            return None
        return self.cut_sizes[at] if at < len(self.cut_sizes) else None


def _routing_layer(lef_layer) -> RoutingLayer:
    min_width = lef_layer.min_width_um
    if min_width is None:
        min_width = lef_layer.width_um
    return RoutingLayer(lef_layer.name, min_width, lef_layer.spacing_um,
                        lef_layer.direction, lef_layer.pitch_x_um, lef_layer.pitch_y_um,
                        lef_layer.offset_x_um, lef_layer.offset_y_um, lef_layer)


def _cut_size(lef_layer) -> tuple[float, float] | None:
    classes = []
    for cls in lef_layer.cut_classes or []:
        length = cls.length_um if cls.length_um is not None else cls.width_um
        classes.append((cls.width_um, length))
    if classes:
        return min(classes, key=lambda size: size[0] * size[1])
    if lef_layer.width_um is not None:
        return (lef_layer.width_um, lef_layer.width_um)
    return None


def layer_stack(library: lef_tools.LefLibrary,
                ignore_layers: tuple[str, ...] = ()) -> LayerStack:
    layers = list(library.layers())
    if ignore_layers:
        present = {layer.name for layer in layers}
        unknown = [name for name in ignore_layers if name not in present]
        if unknown:
            raise ConfigError(
                f"[lef] ignore_layers names layers not in the tech LEF: {unknown}")
        ignored = set(ignore_layers)
        layers = [layer for layer in layers if layer.name not in ignored]
    lef_routing = sorted(
        (layer for layer in layers if layer.kind == "ROUTING"),
        key=lambda layer: layer.routing_order,
    )
    cuts: list[str] = []
    cut_ohms: list[float | None] = []
    cut_sizes: list[tuple[float, float] | None] = []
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
                f"; if {upper.name} is not a signal layer, "
                f"list it under [lef] ignore_layers"
            )
        cuts.append(between[0].name)
        cut_ohms.append(between[0].cut_resistance)
        cut_sizes.append(_cut_size(between[0]))
    return LayerStack(tuple(_routing_layer(layer) for layer in lef_routing), tuple(cuts),
                      tuple(cut_ohms), tuple(cut_sizes))


def read_tech_lef(path: Path, ignore_layers: tuple[str, ...] = ()) -> LayerStack:
    return layer_stack(lef_tools.parse_lef([Path(path)], macros=[]),
                       ignore_layers=ignore_layers)
