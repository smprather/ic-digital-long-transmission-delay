"""Simulator-neutral measurement specifications and their evaluation.

A deck builder records what to measure as `Measure` specs. ngspice renders
them as `meas` lines; other backends evaluate the same specs in Python from
the simulated waveforms, following ngspice `meas` semantics: crossings are
found independently (from the crossing's `after_s` when set) and linearly
interpolated, and avg/integ use the trapezoid rule with linearly
interpolated end points.
"""

import bisect
import itertools
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from longhaul.errors import MeasurementMissing, SimulationFailed


@dataclass(frozen=True)
class Signal:
    """A waveform a measure reads: a node voltage, or a source current.

    `kind` is `"v"` for a node voltage or `"i"` for the current into a voltage
    source's positive terminal. `name` is the node name, or the source's
    element name exactly as the deck writes it (for example `"VSENSE"`).
    """

    kind: str
    name: str


@dataclass(frozen=True)
class Crossing:
    """The first crossing of `level` by `signal` in direction `edge` at or
    after `after_s` (the start of the window it belongs to)."""

    signal: Signal
    level: float
    edge: str  # "rise" or "fall"
    after_s: float = 0.0


@dataclass(frozen=True)
class Measure:
    """One named measurement. `when` uses `targ`.

    `avg` and `integ` run over a window: fixed seconds by `start_s`/`stop_s`,
    or an earlier measure's value by `start_at`/`stop_at`.
    """

    name: str
    kind: str  # "trig_targ", "when", "avg" or "integ"
    trig: Crossing | None = None
    targ: Crossing | None = None
    signal: Signal | None = None
    start_s: float = 0.0
    stop_s: float | None = None
    start_at: str | None = None
    stop_at: str | None = None


def _crossing_time(time: Sequence[float], values: Sequence[float],
                   crossing: Crossing) -> float | None:
    level = crossing.level
    for i in range(1, min(len(time), len(values))):
        prev, curr = values[i - 1], values[i]
        if crossing.edge == "rise":
            hit = prev < level <= curr
        else:
            hit = prev > level >= curr
        if hit:
            span = curr - prev
            if span == 0:
                return None
            at = time[i - 1] + (level - prev) * (time[i] - time[i - 1]) / span
            if at >= crossing.after_s:
                return at
    return None


def _value_at(time: Sequence[float], values: Sequence[float], at: float) -> float:
    """The piecewise-linear value at `at`, clamped to the end samples outside."""
    if at <= time[0]:
        return values[0]
    if at >= time[-1]:
        return values[-1]
    i = bisect.bisect_right(time, at) - 1
    t0, t1 = time[i], time[i + 1]
    if t1 == t0:
        return values[i]
    return values[i] + (values[i + 1] - values[i]) * (at - t0) / (t1 - t0)


def _integral(time: Sequence[float], values: Sequence[float],
              start: float, stop: float) -> float | None:
    """The trapezoidal area over [start, stop], or None when the window reaches
    outside the simulated interval: no area is made up from clamped ends. A
    window edge within rounding of the first or last sample counts as inside."""
    if not time:
        return None
    slack = max(1e-18, 1e-9 * abs(time[-1] - time[0]))
    if start < time[0] - slack or stop > time[-1] + slack:
        return None
    start, stop = max(start, time[0]), min(stop, time[-1])
    knots = [start] + [t for t in time if start < t < stop] + [stop]
    total = 0.0
    for a, b in itertools.pairwise(knots):
        total += 0.5 * (_value_at(time, values, a) + _value_at(time, values, b)) * (b - a)
    return total


def evaluate(measures: Sequence[Measure], time: Sequence[float],
             signals: Mapping[Signal, Sequence[float]]) -> dict[str, float]:
    """Evaluate the measures in order over the waveforms; omit any it cannot.

    `stop_at` reads an earlier measure's result, so a missing earlier measure
    leaves the later one out too.
    """
    times = list(time)
    results: dict[str, float] = {}

    def series(signal: Signal | None) -> Sequence[float] | None:
        if signal is None or signal not in signals or not times:
            return None
        values = signals[signal]
        return values if len(values) == len(times) else None

    def crossing_time(crossing: Crossing | None) -> float | None:
        if crossing is None:
            return None
        values = series(crossing.signal)
        return None if values is None else _crossing_time(times, values, crossing)

    for measure in measures:
        value: float | None = None
        if measure.kind == "trig_targ":
            trig = crossing_time(measure.trig)
            targ = crossing_time(measure.targ)
            value = None if trig is None or targ is None else targ - trig
        elif measure.kind == "when":
            value = crossing_time(measure.targ)
        elif measure.kind in ("avg", "integ"):
            values = series(measure.signal)
            start = measure.start_s
            stop = measure.stop_s
            if measure.start_at:
                start = results.get(measure.start_at)
            if measure.stop_at:
                stop = results.get(measure.stop_at)
            if (values is not None and start is not None and stop is not None
                    and stop > start):
                area = _integral(times, values, start, stop)
                if area is not None:
                    value = area if measure.kind == "integ" else area / (stop - start)
        if value is not None and math.isfinite(value):
            results[measure.name] = value
    return results


_NAME = re.compile(r"[a-z][a-z0-9_]{0,31}\Z")


def check_measure_names(measures: Sequence[Measure]) -> None:
    """Refuse a measure list no simulator dialect can name safely.

    Names are lowercase, start with a letter, use letters/digits/underscore and
    are at most 32 characters, unique ignoring case. A window reference must
    name an earlier measure in the list.
    """
    seen: set[str] = set()
    for measure in measures:
        if _NAME.fullmatch(measure.name) is None:
            raise ValueError(
                f"measure name {measure.name!r} is not portable: use lowercase "
                f"letters, digits and _, starting with a letter, at most 32 "
                f"characters")
        lowered = measure.name.lower()
        if lowered in seen:
            raise ValueError(
                f"measure name {measure.name!r} duplicates another ignoring case")
        for field in ("start_at", "stop_at"):
            reference = getattr(measure, field)
            if reference is not None and reference not in seen:
                raise ValueError(
                    f"measure {measure.name!r}: {field} {reference!r} does not "
                    f"name an earlier measure")
        seen.add(lowered)


def check_measurements(found: Mapping[str, float], names: Sequence[str],
                       optional: Sequence[str] = ()) -> dict[str, float]:
    """The named measurements from `found`, raising as ngspice parsing always has.

    Missing or non-finite values raise MeasurementMissing; a non-positive
    `tr_*` raises SimulationFailed. Name lookup is case-insensitive, as
    simulator output casing is not consistent. Names in `optional` may be
    missing or non-finite and are then left out of the result.
    """
    lowered = {name.lower(): value for name, value in found.items()}
    optional_lower = {n.lower() for n in optional}
    missing = [n for n in names if n.lower() not in optional_lower
               and (n.lower() not in lowered or not math.isfinite(lowered[n.lower()]))]
    if missing:
        raise MeasurementMissing(f"measurement missing or not finite: {', '.join(missing)}")
    values = {n: float(lowered[n.lower()]) for n in names
              if n.lower() in lowered and math.isfinite(lowered[n.lower()])}
    bad = [n for n, v in values.items() if n.lower().startswith("tr_") and not v > 0]
    if bad:
        raise SimulationFailed(f"transition time not positive: {', '.join(bad)}")
    return values


def signal_to_json(signal: Signal) -> dict:
    """One signal as a JSON-ready dict; `signal_from_json` is its inverse."""
    return {"kind": signal.kind, "name": signal.name}


def signal_from_json(doc: Mapping) -> Signal:
    return Signal(kind=doc["kind"], name=doc["name"])


def _crossing_to_json(crossing: Crossing | None) -> dict | None:
    if crossing is None:
        return None
    return {"signal": signal_to_json(crossing.signal), "level": crossing.level,
            "edge": crossing.edge, "after_s": crossing.after_s}


def _crossing_from_json(doc: Mapping | None) -> Crossing | None:
    if doc is None:
        return None
    return Crossing(signal=signal_from_json(doc["signal"]), level=doc["level"],
                    edge=doc["edge"], after_s=doc.get("after_s", 0.0))


def measure_to_json(measure: Measure) -> dict:
    """One measure as a JSON-ready dict; `measure_from_json` is its inverse."""
    return {"name": measure.name, "kind": measure.kind,
            "trig": _crossing_to_json(measure.trig), "targ": _crossing_to_json(measure.targ),
            "signal": signal_to_json(measure.signal) if measure.signal is not None else None,
            "start_s": measure.start_s, "stop_s": measure.stop_s,
            "start_at": measure.start_at, "stop_at": measure.stop_at}


def measure_from_json(doc: Mapping) -> Measure:
    signal = doc.get("signal")
    return Measure(name=doc["name"], kind=doc["kind"],
                   trig=_crossing_from_json(doc.get("trig")),
                   targ=_crossing_from_json(doc.get("targ")),
                   signal=signal_from_json(signal) if signal is not None else None,
                   start_s=doc["start_s"], stop_s=doc.get("stop_s"),
                   start_at=doc.get("start_at"), stop_at=doc.get("stop_at"))


def saved_signals(measures: Sequence[Measure],
                  waveform: Sequence[Signal]) -> tuple[Signal, ...]:
    """Every signal the measures and the waveform read, in first-use order."""
    seen: list[Signal] = []

    def add(signal: Signal) -> None:
        if signal not in seen:
            seen.append(signal)

    for measure in measures:
        for crossing in (measure.trig, measure.targ):
            if crossing is not None:
                add(crossing.signal)
        if measure.signal is not None:
            add(measure.signal)
    for signal in waveform:
        add(signal)
    return tuple(seen)
