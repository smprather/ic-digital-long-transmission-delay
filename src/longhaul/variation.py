"""Liberty Variation Format tables: per-cell 1σ early/late variation delay spread.

A cell's LVF data is one sigma lookup per output edge and sigma type, on the
same slew/load axes as the nominal delay tables. It is converted to SI when the
catalog is built, so the probe looks a stage up with the seconds and farads it
already measures.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from longhaul.errors import ConfigError

SIGMA_TYPES = ("early", "late", "early_and_late")
_EDGE_OF = {"ocv_sigma_cell_rise": "rise", "ocv_sigma_cell_fall": "fall"}


@dataclass(frozen=True)
class SigmaTable:
    """One 1σ lookup table in SI units, flat and row-major with slew slowest."""

    slew_s: tuple[float, ...]
    load_f: tuple[float, ...]
    sigma_s: tuple[float, ...]

    def at(self, slew_s: float, load_f: float) -> float:
        """The bilinear interpolation at (slew, load), held at the grid's edges."""
        return _bilinear(self.slew_s, self.load_f, self.sigma_s, slew_s, load_f)


def _bracket(axis: tuple[float, ...], value: float) -> tuple[int, int, float]:
    """(low index, high index, fraction) of `value` on a sorted axis, clamped."""
    if len(axis) == 1 or value <= axis[0]:
        return 0, 0, 0.0
    if value >= axis[-1]:
        return len(axis) - 1, len(axis) - 1, 0.0
    for i in range(len(axis) - 1):
        if value <= axis[i + 1]:
            span = axis[i + 1] - axis[i]
            return i, i + 1, 0.0 if span == 0 else (value - axis[i]) / span
    return len(axis) - 1, len(axis) - 1, 0.0


def _bilinear(rows: tuple[float, ...], cols: tuple[float, ...],
              values: tuple[float, ...], row: float, col: float) -> float:
    i0, i1, fi = _bracket(rows, row)
    j0, j1, fj = _bracket(cols, col)
    n = len(cols)

    def v(i: int, j: int) -> float:
        return values[i * n + j]

    top = v(i0, j0) + (v(i0, j1) - v(i0, j0)) * fj
    bottom = v(i1, j0) + (v(i1, j1) - v(i1, j0)) * fj
    return top + (bottom - top) * fi


@dataclass(frozen=True)
class CellVariation:
    """The LVF tables of one cell, per output edge and sigma type."""

    rise_early: SigmaTable | None
    rise_late: SigmaTable | None
    fall_early: SigmaTable | None
    fall_late: SigmaTable | None

    def sigma(self, output_edge: str, slew_s: float, load_f: float) -> tuple[float, float]:
        """(early, late) 1σ delay spread in seconds; a missing table is 0."""
        early, late = (self.rise_early, self.rise_late) if output_edge == "rise" \
            else (self.fall_early, self.fall_late)
        return (0.0 if early is None else early.at(slew_s, load_f),
                0.0 if late is None else late.at(slew_s, load_f))


def _check_axis(axis: tuple[float, ...], name: str, table_name: str, where: str) -> None:
    if not axis:
        raise ConfigError(f"{where}: {table_name} has an empty {name} axis")
    for value in axis:
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise ConfigError(f"{where}: {table_name} {name} axis has non-finite value {value!r}")
    for i in range(len(axis) - 1):
        if axis[i] > axis[i + 1]:
            raise ConfigError(f"{where}: {table_name} {name} axis is not sorted")


def _oriented(table, where: str):
    """(slew axis, load axis, values with slew slowest) of a 2D sigma table."""
    roles = table.axis_roles()
    expected_roles = {"input_net_transition", "total_output_net_capacitance"}
    # A template may leave a role unresolved (None); that is not a two-axis table.
    if len(roles) != 2 or None in roles or set(roles) != expected_roles:
        raise ConfigError(
            f"{where}: {table.name} has axes {roles}, expected two-dimensional "
            f"input_net_transition x total_output_net_capacitance")
    slew_axis = roles.index("input_net_transition")
    load_axis = roles.index("total_output_net_capacitance")
    axes = (table.index_1, table.index_2)
    slew, load = tuple(axes[slew_axis]), tuple(axes[load_axis])
    _check_axis(slew, "slew", table.name, where)
    _check_axis(load, "load", table.name, where)
    values = tuple(table.values)
    expected = len(slew) * len(load)
    if len(values) != expected:
        raise ConfigError(
            f"{where}: {table.name} has {len(values)} values for a "
            f"{len(slew)}x{len(load)} grid")
    for value in values:
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or not math.isfinite(value) or value < 0):
            raise ConfigError(
                f"{where}: {table.name} sigma value must be finite and >= 0, got {value!r}")
    if slew_axis == 0 and load_axis == 1:
        return slew, load, values
    # Transpose: the source is row-major with index_1 slowest.
    n1, n2 = len(axes[0]), len(axes[1])
    return slew, load, tuple(values[i * n2 + j]
                             for j in range(n2) for i in range(n1))


def from_arc(arc, time_s: float, cap_f: float, where: str = "timing arc") -> CellVariation | None:
    """A timing arc's LVF tables in SI, or None when it has none."""
    found = {"rise": {}, "fall": {}}
    for table in arc.sigma_tables():
        edge = _EDGE_OF.get(table.name)
        if edge is None:
            continue
        kind = table.sigma_type or "early_and_late"
        if kind not in SIGMA_TYPES:
            raise ConfigError(f"{where}: {table.name} has sigma_type {kind!r}")
        slew, load, values = _oriented(table, where)
        converted = SigmaTable(
            tuple(v * time_s for v in slew), tuple(v * cap_f for v in load),
            tuple(v * time_s for v in values))
        for sigma_type in (("early", "late") if kind == "early_and_late" else (kind,)):
            found[edge][sigma_type] = converted
    if not any(found.values()):
        return None
    return CellVariation(
        rise_early=found["rise"].get("early"), rise_late=found["rise"].get("late"),
        fall_early=found["fall"].get("early"), fall_late=found["fall"].get("late"))


def rss(values) -> float:
    """Root sum of squares: independent 1σ contributions add in quadrature."""
    return math.sqrt(sum(v * v for v in values))


@dataclass(frozen=True)
class EdgeVariation:
    """One input-edge deck's RSS bounds: base delay and the early/late span around it."""

    edge: str
    base_s: float
    sigma_early_s: float
    sigma_late_s: float
    early_s: float
    late_s: float


@dataclass(frozen=True)
class VariationSummary:
    """The five headline numbers, for the edge with the largest late variation delay.

    Early and late are the nominal delay minus and plus N times the whole-route
    RSS 1σ; the window is their difference. Every edge's own values are kept in
    `edges` (rise first).
    """

    critical_edge: str
    base_s: float
    early_s: float
    late_s: float
    sigma_early_s: float
    sigma_late_s: float
    window_s: float
    edges: tuple[EdgeVariation, ...]


def _edge(edge: str, base_s: float, stage_early, stage_late,
          n_sigma: float) -> EdgeVariation:
    sigma_early, sigma_late = rss(stage_early), rss(stage_late)
    return EdgeVariation(edge, base_s, sigma_early, sigma_late,
                         base_s - n_sigma * sigma_early,
                         base_s + n_sigma * sigma_late)


def summarize(*, rise: tuple[float, tuple[float, ...], tuple[float, ...]],
              fall: tuple[float, tuple[float, ...], tuple[float, ...]],
              n_sigma: float) -> VariationSummary:
    """Summarize both edges; each is (base delay, per-stage early σ, per-stage late σ).

    Takes plain numbers rather than a ProbeResult so this module stays below the
    probe in the import order (the catalog builds on it).
    """
    edges = (_edge("rise", *rise, n_sigma), _edge("fall", *fall, n_sigma))
    # The edge whose late bound is worst; a tie keeps the earlier (rise).
    critical = max(edges, key=lambda e: e.late_s)
    return VariationSummary(
        critical_edge=critical.edge, base_s=critical.base_s,
        early_s=critical.early_s, late_s=critical.late_s,
        sigma_early_s=critical.sigma_early_s, sigma_late_s=critical.sigma_late_s,
        window_s=critical.late_s - critical.early_s, edges=edges)


def summarize_probe(probe, n_sigma: float) -> VariationSummary:
    """The summary of a probe's two edges (duck-typed to stay below the probe)."""
    return summarize(
        rise=(probe.delay_rise_s, probe.stage_sigma_rise_early_s,
              probe.stage_sigma_rise_late_s),
        fall=(probe.delay_fall_s, probe.stage_sigma_fall_early_s,
              probe.stage_sigma_fall_late_s),
        n_sigma=n_sigma)
