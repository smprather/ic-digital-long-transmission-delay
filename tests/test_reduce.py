"""Reducing LPE netlists with the vendored spice-subckt-rc-reduce."""

import stat
import threading
from dataclasses import replace
from pathlib import Path

import pytest
from conftest import CONFIG

from longhaul.config import load_config
from longhaul.errors import ConfigError, SimulationFailed
from longhaul.lpe import count_elements
from longhaul.ngspice import run_tool
from longhaul.spice_read import parse_spice
from longhaul.reduce import (
    ReduceSettings,
    reduce_key,
    reduce_netlist,
    reduced_cell_netlist,
    reducer_id,
)

VENDORED = (Path(__file__).parents[1] / "src/longhaul/demo/ihp-sg13cmos5l/lpe" /
            "sg13cmos5l_buf_4.spice")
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


def test_merge_flags_follow_algorithm_defaults(tmp_path):
    from longhaul.reduce import _argv

    src, out = tmp_path / "in.sp", tmp_path / "out.sp"
    binary = Path("reducer")
    assert _argv(binary, "lump", replace(LUMP, merge_devices=True), src, out)[-2:] == [
        "-a", "lump"]
    assert _argv(binary, "merge", replace(LUMP, merge_devices=False), src, out)[-2:] == [
        "--r-threshold", "0"]
    policy = replace(LUMP, merge_devices=False, merge_key_params=("l", "w"),
                     merge_bucket=2, merge_sort_param="sa")
    assert _argv(binary, "lump", policy, src, out)[6:] == [
        "--no-merge-devices", "--merge-key-params", "l,w",
        "--merge-bucket", "2", "--merge-sort-param", "sa"]
    assert _argv(binary, "ticer", replace(LUMP, merge_devices=True), src, out)[-1] == (
        "--merge-devices")
    src.write_text("* fixture\n")
    default_key = reduce_key(src, LUMP, "release")
    assert reduce_key(src, replace(LUMP, merge_devices=True), "release") == default_key
    changes = (LUMP, replace(LUMP, merge_devices=False), replace(LUMP, merge_key_params=("l",)),
               replace(LUMP, merge_bucket=2), replace(LUMP, merge_bucket=2, merge_sort_param="sa"))
    assert len({reduce_key(src, settings, "release") for settings in changes}) == len(changes)


def test_packaged_reducer_uses_configured_merge_policy(tmp_path):
    source = tmp_path / "fingers.spice"
    source.write_text(
        ".subckt cell D G S B\n"
        "M1 D G S B nch w=1u l=1u sa=1n\n"
        "M2 D G S B nch w=1u l=1u sa=2n\n"
        "M3 D G S B nch w=1u l=1u sa=3n\n"
        ".ends cell\n")
    cfg = load_config(CONFIG)
    grouped = replace(cfg, reduce_merge_key_params=("l", "w"), reduce_merge_bucket=2,
                      reduce_merge_sort_param="sa")
    paths = [reduced_cell_netlist(c, tmp_path, source)
             for c in (cfg, grouped, replace(grouped, reduce_merge_devices=False))]
    assert len(set(paths)) == 3

    def fets(path):
        return [item.source for view in parse_spice(path).subckts()
                for item in view.instances() if item.kind == "M"]

    assert [len(fets(path)) for path in paths] == [3, 2, 3]
    assert any("m=2" in line for line in fets(paths[1]))
    direct = reduce_netlist(cfg.reduce_binary, "ideal-cell",
                            replace(LUMP, merge_devices=False), source, tmp_path / "direct.spice")
    assert paths[2].read_bytes() == direct.read_bytes()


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


def test_ideal_cell_on_a_vendored_netlist_leaves_no_resistors(tmp_path):
    cfg = load_config(CONFIG)
    out = reduced_cell_netlist(cfg, tmp_path, VENDORED)
    resistors, capacitors, devices = count_elements(out.read_text())
    # The addendum's lump result for buf_4: 27 nodes to 5, 0 R, 10 C.
    assert resistors == 0 and capacitors == 10
    assert set(devices) == {"sg13_lv_nmos", "sg13_lv_pmos"}
    subckt = next(line for line in out.read_text().splitlines()
                  if line.lower().startswith(".subckt"))
    assert subckt.split()[:5] == [".SUBCKT", "sg13cmos5l_buf_4", "X", "A", "VDD"]


@pytest.mark.parametrize(("family", "device_count"), [("inv", 2), ("buf", 4)])
def test_ideal_cell_merges_extracted_mosfet_wrappers(tmp_path, family, device_count):
    cfg = load_config(CONFIG)
    source = VENDORED.with_name(f"sg13cmos5l_{family}_16.spice")
    reduced = reduced_cell_netlist(cfg, tmp_path, source)
    instances = [item for view in parse_spice(reduced).subckts() for item in view.instances()]
    assert {item.kind for item in instances} == {"C", "X"}
    fets = [item for item in instances if item.kind == "X"]
    assert len(fets) == device_count
    assert all("m=" in fet.source for fet in fets)


def test_ideal_cell_is_cached(tmp_path, monkeypatch):
    cfg = load_config(CONFIG)
    first = reduced_cell_netlist(cfg, tmp_path, VENDORED)
    before = first.stat().st_mtime_ns

    def no_run(*a, **k):
        pytest.fail("reduced a cached netlist")

    monkeypatch.setattr("longhaul.ngspice.subprocess.Popen", no_run)
    assert reduced_cell_netlist(cfg, tmp_path, VENDORED) == first
    assert first.stat().st_mtime_ns == before


def test_key_follows_a_transitive_include(tmp_path):
    src = tmp_path / "in.spice"
    src.write_text(".include inner.lib\n")
    inner = tmp_path / "inner.lib"
    inner.write_text("* one\n")
    base = reduce_key(src, LUMP, "abc")
    assert base == reduce_key(src, LUMP, "abc")
    inner.write_text("* two\n")
    assert reduce_key(src, LUMP, "abc") != base


def test_key_resolves_includes_relative_to_their_own_file(tmp_path):
    sub = tmp_path / "sub"
    sub.mkdir()
    src = sub / "in.spice"
    src.write_text(".lib shared.lib tt\n")
    shared = sub / "shared.lib"
    shared.write_text("* one\n")
    base = reduce_key(src, LUMP, "abc")
    # A same-named file beside the top-level source is not the one it includes.
    (tmp_path / "shared.lib").write_text("* elsewhere\n")
    assert reduce_key(src, LUMP, "abc") == base
    shared.write_text("* two\n")
    assert reduce_key(src, LUMP, "abc") != base


def test_a_cached_reduction_with_a_missing_reference_is_a_miss(tmp_path):
    from longhaul.reduce import _read_cached

    cached = tmp_path / "cache" / "lpe_reduced" / "k.spice"
    cached.parent.mkdir(parents=True)
    target = tmp_path / "gone" / "inner.lib"
    cached.write_text(f'.include "{target}"\n* body\n')
    assert _read_cached(cached) is None  # dangling absolute reference

    target.parent.mkdir(parents=True)
    target.write_text("* inner\n")
    assert _read_cached(cached) == cached

    # A dangling symlink (a cleaned-up per-process alias fallback) misses too.
    dangling = tmp_path / "alias" / "inner.lib"
    dangling.parent.mkdir()
    dangling.symlink_to(tmp_path / "no-such-target.lib")
    cached.write_text(f'.include "{dangling}"\n* body\n')
    assert _read_cached(cached) is None

    # Relative references resolve beside the cached file.
    cached.write_text('.include "rel.lib"\n* body\n')
    assert _read_cached(cached) is None
    (cached.parent / "rel.lib").write_text("* rel\n")
    assert _read_cached(cached) == cached
    assert _read_cached(tmp_path / "absent.spice") is None


def test_reduction_cache_rebuilds_when_an_include_changes(tmp_path):
    binary = script_binary(tmp_path / "reduce", 'cp "$1" "$OUT"')
    cfg = replace(load_config(CONFIG), reduce_algorithm="lump",
                  reduce_binary=str(binary))
    src = tmp_path / "in.spice"
    src.write_text(".include inner.lib\n* body\n")
    inner = tmp_path / "inner.lib"
    inner.write_text("* one\n")
    first = reduced_cell_netlist(cfg, tmp_path / "cache", src)
    inner.write_text("* two\n")
    second = reduced_cell_netlist(cfg, tmp_path / "cache", src)
    assert second != first and second.is_file()
    assert second.read_text() == f'.include "{inner}"\n* body\n'


@pytest.mark.slow
@pytest.mark.parametrize("directive", [".include child.inc", ".lib child.inc tt"])
def test_relocated_reduction_resolves_the_original_relative_directives(tmp_path, directive):
    cfg = load_config(CONFIG)
    sources = tmp_path / "source netlists"
    sources.mkdir()
    src = sources / "cell.spice"
    src.write_text(f"{directive}\n.subckt cell A B\nX1 A B child\n.ends cell\n")
    child = ".subckt child A B\nR1 A B 20k\n.ends child\n"
    if directive.startswith(".lib"):
        child = ".lib tt\n" + child + ".endl tt\n"
    (sources / "child.inc").write_text(child)
    reduced = reduced_cell_netlist(cfg, tmp_path / "cache", src)
    deck = tmp_path / "test.sp"
    deck.write_text(f'* Include test\n.include "{reduced}"\nV1 in 0 1\n'
                    "R0 in out 10k\nX1 out 0 cell\n.control\nop\nprint v(out)\n.endc\n.end\n")

    out = run_tool(["ngspice", "-b", deck.name], cwd=tmp_path, timeout_s=15)

    assert out.code == 0, out.stderr
    assert "v(out) = 6.666667e-01" in out.stdout


def test_reduce_netlist_packrats_its_log(tmp_path):
    src = tmp_path / "in.spice"
    src.write_text("* x\n")
    dst = tmp_path / "out.spice"
    binary = script_binary(tmp_path / "reduce",
                           'echo reducing; echo warn >&2; : > "$OUT"')
    log = tmp_path / "reduce.log"

    reduce_netlist(binary, "lump", LUMP, src, dst, log=log)

    text = log.read_text()
    assert "argv:" in text and "exit_code: 0" in text
    assert "reducing" in text and "warn" in text


def test_reduced_netlist_publishes_its_log_beside_it(tmp_path):
    binary = script_binary(tmp_path / "reduce", 'cp "$1" "$OUT"')
    cfg = replace(load_config(CONFIG), reduce_algorithm="lump",
                  reduce_binary=str(binary))
    src = tmp_path / "in.spice"
    src.write_text("* body\n")

    final = reduced_cell_netlist(cfg, tmp_path / "cache", src)

    published_log = final.parent / f"{final.stem}.log"
    assert published_log.is_file() and "argv:" in published_log.read_text()
    assert not list(final.parent.glob(".staging-*"))


def test_a_failed_reduction_keeps_its_log_under_failed(tmp_path):
    binary = script_binary(tmp_path / "reduce", "echo cannot-reduce >&2; exit 1")
    cfg = replace(load_config(CONFIG), reduce_algorithm="lump",
                  reduce_binary=str(binary))
    src = tmp_path / "in.spice"
    src.write_text("* body\n")

    with pytest.raises(SimulationFailed) as e:
        reduced_cell_netlist(cfg, tmp_path / "cache", src)

    parent = tmp_path / "cache" / "lpe_reduced"
    kept = list((parent / "failed").glob("*.log"))
    assert len(kept) == 1 and "cannot-reduce" in kept[0].read_text()
    assert kept[0] in e.value.log_paths
    assert not list(parent.glob(".staging-*")) and not list(parent.glob("*.tmp"))


def test_ticer_keeps_the_cell_working(tmp_path):
    cfg = load_config(CONFIG)
    out = reduced_cell_netlist(replace(cfg, reduce_algorithm="ticer"), tmp_path, VENDORED)
    resistors, capacitors, devices = count_elements(out.read_text())
    assert resistors > 0 and set(devices) == {"sg13_lv_nmos", "sg13_lv_pmos"}


def test_vendored_decaps_reduce_with_same_settings_as_driver_cells(tmp_path):
    from helpers import FakeWireRCBackend, FixedTransientBackend
    from longhaul.tech import load_tech

    lpe_dir = Path(__file__).parents[1] / "src/longhaul/demo/ihp-sg13cmos5l/lpe"
    cfg = load_config(CONFIG)

    raw4 = lpe_dir / "sg13cmos5l_decap_4.spice"
    raw_r, _, _ = count_elements(raw4.read_text())
    assert raw_r > 0

    lumped4 = reduced_cell_netlist(cfg, tmp_path / "c1", raw4)
    r4, c4, devs4 = count_elements(lumped4.read_text())
    assert r4 == 0 and c4 == 1
    assert set(devs4) == {"sg13_lv_nmos", "sg13_lv_pmos"}

    tech = load_tech(
        CONFIG, tmp_path / "cache",
        wire_rc_backend=FakeWireRCBackend(),
        transient_backend=FixedTransientBackend(),
    )
    driver = tech.catalog.get("std", "buf", 4)
    decap = tech.catalog.resolve_decap("sg13cmos5l_decap_8")
    assert decap is not None
    first = tech.cell_netlists([driver, decap])
    assert count_elements(first[driver.name].read_text())[0] == 0
    assert count_elements(first[decap.name].read_text())[0] == 0

    # Switching to "none" invalidates memoised netlists and exposes full extracted RCs.
    tech.apply_cfg(replace(cfg, reduce_algorithm="none"))
    unreduced = tech.cell_netlists([driver, decap])
    assert unreduced[decap.name] == lpe_dir / "sg13cmos5l_decap_8.spice"
    assert count_elements(unreduced[driver.name].read_text())[0] > 0
    assert count_elements(unreduced[decap.name].read_text())[0] > 0


def test_coarse_cell_netlists_are_independent_of_configured_reduction(tmp_path):
    from helpers import FakeWireRCBackend, FixedTransientBackend
    from longhaul.tech import load_tech

    tech = load_tech(CONFIG, tmp_path / "cache", wire_rc_backend=FakeWireRCBackend(),
                     transient_backend=FixedTransientBackend())
    cell = tech.catalog.get("std", "inv", 16)
    assert tech.cell_netlists([cell], ideal_cell=True) == tech.cell_netlists([cell])
    tech.apply_cfg(replace(tech.cfg, reduce_algorithm="none", reduce_binary=None))
    configured = tech.cell_netlists([cell])[cell.name]
    coarse = tech.cell_netlists([cell], ideal_cell=True)[cell.name]
    assert coarse != configured
    assert {item.kind for view in parse_spice(configured).subckts()
            for item in view.instances()} == {"R", "C", "X"}
    instances = [item for view in parse_spice(coarse).subckts() for item in view.instances()]
    assert {item.kind for item in instances} == {"C", "X"}
    assert sum(item.kind == "X" for item in instances) == 2
    assert tech.cell_netlists([cell])[cell.name] == configured
