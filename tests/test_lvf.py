"""Liberty Variation Format (LVF) sigma tables on timing arcs."""

from pathlib import Path

import pytest

import liberty_tools as lt

LVF_FIXTURE = """
library (lvf_lib) {
  lu_table_template (delay_template) {
    variable_1 : input_net_transition;
    variable_2 : total_output_net_capacitance;
    index_1 ("0.1, 0.2");
    index_2 ("1.0, 2.0");
  }
  lu_table_template (constraint_template) {
    variable_1 : constrained_pin_transition;
    variable_2 : related_pin_transition;
    index_1 ("0.3, 0.4");
    index_2 ("3.0, 4.0");
  }
  cell (buf) {
    pin (A) {
      direction : input;
    }
    pin (Y) {
      direction : output;
      timing () {
        related_pin : "A";
        timing_type : combinational;
        cell_rise (delay_template) {
          values ("1,2", "3,4");
        }
        ocv_sigma_cell_rise (delay_template) {
          sigma_type : early;
          values ("0.01,0.02", "0.03,0.04");
        }
        ocv_sigma_cell_rise (delay_template) {
          sigma_type : late;
          values ("0.05,0.06", "0.07,0.08");
        }
        ocv_sigma_cell_fall (delay_template) {
          sigma_type : early;
          values ("0.11,0.12", "0.13,0.14");
        }
        ocv_sigma_cell_fall (delay_template) {
          sigma_type : late;
          values ("0.15,0.16", "0.17,0.18");
        }
        ocv_sigma_rise_transition (delay_template) {
          values ("0.21,0.22", "0.23,0.24");
        }
        rise_constraint (constraint_template) {
          values ("5,6", "7,8");
        }
        ocv_sigma_fall_constraint (constraint_template) {
          sigma_type : late;
          values ("0.31,0.32", "0.33,0.34");
        }
      }
    }
  }
}
"""


def write_lvf(tmp_path: Path) -> Path:
    path = tmp_path / "lvf.lib"
    path.write_text(LVF_FIXTURE, encoding="utf-8")
    return path


def test_sigma_tables_keep_type_axes_values_and_template(tmp_path):
    doc = lt.parse_file(write_lvf(tmp_path))
    arc = doc.cell("buf").pin("Y").timing_arcs()[0]

    # Nominal tables keep their existing view; sigma groups do not leak in.
    assert arc.tables() == ["cell_rise", "rise_constraint"]
    assert arc.table("cell_rise").values == [1.0, 2.0, 3.0, 4.0]
    assert arc.table("cell_rise").sigma_type is None
    assert {
        row["table"] for row in doc.timing_tables(cell="buf", pin="Y")
    } == {"cell_rise", "rise_constraint"}

    sigma = arc.sigma_tables()
    assert [table.name for table in sigma] == [
        "ocv_sigma_cell_rise",
        "ocv_sigma_cell_rise",
        "ocv_sigma_cell_fall",
        "ocv_sigma_cell_fall",
        "ocv_sigma_rise_transition",
        "ocv_sigma_fall_constraint",
    ]
    assert [table.sigma_type for table in sigma] == [
        "early",
        "late",
        "early",
        "late",
        "early_and_late",
        "late",
    ]

    early = sigma[0]
    assert early.template == "delay_template"
    assert early.index_1 == [0.1, 0.2]
    assert early.index_2 == [1.0, 2.0]
    assert early.values == [0.01, 0.02, 0.03, 0.04]
    assert early.axis_roles() == [
        "input_net_transition",
        "total_output_net_capacitance",
    ]

    late = sigma[1]
    assert late.values == [0.05, 0.06, 0.07, 0.08]

    fall_early = sigma[2]
    assert fall_early.values == [0.11, 0.12, 0.13, 0.14]
    fall_late = sigma[3]
    assert fall_late.values == [0.15, 0.16, 0.17, 0.18]

    transition = sigma[4]
    assert transition.sigma_type == "early_and_late"
    assert transition.values == [0.21, 0.22, 0.23, 0.24]

    constraint = sigma[5]
    assert constraint.template == "constraint_template"
    assert constraint.index_1 == [0.3, 0.4]
    assert constraint.index_2 == [3.0, 4.0]
    assert constraint.values == [0.31, 0.32, 0.33, 0.34]
    assert constraint.axis_roles() == [
        "constrained_pin_transition",
        "related_pin_transition",
    ]


def test_sigma_table_lookup_selects_by_type(tmp_path):
    doc = lt.parse_file(write_lvf(tmp_path))
    arc = doc.cell("buf").pin("Y").timing_arcs()[0]

    early = arc.sigma_table("ocv_sigma_cell_rise", sigma_type="early")
    late = arc.sigma_table("ocv_sigma_cell_rise", sigma_type="late")
    assert early.values == [0.01, 0.02, 0.03, 0.04]
    assert late.values == [0.05, 0.06, 0.07, 0.08]
    assert (
        arc.sigma_table("ocv_sigma_cell_fall", sigma_type="early").values
        == [0.11, 0.12, 0.13, 0.14]
    )
    assert (
        arc.sigma_table("ocv_sigma_rise_transition").sigma_type
        == "early_and_late"
    )

    with pytest.raises(ValueError, match="multiple sigma types"):
        arc.sigma_table("ocv_sigma_cell_rise")

    with pytest.raises(KeyError, match="unknown sigma table"):
        arc.sigma_table("ocv_sigma_cell_rise", sigma_type="typical")

    with pytest.raises(KeyError, match="unknown sigma table"):
        arc.sigma_table("cell_rise")


def test_library_index_cell_exposes_sigma_tables(tmp_path):
    index = lt.LibraryIndex.open(write_lvf(tmp_path))
    arc = index.cell("buf").pin("Y").timing_arcs()[0]
    early = arc.sigma_table("ocv_sigma_cell_rise", sigma_type="early")
    assert early.index_1 == [0.1, 0.2]
    assert early.index_2 == [1.0, 2.0]
    assert early.axis_roles() == [
        "input_net_transition",
        "total_output_net_capacitance",
    ]


def test_skip_tables_leaves_sigma_tables_empty(tmp_path):
    doc = lt.parse_file(write_lvf(tmp_path), skip_tables=True)
    arc = doc.cell("buf").pin("Y").timing_arcs()[0]
    assert arc.tables() == []
    assert arc.sigma_tables() == []
