"""Multi-cell extracted libraries: parsing and per-cell views (no simulator)."""

import re

import pytest

from longhaul.errors import ConfigError
from longhaul.lpe_library import find_cell, read_library, write_view

SMALL = """*|DSPF 1.0
*|DESIGN "cells"
.include "inc/devices.inc"
.param lh_scale = 1
.SUBCKT BUF_X1 Y A
+ VDD VSS
*|NET A 0.1PF
Xh1 A VSS lh_tie
Xd0 Y A VSS VSS nfet_pdk w=1u ; a PDK device subcircuit
R1 A Y 10
.ENDS BUF_X1
.subckt lh_tie a b
Xn a b lh_inner
.ends
.subckt lh_inner a b
C0 a b 1f
.ends
.SUBCKT INV_X1 Y A VDD VSS
R1 A Y 10
.ENDS
"""
PORTS = ("Y", "A", "VDD", "VSS")


def _write(tmp_path, text):
    tmp_path.mkdir(parents=True, exist_ok=True)
    inc = tmp_path / "inc"
    inc.mkdir(exist_ok=True)
    (inc / "devices.inc").write_text("* devices\n")
    path = tmp_path / "lib.dspf"
    path.write_text(text)
    return path


def _lib(tmp_path, text=SMALL):
    return read_library(_write(tmp_path, text))


def test_a_view_holds_the_cell_and_every_helper_it_uses(tmp_path):
    text = _lib(tmp_path).view("BUF_X1", PORTS)
    assert ".subckt BUF_X1 Y A VDD VSS" in text.splitlines()
    assert "Xh1 A VSS lh_tie" in text and ".subckt lh_tie a b" in text
    assert ".subckt lh_inner a b" in text and "INV_X1" not in text


def test_pdk_device_subckts_pass_through(tmp_path):
    assert "Xd0 Y A VSS VSS nfet_pdk w=1u" in _lib(tmp_path).view("BUF_X1", PORTS)


def test_global_cards_are_carried_with_absolute_paths(tmp_path):
    text = _lib(tmp_path).view("BUF_X1", PORTS)
    assert f'.include "{tmp_path / "inc" / "devices.inc"}"' in text
    assert ".param lh_scale = 1" in text and "*|DSPF" not in text


def test_lookup_is_case_insensitive(tmp_path):
    assert ".subckt BUF_X1" in _lib(tmp_path).view("buf_x1", PORTS)


def test_a_matching_port_order_is_kept(tmp_path):
    assert ".subckt BUF_X1 Y A VDD VSS" in _lib(tmp_path).view("BUF_X1", PORTS)


def test_another_catalog_order_reorders_only_the_header(tmp_path):
    text = _lib(tmp_path).view("BUF_X1", ("A", "Y", "VDD", "VSS"))
    assert ".subckt BUF_X1 A Y VDD VSS" in text and "R1 A Y 10" in text


def test_ports_match_regardless_of_case(tmp_path):
    text = _lib(tmp_path).view("BUF_X1", ("y", "a", "vdd", "vss"))
    assert ".subckt BUF_X1 Y A VDD VSS" in text  # same order: the header stays as written


def test_a_reordered_header_keeps_the_netlists_spelling(tmp_path):
    text = _lib(tmp_path).view("BUF_X1", ("a", "y", "vdd", "vss"))
    assert ".subckt BUF_X1 A Y VDD VSS" in text and "R1 A Y 10" in text


def test_ports_that_differ_only_in_case_are_refused(tmp_path):
    text = SMALL.replace("+ VDD VSS", "+ VDD VSS vdd")
    with pytest.raises(ConfigError, match=r"BUF_X1.*VDD.*vdd"):
        _lib(tmp_path, text).view("BUF_X1", PORTS)


def test_a_missing_port_is_refused(tmp_path):
    with pytest.raises(ConfigError, match=r"missing ports \['VNW'\]"):
        _lib(tmp_path).view("BUF_X1", (*PORTS, "VNW"))


def test_a_missing_cell_is_refused(tmp_path):
    with pytest.raises(ConfigError, match=r"NAND2_X1.*not defined in .*lib\.dspf"):
        _lib(tmp_path).view("NAND2_X1", PORTS)


def test_a_duplicated_cell_is_refused(tmp_path):
    text = SMALL + ".subckt buf_x1 Y A VDD VSS\n.ends\n"
    with pytest.raises(ConfigError, match=r"BUF_X1.*defined 2 times.*lines 5, 21"):
        _lib(tmp_path, text).view("BUF_X1", PORTS)


def test_a_duplicate_the_view_does_not_need_is_ignored(tmp_path):
    text = SMALL + ".SUBCKT INV_X1 Y A VDD VSS\n.ENDS\n"
    assert ".subckt BUF_X1" in _lib(tmp_path, text).view("BUF_X1", PORTS)


def test_a_duplicated_helper_is_refused(tmp_path):
    text = SMALL + ".subckt lh_inner a b\n.ends\n"
    with pytest.raises(ConfigError, match=r"lh_inner.*defined 2 times"):
        _lib(tmp_path, text).view("BUF_X1", PORTS)


def test_helper_cycles_are_followed_once(tmp_path):
    text = SMALL.replace("C0 a b 1f", "Xback a b lh_tie")
    assert _lib(tmp_path, text).view("BUF_X1", PORTS).count(".subckt lh_tie") == 1


@pytest.mark.parametrize("card", [".option scale=1e-6", ".temp 25", ".lib corners", ".tran 1p 1n"])
def test_an_unsupported_top_level_card_is_refused(tmp_path, card):
    with pytest.raises(ConfigError, match=rf"{re.escape(card.split()[0])}.*line 3"):
        read_library(_write(tmp_path, SMALL.replace('.include "inc/devices.inc"', card)))


def test_a_top_level_element_is_refused(tmp_path):
    with pytest.raises(ConfigError, match=r"line 3"):
        read_library(_write(tmp_path, SMALL.replace('.include "inc/devices.inc"', "R9 a b 1")))


def test_a_subckt_without_ends_is_refused(tmp_path):
    with pytest.raises(ConfigError, match=r"INV_X1.*\.ends"):
        read_library(_write(tmp_path, SMALL.rstrip().removesuffix(".ENDS") + "\n"))


def test_a_cell_in_two_libraries_is_refused(tmp_path):
    a, b = _lib(tmp_path / "a"), _lib(tmp_path / "b")
    with pytest.raises(ConfigError, match=r"BUF_X1.*more than one library"):
        find_cell([a, b], "BUF_X1")


def test_views_are_content_addressed(tmp_path):
    lib = _lib(tmp_path)
    first = write_view(lib, "BUF_X1", PORTS, tmp_path / "cache")
    assert write_view(lib, "BUF_X1", PORTS, tmp_path / "cache") == first
    assert first.read_text() == lib.view("BUF_X1", PORTS)
    assert first.parent == tmp_path / "cache" / "lpe_views" and first.name.startswith("BUF_X1-")
    changed = _lib(tmp_path, SMALL.replace("R1 A Y 10", "R1 A Y 20"))
    assert write_view(changed, "BUF_X1", PORTS, tmp_path / "cache") != first


def test_views_share_one_filename_across_runs_sharing_a_cache(tmp_path):
    # The carried .include names a $-path, so each run's view text carries
    # that run's own alias path. The filename must still agree (dealiased
    # digest), and the second run must leave its own alias text on disk.
    from longhaul.run_dir import RunPaths, pinned_run_paths

    lib_dir = tmp_path / "lib dir"
    (lib_dir / "inc").mkdir(parents=True)
    (lib_dir / "inc" / "dev$ices.inc").write_text("* devices\n")
    path = lib_dir / "lib.dspf"
    path.write_text(SMALL.replace("inc/devices.inc", "inc/dev$ices.inc"))
    cache = tmp_path / "cache"
    run_a = RunPaths(root=tmp_path / "ua", run_id="a")
    run_b = RunPaths(root=tmp_path / "ub", run_id="b")

    with pinned_run_paths(run_a):
        first = write_view(read_library(path), "BUF_X1", PORTS, cache)
        text_a = first.read_text()
    with pinned_run_paths(run_b):
        second = write_view(read_library(path), "BUF_X1", PORTS, cache)

    assert first == second
    assert str(run_a.assets_dir) in text_a
    assert str(run_b.assets_dir) in second.read_text()
    assert second.read_text() != text_a
    assert not list((cache / "lpe_views").glob("*.tmp"))


def test_a_closing_end_card_ends_the_library(tmp_path):
    # Most SPICE and DSPF files close with .END; anything after it is not read.
    text = SMALL + ".END\n.option scale=1e-6\n"
    assert ".subckt BUF_X1" in _lib(tmp_path, text).view("BUF_X1", PORTS)


def test_a_dollar_inside_a_node_name_is_not_a_comment(tmp_path):
    text = SMALL.replace("Xh1 A VSS lh_tie", "Xh1 n$1 VSS lh_tie $ tie cell")
    view = _lib(tmp_path, text).view("BUF_X1", PORTS)
    assert ".subckt lh_tie a b" in view
    assert "Xh1 n$1 VSS lh_tie $ tie cell" in view  # the body line is kept raw


def test_a_latin1_library_splits(tmp_path):
    path = tmp_path / "latin1.dspf"
    path.write_bytes(
        b".subckt BUF_X1 Y A VDD VSS\n"
        b"R1 A Y 10 ; caf\xe9 resistor\n"
        b".ends BUF_X1\n")
    text = read_library(path).view("BUF_X1", PORTS)
    assert ".subckt BUF_X1 Y A VDD VSS" in text
    assert "café" in text


def test_view_drops_comments_but_keeps_continuations(tmp_path):
    text = (
        "* top comment\n"
        ".subckt BUF_X1 Y A VDD VSS\n"
        "* secretcomment inside the cell\n"
        "R1 A Y\n"
        "+ 10\n"
        ".ends BUF_X1\n")
    view = _lib(tmp_path, text).view("BUF_X1", PORTS)
    assert "secretcomment" not in view
    assert "R1 A Y" in view and "+ 10" in view


def test_a_subckt_running_to_eof_is_refused(tmp_path):
    text = ".subckt BUF_X1 Y A VDD VSS\nR1 A Y 10\n\n"
    with pytest.raises(ConfigError, match=r"BUF_X1.*has no \.ends"):
        read_library(_write(tmp_path, text))


def test_a_lib_section_header_at_top_level_is_refused(tmp_path):
    text = SMALL.replace('.include "inc/devices.inc"', ".lib corners")
    with pytest.raises(ConfigError, match=r"\.lib.*line 3"):
        read_library(_write(tmp_path, text))


def test_dspf_coordinate_tags_are_inline_comments(tmp_path):
    # DSPF tags parasitics with " $X=... $Y=... $layer=..."; they never name a target.
    text = (SMALL.replace("Xh1 A VSS lh_tie", "Xh1 A VSS lh_tie $X=1.0 $Y=2.0")
                 .replace("R1 A Y 10\n.ENDS BUF_X1", "R1 A Y 10 $X=0.5 $Y=0.7 $layer=M1\n.ENDS BUF_X1"))
    view = _lib(tmp_path, text).view("BUF_X1", PORTS)
    assert ".subckt lh_tie a b" in view
    assert "Xh1 A VSS lh_tie $X=1.0 $Y=2.0" in view  # passed on to the simulator
    assert "R1 A Y 10 $X=0.5 $Y=0.7 $layer=M1" in view


def test_reorder_keeps_subckt_continuation_ports_and_comments():
    from longhaul.lpe import reorder_subckt_ports

    source = ".subckt Amp Y A $ ports\n+ VSS VDD ; rails\n+ params: width=1u\n.ends Amp\n"
    reordered = reorder_subckt_ports(source, "amp", ("A", "Y", "VDD", "VSS"))
    assert reordered == ".subckt Amp A Y VDD VSS params: width=1u $ ports\n* ; rails\n.ends Amp\n"
