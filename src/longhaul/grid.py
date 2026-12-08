"""Grid arithmetic shared by the GUI sliders and the sweep tool.

A grid is anchor + index * step, rounded to the decimal precision of both the
anchor and the step, so a value is the same float wherever it is computed and
the anchor's own digits survive. The precision is read from the decimal
representation, so scientific notation such as 1e-6 keeps its six places.
"""
import math
from decimal import Decimal


def _places(value: float) -> int:
    exponent = Decimal(repr(float(value))).normalize().as_tuple().exponent
    return max(0, -exponent)


def decimals(value: float, step: float | None = None) -> int:
    """The decimal places needed for `value` and, when given, `step`."""
    return max(_places(value), 0 if step is None else _places(step))


def value_at(anchor: float, step: float, index: int) -> float:
    return round(anchor + index * step, decimals(anchor, step))


def index_of(value: float, anchor: float, step: float) -> int:
    return round((value - anchor) / step)


def snap(value: float, anchor: float, step: float, low: float, high: float) -> float:
    """The grid value nearest `value` among the grid points inside [low, high]."""
    first = math.ceil((low - anchor) / step - 1e-9)
    last = math.floor((high - anchor) / step + 1e-9) if math.isfinite(high) else None
    if last is not None and last < first:
        raise ValueError(f"no grid point of step {step} lies in [{low}, {high}]")
    index = index_of(value, anchor, step)
    index = max(index, first) if last is None else min(max(index, first), last)
    return value_at(anchor, step, index)


def spaced(first: int, last: int, count: int) -> list[int]:
    """`count` indices spread evenly from `first` to `last` inclusive."""
    if count < 1:
        raise ValueError(f"count must be at least 1, got {count}")
    if count == 1:
        return [first]
    return sorted({round(first + k * (last - first) / (count - 1)) for k in range(count)})
