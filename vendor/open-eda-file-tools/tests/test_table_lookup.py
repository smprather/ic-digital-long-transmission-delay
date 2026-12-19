"""Table lookup, flat value ordering and axis roles (issues #2 and #6)."""

from pathlib import Path

import pytest

import liberty_tools as lt

LIBRARY = """
library (lookup_test) {
  time_unit : "1ns";
  capacitive_load_unit (1, pf);
  lu_table_template (delay_template) {
    variable_1 : input_net_transition;
    variable_2 : total_output_net_capacitance;
  }
  lu_table_template (load_template) {
    variable_1 : total_output_net_capacitance;
    variable_2 : input_net_transition;
  }
  cell (u1) {
    area : 1.0;
    pin (z) {
      direction : output;
      timing () {
        related_pin : "a";
        cell_rise (delay_template) {
          index_1 ("1, 2");
          index_2 ("10, 20, 30");
          values ("1, 2, 3, 4, 5, 6");
        }
        cell_fall (load_template) {
          index_1 ("10, 20, 30");
          index_2 ("1, 2");
          values ("1, 2, 3, 4, 5, 6");
        }
      }
    }
  }
}
"""


@pytest.fixture()
def doc(tmp_path: Path) -> lt.LibertyDocument:
    liberty = tmp_path / "lookup.lib"
    liberty.write_text(LIBRARY, encoding="utf-8")
    return lt.parse_file(liberty)


def _table(doc: lt.LibertyDocument, name: str) -> lt.TimingTable:
    arc = doc.cell("u1").pin("z").timing_arcs()[0]
    return arc.table(name)


def test_template_defaults_apply_to_vectors_and_leave_scalars_axisless(tmp_path: Path):
    path = tmp_path / "inherited_vector.lib"
    path.write_text("""
      library(l) {
        cell(u) {
          pin(Y) {
            timing() {
              cell_rise(scalar) { values("7"); }
              output_current_rise(defaults) {
                vector(defaults) { index_2("40"); values("10, 20"); }
              }
            }
          }
        }
        output_current_template(defaults) {
          variable_1 : input_net_transition;
          variable_2 : total_output_net_capacitance;
          variable_3 : time;
          index_1("1"); index_2("3"); index_3("10, 20");
        }
        output_current_template(unrelated) {
          variable_1 : time; index_1("9, 10");
        }
      }
    """, encoding="utf-8")

    for library in (lt.parse_file(path), lt.LibraryIndex.open(path)):
        (arc,) = library.cell("u").pin("Y").timing_arcs()
        scalar = arc.table("cell_rise")
        assert scalar.axis_roles() == []
        assert scalar.values == [7]

        container = arc.table("output_current_rise")
        assert container.index_1 == container.index_2 == container.index_3 == []
        (vector,) = container.vectors()
        assert vector.lookup(index_1=1, index_2=40, index_3=20) == 20
        assert vector.index_2 == [40]

    (arc,) = lt.parse_file(path, skip_tables=True).cell("u").pin("Y").timing_arcs()
    assert arc.tables() == []


def test_flat_values_are_row_major_with_index_1_slowest(doc):
    table = _table(doc, "cell_rise")

    # index_1 has 2 points, index_2 has 3: values run along index_2 first.
    assert table.values == [1.0, 2.0, 3.0, 4.0, 5.0, 6.0]
    assert table.value_at(0, 0) == 1.0
    assert table.value_at(0, 2) == 3.0
    assert table.value_at(1, 0) == 4.0
    assert table.value_at(1, 2) == 6.0


def test_value_at_rejects_out_of_range_positions(doc):
    table = _table(doc, "cell_rise")

    with pytest.raises(IndexError):
        table.value_at(2, 0)
    with pytest.raises(IndexError):
        table.value_at(0, 3)


def test_value_at_rejects_negative_positions(doc):
    table = _table(doc, "cell_rise")

    with pytest.raises(IndexError):
        table.value_at(-1, 0)
    with pytest.raises(IndexError):
        table.value_at(0, -1)
    with pytest.raises(IndexError):
        table.value_at(0, 0, -1)


def test_lookup_by_index_value(doc):
    table = _table(doc, "cell_rise")

    assert table.lookup(index_1=1.0, index_2=20.0) == 2.0
    assert table.lookup(index_1=2.0, index_2=30.0) == 6.0


def test_lookup_returns_none_for_points_off_the_grid(doc):
    table = _table(doc, "cell_rise")

    assert table.lookup(index_1=1.5, index_2=20.0) is None
    assert table.lookup(index_1=1.0, index_2=25.0) is None


def test_lookup_requires_a_coordinate_for_every_axis(doc):
    table = _table(doc, "cell_rise")

    with pytest.raises(ValueError):
        table.lookup(index_1=1.0)


def test_axis_roles_come_from_the_table_template(doc):
    table = _table(doc, "cell_rise")

    assert table.axis_roles() == [
        "input_net_transition",
        "total_output_net_capacitance",
    ]
    assert table.axis_role(1) == "input_net_transition"
    assert table.axis_role(2) == "total_output_net_capacitance"
    assert table.index_1_variable == "input_net_transition"
    assert table.index_2_variable == "total_output_net_capacitance"


def test_axis_roles_follow_the_table_not_the_template(doc):
    # The same library stores the load on index_1 in this table.
    table = _table(doc, "cell_fall")

    assert table.axis_roles() == [
        "total_output_net_capacitance",
        "input_net_transition",
    ]
    assert table.index_1_variable == "total_output_net_capacitance"


def test_a_three_dimensional_table_is_looked_up_by_position_and_by_value(
    tmp_path: Path,
):
    liberty = tmp_path / "three_d.lib"
    liberty.write_text(
        """
library (three_d) {
  lu_table_template (t3) {
    variable_1 : input_net_transition;
    variable_2 : total_output_net_capacitance;
    variable_3 : time;
  }
  cell (u1) {
    pin (z) {
      direction : output;
      timing () {
        related_pin : "a";
        cell_rise (t3) {
          index_1 ("1, 2");
          index_2 ("10, 20");
          index_3 ("0, 1");
          values ("1, 2, 3, 4, 5, 6, 7, 8");
        }
      }
    }
  }
}
""",
        encoding="utf-8",
    )
    doc = lt.parse_file(liberty)
    table = doc.cell("u1").pin("z").timing_arcs()[0].table("cell_rise")

    assert table.axis_roles() == [
        "input_net_transition",
        "total_output_net_capacitance",
        "time",
    ]

    # index_3 varies fastest, then index_2, then index_1.
    assert table.values == [1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0]

    # By grid position: row indexes index_1, col indexes index_2 and depth
    # indexes index_3.
    assert table.value_at(0, 0, 0) == 1.0
    assert table.value_at(0, 0, 1) == 2.0
    assert table.value_at(0, 1, 0) == 3.0
    assert table.value_at(0, 1, 1) == 4.0
    assert table.value_at(1, 0, 0) == 5.0
    assert table.value_at(1, 1, 1) == 8.0

    # By the value of each axis.
    assert table.lookup(index_1=1.0, index_2=10.0, index_3=0.0) == 1.0
    assert table.lookup(index_1=1.0, index_2=20.0, index_3=1.0) == 4.0
    assert table.lookup(index_1=2.0, index_2=20.0, index_3=1.0) == 8.0

    # By the role the template gives the axis.
    assert table.lookup(
        input_net_transition=1.0,
        total_output_net_capacitance=10.0,
        time=0.0,
    ) == 1.0
    assert table.lookup(transition=2.0, load=20.0, time=1.0) == 8.0

    # A position outside the table is an error.
    with pytest.raises(IndexError):
        table.value_at(0, 0, 2)


def test_a_template_declared_after_the_cell_that_uses_it_still_names_the_axes(
    tmp_path: Path,
):
    liberty = tmp_path / "late_template.lib"
    liberty.write_text(
        """
library (late_template) {
  cell (u1) {
    pin (z) {
      direction : output;
      timing () {
        related_pin : "a";
        cell_rise (delay_template) {
          index_1 ("1, 2");
          index_2 ("10, 20");
          values ("1, 2, 3, 4");
        }
      }
    }
  }
  lu_table_template (delay_template) {
    variable_1 : input_net_transition;
    variable_2 : total_output_net_capacitance;
  }
}
""",
        encoding="utf-8",
    )
    doc = lt.parse_file(liberty)
    table = doc.cell("u1").pin("z").timing_arcs()[0].table("cell_rise")

    # The template is resolved once the whole library body has been parsed,
    # so a template declared after the cell that uses it still names its
    # axes.
    assert table.axis_roles() == [
        "input_net_transition",
        "total_output_net_capacitance",
    ]
    assert table.lookup(transition=1.0, load=10.0) == 1.0
    assert table.lookup(load=20.0, transition=2.0) == 4.0


def test_lookup_by_axis_role(doc):
    table = _table(doc, "cell_rise")

    assert table.lookup(load=20.0, transition=1.0) == 2.0
    assert table.lookup(
        total_output_net_capacitance=30.0, input_net_transition=2.0
    ) == 6.0


def test_lookup_by_role_accepts_the_common_template_names(tmp_path: Path):
    liberty = tmp_path / "synonyms.lib"
    liberty.write_text(
        """
library (synonyms) {
  lu_table_template (t) {
    variable_1 : input_net_transition;
    variable_2 : output_capacitance;
  }
  cell (u1) {
    pin (z) {
      direction : output;
      timing () {
        related_pin : "a";
        cell_rise (t) {
          index_1 ("1, 2");
          index_2 ("10, 20");
          values ("1, 2, 3, 4");
        }
      }
    }
  }
}
""",
        encoding="utf-8",
    )
    doc = lt.parse_file(liberty)
    table = doc.cell("u1").pin("z").timing_arcs()[0].table("cell_rise")

    assert table.axis_roles() == ["input_net_transition", "output_capacitance"]
    assert table.lookup(load=20.0, transition=1.0) == 2.0
    assert table.lookup(capacitance=20.0, slew=1.0) == 2.0


def test_lookup_by_role_rejects_unknown_axis(doc):
    table = _table(doc, "cell_rise")

    with pytest.raises(ValueError):
        table.lookup(voltage=1.0)


def test_tables_without_a_template_have_no_axis_roles(tmp_path: Path):
    liberty = tmp_path / "no_template.lib"
    liberty.write_text(
        """
library (no_template) {
  cell (u1) {
    pin (z) {
      direction : output;
      timing () {
        related_pin : "a";
        cell_rise () {
          index_1 ("1, 2");
          values ("3, 4");
        }
      }
    }
  }
}
""",
        encoding="utf-8",
    )
    doc = lt.parse_file(liberty)
    table = doc.cell("u1").pin("z").timing_arcs()[0].table("cell_rise")

    # One axis, one (unknown) role.
    assert table.axis_roles() == [None]
    assert table.template is None
    # Lookup by index still works without a template.
    assert table.lookup(index_1=2.0) == 4.0


def test_a_table_without_a_grid_has_no_value_to_look_up(tmp_path: Path):
    liberty = tmp_path / "no_grid.lib"
    liberty.write_text(
        """
library (no_grid) {
  cell (u1) {
    pin (z) {
      direction : output;
      timing () {
        related_pin : "a";
        output_current_rise (ccs_template) {
          vector ("1") {
            index_1 ("1");
            index_3 ("0.1");
            values ("2");
          }
        }
      }
    }
  }
}
""",
        encoding="utf-8",
    )
    doc = lt.parse_file(liberty)
    table = doc.cell("u1").pin("z").timing_arcs()[0].table("output_current_rise")

    assert table.index_1 == []
    assert table.values == []
    assert table.lookup() is None
    assert table.lookup(index_1=1.0) is None


@pytest.mark.parametrize("name", ["cell_rise", "cell_fall"])
def test_interpolation_matches_grid_and_axis_roles(doc, name):
    table = _table(doc, name)
    for i in table.index_1:
        for j in table.index_2:
            expected = table.lookup(index_1=i, index_2=j)
            assert table.interpolate(index_1=i, index_2=j) == expected
            assert table.interpolate_ex(index_1=i, index_2=j) == (expected, False)

    expected = 3.0 if name == "cell_rise" else 2.5
    assert table.interpolate(load=15.0, transition=1.5) == expected
    coords = (1.5, 15.0) if name == "cell_rise" else (15.0, 1.5)
    assert table.interpolate(*coords) == expected
    assert table.interpolate_ex(*coords) == (expected, False)
    assert table.interpolate(capacitance=15.0, slew=1.5) == expected


def test_interpolation_controls_extrapolation_per_axis(doc):
    table = _table(doc, "cell_rise")
    assert table.interpolate_ex(load=40.0, transition=1.5) == (5.5, True)
    assert table.interpolate_ex(load=0.0, transition=0.0) == (-3.0, True)
    assert table.interpolate_ex(load=40.0, transition=1.5, extrapolate="clamp") == (4.5, True)
    assert table.interpolate_ex(load=0.0, transition=0.0, extrapolate="clamp") == (1.0, True)
    assert table.interpolate(load=15.0, transition=1.5, extrapolate="error") == 3.0
    with pytest.raises(ValueError, match="axis 2.*outside"):
        table.interpolate(load=40.0, transition=1.5, extrapolate="error")
    with pytest.raises(ValueError, match="extrapolate"):
        table.interpolate(load=20.0, transition=1.5, extrapolate="unknown")  # ty: ignore[invalid-argument-type]


def test_interpolation_validates_coordinates_like_lookup(doc):
    table = _table(doc, "cell_fall")
    with pytest.raises(ValueError, match="axis 2.*needs a coordinate"):
        table.interpolate(load=15.0)
    with pytest.raises(ValueError, match="was given twice"):
        table.interpolate(index_1=15.0, load=15.0, transition=1.5)
    with pytest.raises(ValueError, match="no axis named .voltage."):
        table.interpolate(voltage=0.1)
    with pytest.raises(ValueError, match="only has 2 axes"):
        table.interpolate(15.0, 1.5, 2.0)
    with pytest.raises(ValueError, match="axis 1.*finite"):
        table.interpolate(load=float("nan"), transition=1.5)


def test_interpolate_many_returns_values_and_outside_mask(doc):
    table = _table(doc, "cell_rise")
    assert table.interpolate_many([(1.0, 10.0), (1.5, 15.0), (1.5, 40.0)]) == (
        [1.0, 3.0, 5.5], [False, False, True],
    )
    assert table.interpolate_many(((1.5, 40.0),), extrapolate="clamp") == ([4.5], [True])
    assert table.interpolate_many([]) == ([], [])
    with pytest.raises(ValueError, match="point 1.*2 coordinates"):
        table.interpolate_many([(1.0, 10.0), (1.5,)])
    with pytest.raises(ValueError, match="point 1.*outside"):
        table.interpolate_many([(1.0, 10.0), (1.5, 40.0)], extrapolate="error")


def _interpolation_table(tmp_path: Path, body: str) -> lt.TimingTable:
    path = tmp_path / "interpolation.lib"
    path.write_text(
        f"library (test) {{ cell (u1) {{ pin (z) {{ timing () {{ cell_rise () {{ {body} }} }} }} }} }}",
        encoding="utf-8",
    )
    return _table(lt.parse_file(path), "cell_rise")


def test_interpolation_handles_scalar_linear_and_singleton_axes(tmp_path):
    scalar = _interpolation_table(tmp_path, 'values ("7");')
    assert scalar.interpolate() == 7.0
    assert scalar.interpolate_ex() == (7.0, False)
    assert scalar.interpolate_many([(), ()]) == ([7.0, 7.0], [False, False])
    with pytest.raises(ValueError, match="only has 0 axes"):
        scalar.interpolate(1.0)

    linear = _interpolation_table(tmp_path, 'index_1 ("1, 3, 4"); values ("2, 8, 13");')
    assert linear.interpolate(2.0) == 5.0
    assert linear.interpolate(5.0) == 18.0

    singleton = _interpolation_table(tmp_path, 'index_1 ("1"); index_2 ("2, 4"); values ("6, 8");')
    assert singleton.interpolate_ex(1.0, 3.0) == (7.0, False)
    assert singleton.interpolate_ex(100.0, 3.0) == (7.0, True)
    assert singleton.interpolate_ex(100.0, 3.0, extrapolate="clamp") == (7.0, True)
    with pytest.raises(ValueError, match="axis 1.*outside"):
        singleton.interpolate(100.0, 3.0, extrapolate="error")
    with pytest.raises(ValueError, match="axis 1.*needs a coordinate"):
        singleton.interpolate(index_2=3.0)


def test_trilinear_interpolation_uses_the_row_major_grid(tmp_path):
    table = _interpolation_table(
        tmp_path,
        'index_1 ("1, 3"); index_2 ("2, 6, 7"); index_3 ("0, 5"); '
        'values ("0, 0, 16, 0, 0, 0, 0, 0, 0, 80, 0, 0");',
    )
    assert table.interpolate(1.0, 6.0, 0.0) == 16.0
    assert table.interpolate(2.0, 4.0, 2.5) == 12.0
    assert table.interpolate_ex(4.0, 4.0, 2.5) == (28.0, True)
    assert table.interpolate_ex(4.0, 4.0, 2.5, extrapolate="clamp") == (20.0, True)


@pytest.mark.parametrize(("body", "message"), [
    ('index_1 ("1, 1"); values ("2, 3");', "strictly increasing"),
    ('index_1 ("2, 1"); values ("2, 3");', "strictly increasing"),
    ('index_1 ("nan, 2"); values ("2, 3");', "finite"),
    ('index_1 ("1, 2"); values ("2");', "expected 2 values"),
    ('index_2 ("1, 2"); values ("2, 3");', "missing index_1"),
    ('', "expected 1 value"),
])
def test_interpolation_rejects_malformed_grids(tmp_path, body, message):
    table = _interpolation_table(tmp_path, body)
    args = (1.0,) if table.index_1 else ()
    with pytest.raises(ValueError, match=message):
        table.interpolate(*args)


def test_exact_grid_points_take_priority_over_lookup_tolerance(tmp_path):
    table = _interpolation_table(tmp_path, 'index_1 ("1, 1.0000000001"); values ("2, 3");')
    assert table.lookup(1.0000000001) == table.interpolate(1.0000000001) == 3.0
    assert table.lookup(1.00000000001) == 2.0  # tolerance still applies off the grid
    assert table.interpolate(1.00000000005) == pytest.approx(2.5)



def test_interpolation_preserves_small_distances_from_the_upper_edge(tmp_path):
    table = _interpolation_table(tmp_path, 'index_1 ("-100, 0"); values ("1e17, 0");')
    inside, outside = table.interpolate_ex(-1e-16)
    assert inside == pytest.approx(0.1)
    assert not outside
    extrapolated, outside = table.interpolate_ex(1e-16)
    assert extrapolated == pytest.approx(-0.1)
    assert outside


@pytest.mark.parametrize(("axis", "values", "point", "expected"), [
    ("0, 1e-10", "0, 1e-300", 1e308, 1e18),
    ("0, 1", "1e308, -1e308", -0.1, 1.2e308),
    ("-1e308, 1e308", "0, 2", 0.0, 1.0),
])
def test_interpolation_avoids_intermediate_overflow(tmp_path, axis, values, point, expected):
    table = _interpolation_table(tmp_path, f'index_1 ("{axis}"); values ("{values}");')
    assert table.interpolate(point) == pytest.approx(expected)
