"""The starting stage count, estimated from the repeater's Liberty tables.

The load at which the repeater's output transition equals the transition
limit bounds the load each stage may carry; dividing the wire's effective
cap by that budget (less the next stage's input cap) estimates how many
stages the route needs. The scan still probes and decides; this only
chooses where it starts.
"""

import math
from dataclasses import dataclass

from longhaul.catalog import Cell, TransitionTable
from longhaul.model import RouteInputs, WireModel
from longhaul.sides import Aggressor


def _interp(xs: tuple[float, ...], ys: tuple[float, ...], x: float) -> float:
    """Piecewise-linear interpolation at `x`, extrapolated along the end segments."""
    if len(xs) == 1:
        return ys[0]
    if x <= xs[0]:
        i = 0
    elif x >= xs[-1]:
        i = len(xs) - 2
    else:
        i = next(k for k in range(len(xs) - 1) if xs[k] <= x <= xs[k + 1])
    if xs[i + 1] == xs[i]:
        return ys[i]
    return ys[i] + (x - xs[i]) * (ys[i + 1] - ys[i]) / (xs[i + 1] - xs[i])


def load_at_transition(table: TransitionTable, max_tran_s: float) -> float:
    """The load (F) at which `table`'s transition equals `max_tran_s`.

    Each load column is interpolated in input slew at `max_tran_s` first;
    the result is then inverted piecewise-linearly along the loads,
    extrapolating along the end segment past either end. Flat segments are
    skipped, and the load is clamped at 0.
    """
    loads = table.loads_f
    values = tuple(_interp(table.slews_s, tuple(row[j] for row in table.values_s),
                           max_tran_s)
                   for j in range(len(loads)))

    def segment_load(i: int) -> float:
        return loads[i] + (max_tran_s - values[i]) * (loads[i + 1] - loads[i]) \
            / (values[i + 1] - values[i])

    for i in range(len(values) - 1):
        if values[i] == values[i + 1]:
            continue
        if min(values[i], values[i + 1]) <= max_tran_s <= max(values[i], values[i + 1]):
            return max(0.0, segment_load(i))
    live = [i for i in range(len(values) - 1) if values[i] != values[i + 1]]
    if not live:
        return loads[-1] if max_tran_s > values[-1] else loads[0]
    i = live[0] if max_tran_s < min(values) else live[-1]
    return max(0.0, segment_load(i))


def load_limit_f(cell: Cell, max_tran_s: float) -> float | None:
    """The smallest transition-equals-limit load over the cell's tables, or None."""
    if not cell.transition_tables:
        return None
    return min(load_at_transition(table, max_tran_s) for table in cell.transition_tables)


def coupling_factor(aggressor: Aggressor) -> float:
    """The factor the estimate applies to one active neighbor's coupling cap.

    A neighbor that switches the same way as the victim, with its repeaters
    aligned (no stagger) and no phase lag, moves with the victim stage for
    stage: its coupling cap carries no charge (0x). Every other active
    neighbor counts as an opposite switch (2x).
    """
    if aggressor.mode == "same" and aggressor.stagger == 0 and aggressor.phase_deg == 0:
        return 0.0
    return 2.0


@dataclass(frozen=True)
class StageSeed:
    n: int
    load_limit_f: float | None
    c_per_um_f: float | None
    note: str  # the progress line


def stage_seed(cell: Cell, wire: WireModel | None, route: RouteInputs,
               max_tran_ns: float, max_stages: int) -> StageSeed:
    """Where the stage scan starts for this route, and the line that says why."""
    limit = load_limit_f(cell, max_tran_ns * 1e-9)
    if wire is None:
        return StageSeed(1, limit, None, "starting at N=1: no wire model")
    if limit is None:
        return StageSeed(1, None, None,
                         f"starting at N=1: {cell.name} has no usable "
                         "Liberty transition table")
    # Each neighbor carries half the wire's lateral coupling cap.
    factors = (coupling_factor(route.sides.left), coupling_factor(route.sides.right))
    if route.sides.active:
        c_eff = wire.c_ground_f_per_um + sum(factors) * wire.c_couple_unscaled_f_per_um / 2
    else:
        c_eff = wire.c_f_per_um
    c_in = cell.input_cap_f
    if limit <= c_in:
        return StageSeed(
            max_stages, limit, c_eff,
            f"starting at N={max_stages}: {cell.name} reaches {max_tran_ns:g} ns "
            f"at {limit * 1e15:.0f} fF, under its own {c_in * 1e15:.1f} fF input")
    n = min(max_stages, max(1, math.ceil(c_eff * route.length_um / (limit - c_in))))
    note = (f"starting at N={n}: {cell.name} reaches {max_tran_ns:g} ns "
            f"at {limit * 1e15:.0f} fF; wire {c_eff * 1e18:.0f} aF/um")
    if route.sides.active:
        left, right = factors
        note += (f" (neighbor coupling x{left:g})" if left == right
                 else f" (neighbor coupling x{left:g} left, x{right:g} right)")
    return StageSeed(n, limit, c_eff, note)
