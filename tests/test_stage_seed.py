"""The Liberty start-N estimate: transition tables, load limit, starting count."""

import dataclasses

import pytest
from helpers import route

from longhaul.catalog import TransitionTable
from longhaul.model import WireModel
from longhaul.sides import Aggressor, SideRoutes
from longhaul.stage_seed import load_at_transition, load_limit_f, stage_seed

TABLE = TransitionTable(
    edge="rise",
    slews_s=(0.1e-9, 1.0e-9),
    loads_f=(0.0, 100e-15, 200e-15),
    values_s=((0.1e-9, 0.3e-9, 0.5e-9), (0.3e-9, 0.5e-9, 0.7e-9)),
)


def test_load_at_transition_interpolates_inside_the_table():
    assert load_at_transition(TABLE, 0.5e-9) == pytest.approx(155.556e-15, rel=1e-6)


def test_load_at_transition_extrapolates_past_the_last_load():
    # At an 0.8 ns slew the columns read 0.2556/0.4556/0.6556 ns, so the end
    # segment reaches 0.8 ns at 272.222 fF.
    assert load_at_transition(TABLE, 0.8e-9) == pytest.approx(272.222e-15, rel=1e-6)


def test_load_at_transition_clamps_below_the_first_load_at_zero():
    assert load_at_transition(TABLE, 0.05e-9) == 0.0


def test_load_limit_is_the_smaller_edge(pdk):
    fall = dataclasses.replace(
        TABLE, edge="fall",
        values_s=tuple(tuple(v / 2 for v in row) for row in TABLE.values_s))
    cell = dataclasses.replace(pdk.catalog.get("std", "buf", 4),
                               transition_tables=(TABLE, fall))
    assert load_limit_f(cell, 0.5e-9) == pytest.approx(155.556e-15, rel=1e-6)


def test_demo_buf4_load_limit(pdk):
    cell = pdk.catalog.get("std", "buf", 4)
    assert load_limit_f(cell, 0.5e-9) == pytest.approx(308.48e-15, rel=1e-3)


def _seed_cell(pdk, load_limit_f=308.48e-15):
    """A synthetic cell whose load limit at 0.5 ns is the given load."""
    table = TransitionTable(
        edge="rise", slews_s=(0.1e-9, 1.0e-9),
        loads_f=(0.0, 2 * load_limit_f),
        values_s=((0.25e-9, 0.75e-9), (0.25e-9, 0.75e-9)))
    return dataclasses.replace(pdk.catalog.get("std", "buf", 4),
                               transition_tables=(table,),
                               input_cap_f=3.62851e-15)


def _wire(c_f_per_um=514.5e-18, ground=70.5e-18, couple_unscaled=403.6e-18):
    return WireModel(width_um=0.3, spacing_um=0.3, cuts=1, r_ohm_per_um=0.69,
                     c_f_per_um=c_f_per_um, c_ground_f_per_um=ground,
                     c_couple_f_per_um=couple_unscaled,
                     c_ground_raw_f_per_um=ground,
                     cap=None, via_up_ohm=0.0, via_down_ohm=0.0,
                     via_down_end_ohm=0.0)


def test_seed_plain_route(pdk):
    # A plain route still carries its two neighbor routes (opposite by
    # default), so the seed counts their coupling like any other route.
    seed = stage_seed(_seed_cell(pdk), _wire(), route(pdk, length_um=5000.0),
                      0.5, 64)
    assert seed.n == 15
    assert seed.note.startswith("starting at N=15: ")
    assert "308 fF" in seed.note
    assert seed.note.endswith(" (neighbor coupling x2)")
    assert seed.c_per_um_f == pytest.approx(70.5e-18 + 2 * 403.6e-18)


def test_seed_doubles_coupling_for_active_sides(pdk):
    sides = SideRoutes()
    seed = stage_seed(_seed_cell(pdk), _wire(), route(pdk, length_um=5000.0,
                                                      sides=sides), 0.5, 64)
    assert seed.n == 15
    assert seed.note.endswith(" (neighbor coupling x2)")
    # The active estimate uses the effective ground and the extracted coupling.
    assert seed.c_per_um_f == pytest.approx(70.5e-18 + 2 * 403.6e-18)


def _active(pdk, left, right):
    sides = SideRoutes(left=left, right=right)
    return stage_seed(_seed_cell(pdk), _wire(), route(pdk, length_um=5000.0, sides=sides),
                      0.5, 64)


def test_aligned_same_direction_neighbors_add_no_coupling(pdk):
    # Both neighbors switch with the victim, edge for edge and stage for stage: the
    # coupling cap carries no charge, so the estimate sees the ground cap alone.
    seed = _active(pdk, Aggressor("same"), Aggressor("same"))
    assert seed.c_per_um_f == pytest.approx(70.5e-18)
    assert seed.n == 2
    assert seed.note.endswith(" (neighbor coupling x0)")


def test_each_side_carries_its_own_coupling_factor(pdk):
    seed = _active(pdk, Aggressor("same"), Aggressor("opposite"))
    assert seed.c_per_um_f == pytest.approx(70.5e-18 + 2 * 403.6e-18 / 2)
    assert seed.n == 8
    assert seed.note.endswith(" (neighbor coupling x0 left, x2 right)")


@pytest.mark.parametrize("same", [Aggressor("same", stagger=0.25),
                                  Aggressor("same", phase_deg=45.0)])
def test_a_staggered_or_lagging_same_neighbor_keeps_double_coupling(pdk, same):
    # Shifted repeaters or a phase lag mean it no longer switches with the victim.
    assert _active(pdk, same, same).n == 15


@pytest.mark.parametrize("mode", ["opposite", "static0", "shield"])
def test_other_modes_keep_double_coupling(pdk, mode):
    assert _active(pdk, Aggressor(mode), Aggressor(mode)).n == 15


def test_seed_clamps_to_max_stages(pdk):
    seed = stage_seed(_seed_cell(pdk), _wire(), route(pdk, length_um=5000.0),
                      0.5, 8)
    assert seed.n == 8


def test_seed_load_limit_under_input_cap_starts_at_max_stages(pdk):
    cell = _seed_cell(pdk, load_limit_f=2e-15)  # under its 3.62851 fF input cap
    seed = stage_seed(cell, _wire(), route(pdk, length_um=5000.0), 0.5, 64)
    assert seed.n == 64
    assert "under its own" in seed.note


def test_seed_without_wire_falls_back_to_one(pdk):
    seed = stage_seed(_seed_cell(pdk), None, route(pdk, length_um=5000.0), 0.5, 64)
    assert seed.n == 1
    assert seed.note == "starting at N=1: no wire model"
    assert seed.load_limit_f is not None and seed.c_per_um_f is None


def test_unusable_transition_tables_fall_back_to_one(pdk, tmp_path):
    from dataclasses import replace as dc_replace

    from conftest import CONFIG

    from longhaul.catalog import build_catalog
    from longhaul.config import load_config
    from longhaul.liberty import load_libraries

    cell = dataclasses.replace(pdk.catalog.get("std", "buf", 4), transition_tables=())
    seed = stage_seed(cell, _wire(), route(pdk, length_um=5000.0), 0.5, 64)
    assert seed.n == 1
    assert seed.note == (f"starting at N=1: {cell.name} has no usable "
                         "Liberty transition table")

    # A catalog still builds when the transition tables use a one-axis
    # template; those cells carry no transition tables.
    cfg = load_config(CONFIG)
    lib = load_libraries(cfg)[0][0].path
    text = lib.read_text()
    assert "rise_transition (TIMING_DELAY_7x7ds1)" in text
    text = text.replace("rise_transition (TIMING_DELAY_7x7ds1)",
                        "rise_transition (SCALAR_1x1)")
    text = text.replace("fall_transition (TIMING_DELAY_7x7ds1)",
                        "fall_transition (SCALAR_1x1)")
    anchor = "lu_table_template (TIMING_DELAY_7x7ds1) {"
    start = text.index(anchor)
    end = text.index("\n  }\n", start) + len("\n  }\n")
    scalar = ("  lu_table_template (SCALAR_1x1) {\n"
              "    variable_1 : input_net_transition;\n  }\n")
    text = text[:end] + scalar + text[end:]
    mutated = tmp_path / "scalar-lib"
    mutated.mkdir()
    (mutated / lib.name).write_text(text)
    catalog = build_catalog(dc_replace(cfg, liberty_search_paths=(mutated,)),
                            load_libraries(dc_replace(cfg, liberty_search_paths=(mutated,)))[0])
    buf4 = catalog.get("std", "buf", 4)
    assert buf4.transition_tables == ()
    assert stage_seed(buf4, _wire(), route(pdk, length_um=5000.0), 0.5, 64).n == 1
