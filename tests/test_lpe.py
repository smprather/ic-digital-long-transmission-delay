"""LPE cell netlists: extraction, port reordering, element counts and caching."""

from dataclasses import replace
from pathlib import Path

import pytest

from longhaul import lpe
from longhaul.errors import ConfigError
from longhaul.lpe import count_elements, extract_cell_lpe, lpe_key, reorder_subckt_ports
from longhaul.magic_cap import magic_identity

from conftest import CONFIG
from longhaul.config import load_config

GDS = Path("~/pdk/IHP-Open-PDK/ihp-sg13cmos5l/libs.ref/sg13cmos5l_stdcell/gds/"
           "sg13cmos5l_stdcell.gds").expanduser()
MAGICRC = Path("~/pdk/IHP-Open-PDK/ihp-sg13cmos5l/libs.tech/magic/"
               "ihp-sg13cmos5l.magicrc").expanduser()
PORTS = ("X", "A", "VDD", "VSS")

RAW = """* extracted netlist
.subckt sg13cmos5l_buf_4 VDD A VSS X
R1 A n1 100
R2 n1 VSS 200
C1 n1 VSS 1.5f
X0 X n1 VSS VSS sg13_lv_nmos ad=0.1p
X1 X n1 VDD VDD sg13_lv_pmos ad=0.2p
.ends
"""


def test_reorder_ports():
    out = reorder_subckt_ports(RAW, "sg13cmos5l_buf_4", PORTS)
    assert out.splitlines()[1] == ".subckt sg13cmos5l_buf_4 X A VDD VSS"
    # The body is untouched: internal nets are referenced by name.
    assert out.splitlines()[2:] == RAW.splitlines()[2:]


def test_reorder_keeps_extra_ports_last():
    out = reorder_subckt_ports(RAW, "sg13cmos5l_buf_4", ("X", "A", "VDD"))
    assert out.splitlines()[1] == ".subckt sg13cmos5l_buf_4 X A VDD VSS"


def test_reorder_is_idempotent():
    once = reorder_subckt_ports(RAW, "sg13cmos5l_buf_4", PORTS)
    assert reorder_subckt_ports(once, "sg13cmos5l_buf_4", PORTS) == once


def test_reorder_rejects_missing_port():
    with pytest.raises(ConfigError, match="SUB"):
        reorder_subckt_ports(RAW, "sg13cmos5l_buf_4", ("X", "A", "VDD", "VSS", "SUB"))


def test_reorder_rejects_missing_subckt():
    with pytest.raises(ConfigError, match="sg13cmos5l_inv_2"):
        reorder_subckt_ports(RAW, "sg13cmos5l_inv_2", ("Y", "A", "VDD", "VSS"))


def test_count_elements():
    assert count_elements(RAW) == (2, 1, ("sg13_lv_nmos", "sg13_lv_pmos"))


def test_count_elements_ignores_comments_and_case():
    text = "* C1 n1 0 1f\nc2 n2 0 2f\nr3 n2 0 5\n"
    assert count_elements(text) == (1, 1, ())


def test_key_follows_every_input(tmp_path):
    gds = tmp_path / "cells.gds"
    gds.write_bytes(b"gds")
    rc = tmp_path / "a.magicrc"
    rc.write_text("# rc\n")
    base = lpe_key("sg13cmos5l_buf_4", gds, rc, "magic 8.3", PORTS)
    assert base != lpe_key("sg13cmos5l_inv_2", gds, rc, "magic 8.3", PORTS)
    assert base != lpe_key("sg13cmos5l_buf_4", gds, rc, "magic 8.3.710", PORTS)
    gds.write_bytes(b"gds2")
    assert base != lpe_key("sg13cmos5l_buf_4", gds, rc, "magic 8.3", PORTS)
    # The script version invalidates too, so a changed flow cannot serve old netlists.
    assert base != lpe_key("sg13cmos5l_buf_4", tmp_path / "cells.gds", rc, "magic 8.3", PORTS)


def test_script_version_changes_the_key(tmp_path, monkeypatch):
    gds = tmp_path / "c.gds"
    gds.write_bytes(b"g")
    rc = tmp_path / "a.magicrc"
    rc.write_text("# rc\n")
    base = lpe_key("c", gds, rc, "m", PORTS)
    monkeypatch.setattr(lpe, "LPE_SCRIPT_VERSION", "different")
    assert lpe_key("c", gds, rc, "m", PORTS) != base


def test_missing_gds_names_it(tmp_path):
    with pytest.raises(ConfigError, match=r"nope\.gds.*spice\.lpe\.gds"):
        extract_cell_lpe("sg13cmos5l_buf_4", tmp_path / "nope.gds", MAGICRC, tmp_path,
                         "magic-test", PORTS)


@pytest.mark.slow
def test_buf4_extraction_matches_the_pinned_counts(tmp_path):
    path = extract_cell_lpe("sg13cmos5l_buf_4", GDS, MAGICRC, tmp_path, magic_identity(),
                            PORTS)
    text = path.read_text()
    resistors, capacitors, devices = count_elements(text)
    assert (resistors, capacitors) == (44, 23)
    assert devices == ("sg13_lv_nmos", "sg13_lv_pmos")
    # Magic's own port order is VDD A VSS X; the schematic order is X A VDD VSS.
    subckt = next(line for line in text.splitlines() if line.startswith(".subckt"))
    assert subckt == ".subckt sg13cmos5l_buf_4 X A VDD VSS"


@pytest.mark.slow
def test_second_call_is_cached(tmp_path, monkeypatch):
    first = extract_cell_lpe("sg13cmos5l_buf_4", GDS, MAGICRC, tmp_path, magic_identity(),
                             PORTS)
    monkeypatch.setattr(lpe.subprocess, "Popen",
                        lambda *a, **k: pytest.fail("Magic re-ran a cached cell"))
    again = extract_cell_lpe("sg13cmos5l_buf_4", GDS, MAGICRC, tmp_path, magic_identity(),
                             PORTS)
    assert again == first
    assert (tmp_path / "lpe" / f"{first.stem}.json").exists()


@pytest.mark.slow
def test_unreadable_cache_entry_is_a_miss(tmp_path):
    path = extract_cell_lpe("sg13cmos5l_buf_4", GDS, MAGICRC, tmp_path, magic_identity(),
                            PORTS)
    sidecar = tmp_path / "lpe" / f"{path.stem}.json"
    sidecar.write_text("{not json")
    path.unlink()
    again = extract_cell_lpe("sg13cmos5l_buf_4", GDS, MAGICRC, tmp_path, magic_identity(),
                             PORTS)
    assert again.exists() and count_elements(again.read_text())[:2] == (44, 23)


@pytest.mark.slow
def test_timeout_is_a_config_error(tmp_path):
    with pytest.raises(ConfigError, match="timed out"):
        extract_cell_lpe("sg13cmos5l_buf_4", GDS, MAGICRC, tmp_path, magic_identity(),
                         PORTS, timeout_s=0.001)


def test_a_failed_extraction_keeps_its_log_beside_the_cache(tmp_path, monkeypatch):
    # The error names the log, so the log must outlive Magic's scratch directory.
    gds = tmp_path / "cells.gds"
    gds.write_bytes(b"not really gds")
    rc = tmp_path / "magicrc"
    rc.write_text("# rc\n")

    class FailedMagic:
        pid, returncode = 0, 1

        def __init__(self, *args, **kwargs):
            pass

        def communicate(self, timeout=None):
            return "magic stdout", "magic: cell not found"

    monkeypatch.setattr(lpe.subprocess, "Popen", FailedMagic)
    with pytest.raises(ConfigError, match="failed") as info:
        extract_cell_lpe("sg13cmos5l_buf_4", gds, rc, tmp_path / "cache", "magic-test", PORTS)
    log = Path(str(info.value).rsplit("log ", 1)[1])
    assert log.parent == tmp_path / "cache" / "lpe"
    assert "magic: cell not found" in log.read_text()


def test_a_cancelled_extraction_starts_no_magic_and_publishes_nothing(tmp_path, monkeypatch):
    from longhaul.errors import Cancelled
    from longhaul.ngspice import CancelToken

    gds = tmp_path / "cells.gds"
    gds.write_bytes(b"not really gds")
    rc = tmp_path / "magicrc"
    rc.write_text("# rc\n")
    monkeypatch.setattr(lpe.subprocess, "Popen",
                        lambda *a, **k: pytest.fail("Magic ran a cancelled extraction"))
    token = CancelToken()
    token.cancel()
    with pytest.raises(Cancelled):
        extract_cell_lpe("sg13cmos5l_buf_4", gds, rc, tmp_path / "cache", "magic-test",
                         PORTS, cancel=token)
    assert not (tmp_path / "cache" / "lpe").exists()


def test_a_cancelled_extraction_keeps_its_netlist_out_of_the_cache(tmp_path, monkeypatch):
    from longhaul.errors import Cancelled
    from longhaul.ngspice import CancelToken

    gds = tmp_path / "cells.gds"
    gds.write_bytes(b"not really gds")
    rc = tmp_path / "magicrc"
    rc.write_text("# rc\n")
    token = CancelToken()

    class CancellingMagic:
        pid, returncode = 0, 0

        def __init__(self, *args, **kwargs):
            pass

        def communicate(self, timeout=None):
            token.cancel()
            return "magic stdout", ""

    monkeypatch.setattr(lpe.subprocess, "Popen", CancellingMagic)
    with pytest.raises(Cancelled):
        extract_cell_lpe("sg13cmos5l_buf_4", gds, rc, tmp_path / "cache", "magic-test",
                         PORTS, cancel=token)
    assert not list((tmp_path / "cache" / "lpe").glob("*.spice"))


# --- Task 4: the extraction identity follows the requested port order ---------


def test_key_follows_the_port_order(tmp_path):
    gds = tmp_path / "cells.gds"
    gds.write_bytes(b"gds")
    rc = tmp_path / "a.magicrc"
    rc.write_text("# rc\n")
    base = lpe_key("sg13cmos5l_buf_4", gds, rc, "magic 8.3", PORTS)
    assert base == lpe_key("sg13cmos5l_buf_4", gds, rc, "magic 8.3", PORTS)
    assert base != lpe_key("sg13cmos5l_buf_4", gds, rc, "magic 8.3", ("A", "X", "VDD", "VSS"))
    assert base != lpe_key("sg13cmos5l_buf_4", gds, rc, "magic 8.3", ("X", "A", "VSS", "VDD"))


def _subckt(path):
    """The cell's `.subckt` line; the reducer writes the keyword in upper case."""
    for line in Path(path).read_text().splitlines():
        tokens = line.split()
        if tokens and tokens[0].lower() == ".subckt":
            return ".subckt " + " ".join(tokens[1:])
    raise AssertionError(f"no .subckt line in {path}")


@pytest.mark.slow
def test_extraction_key_changes_with_port_order(tmp_path):
    first = extract_cell_lpe("sg13cmos5l_buf_4", GDS, MAGICRC, tmp_path, magic_identity(),
                             PORTS)
    second = extract_cell_lpe("sg13cmos5l_buf_4", GDS, MAGICRC, tmp_path, magic_identity(),
                              ("A", "X", "VDD", "VSS"))
    assert first != second
    assert _subckt(first) == ".subckt sg13cmos5l_buf_4 X A VDD VSS"
    assert _subckt(second) == ".subckt sg13cmos5l_buf_4 A X VDD VSS"
    # Each order is cached under its own key, so both are served from the cache.
    assert extract_cell_lpe("sg13cmos5l_buf_4", GDS, MAGICRC, tmp_path, magic_identity(),
                            PORTS) == first
    assert extract_cell_lpe("sg13cmos5l_buf_4", GDS, MAGICRC, tmp_path, magic_identity(),
                            ("A", "X", "VDD", "VSS")) == second


@pytest.mark.slow
def test_a_reduced_netlist_is_not_reused_for_another_port_order(tmp_path):
    from longhaul.reduce import reduced_cell_netlist

    cfg = load_config(CONFIG)
    first = extract_cell_lpe("sg13cmos5l_buf_4", GDS, MAGICRC, tmp_path, magic_identity(),
                             PORTS)
    second = extract_cell_lpe("sg13cmos5l_buf_4", GDS, MAGICRC, tmp_path, magic_identity(),
                              ("A", "X", "VDD", "VSS"))
    reduced_first = reduced_cell_netlist(cfg, tmp_path, first)
    reduced_second = reduced_cell_netlist(cfg, tmp_path, second)
    assert reduced_first != reduced_second
    assert _subckt(reduced_first) == ".subckt sg13cmos5l_buf_4 X A VDD VSS"
    assert _subckt(reduced_second) == ".subckt sg13cmos5l_buf_4 A X VDD VSS"


@pytest.mark.slow
def test_extraction_reads_a_gds_whose_path_has_a_space(tmp_path):
    import shutil

    spaced = tmp_path / "my assets"
    spaced.mkdir()
    gds = spaced / "std cells.gds"
    shutil.copy2(GDS, gds)
    path = extract_cell_lpe("sg13cmos5l_buf_4", gds, MAGICRC, tmp_path / "cache",
                            magic_identity(), PORTS)
    assert count_elements(path.read_text())[:2] == (44, 23)


def test_magic_receives_an_unquoted_argv_and_a_braced_script(tmp_path, monkeypatch):
    """No shell sees a path: the argv carries one, and the Tcl script braces it."""
    from types import SimpleNamespace

    gds = tmp_path / "my assets" / "cells.gds"
    gds.parent.mkdir()
    gds.write_bytes(b"gds")
    rc = tmp_path / "my rc" / "a.magicrc"
    rc.parent.mkdir()
    rc.write_text("# rc\n")
    seen = {}

    def fake_run(argv, **kwargs):
        seen["argv"] = list(argv)
        seen["script"] = Path(argv[5]).read_text()
        (Path(kwargs["cwd"]) / "sg13cmos5l_buf_4.spice").write_text(RAW)
        return SimpleNamespace(code=0)

    monkeypatch.setattr(lpe, "run_tool", fake_run)
    extract_cell_lpe("sg13cmos5l_buf_4", gds, rc, tmp_path / "cache", "magic-test", PORTS)
    rcfile = seen["argv"][4]
    assert seen["argv"][:4] == ["magic", "-dnull", "-noconsole", "-rcfile"]
    assert not rcfile.startswith(('"', "'", "{")) and Path(rcfile).resolve() == rc.resolve()
    assert f"gds read {{{gds}}}" in seen["script"]
