"""Grid arithmetic shared by the GUI sliders and the sweep tool.

A grid is anchor + index * step, rounded to the step's decimals so a value is
the same float wherever it is computed.
"""
import math


def decimals(step: float) -> int:
    text = f"{step:.10g}"
    return len(text.split(".")[1]) if "." in text else 0


def value_at(anchor: float, step: float, index: int) -> float:
    return round(anchor + index * step, decimals(step))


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
