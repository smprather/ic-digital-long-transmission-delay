"""Tier 1 bus/bundle completeness: attributes, types, inheritance, pin
lists, slice lookup, the surgical writer, and clock roles."""

from pathlib import Path

import pytest

import liberty_tools as lt


LIB = """
library (bus_lib) {
  voltage_unit : "1V";
  current_unit : "1mA";
  time_unit : "1ns";
  capacitive_load_unit (1, ff);
  bus_naming_style : "%s[%d]";
  power_lut_template (pwr_template) {
    variable_1 : input_transition_time;
    index_1 ("0.1, 0.2");
  }
  type (addr_t) {
    base_type : array;
    data_type : bit;
    bit_width : 2;
    bit_from : 1;
    bit_to : 0;
    downto : true;
  }
  type (scalar_t) {
    base_type : array;
    data_type : bit;
    bit_width : 3;
  }
  cell (RAM) {
    area : 42.5;
    type (local_t) {
      base_type : array;
      data_type : bit;
      bit_width : 4;
      downto : true;
    }
    bus (A) {
      bus_type : addr_t;
      direction : input;
      function : "ADDR";
      three_state : "EN";
      power_down_function : "PD";
      capacitance : 0.01;
      rise_capacitance : 0.011;
      fall_capacitance : 0.012;
      max_transition : 0.5;
      max_capacitance : 0.02;
      min_capacitance : 0.001;
      rise_capacitance_range (0.55, 0.74);
      internal_power () {
        related_pin : "CLK";
        rise_power (pwr_template) { values ("1.0, 2.0"); }
      }
      pin (A[0]) { }
      pin (A[1]) { direction : input; }
    }
    bus (D) {
      bus_type : local_t;
      members ("D0, D1, D2");
      direction : output;
      three_state : "OE";
      pin (D[7:0]) { }
    }
    bus (U) {
      bus_type : missing_t;
      direction : input;
    }
    bundle (CTRL) {
      members ("CS, WE, OE");
      direction : input;
      function : "CS & WE";
      three_state : "T";
      capacitance : 0.02;
      max_transition : 0.25;
      internal_power () {
        rise_power (pwr_template) { values ("3.0, 4.0"); }
      }
      pin (CS) { }
      pin (WE, OE) { direction : input; }
    }
    pin (P, Q) {
      direction : input;
      capacitance : 0.003;
      max_capacitance : 0.004;
      min_capacitance : 0.001;
    }
    pg_pin (VDD, VSS) { pg_type : primary_power; }
    pin (CLK) {
      direction : input;
      clock : true;
    }
  }
  cell (SRAM) {
    bus (CLK_BUS) {
      direction : input;
      clock : true;
    }
    bundle (BCLK) {
      direction : input;
      clock : true;
      pin (BCLK[0]) { clock : true; }
    }
    pin (Q) { direction : output; }
  }
}
"""


def write_lib(tmp_path: Path, text: str = LIB, name: str = "bus.lib") -> Path:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


@pytest.fixture
def doc(tmp_path):
    return lt.parse_file(write_lib(tmp_path))


def test_bus_attributes_scalars_and_units(doc):
    bus = doc.cell("RAM").bus("A")
    assert bus.name == "A"
    assert bus.direction == "input"
    assert bus.function == "ADDR"
    assert str(bus.function_expr()) == "ADDR"
    assert bus.three_state == "EN"
    assert str(bus.three_state_expr()) == "EN"
    assert bus.power_down_function == "PD"
    assert str(bus.power_down_function_expr()) == "PD"
    assert bus.bus_type == "addr_t"
    assert bus.get("capacitance") == "0.01"
    assert bus.get("rise_capacitance_range") == "0.55, 0.74"
    assert ("direction", "input") in bus.attributes()
    assert bus.get("no_such_attribute") is None

    assert bus.capacitance == pytest.approx(0.01)
    assert bus.capacitance_farads == pytest.approx(0.01e-15)
    assert bus.rise_capacitance == pytest.approx(0.011)
    assert bus.rise_capacitance_farads == pytest.approx(0.011e-15)
    assert bus.fall_capacitance == pytest.approx(0.012)
    assert bus.fall_capacitance_farads == pytest.approx(0.012e-15)
    assert bus.max_transition == pytest.approx(0.5)
    assert bus.max_transition_seconds == pytest.approx(0.5e-9)
    assert bus.max_capacitance == pytest.approx(0.02)
    assert bus.max_capacitance_farads == pytest.approx(0.02e-15)
    assert bus.min_capacitance == pytest.approx(0.001)
    assert bus.min_capacitance_farads == pytest.approx(0.001e-15)


def test_bundle_attributes_scalars_and_units(doc):
    bundle = doc.cell("RAM").bundle("CTRL")
    assert bundle.name == "CTRL"
    assert bundle.direction == "input"
    assert bundle.function == "CS & WE"
    assert bundle.three_state == "T"
    assert str(bundle.three_state_expr()) == "T"
    assert bundle.power_down_function is None
    assert bundle.power_down_function_expr() is None
    assert bundle.get("capacitance") == "0.02"
    assert ("three_state", "T") in bundle.attributes()
    assert bundle.capacitance == pytest.approx(0.02)
    assert bundle.capacitance_farads == pytest.approx(0.02e-15)
    assert bundle.max_transition == pytest.approx(0.25)
    assert bundle.rise_capacitance_farads is None


def test_bus_and_bundle_internal_power(doc):
    bus = doc.cell("RAM").bus("A")
    groups = bus.internal_power()
    assert len(groups) == 1
    assert groups[0].related_pin == "CLK"
    assert groups[0].tables() == ["rise_power"]
    table = groups[0].table("rise_power")
    assert table.values == [1.0, 2.0]
    assert table.axis_roles() == ["input_transition_time"]
    assert bus.internal_power(related_pin="OTHER") == []
    assert len(bus.internal_power(related_pin="CLK")) == 1

    bundle = doc.cell("RAM").bundle("CTRL")
    groups = bundle.internal_power()
    assert len(groups) == 1
    assert groups[0].related_pin is None
    assert groups[0].table("rise_power").values == [3.0, 4.0]


def test_power_tables_include_bus_and_bundle(doc):
    rows = doc.internal_power_tables(pin="A")
    assert [row["value"] for row in rows] == [1.0, 2.0]
    assert rows[0]["related_pin"] == "CLK"

    rows = doc.internal_power_tables(pin="CTRL")
    assert [row["value"] for row in rows] == [3.0, 4.0]

    frame = doc.to_polars(kind="power", pin="A")
    assert frame["pin"].to_list() == ["A", "A"]
    assert frame["value"].to_list() == [1.0, 2.0]
    frame = doc.to_polars(kind="power", pin="CTRL")
    assert frame["value"].to_list() == [3.0, 4.0]


def test_bus_type_typed_properties_and_bit_names(doc):
    addr = doc.bus_type("addr_t")
    assert addr.name == "addr_t"
    assert addr.base_type == "array"
    assert addr.data_type == "bit"
    assert addr.bit_width == 2
    assert addr.bit_from == 1
    assert addr.bit_to == 0
    assert addr.downto is True
    assert addr.bit_names("A") == ["A[1]", "A[0]"]
    assert addr.bit_names("A", "%s_%d") == ["A_1", "A_0"]
    assert addr.get("bit_width") == "2"

    scalar = doc.bus_type("scalar_t")
    assert scalar.bit_from is None
    assert scalar.bit_to is None
    assert scalar.downto is None
    assert scalar.bit_names("W") == ["W[0]", "W[1]", "W[2]"]


def test_cell_local_bus_type(doc):
    cell = doc.cell("RAM")
    assert cell.bus_types() == ["local_t"]
    local = cell.bus_type("local_t")
    assert local.base_type == "array"
    assert local.bit_width == 4
    assert local.downto is True
    assert local.bit_names("D") == ["D[3]", "D[2]", "D[1]", "D[0]"]
    with pytest.raises(KeyError):
        cell.bus_type("addr_t")


def test_bus_bit_names_resolution(doc):
    cell = doc.cell("RAM")
    assert doc.bus_naming_style == "%s[%d]"
    assert cell.bus("A").bit_names() == ["A[1]", "A[0]"]
    assert cell.bus("D").bit_names() == ["D[3]", "D[2]", "D[1]", "D[0]"]
    assert cell.bus("U").bit_names() == []


def test_bus_naming_style_default_and_custom(tmp_path):
    plain = lt.parse_file(
        write_lib(
            tmp_path,
            'library (t) { type (w_t) { bit_width : 2; } '
            'cell (C) { bus (W) { bus_type : w_t; direction : input; } } }',
            "plain.lib",
        )
    )
    assert plain.bus_naming_style == "%s[%d]"
    assert plain.cell("C").bus("W").bit_names() == ["W[0]", "W[1]"]

    custom = lt.parse_file(
        write_lib(
            tmp_path,
            'library (t) { bus_naming_style : "%s<%d>"; '
            'type (w_t) { bit_width : 2; bit_from : 5; bit_to : 4; } '
            'cell (C) { bus (W) { bus_type : w_t; direction : input; } } }',
            "custom.lib",
        )
    )
    assert custom.bus_naming_style == "%s<%d>"
    assert custom.cell("C").bus("W").bit_names() == ["W<5>", "W<4>"]


def test_child_pin_inheritance_and_explicit_wins(doc):
    cell = doc.cell("RAM")
    bus_a = cell.bus("A")
    # A[0] declares nothing: direction and three_state come from the bus.
    assert bus_a.pin("A[0]").direction == "input"
    assert bus_a.pin("A[0]").three_state == "EN"
    assert bus_a.pin("A[0]").power_down_function == "PD"
    assert bus_a.pin("A[0]").get("direction") == "input"
    assert bus_a.pin("A[1]").direction == "input"

    bundle = cell.bundle("CTRL")
    assert bundle.pin("CS").direction == "input"
    assert bundle.pin("CS").three_state == "T"


def test_members_before_direction_and_quoted_commas(doc):
    cell = doc.cell("RAM")
    dbus = cell.bus("D")
    # `members ("D0, D1, D2")` precedes `direction` in the fixture.
    assert dbus.pins() == ["D0", "D1", "D2", "D[7:0]"]
    assert dbus.pin("D1").direction == "output"
    assert dbus.pin("D1").three_state == "OE"
    assert cell.bundle("CTRL").members == ["CS", "WE", "OE"]


def test_members_unquoted_and_space_separated(tmp_path):
    doc = lt.parse_file(
        write_lib(
            tmp_path,
            """library (t) {
  cell (C) {
    bundle (B1) { members (X, Y, Z); direction : input; }
    bundle (B2) { members (M N); direction : input; }
    bus (B3) { members (P, Q); direction : output; }
  }
}
""",
            "members.lib",
        )
    )
    cell = doc.cell("C")
    assert cell.bundle("B1").members == ["X", "Y", "Z"]
    assert cell.bundle("B2").members == ["M", "N"]
    assert cell.bus("B3").pins() == ["P", "Q"]
    assert cell.bus("B3").pin("Q").direction == "output"


def test_slice_pin_lookup(doc):
    dbus = doc.cell("RAM").bus("D")
    # D[3] is not a declared pin; the slice pin D[7:0] contains 3.
    assert dbus.pin("D[3]").name == "D[7:0]"
    assert dbus.pin("D[3]").direction == "output"
    assert dbus.pin("D[7:0]").name == "D[7:0]"
    assert dbus.pin("D[0]").name == "D[7:0]"
    with pytest.raises(KeyError):
        dbus.pin("D[8]")
    with pytest.raises(KeyError):
        dbus.pin("X[1]")


def test_slice_lookup_exact_match_wins(tmp_path):
    doc = lt.parse_file(
        write_lib(
            tmp_path,
            """library (t) {
  cell (C) {
    bus (D) {
      direction : input;
      pin (D[7:0]) { capacitance : 0.001; }
      pin (D[3]) { capacitance : 0.002; }
    }
    bundle (E) {
      direction : input;
      pin (E[0:3]) { capacitance : 0.003; }
    }
  }
}
""",
            "slice.lib",
        )
    )
    cell = doc.cell("C")
    dbus = cell.bus("D")
    assert dbus.pin("D[3]").capacitance == pytest.approx(0.002)
    assert dbus.pin("D[5]").name == "D[7:0]"
    assert cell.bundle("E").pin("E[2]").name == "E[0:3]"
    with pytest.raises(KeyError):
        cell.bundle("E").pin("E[4]")


def test_pin_lists(doc):
    cell = doc.cell("RAM")
    assert cell.pins() == ["P", "Q", "CLK"]
    assert cell.pin("P").capacitance == pytest.approx(0.003)
    assert cell.pin("Q").capacitance == pytest.approx(0.003)
    assert cell.pin("Q").direction == "input"
    assert cell.pin("Q").max_capacitance == pytest.approx(0.004)
    assert cell.pin("Q").min_capacitance_farads == pytest.approx(0.001e-15)

    assert [pg.name for pg in cell.pg_pins()] == ["VDD", "VSS"]
    assert cell.pg_pins()[1].attributes() == [("pg_type", "primary_power")]

    bundle = cell.bundle("CTRL")
    assert bundle.pins() == ["CS", "WE", "OE"]
    assert bundle.pin("OE").direction == "input"


def test_skip_tables_keeps_bus_structure(tmp_path):
    path = write_lib(tmp_path, name="skip.lib")
    skipped = lt.parse_file(path, skip_tables=True)
    bus = skipped.cell("RAM").bus("A")
    assert bus.direction == "input"
    assert bus.capacitance == pytest.approx(0.01)
    assert bus.internal_power()[0].tables() == []
    assert bus.bit_names() == ["A[1]", "A[0]"]


def test_library_index_bus_types_and_bit_names(tmp_path):
    path = write_lib(tmp_path, name="index.lib")
    index = lt.LibraryIndex.open(path)
    assert index.bus_types() == ["addr_t", "scalar_t"]
    assert index.bus_type("addr_t").bit_width == 2
    assert index.bus_type("addr_t").bit_names("A") == ["A[1]", "A[0]"]
    assert index.bus_naming_style == "%s[%d]"
    with pytest.raises(KeyError):
        index.bus_type("local_t")

    cell = index.cell("RAM")
    assert cell.bus_types() == ["local_t"]
    assert cell.bus("A").bit_names() == ["A[1]", "A[0]"]
    assert cell.bus("D").bit_names() == ["D[3]", "D[2]", "D[1]", "D[0]"]
    assert cell.bus("A").capacitance == pytest.approx(0.01)
    assert cell.bus("D").pin("D[3]").name == "D[7:0]"


WRITER_LIB = """library (w) {
  cell (RAM) {
    bus (A) {
      direction : input;
      capacitance : 0.01;
      pin (A[0]) { direction : input; capacitance : 0.001; }
    }
    bundle (CTRL) {
      direction : input;
      pin (CS) { direction : input; }
    }
  }
}
"""


def test_bus_and_bundle_set_attribute_round_trip(tmp_path):
    path = write_lib(tmp_path, WRITER_LIB, "writer.lib")
    doc = lt.parse_file(path)

    bus = doc.cell("RAM").bus("A")
    bus.set_attribute("direction", "output")
    # The handle reflects the edit at once, and so does a fresh handle.
    assert bus.direction == "output"
    assert bus.get("direction") == "output"
    assert doc.cell("RAM").bus("A").direction == "output"

    bundle = doc.cell("RAM").bundle("CTRL")
    bundle.set_attribute("capacitance", "0.5")
    assert bundle.capacitance == pytest.approx(0.5)
    assert bundle.get("capacitance") == "0.5"

    text = doc.to_string()
    bus_head = text[text.index("bus (A)") : text.index("pin (A[0])")]
    assert "direction : output;" in bus_head
    assert "direction : input;" not in bus_head
    # The nested pin keeps its own direction, byte for byte.
    assert "pin (A[0]) { direction : input; capacitance : 0.001; }" in text
    assert "capacitance : 0.5;" in text

    out = tmp_path / "out.lib"
    out.write_text(text, encoding="utf-8")
    reparsed = lt.parse_file(out)
    assert reparsed.cell("RAM").bus("A").direction == "output"
    assert reparsed.cell("RAM").bus("A").pin("A[0]").direction == "input"
    assert reparsed.cell("RAM").bundle("CTRL").capacitance == pytest.approx(0.5)
    assert reparsed.cell("RAM").bundle("CTRL").pin("CS").direction == "input"


def test_bus_set_attribute_typed_fields_reflect_edit(tmp_path):
    path = write_lib(tmp_path, WRITER_LIB, "writer2.lib")
    doc = lt.parse_file(path)
    bus = doc.cell("RAM").bus("A")
    bus.set_attribute("three_state", "EN")
    assert bus.three_state == "EN"
    assert str(bus.three_state_expr()) == "EN"
    bus.set_attribute("bus_type", "addr_t")
    assert bus.bus_type == "addr_t"
    assert bus.get("bus_type") == "addr_t"


def test_bus_set_attribute_requires_a_document(tmp_path):
    path = write_lib(tmp_path, WRITER_LIB, "writer3.lib")
    index = lt.LibraryIndex.open(path)
    bus = index.cell("RAM").bus("A")
    with pytest.raises(RuntimeError):
        bus.set_attribute("direction", "output")
    bundle = index.cell("RAM").bundle("CTRL")
    with pytest.raises(RuntimeError):
        bundle.set_attribute("direction", "output")


def test_pin_list_writer_edits_first_pin_only(tmp_path):
    doc = lt.parse_file(write_lib(tmp_path, name="listwriter.lib"))
    # Q came from the shared `pin (P, Q)` group; the source group names P,
    # so the write refuses instead of patching an arbitrary pin.
    doc.cell("RAM").pin("Q").set_attribute("capacitance", "0.009")
    with pytest.raises(ValueError):
        doc.to_string()


def test_clock_roles_see_bus_and_bundle_pins(doc):
    from def_tools.clock_roles import cell_clock_role

    sram = cell_clock_role(doc.cell("SRAM"))
    # CLK_BUS has no nested pins and contributes itself; BCLK[0] inherits
    # the bundle direction and carries its own clock flag.
    assert sram.inputs == ("CLK_BUS", "BCLK[0]")
    assert sram.outputs == ("Q",)
    assert sram.clock_pins == ("CLK_BUS", "BCLK[0]")
    assert sram.endpoint
    assert not sram.clock_gate


def test_clock_roles_bus_clock_pin(tmp_path):
    doc = lt.parse_file(
        write_lib(
            tmp_path,
            """library (t) {
  cell (MACRO) {
    bus (ADDR) {
      direction : input;
      pin (ADDR[0]) { clock : true; }
      pin (ADDR[1]) { }
    }
    pin (Q) { direction : output; }
  }
}
""",
            "clock.lib",
        )
    )
    from def_tools.clock_roles import cell_clock_role

    role = cell_clock_role(doc.cell("MACRO"))
    assert role.inputs == ("ADDR[0]", "ADDR[1]")
    assert role.clock_pins == ("ADDR[0]",)
    assert role.endpoint
