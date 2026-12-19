"""Tests for the ``waveform_tools.measure`` Signal front end."""

from __future__ import annotations

import math
from pathlib import Path
from typing import cast

import pytest

import waveform_tools
from waveform_tools import NoEventError
from waveform_tools.measure import (
    Crossing,
    Extremum,
    Report,
    Signal,
    Window,
    as_signal,
    average,
    combine,
    crossing_between,
    crossings,
    delay,
    delay_between,
    event,
    get_signal,
    ghz,
    hz,
    khz,
    mhz,
    ms,
    ns,
    rise_time,
    signals,
    us,
)


def _token(value, complex_):
    if isinstance(value, complex):
        return f"{value.real!r},{value.imag!r}"
    if complex_:
        return f"{float(value)!r},0.0"
    return repr(float(value))


def _text(variables, rows, *, complex_=False, plotname="Transient Analysis"):
    lines = [
        "Title: demo",
        f"Plotname: {plotname}",
        f"Flags: {'complex' if complex_ else 'real'}",
        f"No. Variables: {len(variables)}",
        f"No. Points: {len(rows)}",
        "Variables:",
    ]
    for index, (name, kind) in enumerate(variables):
        lines.append(f"\t{index} {name} {kind}")
    lines.append("Values:")
    for index, row in enumerate(rows):
        joined = " ".join(_token(v, complex_) for v in row)
        lines.append(f"{index} {joined}")
    return "\n".join(lines) + "\n"


def _plot(tmp_path, variables, rows, **kwargs):
    path = tmp_path / "measure.raw"
    path.write_text(_text(variables, rows, **kwargs))
    return waveform_tools.parse(path).plot(0)


def _signal(tmp_path, points, name="v(out)"):
    plot = _plot(tmp_path, [("time", "time"), (name, "voltage")], points)
    return get_signal(plot, name)


def _direct(values, axis=None, name="v"):
    if axis is None:
        axis = [float(i) for i in range(len(values))]
    return Signal(name=name, axis_name="time", axis=axis, values=list(values))


def test_window_validation_and_resolved():
    assert Window.between(1.0, 2.0) == Window(1.0, 2.0)
    assert Window().resolved(3.0, 7.0) == (3.0, 7.0)
    assert Window(start=5.0).resolved(3.0, 7.0) == (5.0, 7.0)
    with pytest.raises(ValueError, match="after stop"):
        Window(2.0, 1.0)
    with pytest.raises(ValueError, match="non-finite"):
        Window(start=float("inf"))


def test_average_and_integral_nonuniform_axis(tmp_path):
    sig = _signal(tmp_path, [(0.0, 0.0), (1.0, 2.0), (3.0, 2.0)])
    assert sig.integral() == pytest.approx(5.0)
    assert sig.average() == pytest.approx(5.0 / 3.0)
    window = Window(0.5, 2.0)
    assert sig.integral(window) == pytest.approx(2.75)
    assert sig.average(window) == pytest.approx(2.75 / 1.5)


def test_statistics_extrema_rms_stdev_median(tmp_path):
    sig = _signal(tmp_path, [(0.0, 0.0), (1.0, 2.0), (2.0, 0.0)])
    assert sig.maximum_in() == Extremum(x=1.0, value=2.0)
    assert sig.minimum_in() == Extremum(x=0.0, value=0.0)
    assert sig.peak_to_peak() == pytest.approx(2.0)
    assert sig.rms() == pytest.approx(2.0**0.5)
    assert sig.stdev() == pytest.approx(1.0)
    assert sig.median() == pytest.approx(0.0)
    assert sig.peak() == sig.maximum_in()


def test_zero_width_and_outside_windows_raise(tmp_path):
    sig = _signal(tmp_path, [(0.0, 0.0), (1.0, 1.0), (2.0, 0.0)])
    with pytest.raises(ValueError, match="zero-width"):
        sig.average(Window(1.0, 1.0))
    with pytest.raises(ValueError, match="outside the axis range"):
        sig.average(Window(-1.0, 2.0))


def test_expression_sum_average_in_window(tmp_path):
    plot = _plot(
        tmp_path,
        [("time", "time"), ("v(1)", "voltage"), ("v(2)", "voltage")],
        [
            (0.0, 0.0, 1.0),
            (1e-9, 1.0, 1.0),
            (2e-9, 1.0, 0.0),
            (3e-9, 0.0, 0.0),
        ],
    )
    total = get_signal(plot, "v(1)") + get_signal(plot, "v(2)")
    assert total.values() == [1.0, 2.0, 1.0, 0.0]
    assert total.average(Window(ns(1), ns(2))) == pytest.approx(1.5)
    assert average(total, Window(ns(1), ns(2))) == pytest.approx(1.5)
    assert combine([total, total]).value_at(1e-9) == pytest.approx(4.0)
    with pytest.raises(ValueError, match="at least one"):
        combine([])


def test_scalar_arithmetic_and_mismatches():
    sig = _direct([1.0, 2.0, 3.0])
    assert (sig * 2 + 1).values() == [3.0, 5.0, 7.0]
    assert (10.0 - sig).values() == [9.0, 8.0, 7.0]
    assert (sig / 2).values() == [0.5, 1.0, 1.5]
    assert (-sig).values() == [-1.0, -2.0, -3.0]
    coarse = _direct([0.0, 2.0], axis=[0.0, 2.0])
    fine = _direct([0.0, 10.0, 20.0], axis=[0.0, 1.0, 2.0])
    assert (coarse + fine).values() == [0.0, 11.0, 22.0]
    far = _direct([0.0, 3.0], axis=[0.0, 3.0])
    with pytest.raises(ValueError, match="same axis range"):
        sig + far
    mixed = _direct([1j, 2j, 3j])
    with pytest.raises(ValueError, match="mix real and complex"):
        sig + mixed


def test_event_records_nth_and_after(tmp_path):
    sig = _signal(
        tmp_path,
        [(0.0, 0.0), (1.0, 1.0), (2.0, 0.0), (3.0, 1.0), (4.0, 0.0)],
    )
    found = sig.crossings(0.5)
    assert [(c.x, c.direction) for c in found] == [
        (0.5, "rise"),
        (1.5, "fall"),
        (2.5, "rise"),
        (3.5, "fall"),
    ]
    assert all(c.threshold == 0.5 for c in found)
    assert sig.event(0.5, direction="rise", nth=2) == Crossing(2.5, 0.5, "rise")
    assert sig.event(0.5, direction="fall", nth=2).x == 3.5
    assert sig.event_after(0.5, 1.2, direction="rise").x == 2.5
    assert sig.all_events(2.0) == []
    assert crossings(sig, 0.5) == found
    assert event(sig, 0.5, direction="rise", nth=2).x == 2.5
    with pytest.raises(NoEventError):
        sig.event(2.0)
    with pytest.raises(ValueError, match="at least 1"):
        sig.event(0.5, nth=0)
    with pytest.raises(TypeError):
        sig.event(0.5, nth=True)


def test_exact_flat_and_tangent_crossing_rules():
    exact = _direct([-1.0, 0.0, 1.0])
    assert [(c.x, c.direction) for c in exact.crossings(0.0)] == [(1.0, "rise")]
    flat = _direct([-1.0, 0.0, 0.0, 1.0])
    assert [c.x for c in flat.crossings(0.0)] == [1.0]
    touch = _direct([-1.0, 0.0, -1.0])
    assert touch.crossings(0.0) == []


def test_decreasing_axis_direction_and_average():
    sig = _direct([0.0, 1.0, 0.0, 1.0], axis=[3.0, 2.0, 1.0, 0.0])
    found = sig.crossings(0.5)
    assert [(c.x, c.direction) for c in found] == [
        (2.5, "fall"),
        (1.5, "rise"),
        (0.5, "fall"),
    ]
    assert sig.average() == pytest.approx(0.5)


def test_abs_inserts_virtual_zero_points():
    sig = _direct([1.0, -1.0, 1.0])
    rectified = sig.abs()
    assert rectified.axis_values() == [0.0, 0.5, 1.0, 1.5, 2.0]
    assert rectified.values() == [1.0, 0.0, 1.0, 0.0, 1.0]
    assert rectified.minimum_in() == Extremum(x=0.5, value=0.0)
    assert rectified.average() == pytest.approx(0.5)
    assert (rectified + sig).values() == [2.0, 0.0, 0.0, 0.0, 2.0]


def test_signals_kind_filter(tmp_path):
    plot = _plot(
        tmp_path,
        [
            ("time", "time"),
            ("v(1)", "voltage"),
            ("i(v1)", "current"),
            ("v(2)", "voltage"),
        ],
        [(0.0, 0.0, 0.0, 0.0), (1.0, 1.0, 2.0, 3.0)],
    )
    assert [s.name for s in signals(plot)] == ["time", "v(1)", "i(v1)", "v(2)"]
    volts = signals(plot, kind="voltage")
    assert [s.name for s in volts] == ["v(1)", "v(2)"]
    assert [s.name for s in signals(plot, kind="VOLTAGE")] == ["v(1)", "v(2)"]
    assert all(s.kind == "voltage" for s in volts)
    assert get_signal(plot, "v(1)").kind == "voltage"
    with pytest.raises(KeyError):
        get_signal(plot, "v(absent)")
    with pytest.raises(TypeError):
        signals(plot, kind=cast(str, 1))


def test_complex_magnitude_virtual_point_and_phase(tmp_path):
    plot = _plot(
        tmp_path,
        [("frequency", "frequency"), ("v(out)", "voltage")],
        [(1.0, 1 + 1j), (2.0, 1 - 1j), (3.0, 0 + 2j)],
        complex_=True,
    )
    sig = get_signal(plot, "v(out)")
    assert sig.is_complex()
    assert sig.values()[0] == 1 + 1j
    assert sig.value_at(1.5) == 1 + 0j
    mag = sig.magnitude()
    assert mag.axis_values() == [1.0, 1.5, 2.0, 2.4, 3.0]
    assert mag.values()[1] == pytest.approx(1.0)
    closest = mag.minimum_in()
    assert closest.x == pytest.approx(2.4)
    assert closest.value == pytest.approx(0.4**0.5)
    assert sig.phase().value_at(1.0) == pytest.approx(45.0)
    assert as_signal(plot.variable("v(out)")).values() == sig.values()
    with pytest.raises(ValueError, match="complex"):
        sig.average()
    with pytest.raises(ValueError, match="complex"):
        sig.crossings(0.5)
    with pytest.raises(ValueError, match="complex"):
        _direct([1.0, 2.0]).magnitude()


def test_rise_fall_and_pulse_width(tmp_path):
    sig = _signal(
        tmp_path,
        [(0.0, 0.0), (1.0, 0.0), (2.0, 10.0), (3.0, 10.0), (4.0, 0.0)],
    )
    assert sig.rise_time() == pytest.approx(0.8)
    assert sig.fall_time() == pytest.approx(0.8)
    assert rise_time(sig) == pytest.approx(0.8)
    assert sig.pulse_width(5.0) == pytest.approx(2.0)
    assert sig.pulse_widths(5.0) == [pytest.approx(2.0)]


def test_periods_pulse_widths_and_duty_cycle(tmp_path):
    sig = _signal(
        tmp_path,
        [
            (0.0, 0.0),
            (1.0, 1.0),
            (2.0, 0.0),
            (3.0, 1.0),
            (4.0, 0.0),
            (5.0, 1.0),
            (6.0, 0.0),
            (7.0, 1.0),
        ],
    )
    assert sig.period(0.5) == pytest.approx(2.0)
    assert sig.periods(0.5) == [pytest.approx(2.0)] * 3
    assert sig.pulse_widths(0.5) == [pytest.approx(1.0)] * 3
    assert sig.duty_cycle(0.5) == pytest.approx(0.5)


def test_delay_and_crossing_between(tmp_path):
    plot = _plot(
        tmp_path,
        [("time", "time"), ("v(in)", "voltage"), ("v(out)", "voltage")],
        [
            (0.0, 0.0, 0.0),
            (1.0, 1.0, 0.0),
            (2.0, 0.0, 1.0),
            (3.0, 0.0, 0.0),
        ],
    )
    source = get_signal(plot, "v(in)")
    dest = get_signal(plot, "v(out)")
    assert delay(source, dest, threshold=0.5, direction="rise") == pytest.approx(1.0)
    chained = delay_between(
        source.event(0.5, direction="rise"),
        dest.event(0.5, direction="rise"),
    )
    assert chained == pytest.approx(1.0)
    crossed = crossing_between(dest, source)
    assert crossed.x == pytest.approx(1.5)
    assert crossed.threshold == 0.0


def test_frequency_peak_bandwidth_and_gain(tmp_path):
    plot = _plot(
        tmp_path,
        [("frequency", "frequency"), ("v(out)", "voltage")],
        [(0.0, 0.1), (1.0, 0.5), (2.0, 1.0), (3.0, 0.5), (4.0, 0.1)],
    )
    sig = get_signal(plot, "v(out)")
    assert sig.peak() == Extremum(x=2.0, value=1.0)
    band = sig.bandwidth()
    reference = 10.0 ** (-3.0 / 20.0)
    assert band.low == pytest.approx(1.0 + (reference - 0.5) / 0.5)
    assert band.high == pytest.approx(2.0 + (1.0 - reference) / 0.5)
    assert band.width == pytest.approx(band.high - band.low)
    assert band.level_db == pytest.approx(-3.0)
    assert sig.gain_db_at(2.0) == pytest.approx(0.0)
    assert sig.gain_db_at(0.0) == pytest.approx(-20.0)


def test_transforms_derivative_integral_db_parts():
    ramp = _direct([0.0, 1.0, 2.0, 3.0])
    assert ramp.derivative().values() == [1.0, 1.0, 1.0, 1.0]
    assert ramp.deriv_at(1.5) == pytest.approx(1.0)
    const = _direct([1.0, 1.0, 1.0])
    assert const.cumulative_integral().values() == [0.0, 1.0, 2.0]
    levels = _direct([1.0, 10.0, 100.0])
    assert levels.db().values() == pytest.approx([0.0, 20.0, 40.0])
    parts = _direct([1 + 2j, 3 - 4j])
    assert parts.real().values() == [1.0, 3.0]
    assert parts.imag().values() == [2.0, -4.0]
    assert parts.phase(degrees=False).value_at(0.0) == pytest.approx(
        1.1071487177940904
    )


def test_report_units_slice_and_indexing():
    report = Report()
    cross = Crossing(x=1.0, threshold=0.5, direction="rise")
    report.record("t_rise", cross)
    report["avg"] = 2.5
    assert report.get("t_rise") == cross
    assert report["avg"] == 2.5
    assert report.as_dict() == {"t_rise": cross, "avg": 2.5}
    assert report.items()[0] == ("t_rise", cross)
    with pytest.raises(KeyError):
        report["missing"]
    assert ns(1) == pytest.approx(1e-9)
    assert us(1) == pytest.approx(1e-6)
    assert ms(1) == pytest.approx(1e-3)
    assert hz(2) == pytest.approx(2.0)
    assert khz(2) == pytest.approx(2e3)
    assert mhz(2) == pytest.approx(2e6)
    assert ghz(2) == pytest.approx(2e9)
    with pytest.raises(TypeError):
        ns(True)
    sig = _direct([0.0, 2.0, 4.0])
    assert sig[0.5] == pytest.approx(1.0)
    sliced = sig[Window(0.5, 1.5)]
    assert sliced.axis_values() == [0.5, 1.0, 1.5]
    assert sliced.values() == [1.0, 2.0, 3.0]
    with pytest.raises(TypeError):
        sig["middle"]


COLLATERAL = Path(__file__).resolve().parent / "fixtures" / "nutmeg"


def test_ngspice_pulse_rc_timing_collateral():
    waveform = waveform_tools.parse(COLLATERAL / "pulse_rc.raw")
    plot = waveform.plot(0)
    assert plot.complex is False
    assert plot.points == 3299
    assert [(v.name, v.kind) for v in plot.variables()] == [
        ("time", "time"),
        ("v(in)", "voltage"),
        ("v(out)", "voltage"),
        ("i(v1)", "current"),
    ]
    source = get_signal(plot, "v(in)")
    output = get_signal(plot, "v(out)")
    # Ideal pulse: 50us high every 100us, two pulses in the window.
    assert source.pulse_width(0.5) == pytest.approx(50e-6, rel=1e-3)
    assert source.period(0.5) == pytest.approx(100e-6, rel=1e-3)
    assert source.duty_cycle(0.5) == pytest.approx(0.625, abs=0.002)
    # RC step response with tau = 1k * 1n = 1us: 10-90% time is tau*ln(9).
    analytic_rise = 1e-6 * math.log(9)
    assert output.rise_time() == pytest.approx(analytic_rise, rel=0.01)
    assert output.fall_time() == pytest.approx(analytic_rise, rel=0.01)
    assert output.value_at(1e-6) == pytest.approx(1 - math.exp(-1), abs=0.005)


def test_ngspice_ac_rlc_bandwidth_collateral():
    waveform = waveform_tools.parse(COLLATERAL / "ac_rlc_complex.raw")
    plot = waveform.plot(0)
    assert plot.complex is True
    assert plot.points == 401
    assert [(v.name, v.kind) for v in plot.variables()] == [
        ("frequency", "frequency"),
        ("v(a)", "voltage"),
        ("v(in)", "voltage"),
        ("i(l1)", "current"),
        ("v(out)", "voltage"),
        ("i(v1)", "current"),
    ]
    assert [s.name for s in signals(plot, kind="current")] == ["i(l1)", "i(v1)"]
    output = get_signal(plot, "v(out)")
    magnitude = output.magnitude()
    # Series RLC: L=100n, C=25.3p, R=10 (voltage probed across R).
    inductance = 100e-9
    capacitance = 25.3e-12
    resistance = 10.0
    fres = 1.0 / (2 * math.pi * math.sqrt(inductance * capacitance))
    quality = math.sqrt(inductance / capacitance) / resistance
    peak = magnitude.peak()
    assert peak.value == pytest.approx(1.0, abs=0.01)
    assert peak.x == pytest.approx(fres, rel=0.01)
    band = magnitude.bandwidth()
    assert band.low < peak.x < band.high
    assert band.width == pytest.approx(fres / quality, rel=0.02)
    assert magnitude.gain_db_at(peak.x) == pytest.approx(0.0, abs=0.1)
    assert output.phase().value_at(fres) == pytest.approx(0.0, abs=1.0)


def test_ngspice_sum_inputs_average_collateral():
    waveform = waveform_tools.parse(COLLATERAL / "sum_inputs.raw")
    plot = waveform.plot(0)
    assert plot.complex is False
    assert plot.points == 280
    assert [(v.name, v.kind) for v in plot.variables()] == [
        ("time", "time"),
        ("v(o1)", "voltage"),
        ("v(o2)", "voltage"),
        ("v(s1)", "voltage"),
        ("v(s2)", "voltage"),
        ("i(v1)", "current"),
        ("i(v2)", "current"),
    ]
    assert [s.name for s in signals(plot, kind="voltage")] == [
        "v(o1)",
        "v(o2)",
        "v(s1)",
        "v(s2)",
    ]
    total = get_signal(plot, "v(o1)") + get_signal(plot, "v(o2)")

    def antiderivative(t, amp, tau):
        return amp * (t + tau * math.exp(-t / tau))

    tau1 = 1e-6
    tau2 = 470e-9
    expected = (
        (antiderivative(3e-6, 2.0, tau1) - antiderivative(1e-6, 2.0, tau1))
        + (antiderivative(3e-6, 1.0, tau2) - antiderivative(1e-6, 1.0, tau2))
    ) / 2e-6
    window = Window(1e-6, 3e-6)
    assert total.average(window) == pytest.approx(expected, rel=0.01)
    edge = 2 * (1 - math.exp(-1e-6 / tau1)) + (1 - math.exp(-1e-6 / tau2))
    lowest = total.minimum_in(window)
    assert lowest.x == pytest.approx(1e-6, abs=1e-9)
    assert lowest.value == pytest.approx(edge, abs=0.01)


def test_single_point_and_empty_signals():
    single = _direct([5.0], axis=[2.0])
    assert single.value_at(2.0) == pytest.approx(5.0)
    assert single.crossings(1.0) == []
    with pytest.raises(ValueError, match="outside the axis range"):
        single.value_at(3.0)
    with pytest.raises(NoEventError):
        single.event(1.0)
    with pytest.raises(ValueError, match="zero-width"):
        single.average()
    with pytest.raises(ValueError, match="at least 2 points"):
        single.derivative()
    empty = _direct([], axis=[])
    assert empty.crossings(0.5) == []
    with pytest.raises(NoEventError):
        empty.event(0.5)
    with pytest.raises(ValueError, match="no points"):
        empty.value_at(0.0)
    with pytest.raises(ValueError, match="no points"):
        empty.average()


def test_bad_axis_and_nonfinite_value_errors():
    crooked = _direct([0.0, 1.0, 2.0], axis=[0.0, 1.0, 1.0])
    with pytest.raises(ValueError, match="strictly monotonic"):
        crooked.value_at(0.5)
    infinite_axis = _direct([0.0, 1.0], axis=[0.0, float("inf")])
    with pytest.raises(ValueError, match="non-finite axis"):
        infinite_axis.value_at(0.0)
    infinite_value = _direct([1.0, float("inf"), 0.0])
    with pytest.raises(ValueError, match="non-finite value"):
        infinite_value.value_at(0.5)
    with pytest.raises(ValueError, match="non-finite value"):
        infinite_value.crossings(0.5)


def test_nonfinite_outside_event_window_is_ignored():
    sig = _direct([1.0, 0.0, float("inf"), 0.0])
    found = sig.crossings(0.5, window=Window(0.0, 0.9))
    assert [c.x for c in found] == [pytest.approx(0.5)]


def test_bad_direction_and_threshold_errors():
    sig = _direct([0.0, 1.0, 0.0])
    with pytest.raises(ValueError, match="unknown direction"):
        sig.crossings(0.5, direction="sideways")
    with pytest.raises(ValueError, match="non-finite threshold"):
        sig.crossings(float("inf"))
    with pytest.raises(ValueError, match="non-finite threshold"):
        event(sig, float("nan"))
    with pytest.raises(ValueError, match="non-finite axis position"):
        sig.event_after(0.5, float("inf"))


def test_windowed_crossings_include_boundaries(tmp_path):
    sig = _signal(
        tmp_path,
        [(0.0, 0.0), (1.0, 1.0), (2.0, 0.0), (3.0, 1.0), (4.0, 0.0)],
    )
    found = sig.crossings(0.5, window=Window(1.5, 2.5))
    assert [(c.x, c.direction) for c in found] == [(1.5, "fall"), (2.5, "rise")]
    assert sig.crossings(0.5, window=Window(1.6, 2.4)) == []


def test_event_after_nth_inclusive_and_miss(tmp_path):
    sig = _signal(
        tmp_path,
        [(0.0, 0.0), (1.0, 1.0), (2.0, 0.0), (3.0, 1.0), (4.0, 0.0)],
    )
    assert sig.event_after(0.5, 0.0, direction="rise", nth=2).x == pytest.approx(2.5)
    assert sig.event_after(0.5, 0.5, direction="rise").x == pytest.approx(0.5)
    with pytest.raises(NoEventError):
        sig.event_after(0.5, 99.0)


def test_median_even_count_and_window_extrema():
    sig = _direct([0.0, 4.0, 1.0, 3.0])
    assert sig.median() == pytest.approx(2.0)
    window = Window(1.0, 3.0)
    assert sig.minimum_in(window) == Extremum(x=2.0, value=1.0)
    assert sig.maximum_in(window) == Extremum(x=1.0, value=4.0)
    assert sig.peak_to_peak(window) == pytest.approx(3.0)


def test_slice_on_decreasing_axis_keeps_file_order():
    sig = _direct([30.0, 20.0, 10.0, 0.0], axis=[3.0, 2.0, 1.0, 0.0])
    sliced = sig.slice(Window(0.5, 2.5))
    assert sliced.axis_values() == [2.5, 2.0, 1.0, 0.5]
    assert sliced.values() == [25.0, 20.0, 10.0, 5.0]
    point = sig.slice(Window(1.0, 1.0))
    assert point.axis_values() == [1.0]
    assert point.values() == [10.0]
    with pytest.raises(ValueError, match="outside the axis range"):
        sig.slice(Window(0.0, 9.0))


def test_abs_no_insertion_without_sign_change():
    positive = _direct([1.0, 2.0, 3.0])
    assert positive.abs().axis_values() == [0.0, 1.0, 2.0]
    assert positive.abs().values() == [1.0, 2.0, 3.0]
    exact = _direct([1.0, 0.0, -1.0])
    assert exact.abs().axis_values() == [0.0, 1.0, 2.0]
    assert exact.abs().values() == [1.0, 0.0, 1.0]
    flat = _direct([-1.0, 0.0, 0.0, 1.0])
    assert flat.abs().axis_values() == [0.0, 1.0, 2.0, 3.0]
    assert flat.abs().values() == [1.0, 0.0, 0.0, 1.0]


def test_abs_multiple_crossings_average():
    sig = _direct([2.0, -2.0, 2.0, -2.0])
    rectified = sig.abs()
    assert rectified.axis_values() == [0.0, 0.5, 1.0, 1.5, 2.0, 2.5, 3.0]
    assert rectified.values() == [2.0, 0.0, 2.0, 0.0, 2.0, 0.0, 2.0]
    assert rectified.average() == pytest.approx(1.0)


def test_magnitude_through_origin():
    sig = _direct([1 + 0j, -1 + 0j])
    mag = sig.magnitude()
    assert mag.axis_values() == [0.0, 0.5, 1.0]
    assert mag.values() == [1.0, 0.0, 1.0]
    assert mag.minimum_in() == Extremum(x=0.5, value=0.0)
    assert sig.abs().axis_values() == mag.axis_values()


def test_phase_cardinal_points():
    sig = _direct([1 + 0j, -1 + 0j, 0 + 1j, 0 - 1j])
    assert sig.phase().values() == pytest.approx([0.0, 180.0, 90.0, -90.0])
    assert sig.phase(degrees=False).values() == pytest.approx(
        [0.0, math.pi, math.pi / 2, -math.pi / 2]
    )


def test_db_edges_and_power_mode():
    sig = _direct([0.0, 1.0])
    values = sig.db().values()
    assert values[0] == float("-inf")
    assert values[1] == pytest.approx(0.0)
    power = _direct([1.0, 100.0])
    assert power.db(power=True).values() == pytest.approx([0.0, 20.0])
    assert _direct([-10.0]).db().values() == pytest.approx([20.0])
    with pytest.raises(ValueError, match="non-negative"):
        _direct([-1.0]).db(power=True)


def test_derivative_nonuniform_and_complex():
    sig = _direct([0.0, 1.0, 9.0], axis=[0.0, 1.0, 3.0])
    assert sig.derivative().values() == pytest.approx([1.0, 3.0, 4.0])
    with pytest.raises(ValueError, match="outside the axis range"):
        sig.deriv_at(9.0)
    complex_ramp = _direct([0j, 1 + 1j, 2 + 2j])
    assert complex_ramp.derivative().values()[1] == pytest.approx(1 + 1j)
    with pytest.raises(ValueError, match="complex"):
        complex_ramp.deriv_at(1.0)


def test_reflected_arithmetic_and_bad_operands():
    sig = _direct([2.0, 4.0])
    assert (8.0 - sig).values() == [6.0, 4.0]
    assert (2.0 * sig).values() == [4.0, 8.0]
    with pytest.raises(TypeError):
        sig + "nope"
    with pytest.raises(TypeError):
        sig + True
    with pytest.raises(ZeroDivisionError):
        2.0 / _direct([0.0, 1.0])


def test_signal_division_resamples_union_axis():
    top = _direct([2.0, 4.0], axis=[0.0, 2.0])
    bottom = _direct([1.0, 2.0, 4.0], axis=[0.0, 1.0, 2.0])
    ratio = top / bottom
    assert ratio.axis_values() == [0.0, 1.0, 2.0]
    assert ratio.values() == pytest.approx([2.0, 1.5, 1.0])


def test_rise_time_custom_levels_flat_and_bad_levels():
    sig = _direct([0.0, 0.0, 10.0, 10.0, 0.0])
    assert sig.rise_time(low=0.25, high=0.75) == pytest.approx(0.5)
    assert sig.fall_time(low=0.25, high=0.75) == pytest.approx(0.5)
    with pytest.raises(ValueError, match="flat"):
        _direct([1.0, 1.0, 1.0]).rise_time()
    with pytest.raises(ValueError, match="levels must satisfy"):
        sig.rise_time(low=0.9, high=0.1)


def test_rise_time_without_rise_raises_no_event():
    falling = _direct([10.0, 10.0, 0.0, 0.0])
    with pytest.raises(NoEventError):
        falling.rise_time()
    clipped = _direct([0.0, 0.0, 10.0, 10.0, 0.0])
    # Levels come from the window span, so a clipped rise still measures.
    assert clipped.rise_time(window=Window(0.0, 1.2)) == pytest.approx(0.16)


def test_fall_pulse_and_period_direction_rules():
    sig = _direct([1.0, 1.0, 0.0, 0.0, 1.0])
    assert sig.pulse_width(0.5, direction="fall") == pytest.approx(2.0)
    assert sig.pulse_widths(0.5, direction="fall") == [pytest.approx(2.0)]
    assert sig.periods(0.5, direction="fall") == []
    with pytest.raises(NoEventError):
        sig.period(0.5, direction="fall")
    with pytest.raises(ValueError, match="must be"):
        sig.pulse_width(0.5, direction="cross")


def test_duty_cycle_window_subsets():
    full = _direct([0.0, 1.0, 0.0, 1.0])
    assert full.duty_cycle(0.5) == pytest.approx(0.5)
    partial = _direct([0.0, 1.0, 1.0, 0.0], axis=[0.0, 2.0, 3.0, 4.0])
    assert partial.duty_cycle(0.5) == pytest.approx(0.625)
    assert partial.duty_cycle(0.5, window=Window(0.0, 3.0)) == pytest.approx(2.0 / 3.0)


def test_bandwidth_edges_and_decreasing_frequency():
    negative = _direct([-1.0, -2.0, -1.0])
    with pytest.raises(ValueError, match="positive peak"):
        negative.bandwidth()
    bump = _direct([0.1, 0.5, 1.0, 0.5, 0.1])
    with pytest.raises(NoEventError):
        bump.bandwidth(level_db=0.0)
    decreasing = _direct(
        [0.1, 0.5, 1.0, 0.5, 0.1], axis=[4.0, 3.0, 2.0, 1.0, 0.0]
    )
    band = decreasing.bandwidth()
    reference = 10.0 ** (-3.0 / 20.0)
    expected_width = (2.0 + (1.0 - reference) / 0.5) - (1.0 + (reference - 0.5) / 0.5)
    assert band.low < band.high
    assert band.width == pytest.approx(expected_width, rel=0.01)


def test_gain_db_complex_and_zero():
    sig = _direct([0j, 2 + 0j])
    assert sig.gain_db_at(0.0) == float("-inf")
    assert sig.gain_db_at(1.0) == pytest.approx(20 * math.log10(2))


def test_delay_and_crossing_between_no_event():
    source = _direct([0.0, 1.0])
    flat = _direct([0.0, 0.0])
    with pytest.raises(NoEventError):
        delay(source, flat, threshold=0.5, direction="rise")
    high = _direct([2.0, 2.0])
    low = _direct([1.0, 1.0])
    from waveform_tools.measure import crossings_between

    assert crossings_between(high, low) == []
    with pytest.raises(NoEventError):
        crossing_between(high, low)


def test_signal_imaginary_axis_file_errors(tmp_path):
    plot = _plot(
        tmp_path,
        [("frequency", "frequency"), ("v(out)", "voltage")],
        [(1 + 9j, 3 + 4j), (2 + 0j, 0j)],
        complex_=True,
    )
    sig = get_signal(plot, "v(out)")
    assert sig.values() == [3 + 4j, 0j]
    with pytest.raises(ValueError, match="imaginary"):
        sig.value_at(1.5)


def test_no_through_attribute_remains(tmp_path):
    plot = _plot(tmp_path, [("time", "time"), ("v(out)", "voltage")], [(0.0, 0.0), (1.0, 1.0)])
    series = plot.variable("v(out)")
    assert hasattr(series, "event")
    assert hasattr(series, "all_events")
    assert not hasattr(series, "through")
    assert not hasattr(series, "through_all")
    assert not hasattr(get_signal(plot, "v(out)"), "through")


def test_duplicate_variables_signals_keep_both(tmp_path):
    plot = _plot(
        tmp_path,
        [("time", "time"), ("v(out)", "voltage"), ("v(out)", "voltage")],
        [(0.0, 1.0, 2.0), (1.0, 3.0, 4.0)],
    )
    every = signals(plot)
    assert [s.name for s in every] == ["time", "v(out)", "v(out)"]
    assert every[1].values()[0] == pytest.approx(1.0)
    assert every[2].values()[0] == pytest.approx(2.0)
    assert get_signal(plot, "v(out)").values()[0] == pytest.approx(2.0)


def test_report_overwrite_and_cumulative_decreasing():
    report = Report()
    report.record("avg", 1.0)
    report.record("avg", 2.0)
    assert report.get("avg") == pytest.approx(2.0)
    assert len(report.items()) == 1
    sig = _direct([1.0, 1.0, 1.0], axis=[2.0, 1.0, 0.0])
    assert sig.cumulative_integral().values() == [0.0, -1.0, -2.0]
    ramp = _direct([0.0, 2.0])
    assert ramp.median(Window(0.5, 0.5)) == pytest.approx(1.0)
