import re
import shutil
from dataclasses import replace
from typing import Any, cast

import pytest

from conftest import CONFIG
from helpers import config_with, config_with_cell_regex, config_with_netlists, six_port_config
from longhaul.catalog import build_catalog, read_subckts
from longhaul.config import load_config
from longhaul.errors import ConfigError
from longhaul.liberty import load_libraries


@pytest.fixture(scope="module")
def catalog():
    cfg = load_config(CONFIG)
    libs, _, _ = load_libraries(cfg)
    return build_catalog(cfg, libs)


def test_ten_cells(catalog):
    assert len(catalog.cells) == 10 and catalog.warnings == []
    assert catalog.vths() == ["std"]
    assert catalog.drives("std", "buf") == [1, 2, 4, 8, 16]
    assert catalog.drives("std", "inv") == [1, 2, 4, 8, 16]


def test_buf4_and_inv4(catalog):
    b = catalog.get("std", "buf", 4)
    assert (b.name, b.input_pin, b.output_pin, b.inverting) == (
        "sg13cmos5l_buf_4", "A", "X", False)
    assert (b.power_pin, b.ground_pin, b.pin_layer) == ("VDD", "VSS", "Metal1")
    assert b.subckt_ports == ("X", "A", "VDD", "VSS")
    assert (b.min_slew_rise_in, b.min_slew_fall_in, b.max_slew) == (
        0.0186, 0.0186, 2.5074)
    assert b.width_um == pytest.approx(3.84)
    i = catalog.get("std", "inv", 4)
    assert (i.output_pin, i.inverting, i.width_um) == (
        "Y", True, pytest.approx(2.88))


def test_drive_ohms_and_input_cap_from_liberty(catalog):
    b1, b4, b16 = (catalog.get("std", "buf", d) for d in (1, 4, 16))
    # Least-squares slope of cell_rise (the larger edge) against load at the
    # 0.0186 ns slew row: 4.3523 ns/pF.
    assert b1.drive_ohms == pytest.approx(4352.3, rel=1e-4)
    assert b1.drive_ohms > b4.drive_ohms > b16.drive_ohms
    assert catalog.get("std", "inv", 4).drive_ohms == pytest.approx(1086.1, rel=1e-4)
    # The largest of capacitance, rise_capacitance and fall_capacitance.
    assert b1.input_cap_f == pytest.approx(2.14982e-15, rel=1e-6, abs=0.0)
    assert b16.input_cap_f == pytest.approx(1.62359e-14, rel=1e-6, abs=0.0)


def test_nearest_drive(catalog):
    assert catalog.nearest_drive("std", "inv", 3) == 4
    assert catalog.nearest_drive("std", "buf", 32) == 16


def test_get_missing_is_error(catalog):
    with pytest.raises(ConfigError):
        catalog.get("std", "buf", 3)


def test_tristate_dropped_with_warning(tmp_path):
    cfg = config_with_cell_regex(
        tmp_path, r"^sg13cmos5l_(?P<family>ebufn|buf|inv)_(?P<drive>\d+)$")
    cat = build_catalog(cfg, load_libraries(cfg)[0])
    assert len(cat.cells) == 10
    assert sorted(w.split()[0] for w in cat.warnings) == [
        "sg13cmos5l_ebufn_2", "sg13cmos5l_ebufn_4", "sg13cmos5l_ebufn_8"]


def test_missing_subckt_is_error(tmp_path):
    cfg = load_config(CONFIG)
    src = cfg.netlists[0].read_text().splitlines(keepends=True)
    out, skip = [], False
    for line in src:
        if line.lower().startswith(".subckt sg13cmos5l_inv_8 "):
            skip = True
        if not skip:
            out.append(line)
        elif line.lower().startswith(".ends"):
            skip = False
    assert skip is False and len(out) < len(src)
    net = tmp_path / "cells.spice"
    net.write_text("".join(out))
    cfg = config_with_netlists(tmp_path, [net])
    libs, _, _ = load_libraries(cfg)
    with pytest.raises(ConfigError, match="sg13cmos5l_inv_8"):
        build_catalog(cfg, libs)


def test_read_subckts_continuation_and_case(tmp_path):
    net = tmp_path / "n.spice"
    net.write_text(".SUBCKT Foo_1 Y A\n+ VDD VSS\nM1 Y A VSS VSS n\n.ends\n")
    assert read_subckts([net]) == {"foo_1": ("Y", "A", "VDD", "VSS")}


def _subckt_text():
    return load_config(CONFIG).netlists[0].read_text()


def _lef_paths():
    return load_config(CONFIG).lef_files


def _macro_block(text, name):
    m = re.search(rf"^MACRO {name}\b.*?^END {name}\b[^\n]*\n", text, re.M | re.S)
    assert m
    return m


def test_duplicate_subckt_is_error(tmp_path):
    text = _subckt_text()
    m = re.search(
        r"^\.subckt sg13cmos5l_inv_8 .*?^\.ends[^\n]*\n", text, re.M | re.S | re.I)
    assert m
    net = tmp_path / "dup.spice"
    net.write_text(text + "\n" + m.group(0))
    cfg = config_with_netlists(tmp_path, [net])
    libs, _, _ = load_libraries(cfg)
    with pytest.raises(ConfigError, match="sg13cmos5l_inv_8.*more than once"):
        build_catalog(cfg, libs)


def test_duplicate_subckt_of_unselected_cell_is_ignored(tmp_path):
    text = _subckt_text()
    m = re.search(
        r"^\.subckt sg13cmos5l_and2_1 .*?^\.ends[^\n]*\n", text, re.M | re.S | re.I)
    assert m
    net = tmp_path / "dup.spice"
    net.write_text(text + "\n" + m.group(0))
    cfg = config_with_netlists(tmp_path, [net])
    libs, _, _ = load_libraries(cfg)
    assert len(build_catalog(cfg, libs).cells) == 10


def test_missing_lef_macro_is_error(tmp_path):
    tech, cells = _lef_paths()
    text = cells.read_text()
    m = _macro_block(text, "sg13cmos5l_buf_2")
    lef = tmp_path / "cells.lef"
    lef.write_text(text[:m.start()] + text[m.end():])
    cfg = replace(load_config(CONFIG), lef_files=(tech, lef))
    libs, _, _ = load_libraries(cfg)
    with pytest.raises(ConfigError, match="sg13cmos5l_buf_2"):
        build_catalog(cfg, libs)


def test_duplicate_lef_macro_is_error(tmp_path):
    tech, cells = _lef_paths()
    text = cells.read_text()
    m = _macro_block(text, "sg13cmos5l_buf_2")
    lef = tmp_path / "cells.lef"
    lef.write_text(text[:m.end()] + m.group(0) + text[m.end():])
    cfg = replace(load_config(CONFIG), lef_files=(tech, lef))
    libs, _, _ = load_libraries(cfg)
    with pytest.raises(ConfigError, match="sg13cmos5l_buf_2.*more than once"):
        build_catalog(cfg, libs)


def test_duplicate_catalog_key_is_error(tmp_path):
    cfg = load_config(CONFIG)
    lib = load_libraries(cfg)[0][0].path
    extra = tmp_path / "extra"
    extra.mkdir()
    shutil.copy(lib, extra / lib.name)
    cfg = config_with(tmp_path, search_paths=[lib.parent, extra])
    libs, _, _ = load_libraries(cfg)
    assert len(libs) == 2
    with pytest.raises(ConfigError, match="duplicate"):
        build_catalog(cfg, libs)


def _catalog(path):
    cfg = load_config(path)
    return build_catalog(cfg, load_libraries(cfg)[0])


def test_four_port_cells_have_no_aux_rails(catalog):
    assert all(c.aux_rails == () for c in catalog.cells.values())


def test_a_six_port_cell_keeps_its_port_order_and_maps_its_taps(tmp_path):
    cat = _catalog(six_port_config(tmp_path))
    buf = cat.get("std", "buf", 4)
    assert buf.subckt_ports == ("VPW", "X", "VDD", "A", "VNW", "VSS")
    assert (buf.power_pin, buf.ground_pin) == ("VDD", "VSS")
    assert buf.aux_rails == (("VPW", "ground"), ("VNW", "power"))
    assert cat.get("std", "inv", 4).aux_rails == ()  # an unmodified cell


BUF4 = ("sg13cmos5l_buf_4",)


def test_an_unmapped_lef_rail_pin_points_to_rail_pins(tmp_path):
    with pytest.raises(ConfigError, match=r"sg13cmos5l_buf_4.*VNW.*cells\.rail_pins"):
        _catalog(six_port_config(tmp_path, rail_pins={}, cells=BUF4))


def test_an_unmapped_subckt_port_names_the_pin_and_the_key(tmp_path):
    with pytest.raises(ConfigError, match=r"sg13cmos5l_buf_4.*VPW.*cells\.rail_pins"):
        _catalog(six_port_config(tmp_path, rail_pins={}, lef_uses=None, cells=BUF4))


def test_a_mapping_that_contradicts_the_lef_use_is_refused(tmp_path):
    with pytest.raises(ConfigError, match=r"VNW.*USE POWER.*ground"):
        _catalog(six_port_config(tmp_path, rail_pins={"VNW": "ground", "VPW": "ground"},
                                 cells=BUF4))


def test_a_mapped_signal_pin_is_refused(tmp_path):
    with pytest.raises(ConfigError, match=r"cells\.rail_pins maps A.*input"):
        _catalog(six_port_config(
            tmp_path, rail_pins={"VNW": "power", "VPW": "ground", "A": "power"}))


def test_mapping_every_lef_power_pin_leaves_no_primary_rail(tmp_path):
    with pytest.raises(ConfigError, match=r"primary.*VDD"):
        _catalog(six_port_config(
            tmp_path, rail_pins={"VNW": "power", "VPW": "ground", "VDD": "power"}))


def test_a_mapped_pin_absent_from_the_subckt_is_ignored(tmp_path):
    # The LEF has the taps; the .subckt does not.
    cat = _catalog(six_port_config(tmp_path, cells=BUF4, subckt_cells=()))
    assert cat.get("std", "buf", 4).aux_rails == ()


def test_a_subckt_missing_its_input_port_is_refused(tmp_path):
    path = six_port_config(tmp_path, cells=BUF4)
    net = load_config(path).netlists[0]
    net.write_text(net.read_text().replace(
        ".subckt sg13cmos5l_buf_4 VPW X VDD A VNW VSS",
        ".subckt sg13cmos5l_buf_4 VPW X VDD VNW VSS"))
    with pytest.raises(ConfigError, match=r"sg13cmos5l_buf_4.*no port A"):
        _catalog(path)


def test_decap_cells_discovered_in_natural_order(catalog):
    assert catalog.decap_names() == ("sg13cmos5l_decap_4", "sg13cmos5l_decap_8")
    assert catalog.resolve_decap("auto").name == "sg13cmos5l_decap_4"
    assert catalog.resolve_decap("no_preference").name == "sg13cmos5l_decap_4"
    decap8 = catalog.resolve_decap("sg13cmos5l_decap_8")
    assert decap8.name == "sg13cmos5l_decap_8"
    assert (decap8.power_pin, decap8.ground_pin) == ("VDD", "VSS")
    assert decap8.width_um > 0 and decap8.height_um > 0


# --- Issue #61: the LEF pre-filter keeps clock and aux-rail cells, and explains --


class _Pin:
    def __init__(self, name, direction, use=None):
        self.name, self.direction, self.use = name, direction, use


class _Macro:
    def __init__(self, *pins):
        self._pins = pins

    def pins(self):
        return list(self._pins)


_RAILS = (_Pin("VDD", "inout", "power"), _Pin("VSS", "inout", "ground"))


@pytest.mark.parametrize("pins,rail_pins", [
    ((_Pin("A", "input", "signal"), _Pin("Y", "output", "signal")), {}),
    ((_Pin("A", "input"), _Pin("Y", "output")), {}),
    ((_Pin("A", "input", "clock"), _Pin("Y", "output", "clock")), {}),
    ((_Pin("A", "input"), _Pin("Y", "output"), _Pin("VNW", "inout", "analog")),
     {"VNW": "power"}),
    ((_Pin("A", "input"), _Pin("Y", "output"), _Pin("VPW", "inout")), {"VPW": "ground"}),
])
def test_the_lef_prefilter_accepts_clock_and_mapped_aux_rail_cells(pins, rail_pins):
    from longhaul.catalog import _lef_rejection

    assert _lef_rejection(_Macro(*_RAILS, *pins), rail_pins) is None


@pytest.mark.parametrize("pins,reason", [
    ((_Pin("A", "input"), _Pin("Y", "output"), _Pin("VNW", "inout", "analog")),
     "found 3 (A, Y, VNW)"),
    ((_Pin("A", "input", "analog"), _Pin("Y", "output")), "USE ANALOG"),
    ((_Pin("A", "input"), _Pin("B", "input")), "found input, input"),
])
def test_the_lef_prefilter_names_why_it_rejects_a_macro(pins, reason):
    from longhaul.catalog import _lef_rejection

    assert reason in (_lef_rejection(_Macro(*_RAILS, *pins), {}) or "")


def test_a_rejected_lef_macro_and_an_empty_liberty_are_reported(tmp_path):
    from longhaul.catalog import _prefilter_warnings
    from longhaul.liberty import LoadedLibrary

    class _Lef:
        def __init__(self):
            self.macros = {
                "buf_1": _Macro(*_RAILS, _Pin("A", "input"), _Pin("Y", "output"),
                                _Pin("VNW", "inout", "analog")),
                "other": _Macro(*_RAILS, _Pin("A", "input"), _Pin("B", "input"))}

        def macro_names(self):
            return list(self.macros)

        def macro(self, name):
            return self.macros[name]

    class _Doc:
        def cells(self):
            return []

    cfg = load_config(CONFIG)
    cfg = replace(cfg, cell_regex=r"buf_\d+")
    lef, doc = cast(Any, _Lef()), cast(Any, _Doc())
    warnings = _prefilter_warnings(cfg, lef, [LoadedLibrary(tmp_path / "lvt.lib", "lvt", doc)], {})
    assert len(warnings) == 2
    assert warnings[0].startswith("buf_1 dropped by the LEF pre-filter: needs exactly two")
    assert "lvt.lib: contributes no cells" in warnings[1]


def test_the_demo_catalog_has_no_prefilter_warnings():
    cfg = load_config(CONFIG)
    libs, _pvt, _th = load_libraries(cfg)
    catalog = build_catalog(cfg, libs)
    assert not [w for w in catalog.warnings if "pre-filter" in w or "contributes no" in w]


# --- Issue #61: Spectre-syntax schematic netlists give exact port lists ------


@pytest.mark.parametrize("text", [
    "simulator lang=spectre\nsubckt INV A Y \\\n  VDD VSS\nends INV\n",
    "simulator lang=spectre\nsubckt INV (A Y VDD VSS) w=1u\nends INV\n",
    "simulator lang=spectre\nsubckt INV A Y // a comment\n+ VDD VSS\nends INV\n",
    "simulator lang=spectre\ninline subckt INV A Y VDD VSS\nends INV\n",
    "* mixed\n.subckt BUF A X VDD VSS\n.ends\nsimulator lang=spectre\n"
    "subckt INV A Y VDD VSS\nends INV\nsimulator lang=spice\n",
], ids=["backslash", "parenthesised", "comment-then-plus", "inline", "mixed"])
def test_spectre_syntax_subckts_read_with_exact_ports(tmp_path, text):
    path = tmp_path / "cells.scs"
    path.write_text(text)
    subckts = read_subckts([path])
    assert subckts["inv"] == ("A", "Y", "VDD", "VSS")


def test_a_spectre_subckt_with_a_comment_and_no_ports_does_not_raise(tmp_path):
    path = tmp_path / "cells.scs"
    path.write_text("simulator lang=spectre\nsubckt INV // comment\nends INV\n")
    assert read_subckts([path])["inv"] == ()
