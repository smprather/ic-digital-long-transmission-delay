"""Tier 2 Liberty completeness: multi-bit ff/latch, timing and power
attributes, LVF moments, pin CCSN/receiver tables, extra templates."""

from pathlib import Path

import pytest

import liberty_tools as lt


LIB = """
library (t2) {
  voltage_unit : "1V";
  current_unit : "1mA";
  time_unit : "1ns";
  capacitive_load_unit (1, ff);
  lu_table_template (delay_template) {
    variable_1 : input_net_transition;
    variable_2 : total_output_net_capacitance;
    index_1 ("0.1, 0.2");
    index_2 ("1.0, 2.0");
  }
  power_lut_template (pwr_template) {
    variable_1 : input_transition_time;
    index_1 ("0.1, 0.2");
  }
  ocv_table_template (ocv_template) {
    variable_1 : input_net_transition;
    variable_2 : total_output_net_capacitance;
    index_1 ("0.1, 0.2");
    index_2 ("1.0, 2.0");
  }
  iv_table_template (iv_template) {
    variable_1 : input_voltage;
    variable_2 : output_voltage;
    index_1 ("0.0, 1.0");
    index_2 ("0.0, 1.0");
  }
  propagation_lut_template (prop_template) {
    variable_1 : input_net_transition;
    index_1 ("0.1, 0.2");
  }
  em_lut_template (em_template) {
    variable_1 : input_net_transition;
    index_1 ("0.1, 0.2");
  }
  compact_lut_template (compact_template) {
    variable_1 : input_net_transition;
    index_1 ("0.1, 0.2");
  }
  cell (FF2) {
    pin (D0) { direction : input; }
    pin (D1) { direction : input; }
    pin (CK0) { direction : input; }
    pin (CK1) { direction : input; }
    pin (Q0) { direction : output; }
    pin (Q1) {
      direction : output;
      ccsn_first_stage () {
        is_inverting : true;
        dc_current (delay_template) {
          index_1 ("0.0, 1.0");
          index_2 ("0.0, 1.0");
          values ("0.1, 0.2", "0.3, 0.4");
        }
      }
      receiver_capacitance () {
        receiver_capacitance1_rise (delay_template) {
          index_1 ("0.1, 0.2");
          index_2 ("1.0, 2.0");
          values ("0.01, 0.02", "0.03, 0.04");
        }
      }
    }
    ff (IQ0, IQN0) {
      next_state : D0;
      clocked_on : CK0;
      clear_preset_var1 : "CLR";
      clear_preset_var2 : "PRE";
      custom_ff_attr : hello;
    }
    ff_bank (IQ1, IQN1, 4) {
      next_state : D1;
      clocked_on : CK1;
      clocked_on_also : CK0;
    }
    latch (LQ, LQN) {
      enable : CK1;
      enable_also : CK0;
      data_in : D0;
      power_down_function : PD;
    }
  }
  cell (BUF) {
    pin (A) { direction : input; }
    pin (Z) {
      direction : output;
      timing () {
        related_pin : "A";
        mode : fast;
        equal_or_opposite_output : ZN;
        cell_rise (delay_template) { values ("1.0, 2.0", "3.0, 4.0"); }
        ocv_sigma_cell_rise (ocv_template) {
          values ("0.1, 0.2", "0.3, 0.4");
        }
        ocv_std_dev_cell_rise (ocv_template) {
          sigma_type : early;
          values ("0.5, 0.6", "0.7, 0.8");
        }
        receiver_capacitance () {
          receiver_capacitance2_fall (delay_template) {
            values ("0.05, 0.06", "0.07, 0.08");
          }
        }
      }
      timing () {
        related_bus_pins : "BB";
        cell_rise (delay_template) { values ("5.0, 6.0", "7.0, 8.0"); }
      }
      internal_power () {
        related_pin : "A";
        mode : fast;
        rise_power (pwr_template) { values ("1.0, 2.0"); }
        ocv_sigma_rise_power (pwr_template) {
          sigma_type : early;
          values ("0.1, 0.2");
        }
        ocv_sigma_rise_power (pwr_template) {
          sigma_type : late;
          values ("0.3, 0.4");
        }
        ocv_mean_shift_rise_power (pwr_template) { values ("0.9, 1.0"); }
        ocv_skewness_rise_power (pwr_template) { values ("1.1, 1.2"); }
      }
    }
  }
}
"""


def write_lib(tmp_path: Path, text: str = LIB, name: str = "t2.lib") -> Path:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


@pytest.fixture
def doc(tmp_path):
    return lt.parse_file(write_lib(tmp_path))


def test_multi_bit_ff_and_latch_lists(doc):
    cell = doc.cell("FF2")
    ffs = cell.ffs()
    assert [ff.variable1 for ff in ffs] == ["IQ0", "IQ1"]
    assert ffs[0].bank_width is None
    assert ffs[1].bank_width == 4
    assert ffs[1].clocked_on == "CK1"
    assert ffs[1].clocked_on_also == "CK0"
    assert str(ffs[1].clocked_on_also_expr()) == "CK0"
    assert ffs[0].clear_preset_var1 == "CLR"
    assert ffs[0].clear_preset_var2 == "PRE"
    assert ffs[0].get("custom_ff_attr") == "hello"
    assert ("clocked_on", "CK0") in ffs[0].attributes()
    assert ffs[0].get("missing") is None

    latches = cell.latches()
    assert len(latches) == 1
    assert latches[0].enable == "CK1"
    assert latches[0].enable_also == "CK0"
    assert str(latches[0].enable_also_expr()) == "CK0"
    assert latches[0].data_in == "D0"
    assert latches[0].power_down_function == "PD"
    assert str(latches[0].power_down_function_expr()) == "PD"
    assert ("enable_also", "CK0") in latches[0].attributes()


def test_ff_latch_singular_compat(doc):
    cell = doc.cell("FF2")
    assert cell.ff().variable1 == "IQ0"
    assert cell.ff().bank_width is None
    assert cell.ff().clear_preset_var1 == "CLR"
    assert cell.latch().variable1 == "LQ"
    assert cell.latch().enable_also == "CK0"
    assert doc.cell("BUF").ff() is None
    assert doc.cell("BUF").ffs() == []
    assert doc.cell("BUF").latch() is None
    assert doc.cell("BUF").latches() == []


def test_latch_bank_width(tmp_path):
    doc = lt.parse_file(
        write_lib(
            tmp_path,
            """library (t) {
  cell (L) {
    latch_bank (Q, QN, 8) { enable : CK; data_in : D; }
  }
}
""",
            "latchbank.lib",
        )
    )
    latch = doc.cell("L").latch()
    assert latch is not None
    assert latch.bank_width == 8
    assert doc.cell("L").latches()[0].bank_width == 8
    assert latch.get("enable") == "CK"


def test_timing_arc_attributes_and_convenience(doc):
    arcs = doc.cell("BUF").pin("Z").timing_arcs()
    arc = arcs[0]
    assert arc.get("related_pin") == "A"
    assert arc.get("mode") == "fast"
    assert arc.mode == "fast"
    assert arc.equal_or_opposite_output == "ZN"
    assert arc.related_bus_pins is None
    assert ("equal_or_opposite_output", "ZN") in arc.attributes()
    assert arc.get("missing") is None
    # The second timing group carries the bus-pin convenience attribute.
    assert arcs[1].related_bus_pins == "BB"
    assert arcs[1].mode is None


def test_timing_sigma_moments_stay_out_of_nominal(doc):
    arc = doc.cell("BUF").pin("Z").timing_arcs()[0]
    assert arc.tables() == ["cell_rise", "receiver_capacitance2_fall"]
    sigma = arc.sigma_tables()
    assert [table.name for table in sigma] == [
        "ocv_sigma_cell_rise",
        "ocv_std_dev_cell_rise",
    ]
    assert sigma[0].sigma_type == "early_and_late"
    assert sigma[1].sigma_type == "early"
    assert sigma[0].axis_roles() == [
        "input_net_transition",
        "total_output_net_capacitance",
    ]
    assert arc.sigma_table("ocv_std_dev_cell_rise", "early").values == [
        0.5, 0.6, 0.7, 0.8,
    ]
    with pytest.raises(KeyError):
        arc.sigma_table("ocv_std_dev_cell_rise", "late")

    names = {row["table"] for row in doc.timing_tables()}
    assert "receiver_capacitance2_fall" in names
    assert "ocv_sigma_cell_rise" not in names
    assert "ocv_std_dev_cell_rise" not in names


def test_internal_power_attributes_and_sigma(doc):
    group = doc.cell("BUF").pin("Z").internal_power()[0]
    assert group.get("related_pin") == "A"
    assert group.mode == "fast"
    assert ("mode", "fast") in group.attributes()
    assert group.related_bus_pins is None
    assert group.equal_or_opposite_output is None

    assert group.tables() == ["rise_power"]
    assert [(t.name, t.sigma_type) for t in group.sigma_tables()] == [
        ("ocv_sigma_rise_power", "early"),
        ("ocv_sigma_rise_power", "late"),
        ("ocv_mean_shift_rise_power", "early_and_late"),
        ("ocv_skewness_rise_power", "early_and_late"),
    ]
    assert group.sigma_table("ocv_sigma_rise_power", "early").values == [0.1, 0.2]
    assert group.sigma_table("ocv_sigma_rise_power", "late").values == [0.3, 0.4]
    # A missing sigma_type defaults to early_and_late and needs no selector.
    mean = group.sigma_table("ocv_mean_shift_rise_power")
    assert mean.sigma_type == "early_and_late"
    assert mean.values == [0.9, 1.0]
    assert group.sigma_table("ocv_skewness_rise_power").values == [1.1, 1.2]
    with pytest.raises(ValueError):
        group.sigma_table("ocv_sigma_rise_power")
    with pytest.raises(KeyError):
        group.sigma_table("ocv_sigma_rise_power", "middle")
    with pytest.raises(KeyError):
        group.sigma_table("no_such_table")

    rows = doc.internal_power_tables(pin="Z")
    assert [row["value"] for row in rows] == [1.0, 2.0]
    frame = doc.to_polars(kind="power")
    assert frame["value"].to_list() == [1.0, 2.0]


def test_pin_ccsn_stages_and_receiver_capacitances(doc):
    pin = doc.cell("FF2").pin("Q1")
    stages = pin.ccsn_stages()
    assert len(stages) == 1
    assert stages[0].name == "ccsn_first_stage"
    assert stages[0].is_inverting == "true"
    dc = stages[0].dc_current()
    assert dc.values == [0.1, 0.2, 0.3, 0.4]
    assert dc.axis_roles() == [
        "input_net_transition",
        "total_output_net_capacitance",
    ]

    tables = pin.receiver_capacitances()
    assert [table.name for table in tables] == ["receiver_capacitance1_rise"]
    assert tables[0].values == [0.01, 0.02, 0.03, 0.04]
    assert tables[0].axis_roles() == [
        "input_net_transition",
        "total_output_net_capacitance",
    ]
    # A pin without either group returns empty lists, not errors.
    assert doc.cell("FF2").pin("Q0").ccsn_stages() == []
    assert doc.cell("FF2").pin("Q0").receiver_capacitances() == []


def test_additional_template_keywords(doc):
    templates = doc.templates()
    assert templates["delay_template"] == [
        "input_net_transition",
        "total_output_net_capacitance",
        None,
    ]
    assert templates["ocv_template"] == [
        "input_net_transition",
        "total_output_net_capacitance",
        None,
    ]
    assert templates["iv_template"] == ["input_voltage", "output_voltage", None]
    assert templates["prop_template"][0] == "input_net_transition"
    assert templates["em_template"][0] == "input_net_transition"
    assert templates["compact_template"][0] == "input_net_transition"


def test_skip_tables_keeps_structure(tmp_path):
    skipped = lt.parse_file(write_lib(tmp_path, name="skip.lib"), skip_tables=True)
    cell = skipped.cell("FF2")
    assert [ff.variable1 for ff in cell.ffs()] == ["IQ0", "IQ1"]
    assert len(cell.latches()) == 1

    arc = skipped.cell("BUF").pin("Z").timing_arcs()[0]
    assert arc.tables() == []
    assert arc.sigma_tables() == []
    assert arc.attributes() == [
        ("related_pin", "A"),
        ("mode", "fast"),
        ("equal_or_opposite_output", "ZN"),
    ]
    group = skipped.cell("BUF").pin("Z").internal_power()[0]
    assert group.tables() == []
    assert group.sigma_tables() == []

    pin = cell.pin("Q1")
    assert len(pin.ccsn_stages()) == 1
    assert pin.ccsn_stages()[0].dc_current() is None
    assert pin.receiver_capacitances() == []


def test_clock_role_uses_every_ff_and_latch(doc):
    from def_tools.clock_roles import cell_clock_role

    role = cell_clock_role(doc.cell("FF2"))
    # CK1 is clocked_on of the second ff and enable of the latch.
    assert role.clock_pins == ("CK0", "CK1")
    assert role.sequential
    assert role.endpoint
    assert role.inputs == ("D0", "D1", "CK0", "CK1")
