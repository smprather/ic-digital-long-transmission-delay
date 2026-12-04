"""Interim tech-LEF layer reader.

Stands in until open-eda-file-tools issues #25 and #27 expose tech-LEF layers
and spacing tables. All LEF-text details stay in this module.
"""

import math
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class SpacingTable:
    run_lengths: tuple[float, ...]
    widths: tuple[float, ...]
    spacings: tuple[tuple[float, ...], ...]


@dataclass(frozen=True)
class RoutingLayer:
    name: str
    min_width_um: float
    spacing_um: float | None
    spacing_table: SpacingTable | None
    min_cut_rules: tuple[tuple[int, float], ...]

    def min_spacing(self, width_um: float, parallel_run_um: float = math.inf) -> float:
        table = self.spacing_table
        if table is None:
            if self.spacing_um is None:
                raise ValueError(f"layer {self.name} has no spacing rule")
            return self.spacing_um
        row = max((i for i, w in enumerate(table.widths) if w <= width_um), default=0)
        col = max(
            (j for j, r in enumerate(table.run_lengths) if r <= parallel_run_um),
            default=0,
        )
        return table.spacings[row][col]

    def min_cuts(self, width_um: float) -> int:
        return max((n for n, w in self.min_cut_rules if width_um >= w), default=1)


@dataclass(frozen=True)
class LayerStack:
    routing: tuple[RoutingLayer, ...]
    cuts: tuple[str, ...]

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


def _tokenize(text: str) -> list[str]:
    tokens: list[str] = []
    for line in text.splitlines():
        line = line.split("#", 1)[0]
        tokens.extend(line.replace(";", " ; ").split())
    return tokens


def _layer_blocks(tokens: list[str]):
    """Yield (name, statements) for each top-level LAYER ... END block.

    A LAYER inside a VIA or VIARULE reads `LAYER name ;`, so a header is
    recognised only when the name is not followed by `;`.
    """
    i = 0
    n = len(tokens)
    while i < n:
        if tokens[i] == "LAYER" and i + 2 < n and tokens[i + 2] == "TYPE":
            name = tokens[i + 1]
            j = i + 2
            statements: list[list[str]] = []
            current: list[str] = []
            while j < n:
                if tokens[j] == "END" and j + 1 < n and tokens[j + 1] == name and not current:
                    j += 2
                    break
                if tokens[j] == ";":
                    statements.append(current)
                    current = []
                else:
                    current.append(tokens[j])
                j += 1
            yield name, statements
            i = j
        else:
            i += 1


def _parse_table(stmt: list[str]) -> SpacingTable:
    # SPACINGTABLE PARALLELRUNLENGTH r... (WIDTH w s...)+
    k = stmt.index("PARALLELRUNLENGTH")
    runs: list[float] = []
    k += 1
    while k < len(stmt) and stmt[k] != "WIDTH":
        runs.append(float(stmt[k]))
        k += 1
    widths: list[float] = []
    rows: list[tuple[float, ...]] = []
    while k < len(stmt):
        k += 1  # skip WIDTH
        widths.append(float(stmt[k]))
        k += 1
        row: list[float] = []
        while k < len(stmt) and stmt[k] != "WIDTH":
            row.append(float(stmt[k]))
            k += 1
        rows.append(tuple(row))
    return SpacingTable(tuple(runs), tuple(widths), tuple(rows))


def _parse_routing(name: str, statements: list[list[str]]) -> RoutingLayer:
    width: float | None = None
    spacing: float | None = None
    table: SpacingTable | None = None
    cut_rules: list[tuple[int, float]] = []
    for stmt in statements:
        if not stmt:
            continue
        key = stmt[0]
        if key == "WIDTH" and width is None:
            width = float(stmt[1])
        elif key == "SPACING" and len(stmt) >= 2 and spacing is None:
            spacing = float(stmt[1])
        elif key == "SPACINGTABLE" and "PARALLELRUNLENGTH" in stmt:
            table = _parse_table(stmt)
        elif key == "MINIMUMCUT" and len(stmt) >= 4 and stmt[2] == "WIDTH":
            cut_rules.append((int(stmt[1]), float(stmt[3])))
    if width is None:
        raise ValueError(f"routing layer {name} has no WIDTH")
    return RoutingLayer(name, width, spacing, table, tuple(cut_rules))


def read_tech_lef(path: Path) -> LayerStack:
    tokens = _tokenize(Path(path).read_text())
    routing: list[RoutingLayer] = []
    cuts: list[str] = []
    for name, statements in _layer_blocks(tokens):
        layer_type = next((s[1] for s in statements if len(s) >= 2 and s[0] == "TYPE"), None)
        if layer_type == "ROUTING":
            routing.append(_parse_routing(name, statements))
        elif layer_type == "CUT" and routing:
            cuts.append(name)
    return LayerStack(tuple(routing), tuple(cuts))
