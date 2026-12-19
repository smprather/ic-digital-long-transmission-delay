"""PSF ASCII waveform reading and writing (synthetic files, no Spectre)."""

from pathlib import Path

import pytest

from longhaul.errors import SimulationFailed
from longhaul.measure import Signal
from longhaul.psf import read_psf_ascii, write_psf_ascii

FIXTURES = Path(__file__).parent / "fixtures" / "spectre"


def test_a_tiny_psf_file_reads_its_traces():
    w = read_psf_ascii(FIXTURES / "tiny.tran")
    assert w.time == (0.0, 1e-12, 2e-12)
    assert w.signal(Signal("v", "in")) == (0.0, 0.6, 1.2)
    assert w.signal(Signal("v", "ro")) == (1.2, 0.6, 0.0)
    assert w.signal(Signal("i", "VSENSE")) == (-1e-6, -2e-6, -1e-6)  # Spectre lower-cases it


def test_a_written_file_reads_back(tmp_path):
    write_psf_ascii(tmp_path / "w.tran", [0.0, 1e-12], {"in": [0.0, 1.0], "vsense:p": [1e-6, 2e-6]})
    w = read_psf_ascii(tmp_path / "w.tran")
    assert w.signal(Signal("i", "VSENSE")) == (1e-6, 2e-6)


def test_probed_traces_may_keep_their_written_names(tmp_path):
    write_psf_ascii(tmp_path / "w.tran", [0.0, 1.0],
                    {"v(in)": [0.0, 1.0], "i(vsense)": [1e-6, 2e-6]})
    w = read_psf_ascii(tmp_path / "w.tran")
    assert w.signal(Signal("v", "in")) == (0.0, 1.0)
    assert w.signal(Signal("i", "VSENSE")) == (1e-6, 2e-6)


def test_a_missing_trace_names_the_signal():
    with pytest.raises(SimulationFailed, match=r"v\(p3\)"):
        read_psf_ascii(FIXTURES / "tiny.tran").signal(Signal("v", "p3"))


@pytest.mark.parametrize(("old", "new"), [
    ('"I" FLOAT DOUBLE', '"string" STRING *\n"I" FLOAT DOUBLE'),  # `*` is a TYPE kind
    ('"time" 1e-12', '"time" 1e-12 PROP( "x" 1 )'),  # any value may carry a PROP
])
def test_optional_forms_public_parsers_accept_are_read(tmp_path, old, new):
    text = (FIXTURES / "tiny.tran").read_text().replace(old, new, 1)
    (tmp_path / "t.tran").write_text(text)
    w = read_psf_ascii(tmp_path / "t.tran")
    assert w.time == (0.0, 1e-12, 2e-12)
    assert w.signal(Signal("v", "ro")) == (1.2, 0.6, 0.0)


@pytest.mark.parametrize("cut", ["END", "\"grp\" ( 0.6 -2e-06 )"])
def test_a_damaged_file_names_itself(tmp_path, cut):
    text = (FIXTURES / "tiny.tran").read_text().replace(cut, "", 1)
    (tmp_path / "t.tran").write_text(text)
    with pytest.raises(SimulationFailed, match="t.tran"):
        read_psf_ascii(tmp_path / "t.tran")


# --- Issue #71: non-finite values and a backwards time axis are refused -------


def _psf(tmp_path, times, values):
    path = tmp_path / "bad.tran"
    lines = ["HEADER", '"PSFversion" "1.00"', "TYPE", '"V" FLOAT DOUBLE',
             "SWEEP", '"time" "sweep"', "TRACE", '"out" "V"', "VALUE"]
    for at, value in zip(times, values):
        lines += [f'"time" {at}', f'"out" {value}']
    lines.append("END")
    path.write_text("\n".join(lines) + "\n")
    return path


@pytest.mark.parametrize("bad", ["nan", "inf", "-inf", "1e999"])
def test_a_non_finite_trace_value_is_refused(tmp_path, bad):
    with pytest.raises(SimulationFailed, match="not a finite number"):
        read_psf_ascii(_psf(tmp_path, ["0", "1e-9"], ["0", bad]))


@pytest.mark.parametrize("bad", ["nan", "inf", "1e999"])
def test_a_non_finite_time_is_refused(tmp_path, bad):
    with pytest.raises(SimulationFailed, match="not a finite number"):
        read_psf_ascii(_psf(tmp_path, ["0", bad], ["0", "1"]))


def test_a_backwards_time_axis_is_refused(tmp_path):
    with pytest.raises(SimulationFailed, match="goes backwards"):
        read_psf_ascii(_psf(tmp_path, ["0", "2e-9", "1e-9"], ["0", "1", "2"]))
