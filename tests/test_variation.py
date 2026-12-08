"""The LVF sigma tables, their SI lookup and the catalog's variation data."""

import pytest
import liberty_tools

from longhaul.errors import ConfigError
from longhaul.variation import CellVariation, SigmaTable, from_arc


def table(slew, load, values):
    return SigmaTable(tuple(slew), tuple(load), tuple(values))


def test_a_sigma_table_interpolates_bilinearly():
    t = table([1.0, 2.0], [10.0, 20.0], [1.0, 2.0, 3.0, 4.0])
    assert t.at(1.0, 10.0) == 1.0
    assert t.at(2.0, 20.0) == 4.0
    assert t.at(1.5, 15.0) == pytest.approx(2.5)
    assert t.at(1.2, 12.0) == pytest.approx(1.6)


def test_a_sigma_table_clamps_outside_its_grid():
    t = table([1.0, 2.0], [10.0, 20.0], [1.0, 2.0, 3.0, 4.0])
    assert t.at(0.5, 5.0) == 1.0
    assert t.at(3.0, 30.0) == 4.0
    assert t.at(0.5, 20.0) == 2.0


def test_a_one_point_axis_is_a_constant():
    t = table([1.0], [10.0, 20.0], [5.0, 7.0])
    assert t.at(9.0, 10.0) == 5.0
    assert t.at(9.0, 15.0) == pytest.approx(6.0)


def test_cell_variation_is_per_output_edge():
    early = table([1.0], [1.0], [0.1])
    late = table([1.0], [1.0], [0.2])
    v = CellVariation(rise_early=early, rise_late=late, fall_early=None, fall_late=None)
    assert v.sigma("rise", 1.0, 1.0) == (0.1, 0.2)
    # A missing table contributes no spread, not an error.
    assert v.sigma("fall", 1.0, 1.0) == (0.0, 0.0)


SIGMA = '''
        ocv_sigma_cell_rise (tt) { sigma_type : early; index_1("0.1, 0.2"); index_2("1, 2"); values("0.05, 0.1", "0.15, 0.2"); }
        ocv_sigma_cell_rise (tt) { sigma_type : late; index_1("0.1, 0.2"); index_2("1, 2"); values("0.06, 0.12", "0.18, 0.24"); }
        ocv_sigma_cell_fall (tt) { sigma_type : late; index_1("0.1, 0.2"); index_2("1, 2"); values("0.07, 0.14", "0.21, 0.28"); }
'''


def _library(tmp_path, sigma=SIGMA, axes="variable_1 : input_net_transition;\n    variable_2 : total_output_net_capacitance;"):
    text = f'''library (t) {{
  time_unit : "1ns";
  capacitive_load_unit (1, ff);
  lu_table_template (tt) {{
    {axes}
  }}
  cell (buf) {{
    pin (Y) {{
      direction : output;
      function : "A";
      timing () {{
        related_pin : "A";
        cell_rise (tt) {{ index_1("0.1, 0.2"); index_2("1, 2"); values("1, 2", "3, 4"); }}
        cell_fall (tt) {{ index_1("0.1, 0.2"); index_2("1, 2"); values("1, 2", "3, 4"); }}
{sigma}
      }}
    }}
  }}
}}
'''
    path = tmp_path / "t.lib"
    path.write_text(text)
    doc = liberty_tools.parse_file(str(path))
    return doc.cell("buf").pin("Y").timing_arcs(related_pin="A")[0]


def test_from_arc_converts_to_si(tmp_path):
    arc = _library(tmp_path)
    v = from_arc(arc, 1e-9, 1e-15, where="buf A->Y")
    assert v.rise_early.at(0.15e-9, 1.5e-15) == pytest.approx(0.125e-9)
    assert v.rise_late.at(0.1e-9, 1e-15) == pytest.approx(0.06e-9)
    assert v.fall_late is not None and v.fall_early is None
    early, late = v.sigma("fall", 0.1e-9, 1e-15)
    assert early == 0.0
    assert late == pytest.approx(0.07e-9)


def test_from_arc_orients_swapped_axes(tmp_path):
    swapped = ('\n        ocv_sigma_cell_rise (tt) { sigma_type : early; '
               'index_1("1, 2"); index_2("0.1, 0.2"); '
               'values("0.05, 0.1", "0.15, 0.2"); }\n')
    arc = _library(tmp_path, sigma=swapped,
                   axes="variable_1 : total_output_net_capacitance;\n    "
                        "variable_2 : input_net_transition;")
    v = from_arc(arc, 1e-9, 1e-15)
    # The same physical table as the usual orientation: index_1 is now the load.
    assert v.rise_early.at(0.15e-9, 1.5e-15) == pytest.approx(0.125e-9)
    assert v.rise_early.at(0.1e-9, 1e-15) == pytest.approx(0.05e-9)


def test_from_arc_defaults_a_missing_sigma_type_to_both(tmp_path):
    sigma = SIGMA.replace(" sigma_type : early;", "")
    arc = _library(tmp_path, sigma=sigma)
    v = from_arc(arc, 1e-9, 1e-15)
    assert v.rise_early is not None and v.rise_late is not None


def test_from_arc_is_none_without_sigma_tables(tmp_path):
    assert from_arc(_library(tmp_path, sigma=""), 1e-9, 1e-15) is None


def test_an_unoriented_sigma_table_is_refused(tmp_path):
    arc = _library(tmp_path, axes="variable_1 : related_pin_transition;")
    with pytest.raises(ConfigError, match="ocv_sigma_cell_rise"):
        from_arc(arc, 1e-9, 1e-15, where="buf A->Y")
