"""Tests for the nutmeg reader, measurements, and ``waveform-tools`` CLI."""

from __future__ import annotations

import math
import struct
from pathlib import Path

import pytest
from click import unstyle
from click.testing import CliRunner

import waveform_tools
from waveform_tools import NoEventError
from waveform_tools.cli import main


def _ascii(points, *, title="demo", plotname="Transient Analysis"):
    """Two-variable ASCII nutmeg text from (axis, value) points."""
    lines = [
        f"Title: {title}",
        f"Plotname: {plotname}",
        "Flags: real",
        "No. Variables: 2",
        f"No. Points: {len(points)}",
        "Variables:",
        "\t0 time time",
        "\t1 v(out) voltage",
        "Values:",
    ]
    for index, (axis, value) in enumerate(points):
        lines.append(f"{index} {axis!r} {value!r}")
    return "\n".join(lines) + "\n"


def _write(tmp_path, text, name="wave.raw"):
    path = tmp_path / name
    path.write_text(text)
    return path


def _series(tmp_path, points):
    path = _write(tmp_path, _ascii(points))
    return waveform_tools.parse(path).plot(0).variable("v(out)")


def _binary(points):
    rows = b"".join(
        struct.pack("<d", axis) + struct.pack("<d", value)
        for axis, value in points
    )
    header = (
        "Title: demo\n"
        "Plotname: Transient Analysis\n"
        "Flags: real\n"
        "No. Variables: 2\n"
        f"No. Points: {len(points)}\n"
        "Variables:\n"
        "\t0 time time\n"
        "\t1 v(out) voltage\n"
        "Binary:\n"
    ).encode()
    return header + rows


WAVE = [(0.0, 0.0), (1.0, 1.0), (2.0, 0.0), (3.0, 1.0)]


def test_parse_ascii_real_plot_and_series(tmp_path):
    waveform = waveform_tools.parse(_write(tmp_path, _ascii(WAVE)))
    assert waveform.title == "demo"
    assert waveform.date is None
    plot = waveform.plot(0)
    assert plot.name == "Transient Analysis"
    assert plot.complex is False
    assert plot.points == 4
    assert [(v.name, v.kind) for v in plot.variables()] == [
        ("time", "time"),
        ("v(out)", "voltage"),
    ]
    series = plot.variable("v(out)")
    assert series.name == "v(out)"
    assert series.kind == "voltage"
    assert series.axis_name == "time"
    assert series.axis_values() == [0.0, 1.0, 2.0, 3.0]
    assert series.values() == [0.0, 1.0, 0.0, 1.0]
    assert waveform.plots()[0].name == plot.name


def test_value_at_interpolates_exact_and_out_of_range(tmp_path):
    series = _series(tmp_path, WAVE)
    assert series.value_at(0.5) == 0.5
    assert series.value_at(1.25) == 0.75
    assert series.value_at(3.0) == 1.0
    with pytest.raises(ValueError, match="outside the axis range"):
        series.value_at(3.5)
    with pytest.raises(ValueError, match="outside the axis range"):
        series.value_at(-0.5)


def test_event_cross_rise_fall_and_default(tmp_path):
    series = _series(tmp_path, WAVE)
    assert series.event(0.5) == 0.5
    assert series.event(0.5, direction="cross") == 0.5
    assert series.event(0.5, direction="rise") == 0.5
    assert series.event(0.5, direction="fall") == 1.5
    assert series.all_events(0.5, direction="cross") == [0.5, 1.5, 2.5]
    assert series.all_events(0.5, direction="rise") == [0.5, 2.5]
    assert series.all_events(0.5, direction="fall") == [1.5]
    assert series.all_events(2.0, direction="cross") == []
    assert series.minimum() == 0.0
    assert series.maximum() == 1.0
    assert series.first() == 0.0
    assert series.last() == 1.0


def test_event_window_and_no_event_error(tmp_path):
    series = _series(tmp_path, WAVE)
    assert series.event(0.5, direction="rise", start=1.0) == 2.5
    assert series.all_events(0.5, start=0.6, stop=1.4) == []
    with pytest.raises(NoEventError) as caught:
        series.event(0.5, direction="rise", start=1.0, stop=2.0)
    exc = caught.value
    assert isinstance(exc, LookupError)
    assert not isinstance(exc, ValueError)
    assert "v(out)" in str(exc)
    assert "0.5" in str(exc)
    assert "rise" in str(exc)
    with pytest.raises(ValueError, match="after stop"):
        series.event(0.5, start=2.0, stop=1.0)


def test_event_rejects_unknown_direction(tmp_path):
    series = _series(tmp_path, WAVE)
    for bad in ("rising", "falling", "either", "sideways"):
        with pytest.raises(ValueError, match="unknown direction"):
            series.event(0.5, direction=bad)
        with pytest.raises(ValueError, match="unknown direction"):
            series.all_events(0.5, direction=bad)


def test_crossing_endpoint_rules(tmp_path):
    exact = _series(tmp_path, [(0.0, -1.0), (1.0, 0.0), (2.0, 1.0)])
    assert exact.all_events(0.0, direction="rise") == [1.0]
    flat = _series(
        tmp_path, [(0.0, -1.0), (1.0, 0.0), (2.0, 0.0), (3.0, 1.0)]
    )
    assert flat.all_events(0.0, direction="cross") == [1.0]
    tangent = _series(tmp_path, [(0.0, -1.0), (1.0, 0.0), (2.0, -1.0)])
    assert tangent.all_events(0.0, direction="cross") == []
    first_point = _series(tmp_path, [(0.0, 0.0), (1.0, 1.0), (2.0, 2.0)])
    assert first_point.all_events(0.0, direction="cross") == []
    with pytest.raises(NoEventError):
        tangent.event(0.0, direction="cross")


def test_decreasing_axis_uses_slope_direction(tmp_path):
    series = _series(
        tmp_path, [(3.0, 0.0), (2.0, 1.0), (1.0, 2.0), (0.0, 3.0)]
    )
    assert series.value_at(1.5) == 1.5
    assert series.event(1.5, direction="fall") == 1.5
    with pytest.raises(NoEventError):
        series.event(1.5, direction="rise")


def test_measurement_failures_are_value_errors(tmp_path):
    crooked = _series(tmp_path, [(0.0, 0.0), (2.0, 1.0), (1.0, 2.0)])
    with pytest.raises(ValueError, match="strictly monotonic"):
        crooked.value_at(0.5)
    with pytest.raises(ValueError, match="strictly monotonic"):
        crooked.event(0.5)
    empty_path = _write(tmp_path, _ascii([]), name="empty.raw")
    empty = waveform_tools.parse(empty_path).plot(0).variable("v(out)")
    assert empty.all_events(0.5) == []
    with pytest.raises(NoEventError):
        empty.event(0.5)
    with pytest.raises(ValueError):
        empty.value_at(0.0)
    with pytest.raises(ValueError):
        empty.minimum()
    with pytest.raises(ValueError):
        empty.first()


def test_binary_matches_ascii_answers(tmp_path):
    path = tmp_path / "wave.raw"
    path.write_bytes(_binary(WAVE))
    series = waveform_tools.parse(path).plot(0).variable("v(out)")
    assert series.values() == [0.0, 1.0, 0.0, 1.0]
    assert series.value_at(0.5) == 0.5
    assert series.all_events(0.5, direction="cross") == [0.5, 1.5, 2.5]


COMPLEX = """Title: ac
Plotname: AC Analysis
Flags: complex
No. Variables: 2
No. Points: 2
Variables:
\t0 frequency frequency
\t1 v(out) voltage
Values:
0 1.0,0.0 3.0,4.0
1 2.0,0.0 0.0,0.0
"""


def test_complex_values_and_magnitude(tmp_path):
    waveform = waveform_tools.parse(_write(tmp_path, COMPLEX))
    plot = waveform.plot(0)
    assert plot.complex is True
    series = plot.variable("v(out)")
    assert series.values() == [3.0 + 4.0j, 0.0 + 0.0j]
    assert series.value_at(1.5) == 1.5 + 2.0j
    assert series.first() == 3.0 + 4.0j
    with pytest.raises(ValueError, match="complex"):
        series.minimum()
    with pytest.raises(ValueError, match="complex"):
        series.event(2.5)
    magnitude = series.magnitude()
    assert magnitude.values() == [5.0, 0.0]
    assert magnitude.name == "v(out)"
    assert magnitude.event(2.5, direction="fall") == 1.5


def test_real_magnitude_raises_and_complex_axis_imag(tmp_path):
    real = _series(tmp_path, WAVE)
    with pytest.raises(ValueError, match="complex"):
        real.magnitude()
    bad_axis = COMPLEX.replace("1.0,0.0 3.0,4.0", "1.0,9.0 3.0,4.0")
    series = waveform_tools.parse(
        _write(tmp_path, bad_axis, name="bad.raw")
    ).plot(0).variable("v(out)")
    assert series.values() == [3.0 + 4.0j, 0.0 + 0.0j]
    with pytest.raises(ValueError, match="imaginary"):
        series.value_at(1.5)


def test_multiple_plots_selection_and_duplicates(tmp_path):
    text = _ascii(WAVE, title="first") + _ascii(
        [(0.0, 5.0)], title="second", plotname="DC Analysis"
    )
    waveform = waveform_tools.parse(_write(tmp_path, text))
    assert waveform.title == "first"
    assert [plot.name for plot in waveform.plots()] == [
        "Transient Analysis",
        "DC Analysis",
    ]
    assert waveform.plot(1).name == "DC Analysis"
    assert waveform.plot("DC Analysis").points == 1
    with pytest.raises(IndexError):
        waveform.plot(2)
    with pytest.raises(IndexError):
        waveform.plot(-1)
    with pytest.raises(KeyError):
        waveform.plot("nope")
    with pytest.raises(TypeError):
        waveform.plot(True)


def test_duplicate_variable_lookup_returns_last(tmp_path):
    text = """Title: dup
Plotname: Transient Analysis
Flags: real
No. Variables: 3
No. Points: 1
Variables:
\t0 time time
\t1 v(out) voltage
\t2 v(out) voltage
Values:
0 0.0 1.0 9.0
"""
    plot = waveform_tools.parse(_write(tmp_path, text)).plot(0)
    assert [v.name for v in plot.variables()] == ["time", "v(out)", "v(out)"]
    assert plot.variable("v(out)").values() == [9.0]
    with pytest.raises(KeyError):
        plot.variable("missing")


@pytest.mark.parametrize(
    "text,detail",
    [
        (lambda: _ascii(WAVE).replace("3 3.0 1.0\n", ""), "truncated"),
        (
            lambda: _ascii(WAVE).replace("Flags: real", "Flags: sideways"),
            "unknown Flags",
        ),
        (
            lambda: _ascii(WAVE).replace("1 1.0 1.0", "1 1.0 bogus"),
            "invalid value",
        ),
        (
            lambda: _ascii(WAVE).replace("1 1.0 1.0", "7 1.0 1.0"),
            "non-sequential point index",
        ),
    ],
)
def test_malformed_ascii_files(tmp_path, text, detail):
    with pytest.raises(ValueError, match=detail.replace(" ", r"\s")):
        waveform_tools.parse(_write(tmp_path, text()))


def test_malformed_binary_and_huge_counts(tmp_path):
    path = tmp_path / "short.raw"
    path.write_bytes(_binary(WAVE)[:-4])
    with pytest.raises(ValueError, match="truncated Binary"):
        waveform_tools.parse(path)
    huge = _binary(WAVE).replace(b"No. Points: 4", b"No. Points: 999999999")
    path.write_bytes(huge)
    with pytest.raises(ValueError, match="truncated Binary"):
        waveform_tools.parse(path)


def test_missing_values_section_and_missing_file(tmp_path):
    text = _ascii(WAVE).split("Values:")[0]
    with pytest.raises(ValueError, match="truncated nutmeg header"):
        waveform_tools.parse(_write(tmp_path, text))
    with pytest.raises(OSError):
        waveform_tools.parse(tmp_path / "absent.raw")


def test_header_tolerance(tmp_path):
    text = _ascii(WAVE)
    text = text.replace("Flags: real", "flags: REAL")
    text = text.replace("No. Points: 4", "No. Points: 4\r\nDimensions: 1 3")
    text = text.replace("Values:", "Command: echo hi\r\nValues:")
    text = text.replace("\n", "\r\n")
    series = waveform_tools.parse(_write(tmp_path, text)).plot(0).variable(
        "v(out)"
    )
    assert series.event(0.5, direction="rise") == 0.5


def test_cli_summary_variables_measure(tmp_path):
    path = _write(tmp_path, _ascii(WAVE))
    runner = CliRunner()
    result = runner.invoke(main, ["summary", str(path)])
    assert result.exit_code == 0, result.output
    assert "title: demo" in result.output
    assert "plots: 1" in result.output
    assert "flags=real" in result.output
    assert "points=4" in result.output

    result = runner.invoke(main, ["variables", str(path)])
    assert result.exit_code == 0, result.output
    assert "index\tname\ttype" in result.output
    assert "1\tv(out)\tvoltage" in result.output

    result = runner.invoke(main, ["measure", str(path), "v(out)", "--at", "0.5"])
    assert result.exit_code == 0, result.output
    assert "axis: time" in result.output
    assert "value: 0.5" in result.output

    result = runner.invoke(
        main,
        [
            "measure",
            str(path),
            "v(out)",
            "--event",
            "0.5",
            "--direction",
            "rise",
            "--from",
            "1.0",
        ],
    )
    assert result.exit_code == 0, result.output
    assert "crossing: 2.5" in result.output

    result = runner.invoke(main, ["measure", str(path), "v(out)", "--min"])
    assert result.exit_code == 0, result.output
    assert "minimum: 0.0" in result.output


def test_cli_measure_failures(tmp_path):
    path = _write(tmp_path, _ascii(WAVE))
    runner = CliRunner()
    result = runner.invoke(
        main,
        [
            "measure",
            str(path),
            "v(out)",
            "--event",
            "0.5",
            "--direction",
            "rise",
            "--from",
            "1.0",
            "--to",
            "2.0",
        ],
    )
    assert result.exit_code != 0
    assert "no rise crossing" in result.output
    assert "Traceback" not in result.output

    for args in (
        ["measure", str(path), "v(out)"],
        ["measure", str(path), "v(out)", "--at", "0.5", "--min"],
        ["measure", str(path), "missing", "--at", "0.5"],
        ["measure", str(path), "v(out)", "--at", "99.0"],
    ):
        result = runner.invoke(main, args)
        assert result.exit_code != 0, (args, result.output)
        assert "Traceback" not in result.output


def test_cli_plot_selection(tmp_path):
    text = _ascii(WAVE) + _ascii([(0.0, 5.0)], plotname="DC Analysis")
    path = _write(tmp_path, text)
    runner = CliRunner()
    result = runner.invoke(main, ["variables", str(path)])
    assert result.exit_code != 0
    assert "use --plot" in unstyle(result.output)
    result = runner.invoke(main, ["variables", str(path), "--plot", "1"])
    assert result.exit_code == 0, result.output
    assert "frequency" not in result.output
    result = runner.invoke(
        main, ["variables", str(path), "--plot", "DC Analysis"]
    )
    assert result.exit_code == 0, result.output
    result = runner.invoke(main, ["summary", str(path)])
    assert result.exit_code == 0, result.output
    assert "plots: 2" in result.output
    result = runner.invoke(main, ["variables", str(path), "--plot", "9"])
    assert result.exit_code != 0


COLLATERAL = Path(__file__).resolve().parent / "fixtures" / "nutmeg"


def test_ngspice_ascii_transient_collateral():
    waveform = waveform_tools.parse(COLLATERAL / "rc_ascii.raw")
    assert waveform.title is not None
    assert "rc step transient" in waveform.title
    assert waveform.date
    plot = waveform.plot(0)
    assert plot.name == "Transient Analysis"
    assert plot.complex is False
    assert plot.points == 111
    assert [v.name for v in plot.variables()] == [
        "time",
        "v(in)",
        "v(out)",
        "i(v1)",
    ]
    assert plot.variable("v(in)").values()[0] == pytest.approx(5.0)
    series = plot.variable("v(out)")
    axis = series.axis_values()
    # ngspice stores its first accepted step, not t=0.
    assert axis[0] == pytest.approx(0.0, abs=1e-6)
    assert axis[-1] == pytest.approx(5e-3)
    assert all(b > a for a, b in zip(axis, axis[1:], strict=False))
    # RC step response: 5 * (1 - exp(-t / 1ms)) with R=1k, C=1u.
    assert series.first() == pytest.approx(0.0, abs=0.01)
    assert series.value_at(1e-3) == pytest.approx(
        5 * (1 - math.exp(-1)), abs=0.02
    )
    assert series.last() == pytest.approx(5 * (1 - math.exp(-5)), abs=0.01)
    crossing = series.event(
        5 * (1 - math.exp(-1)), direction="rise"
    )
    assert crossing == pytest.approx(1e-3, abs=2e-4)
    with pytest.raises(NoEventError):
        series.event(2.5, direction="fall")


def test_ngspice_binary_matches_ascii_collateral():
    ascii_series = (
        waveform_tools.parse(COLLATERAL / "rc_ascii.raw")
        .plot(0)
        .variable("v(out)")
    )
    binary_series = (
        waveform_tools.parse(COLLATERAL / "rc_binary.raw")
        .plot(0)
        .variable("v(out)")
    )
    assert binary_series.axis_values() == pytest.approx(
        ascii_series.axis_values(), rel=1e-9, abs=1e-15
    )
    assert binary_series.values() == pytest.approx(
        ascii_series.values(), rel=1e-9, abs=1e-12
    )
    assert binary_series.event(2.5, direction="rise") == pytest.approx(
        ascii_series.event(2.5, direction="rise"), rel=1e-6
    )
    # Analytic crossing of 2.5 V: t = -1ms * ln(1 - 2.5/5).
    assert binary_series.event(2.5, direction="rise") == pytest.approx(
        -1e-3 * math.log(0.5), abs=2e-4
    )


def test_ngspice_ac_complex_collateral():
    waveform = waveform_tools.parse(COLLATERAL / "rc_ac_complex.raw")
    plot = waveform.plot(0)
    assert plot.name == "AC Analysis"
    assert plot.complex is True
    assert plot.points == 41
    assert [(v.name, v.kind) for v in plot.variables()] == [
        ("frequency", "frequency"),
        ("v(in)", "voltage"),
        ("v(out)", "voltage"),
        ("i(v1)", "current"),
    ]
    series = plot.variable("v(out)")
    assert all(isinstance(value, complex) for value in series.values())
    assert series.axis_values()[0] == pytest.approx(10.0)
    assert series.axis_values()[-1] == pytest.approx(100000.0)
    with pytest.raises(ValueError, match="complex"):
        series.event(0.5)
    magnitude = series.magnitude()
    assert magnitude.values()[0] == pytest.approx(1.0, abs=0.01)
    assert magnitude.values()[-1] == pytest.approx(0.0, abs=0.01)
    assert magnitude.minimum() == pytest.approx(magnitude.values()[-1])
    # -3 dB crossing near the 159 Hz corner (1k, 1u), coarse decade grid.
    crossing = magnitude.event(0.7071, direction="fall")
    assert 100.0 < crossing < 260.0
    input_mag = plot.variable("v(in)").magnitude()
    assert input_mag.values()[0] == pytest.approx(1.0, abs=0.01)
