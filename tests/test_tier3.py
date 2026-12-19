"""Tier 3 Liberty completeness: memory, statetable, modes, test_cell,
electromigration, library wire/voltage groups, and scaled cells."""

from pathlib import Path

import pytest

import liberty_tools as lt


LIB = """
library (t3) {
  voltage_unit : "1V";
  current_unit : "1mA";
  time_unit : "1ns";
  capacitive_load_unit (1, ff);
  voltage_map (VDD, 0.8);
  voltage_map (VSS, 0.0);
  lu_table_template (delay_t) {
    variable_1 : input_net_transition;
    variable_2 : total_output_net_capacitance;
    index_1 ("0.1, 0.2");
    index_2 ("1.0, 2.0");
  }
  wire_load (wl1) {
    resistance : 0.5;
    capacitance : 0.2;
    area : 0.1;
    slope : 1.5;
    fanout_length (1, 100);
    fanout_length (2, 200);
  }
  wire_load_selection (sel1) {
    wire_load_from_area (0.0, 10.0, wl1);
  }
  wire_load_table (wlt1) {
    capacitance : 0.3;
  }
  input_voltage (vin) {
    vil : 0.3;
    vih : 0.6;
    vimin : 0.0;
    vimax : 0.9;
  }
  output_voltage (vout) {
    vol : 0.1;
    voh : 0.8;
    vomin : 0.0;
    vomax : 1.0;
  }
  power_supply () {
    default_power_rail : VDD;
    power_rail (VDD, 0.8);
    power_rail (VSS, 0.0);
  }
  cell (SRAM) {
    memory () {
      type : ram;
      address_width : 10;
      word_width : 32;
    }
    mode_definition (MODES) {
      mode_value (FAIL) {
        when : "TEST";
        sdf_cond : "MODE==1";
      }
      mode_value (PASS) {
        when : "!TEST";
      }
    }
    pin (ADDR) {
      direction : input;
      memory_read () {
        address : "ADDR";
        clocked_on : CK;
      }
    }
    pin (CK) { direction : input; }
    pin (Q) {
      direction : output;
      memory_write () {
        address : "ADDR";
        enable : WE;
      }
      electromigration () {
        related_pin : "Q";
        when : "CLK";
        em_max_toggle_rate (delay_t) {
          index_1 ("0.1, 0.2");
          index_2 ("1.0, 2.0");
          values ("10.0, 20.0", "30.0, 40.0");
        }
      }
    }
    bus (DQ) {
      direction : inout;
      electromigration () {
        related_bus_pins : "DQ";
        em_max_toggle_rate (delay_t) {
          values ("1.0, 2.0", "3.0, 4.0");
        }
      }
    }
    bundle (CTRL) {
      members ("CS, WE");
      direction : input;
      memory_read () {
        address : "ADDR";
        clocked_on : CK;
      }
      electromigration () {
        related_bus_pins : "CTRL";
        em_max_toggle_rate (delay_t) {
          values ("5.0, 6.0", "7.0, 8.0");
        }
      }
      pin (CS) { direction : input; }
    }
    statetable ("IN1 IN2", "S1 S2") {
      table : "L L : S1 : S2 , H H : S2 : S1 ,";
    }
    test_cell () {
      pin (SE) { direction : input; capacitance : 0.005; }
      pin (SO, SI) { direction : output; }
      bus (tb) {
        bus_type : addr_t;
        direction : input;
      }
      ff (TIQ, TIQN) {
        next_state : SE;
        clocked_on : CK;
      }
    }
  }
  type (addr_t) { bit_width : 2; }
  scaled_cell (SRAM, slow) {
    pin (ADDR) { direction : input; capacitance : 0.02; }
    pin (Q) {
      direction : output;
      timing () {
        related_pin : "ADDR";
        cell_rise (delay_t) { values ("9.0, 9.0", "9.0, 9.0"); }
      }
    }
    memory () { type : ram; }
  }
  scaled_cell (SRAM, fast) {
    pin (ADDR) { direction : input; capacitance : 0.03; }
  }
  cell (BUF) {
    pin (A) { direction : input; }
    pin (Z) { direction : output; }
  }
}
"""


def write_lib(tmp_path: Path, text: str = LIB, name: str = "t3.lib") -> Path:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


@pytest.fixture
def doc(tmp_path):
    return lt.parse_file(write_lib(tmp_path))


def test_memory_and_ports(doc):
    cell = doc.cell("SRAM")
    memory = cell.memory()
    assert memory is not None
    assert memory.memory_type == "ram"
    assert memory.address_width == 10
    assert memory.word_width == 32
    assert memory.get("type") == "ram"
    assert ("word_width", "32") in memory.attributes()

    read = cell.pin("ADDR").memory_read()
    assert read is not None
    assert read.address == "ADDR"
    assert read.clocked_on == "CK"
    assert read.enable is None

    write = cell.pin("Q").memory_write()
    assert write is not None
    assert write.address == "ADDR"
    assert write.enable == "WE"
    assert cell.pin("ADDR").memory_write() is None
    assert doc.cell("BUF").memory() is None


def test_statetable_rows(doc):
    statetable = doc.cell("SRAM").statetable()
    assert statetable is not None
    assert statetable.input_nodes == ["IN1", "IN2"]
    assert statetable.internal_nodes == ["S1", "S2"]
    assert statetable.table == "L L : S1 : S2 , H H : S2 : S1 ,"
    assert statetable.rows == [
        (["L", "L"], ["S1"], ["S2"]),
        (["H", "H"], ["S2"], ["S1"]),
    ]
    assert statetable.get("table") == statetable.table
    assert doc.cell("BUF").statetable() is None


def test_mode_definitions(doc):
    cell = doc.cell("SRAM")
    definitions = cell.mode_definitions()
    assert len(definitions) == 1
    definition = definitions[0]
    assert definition.name == "MODES"
    assert cell.mode_definition("MODES").name == "MODES"
    with pytest.raises(KeyError):
        cell.mode_definition("NOPE")

    values = definition.values()
    assert [value.name for value in values] == ["FAIL", "PASS"]
    assert values[0].when == "TEST"
    assert str(values[0].when_expr()) == "TEST"
    assert values[0].sdf_cond == "MODE==1"
    assert values[0].get("when") == "TEST"
    assert values[1].when == "!TEST"
    assert values[1].sdf_cond is None
    assert definition.value("FAIL").name == "FAIL"
    with pytest.raises(KeyError):
        definition.value("NOPE")
    assert doc.cell("BUF").mode_definitions() == []


def test_test_cell(doc):
    test_cell = doc.cell("SRAM").test_cell()
    assert test_cell is not None
    assert test_cell.pins() == ["SE", "SO", "SI"]
    assert test_cell.pin("SE").direction == "input"
    assert test_cell.pin("SE").capacitance == pytest.approx(0.005)
    assert test_cell.pin("SE").capacitance_farads == pytest.approx(0.005e-15)
    assert test_cell.pin("SI").direction == "output"
    assert test_cell.buses() == ["tb"]
    assert test_cell.bus("tb").bit_names() == ["tb[0]", "tb[1]"]
    assert test_cell.bundles() == []
    assert [ff.variable1 for ff in test_cell.ffs()] == ["TIQ"]
    ff = test_cell.ff()
    assert ff is not None
    assert ff.clocked_on == "CK"
    assert test_cell.latches() == []
    assert test_cell.latch() is None
    assert test_cell.statetable() is None
    with pytest.raises(KeyError):
        test_cell.pin("NOPE")
    assert doc.cell("BUF").test_cell() is None


def test_electromigration(doc):
    cell = doc.cell("SRAM")
    groups = cell.pin("Q").electromigrations()
    assert len(groups) == 1
    group = groups[0]
    assert group.related_pin == "Q"
    assert group.related_bus_pins is None
    assert group.when == "CLK"
    assert str(group.when_expr()) == "CLK"
    assert group.get("related_pin") == "Q"
    assert group.tables() == ["em_max_toggle_rate"]
    table = group.table("em_max_toggle_rate")
    assert table.values == [10.0, 20.0, 30.0, 40.0]
    assert table.axis_roles() == [
        "input_net_transition",
        "total_output_net_capacitance",
    ]
    with pytest.raises(KeyError):
        group.table("no_such_table")

    bus_groups = cell.bus("DQ").electromigrations()
    assert len(bus_groups) == 1
    assert bus_groups[0].related_bus_pins == "DQ"
    assert bus_groups[0].related_pin is None
    assert doc.cell("BUF").pin("A").electromigrations() == []

    bundle = cell.bundle("CTRL")
    bundle_groups = bundle.electromigrations()
    assert len(bundle_groups) == 1
    assert bundle_groups[0].related_bus_pins == "CTRL"
    assert bundle_groups[0].table("em_max_toggle_rate").values == [
        5.0, 6.0, 7.0, 8.0,
    ]
    bundle_read = bundle.memory_read()
    assert bundle_read is not None
    assert bundle_read.address == "ADDR"
    assert bundle_read.clocked_on == "CK"
    assert bundle.memory_write() is None


def test_voltage_map(doc):
    assert doc.voltage_maps() == [("VDD", 0.8), ("VSS", 0.0)]
    assert doc.voltage_map("VDD") == pytest.approx(0.8)
    assert doc.voltage_map("VSS") == pytest.approx(0.0)
    assert doc.voltage_map("NOPE") is None
    # The pre-existing attribute rendering is unchanged.
    assert doc.get("voltage_map") == "VDD, 0.8"


def test_wire_load_groups(doc):
    assert doc.wire_loads() == ["wl1"]
    wire_load = doc.wire_load("wl1")
    assert wire_load.name == "wl1"
    assert wire_load.resistance == pytest.approx(0.5)
    assert wire_load.capacitance == pytest.approx(0.2)
    assert wire_load.area == pytest.approx(0.1)
    assert wire_load.slope == pytest.approx(1.5)
    assert wire_load.fanout_lengths == [(1.0, 100.0), (2.0, 200.0)]
    assert wire_load.get("resistance") == "0.5"
    with pytest.raises(KeyError):
        doc.wire_load("NOPE")

    assert doc.wire_load_selections() == ["sel1"]
    selection = doc.wire_load_selection("sel1")
    assert selection.areas == [(0.0, 10.0, "wl1")]

    assert doc.wire_load_tables() == ["wlt1"]
    assert doc.wire_load_table("wlt1").get("capacitance") == "0.3"


def test_voltage_groups_and_power_supply(doc):
    assert doc.input_voltages() == ["vin"]
    vin = doc.input_voltage("vin")
    assert vin.vil == pytest.approx(0.3)
    assert vin.vih == pytest.approx(0.6)
    assert vin.vimin == pytest.approx(0.0)
    assert vin.vimax == pytest.approx(0.9)
    assert vin.vol is None

    assert doc.output_voltages() == ["vout"]
    vout = doc.output_voltage("vout")
    assert vout.vol == pytest.approx(0.1)
    assert vout.voh == pytest.approx(0.8)
    assert vout.vomin == pytest.approx(0.0)
    assert vout.vomax == pytest.approx(1.0)

    supply = doc.power_supply()
    assert supply is not None
    assert supply.default_power_rail == "VDD"
    assert supply.power_rails == [("VDD", 0.8), ("VSS", 0.0)]
    assert supply.get("default_power_rail") == "VDD"


def test_scaled_cells(doc):
    assert doc.cells() == ["SRAM", "BUF"]
    assert doc.scaled_cells() == [("slow", "SRAM"), ("fast", "SRAM")]

    slow = doc.scaled_cell("SRAM", "slow")
    assert slow.name == "SRAM"
    assert slow.pins() == ["ADDR", "Q"]
    assert slow.pin("ADDR").capacitance == pytest.approx(0.02)
    memory = slow.memory()
    assert memory is not None
    assert memory.memory_type == "ram"
    assert slow.pin("Q").timing_arcs()[0].tables() == ["cell_rise"]

    fast = doc.scaled_cell("SRAM", "fast")
    assert fast.pin("ADDR").capacitance == pytest.approx(0.03)

    with pytest.raises(KeyError):
        doc.scaled_cell("SRAM", "NOPE")
    with pytest.raises(KeyError):
        doc.scaled_cell("BUF", "slow")

    # Scaled cells never enter the timing exports: the scaled timing arc
    # (9.0 values) is absent, and no row names a scaled variant.
    rows = doc.timing_tables()
    assert all(row["value"] != 9.0 for row in rows)


def test_scaled_cell_filter(tmp_path):
    path = write_lib(tmp_path, name="filter.lib")
    doc = lt.parse_file(path, cells=["BUF"])
    assert doc.cells() == ["BUF"]
    assert doc.scaled_cells() == []
    doc = lt.parse_file(path, cells=["SRAM"])
    assert doc.cells() == ["SRAM"]
    assert {condition for condition, _ in doc.scaled_cells()} == {"slow", "fast"}


def test_library_index_pass_throughs(tmp_path):
    path = write_lib(tmp_path, name="index.lib")
    index = lt.LibraryIndex.open(path)
    assert index.cell_names() == ["SRAM", "BUF"]
    assert index.voltage_maps() == [("VDD", 0.8), ("VSS", 0.0)]
    assert index.voltage_map("VDD") == pytest.approx(0.8)
    assert index.voltage_map("NOPE") is None
    assert index.wire_loads() == ["wl1"]
    assert index.wire_load("wl1").fanout_lengths == [(1.0, 100.0), (2.0, 200.0)]
    assert index.wire_load_selections() == ["sel1"]
    assert index.wire_load_selection("sel1").areas == [(0.0, 10.0, "wl1")]
    assert index.wire_load_tables() == ["wlt1"]
    assert index.wire_load_table("wlt1").get("capacitance") == "0.3"
    assert index.input_voltage("vin").vil == pytest.approx(0.3)
    assert index.output_voltage("vout").voh == pytest.approx(0.8)
    supply = index.power_supply()
    assert supply is not None
    assert supply.default_power_rail == "VDD"
    assert supply.power_rails == [("VDD", 0.8), ("VSS", 0.0)]
    with pytest.raises(KeyError):
        index.wire_load("NOPE")

    cell = index.cell("SRAM")
    memory = cell.memory()
    assert memory is not None
    assert memory.address_width == 10
    test_cell = cell.test_cell()
    assert test_cell is not None
    assert test_cell.pins() == ["SE", "SO", "SI"]


def test_skip_tables_keeps_structure(tmp_path):
    skipped = lt.parse_file(write_lib(tmp_path, name="skip.lib"), skip_tables=True)
    cell = skipped.cell("SRAM")
    memory = cell.memory()
    assert memory is not None
    assert memory.memory_type == "ram"
    groups = cell.pin("Q").electromigrations()
    assert len(groups) == 1
    assert groups[0].related_pin == "Q"
    assert groups[0].tables() == []
    scaled = skipped.scaled_cell("SRAM", "slow")
    assert scaled.pins() == ["ADDR", "Q"]
    assert scaled.pin("Q").timing_arcs()[0].tables() == []


def test_scaled_parallel_parity(tmp_path):
    header = LIB.split("cell (SRAM)")[0]
    pad = "/* " + "x" * 200 + " */\n  "
    cells = "".join(
        f'{pad}cell (C{i}) {{ pin (A) {{ direction : input; }} '
        f'pin (Z) {{ direction : output; }} }}\n'
        for i in range(400)
    )
    text = (
        header
        + cells
        + """
  scaled_cell (C1, slow) {
    pin (A) { direction : input; capacitance : 0.02; }
    memory () { type : ram; }
  }
  cell (SRAM) {
    pin (A) { direction : input; }
  }
}
"""
    )
    path = write_lib(tmp_path, text, "big.lib")
    assert path.stat().st_size > 64 * 1024
    try:
        lt.set_threads(1)
        sequential = lt.parse_file(path)
        lt.set_threads(4)
        parallel = lt.parse_file(path)
    finally:
        lt.set_threads(None)
    assert sequential.cells() == parallel.cells()
    assert len(sequential.cells()) == 401
    for doc in (sequential, parallel):
        assert doc.scaled_cells() == [("slow", "C1")]
        scaled = doc.scaled_cell("C1", "slow")
        assert scaled.pin("A").capacitance == pytest.approx(0.02)
        memory = scaled.memory()
        assert memory is not None and memory.memory_type == "ram"
        assert doc.voltage_map("VDD") == pytest.approx(0.8)
        assert doc.wire_load("wl1").fanout_lengths == [(1.0, 100.0), (2.0, 200.0)]
