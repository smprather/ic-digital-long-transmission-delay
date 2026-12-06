"""Reducing LPE netlists with the vendored spice-subckt-rc-reduce."""

import os
import stat
import threading
from dataclasses import replace
from pathlib import Path

import pytest

from longhaul.errors import ConfigError, SimulationFailed
from longhaul.lpe import count_elements, extract_cell_lpe
from longhaul.magic_cap import magic_identity
from longhaul.reduce import (
    ReduceSettings, reduce_key, reduce_netlist, reduced_cell_netlist, reducer_id,
)

from longhaul.config import load_config
from conftest import CONFIG

GDS = Path("~/pdk/IHP-Open-PDK/ihp-sg13cmos5l/libs.ref/sg13cmos5l_stdcell/gds/"
           "sg13cmos5l_stdcell.gds").expanduser()
MAGICRC = Path("~/pdk/IHP-Open-PDK/ihp-sg13cmos5l/libs.tech/magic/"
               "ihp-sg13cmos5l.magicrc").expanduser()
PORTS = ("X", "A", "VDD", "VSS")
LUMP = ReduceSettings("lump", 1e-14, 6, 0.0, False)


def script_binary(path: Path, body: str) -> Path:
    """A fake reducer: records argv, then runs `body` with `-o`'s path in $OUT."""
    path.write_text(
        "#!/bin/sh\n"
        f'printf "%s\\n" "$@" > "{path}.argv"\n'
        'prev=""; for a in "$@"; do if [ "$prev" = "-o" ]; then OUT="$a"; fi; prev="$a"; done\n'
        f"{body}\n")
    path.chmod(path.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
    return path


def recorded_argv(path: Path) -> list[str]:
    """The arguments the fake saw. Shell `$@` omits $0, so the binary is not in it."""
    return (path.parent / f"{path.name}.argv").read_text().split()


def test_argv_per_algorithm(tmp_path):
    src = tmp_path / "in.spice"
    src.write_text("* x\n")
    dst = tmp_path / "out.spice"
    binary = script_binary(tmp_path / "reduce", ': > "$OUT"')
    reduce_netlist(binary, "ticer", ReduceSettings("ticer", 1e-13, 4, 0.0, True), src, dst)
    assert recorded_argv(binary) == [
        str(src), "-o", str(dst), "-a", "ticer", "--tau", "1e-13",
        "--max-fill", "4", "--short-body-to-rail"]
    reduce_netlist(binary, "lump", LUMP, src, dst)
    # Recorded as src, -o, dst, -a, <algorithm>; the flags start at index 3.
    assert recorded_argv(binary)[3:] == ["-a", "lump"]
    reduce_netlist(binary, "merge", ReduceSettings("merge", 1e-14, 6, 50.0, False), src, dst)
    tail = recorded_argv(binary)[3:]
    assert tail[:3] == ["-a", "merge", "--r-threshold"]
    assert float(tail[3]) == 50.0


def test_none_returns_the_source(tmp_path):
    src = tmp_path / "in.spice"
    src.write_text("* x\n")
    cfg = load_config(CONFIG)
    assert reduced_cell_netlist(replace(cfg, reduce_algorithm="none"), tmp_path, src) == src


def test_key_follows_source_settings_and_binary(tmp_path):
    src = tmp_path / "in.spice"
    src.write_text("* a\n")
    base = reduce_key(src, LUMP, "abc")
    assert base == reduce_key(src, LUMP, "abc")
    assert base != reduce_key(src, replace(LUMP, short_body_to_rail=True), "abc")
    assert base != reduce_key(src, replace(LUMP, algorithm="merge"), "abc")
    assert base != reduce_key(src, LUMP, "def")
    src.write_text("* b\n")
    assert base != reduce_key(src, LUMP, "abc")


def test_failed_reduction_raises_with_the_input(tmp_path):
    src = tmp_path / "in.spice"
    src.write_text("* x\n")
    binary = script_binary(tmp_path / "reduce", "echo 'cannot parse' >&2; exit 1")
    with pytest.raises(SimulationFailed, match=r"in\.spice"):
        reduce_netlist(binary, "lump", LUMP, src, tmp_path / "out.spice")


def test_missing_binary_names_the_key_and_the_build_command(tmp_path):
    src = tmp_path / "in.spice"
    src.write_text("* x\n")
    with pytest.raises(ConfigError, match=r"spice\.lpe\.reduce\.binary"):
        reduce_netlist(tmp_path / "nope", "lump", LUMP, src, tmp_path / "out.spice")


def test_missing_binary_message_has_the_cargo_command(tmp_path):
    src = tmp_path / "in.spice"
    src.write_text("* x\n")
    with pytest.raises(ConfigError, match="cargo build --release"):
        reduce_netlist(tmp_path / "nope", "lump", LUMP, src, tmp_path / "out.spice")


def test_reducer_id_is_the_binary_hash(tmp_path):
    a = tmp_path / "a"
    a.write_bytes(b"one")
    assert reducer_id(a) == reducer_id(a)
    a.write_bytes(b"two")
    assert reducer_id(a) != "9a6cd7ae79f5a1e0d45c1b0c8f2c6c4ae5c5d8b8b9e6d7e5f4c3b2a1908f7e6d"


def test_a_cancelled_reduction_leaves_no_staging_behind(tmp_path):
    from longhaul.errors import Cancelled
    from longhaul.ngspice import CancelToken

    src = tmp_path / "in.spice"
    src.write_text("* x\n")
    binary = script_binary(tmp_path / "reduce", "sleep 30")
    cfg = replace(load_config(CONFIG), reduce_algorithm="lump",
                  reduce_binary=str(binary))
    token = CancelToken()
    threading.Timer(0.2, token.cancel).start()
    with pytest.raises(Cancelled):
        reduced_cell_netlist(cfg, tmp_path, src, cancel=token)
    assert list((tmp_path / "lpe_reduced").glob("*")) == []


@pytest.mark.slow
def test_lump_on_buf4_leaves_no_resistors(tmp_path):
    src = extract_cell_lpe("sg13cmos5l_buf_4", GDS, MAGICRC, tmp_path, magic_identity(),
                           PORTS)
    cfg = load_config(CONFIG)
    out = reduced_cell_netlist(cfg, tmp_path, src)
    resistors, capacitors, devices = count_elements(out.read_text())
    # The addendum's lump result for buf_4: 27 nodes to 5, 0 R, 10 C.
    assert resistors == 0 and capacitors == 10
    assert set(devices) == {"sg13_lv_nmos", "sg13_lv_pmos"}
    subckt = next(line for line in out.read_text().splitlines()
                  if line.lower().startswith(".subckt"))
    assert subckt.split()[:5] == [".SUBCKT", "sg13cmos5l_buf_4", "X", "A", "VDD"]


@pytest.mark.slow
def test_lump_is_cached(tmp_path, monkeypatch):
    src = extract_cell_lpe("sg13cmos5l_buf_4", GDS, MAGICRC, tmp_path, magic_identity(),
                           PORTS)
    cfg = load_config(CONFIG)
    first = reduced_cell_netlist(cfg, tmp_path, src)
    before = first.stat().st_mtime_ns

    def no_run(*a, **k):
        pytest.fail("reduced a cached netlist")

    monkeypatch.setattr("longhaul.reduce.subprocess.run", no_run)
    assert reduced_cell_netlist(cfg, tmp_path, src) == first
    assert first.stat().st_mtime_ns == before


@pytest.mark.slow
def test_ticer_keeps_the_cell_working(tmp_path):
    src = extract_cell_lpe("sg13cmos5l_buf_4", GDS, MAGICRC, tmp_path, magic_identity(),
                           PORTS)
    cfg = load_config(CONFIG)
    out = reduced_cell_netlist(replace(cfg, reduce_algorithm="ticer"), tmp_path, src)
    resistors, capacitors, devices = count_elements(out.read_text())
    assert resistors > 0 and set(devices) == {"sg13_lv_nmos", "sg13_lv_pmos"}
