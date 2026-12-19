"""Signal measurements over nutmeg series: statistics, events, timing.

This module is the Python front end described by the prototype
design. ``NutmegSeries`` stays the storage kernel in Rust. A
``Signal`` wraps one series or an arithmetic or transform result
as a piecewise-linear function on a shared axis, so expressions
compose: ``get_signal(plot, "v(1)") + get_signal(plot, "v(2)")``
measures like any single series.

The vocabulary follows SPICE ``.MEAS``. Windows replace
``FROM`` and ``TO``. Event counts replace ``RISE=n``. Derived
results are ordinary Python values instead of ``PARAM`` strings.

Axis values stay in file units and are never converted. The
axis must be finite and strictly monotonic in either direction.
Statistics integrate with linear interpolation at window edges,
so non-uniform axes measure correctly. Crossings follow the
reader rule: exact threshold hits count once when the signs on
both sides differ, and flat runs and tangent touches never count.

Singular event searches raise ``NoEventError``. Plural searches
return an empty list. Failures that prevent a measurement raise
``ValueError``. Complex signals support point reads, arithmetic,
and transforms. Crossings and statistics need real signals, so
call ``magnitude()`` first on AC data.
"""

from __future__ import annotations

import math
from bisect import bisect_left
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, Sequence

from liberty_tools._native import NoEventError

if TYPE_CHECKING:
    from waveform_tools import NutmegPlot, NutmegSeries

__all__ = [
    "Bandwidth",
    "Crossing",
    "Direction",
    "Extremum",
    "Report",
    "Signal",
    "Window",
    "all_events",
    "as_signal",
    "average",
    "bandwidth",
    "combine",
    "crossing_between",
    "crossings",
    "crossings_between",
    "delay",
    "delay_between",
    "deriv_at",
    "duty_cycle",
    "event",
    "fall_time",
    "gain_db_at",
    "get_signal",
    "ghz",
    "hz",
    "integral",
    "khz",
    "mhz",
    "ms",
    "ns",
    "period",
    "periods",
    "pulse_width",
    "pulse_widths",
    "rise_time",
    "rms",
    "signals",
    "us",
]

Direction = Literal["rise", "fall", "cross"]
_DIRECTIONS = ("rise", "fall", "cross")


def _as_float(value: object, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{label} must be a float, not {type(value).__name__}")
    return float(value)


def _to_float(value: float | complex) -> float:
    if isinstance(value, complex):
        raise ValueError("expected a real value, not a complex value")
    return float(value)


@dataclass(frozen=True)
class Window:
    """Inclusive axis window. ``None`` means the axis extent."""

    start: float | None = None
    stop: float | None = None

    def __post_init__(self) -> None:
        for label, bound in (("start", self.start), ("stop", self.stop)):
            if bound is not None and not math.isfinite(bound):
                raise ValueError(f"non-finite measurement window {label} {bound}")
        if self.start is not None and self.stop is not None and self.start > self.stop:
            raise ValueError(
                f"measurement window start {self.start} is after stop {self.stop}"
            )

    @classmethod
    def between(cls, start: float, stop: float) -> Window:
        return cls(start=_as_float(start, "window start"), stop=_as_float(stop, "window stop"))

    def resolved(self, axis_min: float, axis_max: float) -> tuple[float, float]:
        lo = self.start if self.start is not None else axis_min
        hi = self.stop if self.stop is not None else axis_max
        return (lo, hi)


@dataclass(frozen=True)
class Crossing:
    """One threshold pass: axis position, level, and slope."""

    x: float
    threshold: float
    direction: Direction


@dataclass(frozen=True)
class Extremum:
    """Largest or smallest value in scope, with its axis position."""

    x: float
    value: float


@dataclass(frozen=True)
class Bandwidth:
    """Band where the signal stays within ``level_db`` of its peak."""

    low: float
    high: float
    width: float
    level_db: float


ResultValue = float | Crossing | Extremum | Bandwidth


class Report:
    """Named measurement results, keyed like SPICE ``.MEAS`` names."""

    def __init__(self) -> None:
        self._values: dict[str, ResultValue] = {}

    def record(self, name: str, value: ResultValue) -> None:
        self._values[name] = value

    def get(self, name: str) -> ResultValue:
        return self._values[name]

    def __getitem__(self, name: str) -> ResultValue:
        return self._values[name]

    def __setitem__(self, name: str, value: ResultValue) -> None:
        self._values[name] = value

    def as_dict(self) -> dict[str, ResultValue]:
        return dict(self._values)

    def items(self) -> list[tuple[str, ResultValue]]:
        return list(self._values.items())


class Signal:
    """One quantity on a shared axis, read as a piecewise-linear function.

    Build with ``get_signal`` or ``as_signal`` and combine with
    ``+``, ``-``, ``*``, and division. Operands must span the same
    axis range. Refined axes resample by interpolation, which is
    exact for piecewise-linear signals. Real and complex signals
    never mix. Indexing with a float reads one interpolated
    value, and indexing with a window slices by axis position.
    """

    def __init__(
        self,
        *,
        name: str,
        axis_name: str,
        axis: Sequence[float],
        values: Sequence[float | complex],
        kind: str = "",
        axis_imag_nonzero: bool = False,
    ) -> None:
        self._name = name
        self._axis_name = axis_name
        self._axis = tuple(float(v) for v in axis)
        self._values = tuple(values)
        self._kind = kind
        self._axis_imag_nonzero = axis_imag_nonzero
        self._axis_checked = False
        self._axis_error: str | None = None
        self._order = "single"
        self._asc_axis: tuple[float, ...] = ()
        self._asc_values: tuple[float | complex, ...] = ()

    @classmethod
    def from_series(cls, series: NutmegSeries) -> Signal:
        axis = series.axis_values()
        imag_nonzero = False
        if axis:
            try:
                series.value_at(axis[0])
            except ValueError as exc:
                imag_nonzero = "imaginary" in str(exc)
        return cls(
            name=series.name,
            axis_name=series.axis_name,
            axis=axis,
            values=series.values(),
            kind=series.kind,
            axis_imag_nonzero=imag_nonzero,
        )

    @property
    def name(self) -> str:
        return self._name

    @property
    def axis_name(self) -> str:
        return self._axis_name

    @property
    def kind(self) -> str:
        return self._kind

    def axis_values(self) -> list[float]:
        return list(self._axis)

    def values(self) -> list[float | complex]:
        return list(self._values)

    def is_complex(self) -> bool:
        return any(isinstance(v, complex) for v in self._values)

    def __len__(self) -> int:
        return len(self._values)

    def __repr__(self) -> str:
        return f"Signal(name={self._name!r}, points={len(self)})"

    def _check_axis(self) -> str:
        if self._axis_checked:
            if self._axis_error is not None:
                raise ValueError(self._axis_error)
            return self._order
        self._axis_checked = True
        error: str | None = None
        order = "single"
        if self._axis_imag_nonzero:
            error = (
                f"axis variable {self._axis_name!r} of signal {self._name!r} has a "
                "nonzero imaginary part; measurements need a real axis"
            )
        else:
            for index, value in enumerate(self._axis):
                if not math.isfinite(value):
                    error = f"non-finite axis value at point {index} for signal {self._name!r}"
                    break
        if error is None and len(self._axis) >= 2:
            increasing = all(b > a for a, b in zip(self._axis, self._axis[1:]))
            decreasing = all(b < a for a, b in zip(self._axis, self._axis[1:]))
            if increasing:
                order = "increasing"
            elif decreasing:
                order = "decreasing"
            else:
                error = (
                    f"axis {self._axis_name!r} for signal {self._name!r} "
                    "is not strictly monotonic"
                )
        self._axis_error = error
        self._order = order
        if error is not None:
            raise ValueError(error)
        if order == "decreasing":
            self._asc_axis = tuple(reversed(self._axis))
            self._asc_values = tuple(reversed(self._values))
        else:
            self._asc_axis = self._axis
            self._asc_values = self._values
        return order

    def _extent(self) -> tuple[float, float]:
        first = self._axis[0]
        last = self._axis[-1]
        return (min(first, last), max(first, last))

    def _real_values(self, action: str) -> list[float]:
        if self.is_complex():
            raise ValueError(
                f"{action} needs a real signal; signal {self._name!r} is complex "
                "(use magnitude())"
            )
        return [_to_float(v) for v in self._values]

    def _finite_at(self, index: int, ys: Sequence[float]) -> float:
        value = ys[index]
        if not math.isfinite(value):
            raise ValueError(f"non-finite value at point {index} for signal {self._name!r}")
        return value

    def value_at(self, x: float) -> float | complex:
        self._check_axis()
        if not self._axis:
            raise ValueError(f"signal {self._name!r} has no points to measure")
        fx = _as_float(x, "axis position")
        if not math.isfinite(fx):
            raise ValueError(f"non-finite measurement position {fx} for signal {self._name!r}")
        lo, hi = self._extent()
        if fx < lo or fx > hi:
            raise ValueError(
                f"position {fx} is outside the axis range [{lo}, {hi}] "
                f"for signal {self._name!r}"
            )
        asc_axis = self._asc_axis
        asc_values = self._asc_values
        complex_signal = self.is_complex()

        def checked(index: int) -> float:
            value = _to_float(asc_values[index])
            if not math.isfinite(value):
                file_index = index
                if self._order == "decreasing":
                    file_index = len(asc_axis) - 1 - index
                raise ValueError(
                    f"non-finite value at point {file_index} for signal {self._name!r}"
                )
            return value

        if len(asc_axis) == 1:
            if complex_signal:
                return asc_values[0]
            return checked(0)
        index = bisect_left(asc_axis, fx)
        if index < len(asc_axis) and asc_axis[index] == fx:
            if complex_signal:
                return asc_values[index]
            return checked(index)
        x0 = asc_axis[index - 1]
        x1 = asc_axis[index]
        fraction = (fx - x0) / (x1 - x0)
        if complex_signal:
            y0 = asc_values[index - 1]
            y1 = asc_values[index]
            return y0 + fraction * (y1 - y0)  # type: ignore[operator]
        y0 = checked(index - 1)
        y1 = checked(index)
        return y0 + fraction * (y1 - y0)

    def values_at(self, xs: Sequence[float]) -> list[float | complex]:
        return [self.value_at(x) for x in xs]

    def __getitem__(self, key: float | Window) -> float | complex | Signal:
        if isinstance(key, Window):
            return self.slice(key)
        if isinstance(key, bool) or not isinstance(key, (int, float)):
            raise TypeError(
                f"signal indices must be a float position or a Window, "
                f"not {type(key).__name__}"
            )
        return self.value_at(float(key))

    def slice(self, window: Window) -> Signal:
        self._check_axis()
        if not self._axis:
            raise ValueError(f"signal {self._name!r} has no points to measure")
        lo, hi = window.resolved(*self._extent())
        self.value_at(lo)
        self.value_at(hi)
        if lo == hi:
            xs: list[float] = [lo]
            ys: list[float | complex] = [self.value_at(lo)]
        else:
            xs = [lo] + [x for x in self._asc_axis if lo < x < hi] + [hi]
            ys = [self.value_at(x) for x in xs]
        if self._order == "decreasing":
            xs.reverse()
            ys.reverse()
        return Signal(
            name=self._name,
            axis_name=self._axis_name,
            axis=xs,
            values=ys,
            kind=self._kind,
        )

    def _window_pairs(self, window: Window | None) -> tuple[list[float], list[float]]:
        sliced = self.slice(window if window is not None else Window())
        pairs = sorted(zip(sliced._axis, (_to_float(v) for v in sliced._values)))
        return ([p[0] for p in pairs], [p[1] for p in pairs])

    @staticmethod
    def _trapz(xs: Sequence[float], ys: Sequence[float]) -> float:
        total = 0.0
        for i in range(len(xs) - 1):
            total += 0.5 * (ys[i] + ys[i + 1]) * (xs[i + 1] - xs[i])
        return total

    def _stat_width(self, xs: Sequence[float]) -> float:
        width = xs[-1] - xs[0]
        if width == 0.0:
            raise ValueError(f"zero-width measurement window for signal {self._name!r}")
        return width

    def average(self, window: Window | None = None) -> float:
        self._real_values("average")
        xs, ys = self._window_pairs(window)
        return self._trapz(xs, ys) / self._stat_width(xs)

    def integral(self, window: Window | None = None) -> float:
        self._real_values("integral")
        xs, ys = self._window_pairs(window)
        self._stat_width(xs)
        return self._trapz(xs, ys)

    def rms(self, window: Window | None = None) -> float:
        self._real_values("rms")
        xs, ys = self._window_pairs(window)
        width = self._stat_width(xs)
        return math.sqrt(self._trapz(xs, [y * y for y in ys]) / width)

    def stdev(self, window: Window | None = None) -> float:
        self._real_values("stdev")
        xs, ys = self._window_pairs(window)
        width = self._stat_width(xs)
        mean = self._trapz(xs, ys) / width
        return math.sqrt(self._trapz(xs, [(y - mean) ** 2 for y in ys]) / width)

    def median(self, window: Window | None = None) -> float:
        self._real_values("median")
        sliced = self.slice(window if window is not None else Window())
        ys = sorted(_to_float(v) for v in sliced._values)
        mid = len(ys) // 2
        if len(ys) % 2 == 1:
            return ys[mid]
        return 0.5 * (ys[mid - 1] + ys[mid])

    def minimum_in(self, window: Window | None = None) -> Extremum:
        self._real_values("minimum_in")
        sliced = self.slice(window if window is not None else Window())
        best_x = sliced._axis[0]
        best_y = _to_float(sliced._values[0])
        for x, raw in zip(sliced._axis[1:], sliced._values[1:]):
            y = _to_float(raw)
            if y < best_y:
                best_x = x
                best_y = y
        return Extremum(x=best_x, value=best_y)

    def maximum_in(self, window: Window | None = None) -> Extremum:
        self._real_values("maximum_in")
        sliced = self.slice(window if window is not None else Window())
        best_x = sliced._axis[0]
        best_y = _to_float(sliced._values[0])
        for x, raw in zip(sliced._axis[1:], sliced._values[1:]):
            y = _to_float(raw)
            if y > best_y:
                best_x = x
                best_y = y
        return Extremum(x=best_x, value=best_y)

    def peak_to_peak(self, window: Window | None = None) -> float:
        return self.maximum_in(window).value - self.minimum_in(window).value

    def peak(self, window: Window | None = None) -> Extremum:
        return self.maximum_in(window)

    @staticmethod
    def _validate_direction(direction: str) -> None:
        if direction not in _DIRECTIONS:
            raise ValueError(
                f"unknown direction {direction!r}: expected \"rise\", \"fall\", or \"cross\""
            )

    @staticmethod
    def _validate_nth(nth: int) -> None:
        if isinstance(nth, bool) or not isinstance(nth, int):
            raise TypeError(f"nth must be an int, not {type(nth).__name__}")
        if nth < 1:
            raise ValueError(f"nth must be at least 1, not {nth}")

    def crossings(
        self,
        threshold: float,
        *,
        direction: Direction = "cross",
        window: Window | None = None,
    ) -> list[Crossing]:
        self._validate_direction(direction)
        ys = self._real_values("event")
        self._check_axis()
        thr = _as_float(threshold, "threshold")
        if not math.isfinite(thr):
            raise ValueError(f"non-finite threshold {thr} for signal {self._name!r}")
        if not ys:
            return []
        lo, hi = (window if window is not None else Window()).resolved(*self._extent())
        for index in range(len(ys) - 1):
            x0 = self._axis[index]
            x1 = self._axis[index + 1]
            if max(x0, x1) >= lo and min(x0, x1) <= hi:
                self._finite_at(index, ys)
                self._finite_at(index + 1, ys)
        signs: list[int] = []
        for value in ys:
            if value > thr:
                signs.append(1)
            elif value < thr:
                signs.append(-1)
            else:
                signs.append(0)

        def slope_dir(i: int, j: int) -> Direction:
            dy = ys[j] - ys[i]
            dx = self._axis[j] - self._axis[i]
            return "rise" if dy * dx > 0.0 else "fall"

        def accepted(found: Direction) -> bool:
            return direction == "cross" or direction == found

        events: list[Crossing] = []
        index = 0
        while index < len(ys):
            if signs[index] == 0:
                run_start = index
                while index + 1 < len(ys) and signs[index + 1] == 0:
                    index += 1
                run_end = index
                if run_start > 0 and run_end + 1 < len(ys):
                    prev = run_start - 1
                    nxt = run_end + 1
                    if signs[prev] != signs[nxt]:
                        position = self._axis[run_start]
                        found = slope_dir(prev, nxt)
                        if lo <= position <= hi and accepted(found):
                            events.append(Crossing(position, thr, found))
                index += 1
                continue
            if (
                index + 1 < len(ys)
                and signs[index + 1] != 0
                and signs[index + 1] != signs[index]
            ):
                x0 = self._axis[index]
                x1 = self._axis[index + 1]
                y0 = ys[index]
                y1 = ys[index + 1]
                position = x0 + (thr - y0) * (x1 - x0) / (y1 - y0)
                found = slope_dir(index, index + 1)
                if lo <= position <= hi and accepted(found):
                    events.append(Crossing(position, thr, found))
            index += 1
        return events

    def all_events(
        self,
        threshold: float,
        *,
        direction: Direction = "cross",
        window: Window | None = None,
    ) -> list[Crossing]:
        return self.crossings(threshold, direction=direction, window=window)

    def _no_event(self, threshold: float, direction: str, nth: int) -> NoEventError:
        message = (
            f"no {direction} crossing #{nth} of {threshold} for signal {self._name!r}"
        )
        if self._axis:
            lo, hi = self._extent()
            message += f" in window [{lo}, {hi}]"
        return NoEventError(message)

    def event(
        self,
        threshold: float,
        *,
        direction: Direction = "cross",
        window: Window | None = None,
        nth: int = 1,
    ) -> Crossing:
        self._validate_nth(nth)
        found = self.crossings(threshold, direction=direction, window=window)
        if nth > len(found):
            raise self._no_event(_as_float(threshold, "threshold"), direction, nth)
        return found[nth - 1]

    def event_after(
        self,
        threshold: float,
        x: float,
        *,
        direction: Direction = "cross",
        nth: int = 1,
    ) -> Crossing:
        self._validate_nth(nth)
        fx = _as_float(x, "axis position")
        if not math.isfinite(fx):
            raise ValueError(f"non-finite axis position {fx} for signal {self._name!r}")
        found = [c for c in self.crossings(threshold, direction=direction) if c.x >= fx]
        if nth > len(found):
            raise self._no_event(_as_float(threshold, "threshold"), direction, nth)
        return found[nth - 1]

    def _derived(
        self,
        axis: Sequence[float],
        values: Sequence[float | complex],
        *,
        kind: str | None = None,
    ) -> Signal:
        return Signal(
            name=self._name,
            axis_name=self._axis_name,
            axis=axis,
            values=values,
            kind=self._kind if kind is None else kind,
        )

    def abs(self) -> Signal:
        """Absolute value with a virtual zero point at each crossing."""
        if self.is_complex():
            return self.magnitude()
        ys = [_to_float(v) for v in self._values]
        xs: list[float] = []
        out: list[float] = []
        for index, value in enumerate(ys):
            if index > 0:
                prev_x = self._axis[index - 1]
                prev_y = ys[index - 1]
                if (
                    math.isfinite(prev_y)
                    and math.isfinite(value)
                    and prev_y * value < 0.0
                ):
                    root = prev_x + (0.0 - prev_y) * (self._axis[index] - prev_x) / (
                        value - prev_y
                    )
                    xs.append(root)
                    out.append(0.0)
            xs.append(self._axis[index])
            out.append(abs(value))
        return self._derived(xs, out)

    def magnitude(self) -> Signal:
        """Modulus with a virtual closest-approach point per segment."""
        if not self.is_complex():
            raise ValueError(
                f"magnitude() needs a complex signal; signal {self._name!r} is real"
            )
        zs = [complex(v) for v in self._values]
        xs: list[float] = []
        out: list[float] = []
        for index, z in enumerate(zs):
            if index > 0:
                prev_z = zs[index - 1]
                delta = z - prev_z
                denom = (delta * delta.conjugate()).real
                if denom > 0.0:
                    t = -(prev_z * delta.conjugate()).real / denom
                    if 0.0 < t < 1.0:
                        span = self._axis[index] - self._axis[index - 1]
                        xs.append(self._axis[index - 1] + t * span)
                        out.append(abs(prev_z + t * delta))
            xs.append(self._axis[index])
            out.append(abs(z))
        return self._derived(xs, out)

    def phase(self, *, degrees: bool = True) -> Signal:
        """Per-point phase in degrees or radians, without unwrapping."""
        if not self.is_complex():
            raise ValueError(
                f"phase() needs a complex signal; signal {self._name!r} is real"
            )
        out = [math.atan2(complex(v).imag, complex(v).real) for v in self._values]
        if degrees:
            out = [math.degrees(a) for a in out]
        return self._derived(self._axis, out)

    def real(self) -> Signal:
        return self._derived(
            self._axis,
            [complex(v).real if isinstance(v, complex) else float(v) for v in self._values],
        )

    def imag(self) -> Signal:
        return self._derived(
            self._axis,
            [complex(v).imag if isinstance(v, complex) else 0.0 for v in self._values],
        )

    def db(self, *, power: bool = False) -> Signal:
        """Decibels of magnitude: 20log10 by default, 10log10 for power."""
        out: list[float] = []
        for value in self._values:
            if power and not isinstance(value, complex) and float(value) < 0.0:
                raise ValueError(
                    f"db(power=True) needs non-negative values for signal {self._name!r}"
                )
            mag = abs(value)
            if mag == 0.0:
                out.append(float("-inf"))
            elif power:
                out.append(10.0 * math.log10(mag))
            else:
                out.append(20.0 * math.log10(mag))
        return self._derived(self._axis, out, kind="")

    def derivative(self) -> Signal:
        """Per-point slope dy/dx with one-sided ends."""
        self._check_axis()
        if len(self._axis) < 2:
            raise ValueError(f"derivative needs at least 2 points for signal {self._name!r}")
        vals = self._values
        out: list[float | complex] = []
        for i in range(len(vals)):
            if i == 0:
                j, k = 0, 1
            elif i == len(vals) - 1:
                j, k = i - 1, i
            else:
                j, k = i - 1, i + 1
            out.append((vals[k] - vals[j]) / (self._axis[k] - self._axis[j]))
        return self._derived(self._axis, out, kind="")

    def deriv_at(self, x: float) -> float:
        if self.is_complex():
            raise ValueError(
                f"deriv_at needs a real signal; signal {self._name!r} is complex"
            )
        result = self.derivative().value_at(x)
        return _to_float(result)

    def cumulative_integral(self) -> Signal:
        """Running trapezoidal integral from the first point."""
        zero: float | complex = 0j if self.is_complex() else 0.0
        out: list[float | complex] = []
        total: float | complex = zero
        for i, value in enumerate(self._values):
            if i > 0:
                dx = self._axis[i] - self._axis[i - 1]
                total = total + 0.5 * (self._values[i - 1] + value) * dx  # type: ignore[operator]
            out.append(total)
        return self._derived(self._axis, out, kind="")

    def _combine(
        self,
        other: Signal,
        symbol: str,
        func,
    ) -> Signal:
        if self.is_complex() != other.is_complex():
            raise ValueError(
                "cannot mix real and complex signals "
                "(use magnitude(), real(), or imag() first)"
            )
        self._check_axis()
        other._check_axis()
        if not self._axis or not other._axis:
            raise ValueError(
                f"cannot combine signals with no points: {self._name!r}, {other._name!r}"
            )
        if self._extent() != other._extent():
            raise ValueError(
                f"signals {self._name!r} and {other._name!r} do not share "
                "the same axis range"
            )
        if self._axis == other._axis:
            xs = list(self._axis)
            vals = [func(a, b) for a, b in zip(self._values, other._values)]
        else:
            merged = sorted(set(self._axis) | set(other._axis))
            if self._order == "decreasing":
                merged.reverse()
            xs = merged
            vals = [func(self.value_at(x), other.value_at(x)) for x in xs]
        kind = self._kind if self._kind == other._kind else ""
        return Signal(
            name=f"({self._name} {symbol} {other._name})",
            axis_name=self._axis_name,
            axis=xs,
            values=vals,
            kind=kind,
        )

    def _scalar_op(self, other: float, symbol: str, func, reverse: bool) -> Signal:
        label = repr(other)
        if reverse:
            vals = [func(other, v) for v in self._values]
            name = f"({label} {symbol} {self._name})"
        else:
            vals = [func(v, other) for v in self._values]
            name = f"({self._name} {symbol} {label})"
        return Signal(
            name=name,
            axis_name=self._axis_name,
            axis=self._axis,
            values=vals,
            kind=self._kind,
            axis_imag_nonzero=self._axis_imag_nonzero,
        )

    def __add__(self, other: object) -> Signal:
        if isinstance(other, Signal):
            return self._combine(other, "+", lambda a, b: a + b)
        if isinstance(other, (int, float)) and not isinstance(other, bool):
            return self._scalar_op(float(other), "+", lambda a, b: a + b, False)
        return NotImplemented

    def __radd__(self, other: object) -> Signal:
        if isinstance(other, (int, float)) and not isinstance(other, bool):
            return self._scalar_op(float(other), "+", lambda a, b: a + b, True)
        return NotImplemented

    def __sub__(self, other: object) -> Signal:
        if isinstance(other, Signal):
            return self._combine(other, "-", lambda a, b: a - b)
        if isinstance(other, (int, float)) and not isinstance(other, bool):
            return self._scalar_op(float(other), "-", lambda a, b: a - b, False)
        return NotImplemented

    def __rsub__(self, other: object) -> Signal:
        if isinstance(other, (int, float)) and not isinstance(other, bool):
            return self._scalar_op(float(other), "-", lambda a, b: a - b, True)
        return NotImplemented

    def __mul__(self, other: object) -> Signal:
        if isinstance(other, Signal):
            return self._combine(other, "*", lambda a, b: a * b)
        if isinstance(other, (int, float)) and not isinstance(other, bool):
            return self._scalar_op(float(other), "*", lambda a, b: a * b, False)
        return NotImplemented

    def __rmul__(self, other: object) -> Signal:
        if isinstance(other, (int, float)) and not isinstance(other, bool):
            return self._scalar_op(float(other), "*", lambda a, b: a * b, True)
        return NotImplemented

    def __truediv__(self, other: object) -> Signal:
        if isinstance(other, Signal):
            return self._combine(other, "/", lambda a, b: a / b)
        if isinstance(other, (int, float)) and not isinstance(other, bool):
            return self._scalar_op(float(other), "/", lambda a, b: a / b, False)
        return NotImplemented

    def __rtruediv__(self, other: object) -> Signal:
        if isinstance(other, (int, float)) and not isinstance(other, bool):
            return self._scalar_op(float(other), "/", lambda a, b: a / b, True)
        return NotImplemented

    def __neg__(self) -> Signal:
        return self._derived(self._axis, [-v for v in self._values])

    def _levels(
        self,
        window: Window | None,
        low: float,
        high: float,
    ) -> tuple[float, float]:
        lo_frac = _as_float(low, "low")
        hi_frac = _as_float(high, "high")
        if not (math.isfinite(lo_frac) and math.isfinite(hi_frac)) or not (
            0.0 <= lo_frac < hi_frac <= 1.0
        ):
            raise ValueError(
                f"levels must satisfy 0 <= low < high <= 1, not low={low}, high={high}"
            )
        ymin = self.minimum_in(window).value
        ymax = self.maximum_in(window).value
        if ymax == ymin:
            raise ValueError(f"signal {self._name!r} is flat in the window; levels are undefined")
        span = ymax - ymin
        return (ymin + lo_frac * span, ymin + hi_frac * span)

    def _after_in_file(self, candidate: Crossing, reference: Crossing) -> bool:
        if self._order == "decreasing":
            return candidate.x <= reference.x
        return candidate.x >= reference.x

    def rise_time(
        self,
        *,
        window: Window | None = None,
        low: float = 0.1,
        high: float = 0.9,
    ) -> float:
        lo_level, hi_level = self._levels(window, low, high)
        start = self.event(lo_level, direction="rise", window=window)
        for cand in self.crossings(hi_level, direction="rise", window=window):
            if self._after_in_file(cand, start):
                return abs(cand.x - start.x)
        raise NoEventError(
            f"no rising crossing of high level {hi_level} after low level "
            f"{lo_level} for signal {self._name!r}"
        )

    def fall_time(
        self,
        *,
        window: Window | None = None,
        low: float = 0.1,
        high: float = 0.9,
    ) -> float:
        lo_level, hi_level = self._levels(window, low, high)
        start = self.event(hi_level, direction="fall", window=window)
        for cand in self.crossings(lo_level, direction="fall", window=window):
            if self._after_in_file(cand, start):
                return abs(cand.x - start.x)
        raise NoEventError(
            f"no falling crossing of low level {lo_level} after high level "
            f"{hi_level} for signal {self._name!r}"
        )

    @staticmethod
    def _validate_pulse_direction(direction: str) -> None:
        if direction not in ("rise", "fall"):
            raise ValueError(
                f"direction must be \"rise\" or \"fall\" here, not {direction!r}"
            )

    def pulse_widths(
        self,
        threshold: float,
        *,
        direction: Direction = "rise",
        window: Window | None = None,
    ) -> list[float]:
        self._validate_pulse_direction(direction)
        events = self.crossings(threshold, direction="cross", window=window)
        widths: list[float] = []
        for first, second in zip(events, events[1:]):
            if first.direction == direction and second.direction != direction:
                widths.append(abs(second.x - first.x))
        return widths

    def pulse_width(
        self,
        threshold: float,
        *,
        direction: Direction = "rise",
        window: Window | None = None,
    ) -> float:
        widths = self.pulse_widths(threshold, direction=direction, window=window)
        if not widths:
            raise NoEventError(
                f"no complete {direction} pulse at {threshold} for signal {self._name!r}"
            )
        return widths[0]

    def periods(
        self,
        threshold: float,
        *,
        direction: Direction = "rise",
        window: Window | None = None,
    ) -> list[float]:
        self._validate_pulse_direction(direction)
        seq = [
            c
            for c in self.crossings(threshold, direction="cross", window=window)
            if c.direction == direction
        ]
        return [abs(b.x - a.x) for a, b in zip(seq, seq[1:])]

    def period(
        self,
        threshold: float,
        *,
        direction: Direction = "rise",
        window: Window | None = None,
    ) -> float:
        values = self.periods(threshold, direction=direction, window=window)
        if not values:
            raise NoEventError(
                f"no second {direction} crossing of {threshold} for signal {self._name!r}"
            )
        return values[0]

    def duty_cycle(
        self,
        threshold: float,
        *,
        window: Window | None = None,
    ) -> float:
        thr = _as_float(threshold, "threshold")
        if not math.isfinite(thr):
            raise ValueError(f"non-finite threshold {thr} for signal {self._name!r}")
        self._real_values("duty_cycle")
        win = window if window is not None else Window()
        xs, ys = self._window_pairs(win)
        width = xs[-1] - xs[0]
        if width == 0.0:
            raise ValueError(f"zero-width measurement window for signal {self._name!r}")
        events = sorted(self.crossings(thr, window=win), key=lambda c: c.x)
        above = ys[0] > thr
        high_time = 0.0
        prev_x = xs[0]
        for crossing in events:
            if above:
                high_time += crossing.x - prev_x
            above = not above
            prev_x = crossing.x
        if above:
            high_time += xs[-1] - prev_x
        return high_time / width

    def bandwidth(
        self,
        *,
        level_db: float = -3.0,
        window: Window | None = None,
    ) -> Bandwidth:
        level = _as_float(level_db, "level_db")
        if not math.isfinite(level):
            raise ValueError(f"non-finite level_db {level} for signal {self._name!r}")
        top = self.maximum_in(window)
        if top.value <= 0.0:
            raise ValueError(f"bandwidth needs a positive peak for signal {self._name!r}")
        reference = top.value * (10.0 ** (level / 20.0))
        events = sorted(self.crossings(reference, window=window), key=lambda c: c.x)
        lows = [c.x for c in events if c.x <= top.x]
        highs = [c.x for c in events if c.x >= top.x]
        if not lows:
            raise NoEventError(
                f"signal {self._name!r} never falls to {level} dB of peak "
                f"{top.value} below {top.x}"
            )
        if not highs:
            raise NoEventError(
                f"signal {self._name!r} never falls to {level} dB of peak "
                f"{top.value} above {top.x}"
            )
        low = max(lows)
        high = min(highs)
        return Bandwidth(low=low, high=high, width=high - low, level_db=level)

    def gain_db_at(self, x: float) -> float:
        mag = abs(self.value_at(x))
        if mag == 0.0:
            return float("-inf")
        return 20.0 * math.log10(mag)


def as_signal(series: NutmegSeries) -> Signal:
    """Wrap one series without changing its values."""
    return Signal.from_series(series)


def get_signal(plot: NutmegPlot, name: str) -> Signal:
    """``plot.variable(name)`` as a Signal. KeyError if absent."""
    return as_signal(plot.variable(name))


def signals(plot: NutmegPlot, *, kind: str | None = None) -> list[Signal]:
    """Every variable as a Signal, in file order, duplicates kept.

    With ``kind``, only variables whose type word matches
    case-insensitively, for example ``kind="voltage"``.
    """
    if kind is not None and not isinstance(kind, str):
        raise TypeError(f"kind must be a str or None, not {type(kind).__name__}")
    wanted = kind.lower() if kind is not None else None
    out: list[Signal] = []
    for index, variable in enumerate(plot.variables()):
        if wanted is not None and variable.kind.lower() != wanted:
            continue
        out.append(as_signal(plot.series(index)))
    return out


def combine(items: Sequence[Signal]) -> Signal:
    """Sum of signals on a shared axis. Empty input: ValueError."""
    seq = list(items)
    if not seq:
        raise ValueError("combine needs at least one signal")
    result = seq[0]
    for item in seq[1:]:
        result = result + item
    return result


def average(signal: Signal, window: Window | None = None) -> float:
    return signal.average(window)


def integral(signal: Signal, window: Window | None = None) -> float:
    return signal.integral(window)


def rms(signal: Signal, window: Window | None = None) -> float:
    return signal.rms(window)


def deriv_at(signal: Signal, x: float) -> float:
    return signal.deriv_at(x)


def bandwidth(
    signal: Signal,
    *,
    level_db: float = -3.0,
    window: Window | None = None,
) -> Bandwidth:
    return signal.bandwidth(level_db=level_db, window=window)


def gain_db_at(signal: Signal, x: float) -> float:
    return signal.gain_db_at(x)


def crossings(
    signal: Signal,
    threshold: float,
    *,
    direction: Direction = "cross",
    window: Window | None = None,
) -> list[Crossing]:
    return signal.crossings(threshold, direction=direction, window=window)


def all_events(
    signal: Signal,
    threshold: float,
    *,
    direction: Direction = "cross",
    window: Window | None = None,
) -> list[Crossing]:
    return signal.all_events(threshold, direction=direction, window=window)


def event(
    signal: Signal,
    threshold: float,
    *,
    direction: Direction = "cross",
    window: Window | None = None,
    nth: int = 1,
) -> Crossing:
    return signal.event(threshold, direction=direction, window=window, nth=nth)


def crossing_between(
    first: Signal,
    second: Signal,
    *,
    direction: Direction = "cross",
    window: Window | None = None,
) -> Crossing:
    """First crossing of ``first`` against ``second`` (difference 0)."""
    return (first - second).event(0.0, direction=direction, window=window)


def crossings_between(
    first: Signal,
    second: Signal,
    *,
    direction: Direction = "cross",
    window: Window | None = None,
) -> list[Crossing]:
    return (first - second).crossings(0.0, direction=direction, window=window)


def delay_between(first: Crossing, second: Crossing) -> float:
    """``second.x - first.x``: the TRIG/TARG result as subtraction."""
    return second.x - first.x


def delay(
    source: Signal,
    dest: Signal,
    *,
    threshold: float,
    direction: Direction = "cross",
    window: Window | None = None,
) -> float:
    """``dest`` event position minus ``source`` event position."""
    dest_event = dest.event(threshold, direction=direction, window=window)
    source_event = source.event(threshold, direction=direction, window=window)
    return dest_event.x - source_event.x


def rise_time(
    signal: Signal,
    *,
    window: Window | None = None,
    low: float = 0.1,
    high: float = 0.9,
) -> float:
    return signal.rise_time(window=window, low=low, high=high)


def fall_time(
    signal: Signal,
    *,
    window: Window | None = None,
    low: float = 0.1,
    high: float = 0.9,
) -> float:
    return signal.fall_time(window=window, low=low, high=high)


def pulse_width(
    signal: Signal,
    threshold: float,
    *,
    direction: Direction = "rise",
    window: Window | None = None,
) -> float:
    return signal.pulse_width(threshold, direction=direction, window=window)


def pulse_widths(
    signal: Signal,
    threshold: float,
    *,
    direction: Direction = "rise",
    window: Window | None = None,
) -> list[float]:
    return signal.pulse_widths(threshold, direction=direction, window=window)


def period(
    signal: Signal,
    threshold: float,
    *,
    direction: Direction = "rise",
    window: Window | None = None,
) -> float:
    return signal.period(threshold, direction=direction, window=window)


def periods(
    signal: Signal,
    threshold: float,
    *,
    direction: Direction = "rise",
    window: Window | None = None,
) -> list[float]:
    return signal.periods(threshold, direction=direction, window=window)


def duty_cycle(
    signal: Signal,
    threshold: float,
    *,
    window: Window | None = None,
) -> float:
    return signal.duty_cycle(threshold, window=window)


def _scaled(value: float, factor: float, label: str) -> float:
    return _as_float(value, label) * factor


def ns(value: float) -> float:
    return _scaled(value, 1e-9, "nanoseconds")


def us(value: float) -> float:
    return _scaled(value, 1e-6, "microseconds")


def ms(value: float) -> float:
    return _scaled(value, 1e-3, "milliseconds")


def hz(value: float) -> float:
    return _scaled(value, 1.0, "hertz")


def khz(value: float) -> float:
    return _scaled(value, 1e3, "kilohertz")


def mhz(value: float) -> float:
    return _scaled(value, 1e6, "megahertz")


def ghz(value: float) -> float:
    return _scaled(value, 1e9, "gigahertz")
