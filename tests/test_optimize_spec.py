import logging
from dataclasses import replace
from typing import Any

import pytest
from helpers import fake_tech

from longhaul.catalog import Catalog
from longhaul.errors import PlanError, RouteError
from longhaul.model import default_route
from longhaul.optimize import apply
from longhaul.optimize_spec import (
    KnobRange,
    check_problem,
    dump_problem,
    format_spec,
    load_problem,
    parse_free_spec,
    parse_value,
    reference_limit,
    resolve_rules,
)

BASE = """
[optimize]
name = "t"

[objective]
delay = 1.0

[lock]
length_um = 5000.0
max_tran_ns = 0.5
spacing_factor = 1.0
below_layer = "one_below"
above_layer = "one_above"
family = "buf"
supply_pin_ohms = 50.0
below_scale = 1.0
above_scale = 1.0
via_cuts = 1

[free]
layer = "all"
drive = [1, 2, 4]
width_factor = { min = 1.0, max = 2.0, step = 0.5 }
"""


def write(tmp_path, text, name="opt.toml"):
    path = tmp_path / name
    path.write_text(text)
    return path


def test_every_free_knob_expands_to_its_grid(pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)
    problem = load_problem(write(tmp_path, BASE))
    check_problem(problem, tech)
    assert problem.grid(tech, "layer").values == tuple(tech.stack.names())
    assert problem.grid(tech, "drive").values == (1, 2, 4)
    assert problem.grid(tech, "width_factor").values == (1.0, 1.5, 2.0)
    assert problem.grid(tech, "width_factor").quantum == 0.5


def test_off_grid_locks_keep_the_exact_solve_route(pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)
    problem = load_problem(write(tmp_path, BASE))
    problem = replace(problem, locked={**problem.locked, "width_factor": 1.3,
                                       "length_um": 3000.1234},
                      free={k: v for k, v in problem.free.items() if k != "width_factor"})
    check_problem(problem, tech)
    route = problem.base_route(tech.cfg, tech.catalog, tech.stack)
    assert route.width_factor == 1.3 and route.length_um == 3000.1234


def test_a_knob_in_both_lock_and_free_is_refused(tmp_path):
    text = BASE.replace('family = "buf"', 'family = "buf"\nlayer = "Metal2"')
    with pytest.raises(PlanError, match="layer is in both lock and free"):
        load_problem(write(tmp_path, text))


def test_all_zero_weights_are_refused(tmp_path):
    text = BASE.replace("delay = 1.0", "delay = 0.0")
    with pytest.raises(PlanError, match="not all 0"):
        load_problem(write(tmp_path, text))


def test_the_sum_of_objective_weights_must_be_finite(pdk, tmp_path):
    text = BASE.replace("delay = 1.0", "delay = 1e308\nenergy = 1e308")
    with pytest.raises(PlanError, match=r"objective.*finite"):
        load_problem(write(tmp_path, text))

    problem = load_problem(write(tmp_path, BASE))
    problem = replace(problem, weights={"delay": 1e308, "energy": 1e308})
    with pytest.raises(PlanError, match=r"objective.*finite"):
        check_problem(problem, fake_tech(pdk, tmp_path))


def test_an_invalid_utf8_problem_names_the_file(tmp_path):
    path = tmp_path / "invalid.toml"
    path.write_bytes(b"\xff")
    with pytest.raises(PlanError, match=r"invalid\.toml.*UTF-8"):
        load_problem(path)


def test_an_objective_number_outside_the_float_range_gets_a_typed_error(tmp_path):
    text = BASE.replace("delay = 1.0", "delay = " + "9" * 400)
    with pytest.raises(PlanError, match=r"objective\.delay.*finite"):
        load_problem(write(tmp_path, text))


@pytest.mark.parametrize("knob,low,high", [("width_factor", 1.0, 4.0),
                                          ("max_tran_ns", 0.1, 2.0)])
def test_a_tiny_positive_range_step_gets_a_typed_error(tmp_path, knob, low, high):
    text = BASE.replace("max_tran_ns = 0.5\n", "") if knob == "max_tran_ns" else BASE
    text = text.rsplit("width_factor = ", 1)[0]
    text += f"{knob} = {{ min = {low}, max = {high}, step = 1e-320 }}\n"
    with pytest.raises(PlanError, match=rf"free\.{knob}.*step"):
        load_problem(write(tmp_path, text))
    with pytest.raises(PlanError, match=rf"{knob}.*step"):
        parse_free_spec(knob, f"{low}:{high}:1e-320")


def test_an_unknown_key_is_refused_with_the_dotted_key(tmp_path):
    text = BASE.replace("delay = 1.0", "delay = 1.0\nfoo = 1")
    with pytest.raises(PlanError, match=r"objective\.foo"):
        load_problem(write(tmp_path, text))


def test_a_missing_limit_is_refused(tmp_path):
    text = BASE.replace("max_tran_ns = 0.5\n", "")
    with pytest.raises(PlanError, match="max_tran_ns must be in lock or in free"):
        load_problem(write(tmp_path, text))


def test_the_limit_can_be_free(pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)
    text = BASE.replace("max_tran_ns = 0.5\n", "").replace(
        "layer = \"all\"", "max_tran_ns = [0.3, 0.5, 1.0]\nlayer = \"all\"")
    problem = load_problem(write(tmp_path, text))
    check_problem(problem, tech)
    assert problem.limit_is_free
    assert problem.grid(tech, "max_tran_ns").values == (0.3, 0.5, 1.0)
    assert problem.max_tran_ns == 1.0  # the reference is the loosest limit


def test_free_max_tran_rejects_a_nonpositive_value(tmp_path):
    text = BASE.replace("max_tran_ns = 0.5\n", "").replace(
        "layer = \"all\"", "max_tran_ns = [0.0, 0.5]\nlayer = \"all\"")
    with pytest.raises(PlanError, match="above 0"):
        load_problem(write(tmp_path, text))


def test_free_length_all_is_refused(tmp_path):
    text = BASE.replace("length_um = 5000.0\n", "").replace('layer = "all"',
                                                            'length_um = "all"')
    with pytest.raises(PlanError, match="length_um"):
        load_problem(write(tmp_path, text))


def test_older_files_load_inactive(tmp_path):
    from longhaul.sides import SideRoutes

    assert load_problem(write(tmp_path, BASE)).sides == SideRoutes()


def test_legacy_budget_key_warns_once_loads_and_is_not_written_back(pdk, tmp_path, caplog):
    tech = fake_tech(pdk, tmp_path)
    legacy = BASE.replace('name = "t"\n', 'name = "legacy"\nbudget_sims = 400\n')
    legacy_path = write(tmp_path, legacy, "legacy.toml")
    with caplog.at_level(logging.WARNING, logger="longhaul"):
        problem = load_problem(legacy_path)
    assert [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING] == [
        ("optimize.budget_sims is no longer used: the search restarts until "
         "the domain is exhausted, cancelled, or max_minutes elapses; run "
         f"longhaul check --update --opt {legacy_path} to remove it")]
    assert problem.name == "legacy"
    check_problem(problem, tech)
    # A written problem never contains the removed key, so reloading is silent.
    dumped = dump_problem(problem)
    assert "budget_sims" not in dumped
    reloaded_path = write(tmp_path, dumped, "reloaded.toml")
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="longhaul"):
        assert load_problem(reloaded_path).name == "legacy"
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []


def test_problem_candidates_carry_the_sides(pdk, tmp_path):
    from longhaul.sides import SideRoutes

    tech = fake_tech(pdk, tmp_path)
    text = BASE + '\n[sides]\nperiod_ns = 5.0\nmode = "same"\n' \
        'phase_deg = 30.0\nstagger = 0.1\n'
    problem = load_problem(write(tmp_path, text))
    check_problem(problem, tech)
    base = problem.base_route(tech.cfg, tech.catalog, tech.stack)
    assert problem.sides == SideRoutes(period_ns=5.0, mode="same",
                                       phase_deg=30.0, stagger=0.1)
    assert base.sides == problem.sides.effective()


def test_the_active_key_is_refused_in_an_optimize_file(tmp_path):
    from longhaul.errors import PlanError

    with pytest.raises(PlanError, match=r"sides\.active was removed in 0\.10\.0"):
        load_problem(write(tmp_path, BASE + "\n[sides]\nactive = false\n"))


def test_study_keeps_the_settings_in_its_file(tmp_path):
    from longhaul.sides import SideRoutes

    entered = SideRoutes(7.0, mode="same", phase_deg=30.0, stagger=0.2)
    problem = replace(load_problem(write(tmp_path, BASE)), sides=entered)
    text = dump_problem(problem)
    assert "[sides]" in text
    again = load_problem(write(tmp_path, text, "again.toml"))
    assert again.sides == entered  # as entered, not collapsed to the default


def test_round_trip_writes_a_runnable_file(pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)
    problem = load_problem(write(tmp_path, BASE))
    again = load_problem(write(tmp_path, dump_problem(problem), "again.toml"))
    assert again.locked == problem.locked and again.free == problem.free
    assert again.weights == problem.weights
    assert again.max_tran_ns == problem.max_tran_ns
    check_problem(again, tech)


def test_the_below_and_above_rules_follow_the_layer(pdk):
    stack = pdk.stack
    names = stack.names()
    route = replace(default_route(pdk.cfg, pdk.catalog, stack), layer=names[2],
                    below_layer="one_below", above_layer="one_above")
    resolved = resolve_rules(route, stack)
    assert resolved.below_layer == names[1]
    assert resolved.above_layer == names[3]
    assert resolve_rules(replace(route, layer=names[0]), stack).below_layer == "FOX"
    assert resolve_rules(replace(route, layer=names[-1]), stack).above_layer == "none"


def test_the_rules_clip_at_both_ends_of_the_stack(pdk):
    stack = pdk.stack
    names = stack.names()
    base = replace(default_route(pdk.cfg, pdk.catalog, stack), layer=names[0])
    # Bottom-most layer clamps to FOX; top-most layer clamps to none.
    assert resolve_rules(replace(base, below_layer="one_below"), stack).below_layer == "FOX"
    assert resolve_rules(replace(base, below_layer="fox"), stack).below_layer == "FOX"
    top = replace(base, layer=names[-1])
    assert resolve_rules(replace(top, above_layer="one_above"), stack).above_layer == "none"
    assert resolve_rules(replace(top, above_layer="none"), stack).above_layer == "none"
    # Every resolved relative combination across the whole stack is valid.
    from longhaul.model import validate_route
    for layer in names:
        for below in ("one_below", "fox"):
            for above in ("one_above", "none"):
                route = resolve_rules(replace(base, layer=layer, below_layer=below,
                                              above_layer=above), stack)
                validate_route(pdk.cfg, pdk.catalog, stack, route)


# --- Task 3: one parser and one reference-limit rule ---------------------------


def test_the_shared_parser_agrees_with_the_cli():
    from longhaul import cli
    from longhaul.errors import RouteError

    for key, text in (("length_um", "3000"), ("length_um", "1e3"),
                      ("width_factor", "1.5"), ("spacing_factor", "2"),
                      ("drive", "4"), ("via_cuts", "2"), ("shielded", "true"),
                      ("shielded", "0"), ("layer", "Metal4"), ("vth", "std")):
        assert parse_value(key, text) == cli._parse_sets([f"{key}={text}"])[key], key
    for key, text in (("drive", "x"), ("shielded", "maybe"), ("length_um", "abc")):
        with pytest.raises(PlanError):
            parse_value(key, text)
        with pytest.raises(RouteError):
            cli._parse_sets([f"{key}={text}"])


def test_the_shared_parser_takes_a_locale_number_reader():
    seen = []

    def reader(text):
        seen.append(text)
        return float(text.replace(",", "."))

    assert parse_value("length_um", "3000,5", number=reader) == 3000.5
    assert seen == ["3000,5"]


def test_a_parsed_value_names_its_field():
    with pytest.raises(PlanError, match=r"^length_um: "):
        parse_value("length_um", "")
    with pytest.raises(PlanError, match=r"^max_tran_ns: .*above 0"):
        parse_value("max_tran_ns", "0")
    with pytest.raises(PlanError, match=r"^length_um: .*finite"):
        parse_value("length_um", "inf")


def test_free_specs_parse_to_the_same_shapes_as_a_file(tmp_path):
    assert parse_free_spec("layer", "all") == "all"
    assert parse_free_spec("drive", "1, 4, 16") == (1, 4, 16)
    assert parse_free_spec("width_factor", "1:3:0.5") == KnobRange(1.0, 3.0, 0.5)
    assert parse_free_spec("max_tran_ns", "0.3, 0.5") == (0.3, 0.5)
    # Three values separated by commas stay a list: only colons mean a range.
    assert parse_free_spec("max_tran_ns", "0.3, 0.5, 1.0") == (0.3, 0.5, 1.0)
    with pytest.raises(PlanError, match="width_factor"):
        parse_free_spec("width_factor", "1:3:0")
    with pytest.raises(PlanError, match="width_factor"):
        parse_free_spec("width_factor", "1:3")
    with pytest.raises(PlanError, match="layer"):
        parse_free_spec("layer", "Metal4,,Metal5")


def test_the_reference_limit_is_the_locked_one_or_the_loosest_free_one(pdk, tmp_path):
    problem = load_problem(write(tmp_path, BASE))
    assert reference_limit(problem.locked, problem.free) == problem.max_tran_ns == 0.5
    unlocked = {k: v for k, v in problem.locked.items() if k != "max_tran_ns"}
    listed = replace(problem, locked=unlocked,
                     free={**problem.free, "max_tran_ns": (0.3, 0.5, 1.0)})
    assert reference_limit(listed.locked, listed.free) == 1.0
    ranged = replace(listed, free={**listed.free,
                                   "max_tran_ns": KnobRange(0.2, 0.8, 0.2)})
    assert reference_limit(ranged.locked, ranged.free) == 0.8
    # The file loader uses the same rule.
    text = BASE.replace("max_tran_ns = 0.5\n", "").replace(
        'layer = "all"', 'max_tran_ns = [0.3, 0.5, 1.0]\nlayer = "all"')
    loaded = load_problem(write(tmp_path, text, "free-limit.toml"))
    assert loaded.max_tran_ns == reference_limit(loaded.locked, loaded.free) == 1.0


# --- Task 6: unambiguous round trips and typed domain diagnostics ------------


def test_a_three_value_numeric_list_round_trips_through_the_cell_and_the_file(
        pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)
    spec = (1.0, 1.5, 2.0)
    # Only colons mean a range, so three comma-separated values stay a list.
    assert parse_free_spec("width_factor", format_spec(spec)) == spec
    text = BASE.replace("width_factor = { min = 1.0, max = 2.0, step = 0.5 }",
                        "width_factor = [1.0, 1.5, 2.0]")
    problem = load_problem(write(tmp_path, text, "three.toml"))
    check_problem(problem, tech)
    assert problem.grid(tech, "width_factor").values == spec
    again = load_problem(write(tmp_path, dump_problem(problem), "three-again.toml"))
    assert again.free["width_factor"] == spec
    # And a range stays a range.
    ranged = replace(problem, free={**problem.free,
                                    "width_factor": KnobRange(1.0, 3.0, 0.5)})
    assert parse_free_spec("width_factor", format_spec(ranged.free["width_factor"])) \
        == KnobRange(1.0, 3.0, 0.5)


def test_a_three_value_colon_list_is_refused_instead_of_read_as_a_range(tmp_path):
    # "1:2:4" is a three-value list written with colons, which a range cannot be:
    # its step is larger than its span, so reading it as a range silently keeps
    # one value. Refuse it, and name the field.
    with pytest.raises(PlanError, match="width_factor"):
        parse_free_spec("width_factor", "1:2:4")
    text = BASE.replace("width_factor = { min = 1.0, max = 2.0, step = 0.5 }",
                        "width_factor = { min = 1.0, max = 2.0, step = 4.0 }")
    with pytest.raises(PlanError, match=r"free\.width_factor"):
        load_problem(write(tmp_path, text))


def test_a_categorical_range_is_refused(tmp_path):
    with pytest.raises(PlanError, match="drive"):
        parse_free_spec("drive", "1:4:1")
    with pytest.raises(PlanError, match="layer"):
        parse_free_spec("layer", "Metal2:Metal4")
    text = BASE.replace("drive = [1, 2, 4]", "drive = { min = 1, max = 4, step = 1 }")
    with pytest.raises(PlanError, match=r"free\.drive"):
        load_problem(write(tmp_path, text))


def test_a_quoted_entry_round_trips_through_the_cell_and_the_file(tmp_path):
    spec = ("a, b", 'c"d', "e:f")
    text = format_spec(spec)
    assert parse_free_spec("layer", text) == spec
    problem = load_problem(write(tmp_path, BASE))
    odd = replace(problem, free={**problem.free, "layer": ("Metal2", 'a"b\\c\ne')})
    again = load_problem(write(tmp_path, dump_problem(odd), "odd.toml"))
    assert again.free["layer"] == ("Metal2", 'a"b\\c\ne')


def test_malformed_provenance_is_refused_with_a_typed_error(tmp_path):
    for text, match in (
            ("provenance = 5\n" + BASE, "provenance"),
            (BASE + '\n[provenance]\ncandidates = "many"\n', "provenance.candidates"),
            (BASE + "\n[provenance]\nconfig = 5\n", "provenance.config"),
            (BASE + "\n[provenance]\nunknown = 1\n", "provenance.unknown"),
            (BASE + "\n[provenance]\nsettings = 5\n", "provenance.settings"),
            (BASE + "\n[provenance.settings]\nx = [1, 2]\n", r"provenance\.settings\.x")):
        with pytest.raises(PlanError, match=match):
            load_problem(write(tmp_path, text, "prov.toml"))


def test_an_invalid_domain_value_names_its_field_and_value(pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)
    text = BASE.replace('layer = "all"', 'layer = ["Metal2", "Metal9"]')
    problem = load_problem(write(tmp_path, text, "layer.toml"))
    with pytest.raises(PlanError, match=r"free\.layer: .*Metal9"):
        check_problem(problem, tech)
    drive = BASE.replace("drive = [1, 2, 4]", "drive = [1, 3]")
    with pytest.raises(PlanError, match=r"free\.drive: .*3"):
        check_problem(load_problem(write(tmp_path, drive, "drive.toml")), tech)
    unknown = replace(load_problem(write(tmp_path, BASE, "knob.toml")),
                      free={**load_problem(write(tmp_path, BASE, "knob2.toml")).free,
                            "bogus": (1,)})
    with pytest.raises(PlanError, match=r"free\.bogus"):
        check_problem(unknown, tech)


def test_a_neighbor_only_some_free_layers_can_serve_is_a_problem_error(pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)
    # Metal2 is a real layer, so it is a valid lock; freeing the layer would
    # drop every freed layer except Metal1, so the study is refused with the
    # dropped layers and the fix named.
    text = BASE.replace('above_layer = "one_above"', 'above_layer = "Metal2"')
    with pytest.raises(PlanError, match=r"Metal above is fixed to Metal2"):
        check_problem(load_problem(write(tmp_path, text, "plane.toml")), tech)
    # With the layer locked too, the base route itself is invalid instead.
    locked = text.replace('layer = "all"\n', "").replace(
        "max_tran_ns = 0.5\n", 'max_tran_ns = 0.5\nlayer = "Metal4"\n')
    with pytest.raises(RouteError, match="above_layer"):
        check_problem(load_problem(write(tmp_path, locked, "locked.toml")), tech)


@pytest.mark.parametrize("free", ['family = ["buf"]', 'vth = ["ztest"]'])
def test_a_free_cell_knob_can_make_a_locked_drive_available(pdk, tmp_path, free):
    tech = fake_tech(pdk, tmp_path)
    tech.cfg = replace(tech.cfg, default_family="inv")
    cells = dict(tech.catalog.cells)
    del cells["std", "inv", 16]
    cells["ztest", "inv", 16] = replace(cells["std", "buf", 16], vth="ztest", family="inv")
    tech.catalog = Catalog(cells)
    text = BASE.replace('family = "buf"', "drive = 16\nend_load = false").replace(
        "end_load = true\n", "").replace("drive = [1, 2, 4]", free)
    check_problem(load_problem(write(tmp_path, text)), tech)

    with pytest.raises(RouteError, match="drive"):
        check_problem(load_problem(write(tmp_path, text.replace(free, ""))), tech)


def test_relative_neighbors_accept_adjacent_only(pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)
    check_problem(load_problem(write(tmp_path, BASE)), tech)  # one_below / one_above
    with pytest.raises(PlanError, match="below_layer"):
        check_problem(load_problem(write(
            tmp_path, BASE.replace('below_layer = "one_below"',
                                   'below_layer = "two_below"'))), tech)
    with pytest.raises(PlanError, match="above_layer"):
        check_problem(load_problem(write(
            tmp_path, BASE.replace('above_layer = "one_above"',
                                   'above_layer = "two_above"'))), tech)
    with pytest.raises(PlanError, match="above_layer"):
        check_problem(load_problem(write(
            tmp_path, BASE.replace('above_layer = "one_above"',
                                   'above_layer = "top"'))), tech)


def test_inherited_rules_survive_until_the_candidate_layer_is_known(pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)
    # No explicit below/above locks: the config's raw rules are inherited.
    text = BASE.replace('below_layer = "one_below"\n', "").replace(
        'above_layer = "one_above"\n', "")
    problem = load_problem(write(tmp_path, text))
    assert problem.rules(tech.cfg) == {
        "below_layer": tech.cfg.below_layer,
        "above_layer": tech.cfg.above_layer,
        # BASE locks both scales; they travel with the rules.
        "below_scale": 1.0, "above_scale": 1.0}
    base = problem.base_route(tech.cfg, tech.catalog, tech.stack)
    assert (base.layer, base.below_layer, base.above_layer) == ("Metal4", "Metal3", "TopMetal1")
    # The concrete below_layer (Metal3) inherited from the config would drop
    # every freed layer except Metal4, so freeing the layer is refused.
    with pytest.raises(PlanError, match=r"Metal below is fixed to Metal3"):
        problem.grid(tech, "layer")


def test_a_backend_without_plane_support_refuses_one_above(pdk, tmp_path):
    from longhaul.wire_rc import AnalyticalWireRCBackend

    tech = fake_tech(pdk, tmp_path)
    tech.wire_rc_backend = AnalyticalWireRCBackend()
    problem = load_problem(write(tmp_path, BASE.replace(
        'below_layer = "one_below"', 'below_layer = "FOX"')))
    with pytest.raises(PlanError, match=r"above_layer.*models no metal layers"):
        check_problem(problem, tech)


def test_one_step_transition_range_round_trips(pdk, tmp_path):
    text = BASE.replace("max_tran_ns = 0.5\n", "").replace(
        "width_factor = { min = 1.0, max = 2.0, step = 0.5 }",
        "width_factor = { min = 1.0, max = 2.0, step = 0.5 }\n"
        "max_tran_ns = { min = 0.4, max = 0.5, step = 0.1 }")
    problem = load_problem(write(tmp_path, text, "range.toml"))
    assert problem.free["max_tran_ns"] == KnobRange(0.4, 0.5, 0.1)
    assert problem.free["max_tran_ns"].values() == (0.4, 0.5)
    assert problem.max_tran_ns == 0.5

    # The GUI's cell parser reads the same one-step range.
    gui = parse_free_spec("max_tran_ns", "0.4:0.5:0.1")
    assert gui == KnobRange(0.4, 0.5, 0.1)
    assert gui.values() == (0.4, 0.5)
    with pytest.raises(PlanError, match="wider than its span"):
        parse_free_spec("max_tran_ns", "0.4:0.5:0.2")


@pytest.mark.parametrize("text", ["1e-12:2e-12:3e-12", "999999999:1000000000:1.1"])
def test_a_step_wider_than_its_span_uses_the_same_tolerance_at_any_scale(text):
    with pytest.raises(PlanError, match="wider than its span"):
        parse_free_spec("max_tran_ns", text)


def test_a_concrete_neighbor_on_a_free_layer_needs_every_layer_compatible(pdk, tmp_path):
    from longhaul.optimize_spec import Problem

    tech = fake_tech(pdk, tmp_path)
    names = tech.stack.names()
    base: dict[str, Any] = dict(name="t", free={"layer": "all"}, weights={"delay": 1.0},
                                max_tran_ns=0.5)
    concrete = Problem(locked={"below_layer": names[1], "above_layer": names[3]},
                       **base)
    with pytest.raises(PlanError, match=r"Metal below is fixed to Metal2.*dropped"):
        concrete.grid(tech, "layer")
    # When every freed layer is compatible, the concrete planes are allowed.
    compatible = replace(concrete, free={"layer": (names[2],)})
    assert compatible.grid(tech, "layer").values == names[2:3]
    # Relative rules follow every layer (clamping at bottom/top), so none drop.
    relative = Problem(locked={"below_layer": "one_below", "above_layer": "one_above"},
                       **base)
    assert relative.grid(tech, "layer").values == names
    unbounded = Problem(locked={"below_layer": "FOX", "above_layer": "none"}, **base)
    assert unbounded.grid(tech, "layer").values == names
    # A below_layer at the top of the stack leaves nothing to search.
    empty = Problem(locked={"below_layer": names[-1], "above_layer": "none"}, **base)
    with pytest.raises(PlanError, match="no freed layer can sit on"):
        empty.grid(tech, "layer")


def test_a_concrete_below_plane_dropping_free_layers_names_the_drop_and_fix(
        pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)
    text = BASE.replace('below_layer = "one_below"', 'below_layer = "Metal3"')
    problem = load_problem(write(tmp_path, text, "below.toml"))
    with pytest.raises(PlanError) as caught:
        check_problem(problem, tech)
    assert str(caught.value) == (
        "Routing layer is free but Metal below is fixed to Metal3, which only "
        "Metal4 can sit on (Metal1, Metal2, Metal3, TopMetal1 dropped). Set "
        "Metal below to a rule (one below, fox) or lock the layer.")


def test_a_concrete_above_plane_dropping_free_layers_names_the_drop_and_fix(
        pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)
    text = BASE.replace('above_layer = "one_above"', 'above_layer = "Metal3"')
    problem = load_problem(write(tmp_path, text, "above.toml"))
    with pytest.raises(PlanError) as caught:
        check_problem(problem, tech)
    assert str(caught.value) == (
        "Routing layer is free but Metal above is fixed to Metal3, which only "
        "Metal2 can sit under (Metal1, Metal3, Metal4, TopMetal1 dropped). Set "
        "Metal above to a rule (one above, none) or lock the layer.")


@pytest.mark.parametrize("below,above", [("one_below", "one_above"), ("fox", "none")])
def test_a_planar_rule_allows_every_free_layer(pdk, tmp_path, below, above):
    tech = fake_tech(pdk, tmp_path)
    text = BASE.replace('below_layer = "one_below"', f'below_layer = "{below}"')
    text = text.replace('above_layer = "one_above"', f'above_layer = "{above}"')
    problem = load_problem(write(tmp_path, text, "rules.toml"))
    check_problem(problem, tech)
    assert problem.grid(tech, "layer").values == tuple(tech.stack.names())


def test_a_concrete_plane_compatible_with_every_free_layer_is_allowed(pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)
    text = BASE.replace('below_layer = "one_below"', 'below_layer = "Metal3"')
    text = text.replace('above_layer = "one_above"', 'above_layer = "TopMetal1"')
    text = text.replace('layer = "all"', 'layer = ["Metal4"]')
    problem = load_problem(write(tmp_path, text, "compatible.toml"))
    check_problem(problem, tech)
    assert problem.grid(tech, "layer").values == ("Metal4",)


def test_the_window_weight_round_trips(pdk, tmp_path):
    text = BASE.replace("[objective]\ndelay = 1.0\n",
                        "[objective]\ndelay = 1.0\nwindow = 0.5\n")
    problem = load_problem(write(tmp_path, text))
    assert problem.weights == {"delay": 1.0, "window": 0.5, "energy": 0.0,
                              "area": 0.0, "um_per_bit": 0.0, "worst_tran": 0.0,
                              "ir_drop": 0.0, "tracks_per_bit": 0.0}
    again = load_problem(write(tmp_path, dump_problem(problem), "window-again.toml"))
    assert again.weights == problem.weights


def test_spacing_factor_is_a_searchable_knob_with_its_config_grid(pdk, tmp_path):
    from longhaul.optimize_spec import FIXED_FIELDS, KNOBS, NUMERIC

    tech = fake_tech(pdk, tmp_path)
    assert "spacing_factor" in KNOBS and "spacing_factor" not in FIXED_FIELDS
    assert "spacing_factor" in NUMERIC
    text = BASE.replace("spacing_factor = 1.0\n", "").replace(
        "[free]\n", "[free]\nspacing_factor = [1, 2]\n")
    problem = load_problem(write(tmp_path, text))
    check_problem(problem, tech)
    assert problem.free["spacing_factor"] == (1.0, 2.0)
    assert problem.grid(tech, "spacing_factor").values == (1.0, 2.0)
    # "all" expands to the config's [wire.spacing_factor] range.
    ranged = load_problem(write(tmp_path, BASE.replace(
        "spacing_factor = 1.0\n", "").replace(
        "[free]\n", '[free]\nspacing_factor = "all"\n'), "all.toml"))
    grid = ranged.grid(tech, "spacing_factor")
    assert grid.values[0] == tech.cfg.spacing_factor.min
    assert grid.values[-1] == tech.cfg.spacing_factor.max


def test_shielded_is_a_two_value_knob(pdk, tmp_path):
    from longhaul.optimize_spec import FIXED_FIELDS, KNOBS

    tech = fake_tech(pdk, tmp_path)
    assert "shielded" in KNOBS and "shielded" not in FIXED_FIELDS
    text = BASE.replace("[free]\n", "[free]\nshielded = [false, true]\n")
    problem = load_problem(write(tmp_path, text))
    check_problem(problem, tech)
    assert problem.free["shielded"] == (False, True)
    assert problem.grid(tech, "shielded").values == (False, True)
    text_all = BASE.replace("[free]\n", '[free]\nshielded = "all"\n')
    assert load_problem(write(tmp_path, text_all, "all.toml")).free["shielded"] == "all"
    assert load_problem(write(tmp_path, text_all, "all2.toml")).grid(
        tech, "shielded").values == (False, True)
    bad = BASE.replace("[free]\n", '[free]\nshielded = ["yes"]\n')
    with pytest.raises(PlanError, match=r"free\.shielded"):
        load_problem(write(tmp_path, bad, "bad.toml"))


def test_search_mode_defaults_to_batch_and_round_trips(tmp_path):
    problem = load_problem(write(tmp_path, BASE))
    assert problem.search == "batch"
    text = BASE.replace('name = "t"\n', 'name = "t"\nsearch = "pattern"\n')
    problem = load_problem(write(tmp_path, text, "pattern.toml"))
    assert problem.search == "pattern"
    dumped = dump_problem(problem)
    assert 'search = "pattern"' in dumped
    again = load_problem(write(tmp_path, dumped, "again.toml"))
    assert again.search == "pattern"
    for bad in ('"fast"', "1", "true"):
        with pytest.raises(PlanError, match=r"optimize\.search"):
            load_problem(write(tmp_path, BASE.replace(
                'name = "t"\n', f'name = "t"\nsearch = {bad}\n'), "bad.toml"))


def test_explore_fraction_defaults_validates_and_round_trips(tmp_path):
    problem = load_problem(write(tmp_path, BASE))
    assert problem.explore_fraction == 0.1
    text = BASE.replace('name = "t"\n',
                        'name = "t"\nexplore_fraction = 0.25\n')
    problem = load_problem(write(tmp_path, text, "explore.toml"))
    assert problem.explore_fraction == 0.25
    dumped = dump_problem(problem)
    assert "explore_fraction = 0.25" in dumped
    again = load_problem(write(tmp_path, dumped, "again.toml"))
    assert again.explore_fraction == 0.25
    for bad in ("-0.1", "1.01", "nan", "inf", '"0.5"', "true"):
        with pytest.raises(PlanError, match=r"optimize\.explore_fraction"):
            load_problem(write(tmp_path, BASE.replace(
                'name = "t"\n', f'name = "t"\nexplore_fraction = {bad}\n'),
                "bad.toml"))


def test_max_minutes_is_parsed_validated_and_round_trips(tmp_path):
    problem = load_problem(write(tmp_path, BASE))
    assert problem.max_minutes is None
    text = BASE.replace('name = "t"\n', 'name = "t"\nmax_minutes = 12.5\n')
    problem = load_problem(write(tmp_path, text, "max.toml"))
    assert problem.max_minutes == 12.5
    dumped = dump_problem(problem)
    assert "max_minutes = 12.5" in dumped
    assert load_problem(write(tmp_path, dumped, "again.toml")).max_minutes == 12.5
    for bad in ("0", "-1", "nan", "inf"):
        with pytest.raises(PlanError, match=r"optimize\.max_minutes"):
            load_problem(write(tmp_path, BASE.replace(
                'name = "t"\n', f'name = "t"\nmax_minutes = {bad}\n'), "bad.toml"))


def test_um_per_bit_is_an_objective_metric_and_round_trips(tmp_path):
    from longhaul.optimize_spec import METRICS

    assert "um_per_bit" in METRICS
    text = BASE.replace("[objective]\ndelay = 1.0\n",
                        "[objective]\ndelay = 1.0\num_per_bit = 0.25\n")
    problem = load_problem(write(tmp_path, text))
    assert problem.weights["um_per_bit"] == 0.25
    assert load_problem(write(tmp_path, dump_problem(problem), "again.toml")).weights == problem.weights


def test_worst_tran_is_an_objective_metric_and_round_trips(tmp_path):
    from longhaul.optimize_spec import METRICS

    assert "worst_tran" in METRICS
    text = BASE.replace("[objective]\ndelay = 1.0\n",
                        "[objective]\ndelay = 1.0\nworst_tran = 0.4\n")
    problem = load_problem(write(tmp_path, text))
    assert problem.weights["worst_tran"] == 0.4
    assert load_problem(write(tmp_path, dump_problem(problem), "tran-again.toml")).weights == problem.weights


def test_old_tol_and_restarts_warn_once_and_do_not_round_trip(tmp_path, caplog):
    text = BASE.replace('name = "t"\n', 'name = "t"\n') + \
        "\n[search]\ntol = 0.05\nrestarts = 3\n"
    path = write(tmp_path, text)
    with caplog.at_level(logging.WARNING, logger="longhaul"):
        problem = load_problem(path)
    warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(warnings) == 1
    assert "search.tol/restarts" in warnings[0]
    assert "no longer used" in warnings[0] and "max_minutes" in warnings[0]
    assert warnings[0].endswith(
        f"; run longhaul check --update --opt {path} to remove it")
    assert not hasattr(problem, "tol") and not hasattr(problem, "restarts")
    dumped = dump_problem(problem)
    assert "tol" not in dumped and "restarts" not in dumped
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="longhaul"):
        load_problem(write(tmp_path, dumped, "again.toml"))
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


@pytest.mark.parametrize("key", [
    "optimize.budget_sims", "optimize.tol", "optimize.restarts",
    "search.tol", "search.restarts",
])
def test_every_obsolete_optimize_key_warns_with_the_opt_remedy(
        tmp_path, caplog, key):
    table, leaf = key.split(".")
    if table == "optimize":
        text = BASE.replace('name = "t"\n', f'name = "t"\n{leaf} = 1\n')
    else:
        text = BASE + f"\n[search]\n{leaf} = 1\n"
    path = write(tmp_path, text)
    with caplog.at_level(logging.WARNING, logger="longhaul"):
        load_problem(path)
    warnings = [r.getMessage() for r in caplog.records
                if r.levelno >= logging.WARNING]
    assert len(warnings) == 1
    assert warnings[0].startswith(f"{key} ")
    assert warnings[0].endswith(
        f"; run longhaul check --update --opt {path} to remove it")


def test_old_sides_identical_loads_with_one_warning(tmp_path, caplog):
    from longhaul.sides import SideRoutes

    text = BASE + ('\n[sides]\nperiod_ns = 5.0\n'
                   'left = { mode = "same", phase_deg = 30.0, stagger = 0.1 }\n'
                   'right = { mode = "same", phase_deg = 30.0, stagger = 0.1 }\n')
    path = write(tmp_path, text)
    with caplog.at_level(logging.WARNING, logger="longhaul"):
        problem = load_problem(path)
    warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(warnings) == 1 and "one symmetric setting" in warnings[0]
    assert warnings[0].endswith(
        f"; run longhaul check --update --opt {path} to rewrite it")
    assert problem.sides == SideRoutes(period_ns=5.0, mode="same",
                                       phase_deg=30.0, stagger=0.1)
    dumped = dump_problem(problem)
    assert "left = " not in dumped and "mode = \"same\"" in dumped
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="longhaul"):
        load_problem(write(tmp_path, dumped, "again.toml"))
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_old_sides_both_shield_load_as_shielded_true_with_one_warning(tmp_path, caplog):
    text = BASE + ('\n[sides]\nperiod_ns = 5.0\n'
                   'left = { mode = "shield" }\nright = { mode = "shield" }\n')
    with caplog.at_level(logging.WARNING, logger="longhaul"):
        problem = load_problem(write(tmp_path, text))
    warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(warnings) == 1 and "shielded = true" in warnings[0]
    assert problem.locked["shielded"] is True
    assert problem.base_route.__self__ is problem
    dumped = dump_problem(problem)
    assert "shielded = true" in dumped
    assert "mode = \"shield\"" not in dumped
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="longhaul"):
        again = load_problem(write(tmp_path, dumped, "again.toml"))
    assert again.locked["shielded"] is True
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


@pytest.mark.parametrize("conflict", ["lock", "free"])
def test_old_sides_both_shield_conflicts_with_explicit_shielded_control(tmp_path, conflict):
    if conflict == "lock":
        body = "shielded = false\n"
        table = "[lock]\n"
    else:
        body = "shielded = [false, true]\n"
        table = "[free]\n"
    text = BASE.replace(table, table + body) + \
        '\n[sides]\nleft = { mode = "shield" }\nright = { mode = "shield" }\n'
    with pytest.raises(PlanError, match=r"conflicts with old \[sides\]"):
        load_problem(write(tmp_path, text))


def test_old_sides_different_and_one_sided_shield_fail(tmp_path):
    diff = BASE + ('\n[sides]\nleft = { mode = "same" }\n'
                   'right = { mode = "opposite" }\n')
    with pytest.raises(PlanError, match="old left and right neighbors differ"):
        load_problem(write(tmp_path, diff, "diff.toml"))
    one = BASE + ('\n[sides]\nleft = { mode = "shield" }\n'
                  'right = { mode = "opposite" }\n')
    with pytest.raises(PlanError, match="one-sided shield"):
        load_problem(write(tmp_path, one, "one.toml"))


def test_vdd_boost_is_always_locked_not_a_free_knob(tmp_path):
    from longhaul.optimize_spec import FIXED_FIELDS, KNOBS

    assert "vdd_boost_pct" in FIXED_FIELDS
    assert "vdd_boost_pct" not in KNOBS
    text = BASE.replace("[free]\n", "[free]\nvdd_boost_pct = [0, 6]\n")
    with pytest.raises(PlanError, match=r"free\.vdd_boost_pct.*always locked"):
        load_problem(write(tmp_path, text))


def test_vdd_boost_lock_applies_and_round_trips(pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)
    text = BASE.replace('supply_pin_ohms = 50.0\n',
                        'supply_pin_ohms = 50.0\nvdd_boost_pct = 6.0\n')
    problem = load_problem(write(tmp_path, text))
    assert problem.locked["vdd_boost_pct"] == 6.0
    assert problem.fixed["vdd_boost_pct"] == 6.0
    check_problem(problem, tech)
    route = problem.base_route(tech.cfg, tech.catalog, tech.stack)
    assert route.vdd_boost_pct == 6.0
    again = load_problem(write(tmp_path, dump_problem(problem), "boost-again.toml"))
    assert again.locked["vdd_boost_pct"] == 6.0


@pytest.mark.parametrize("boost", [25.0, -11.0])
def test_a_vdd_boost_lock_outside_the_range_is_refused(pdk, tmp_path, boost):
    tech = fake_tech(pdk, tmp_path)
    text = BASE.replace('supply_pin_ohms = 50.0\n',
                        f'supply_pin_ohms = 50.0\nvdd_boost_pct = {boost}\n')
    problem = load_problem(write(tmp_path, text))
    with pytest.raises(PlanError, match=r"lock\.vdd_boost_pct.*lies outside"):
        check_problem(problem, tech)


def test_sigma_round_trips_through_the_problem_file(tmp_path):
    text = BASE.replace('[optimize]\nname = "t"\n',
                        '[optimize]\nname = "t"\nsigma = 1.5\n')
    problem = load_problem(write(tmp_path, text))
    assert problem.sigma == 1.5
    again = load_problem(write(tmp_path, dump_problem(problem), "sigma-again.toml"))
    assert again.sigma == 1.5


@pytest.mark.parametrize("value", [-1, float("nan"), "soon"])
def test_a_bad_sigma_is_refused(tmp_path, value):
    text = BASE.replace('[optimize]\nname = "t"\n',
                        f'[optimize]\nname = "t"\nsigma = {value!r}\n')
    with pytest.raises(PlanError, match=r"optimize\.sigma"):
        load_problem(write(tmp_path, text))


def test_scales_follow_candidates_off_a_layer_that_had_no_such_plane(pdk, tmp_path):
    cfg = replace(pdk.cfg, layer="TopMetal1")
    text = BASE.replace("below_scale = 1.0", "below_scale = 0.5").replace(
        "above_scale = 1.0", "above_scale = 0.5")
    problem = load_problem(write(tmp_path, text))
    rules = problem.rules(cfg)
    base = problem.base_route(cfg, pdk.catalog, pdk.stack)
    assert (base.layer, base.above_layer, base.above_scale) == ("TopMetal1", "none", 1.0)

    lower = apply(problem, pdk.stack, base, rules, layer="Metal4")
    assert (lower.above_layer, lower.above_scale, lower.below_scale) == ("TopMetal1", 0.5, 0.5)
    bottom = apply(problem, pdk.stack, lower, rules, layer="Metal1")
    assert (bottom.below_layer, bottom.below_scale) == ("FOX", 1.0)
    again = apply(problem, pdk.stack, bottom, rules, layer="Metal4")
    assert (again.above_scale, again.below_scale) == (0.5, 0.5)

    fixed_layer = replace(problem, locked={**problem.locked, "layer": "Metal4"},
                          free={k: v for k, v in problem.free.items() if k != "layer"})
    assert fixed_layer.base_route(cfg, pdk.catalog, pdk.stack).above_scale == 0.5


def test_view_table_and_graph_round_trip(tmp_path):
    from longhaul.optimize_spec import (
        GraphViewSpec,
        TableFilterSpec,
        TableViewSpec,
        ViewSpec,
    )

    base = load_problem(write(tmp_path, BASE))
    assert base.view is None
    assert "[view" not in dump_problem(base)

    view = ViewSpec(
        table=TableViewSpec(
            show="Feasible",
            column_order=("layer", "drive", "delay_late_s", "energy_cycle_j"),
            hidden_columns=("sigma_early_s", "sigma_late_s"),
            sort_column="energy_cycle_j",
            sort_order="desc",
            filters={
                "Routing layer": TableFilterSpec(kind="excluded", values=("Metal1", "Metal2")),
                "Energy (pJ)": TableFilterSpec(kind="range", lo=0.5, hi=12.5, keep_missing=True),
            },
        ),
        graph=GraphViewSpec(
            x="Area (µm²)",
            y="Energy (pJ)",
            color="Routing layer",
            size="Area (µm²)",
            symbol="Family",
            log_x=True,
            log_y=False,
        ),
    )
    with_view = replace(base, view=view)
    dumped = dump_problem(with_view)
    assert "[view.table]" in dumped
    assert '[view.table.filters."Energy (pJ)"]' in dumped
    assert "[view.graph]" in dumped
    reloaded = load_problem(write(tmp_path, dumped, "with-view.toml"))
    assert reloaded.view == view


@pytest.mark.parametrize("snippet,match", [
    ("[view]\nbogus = 1\n", "view"),
    ('[view.table]\nsort_order = "sideways"\n', r"view\.table\.sort_order"),
    ('[view.table.filters."Layer"]\nkind = "unknown"\n', r"view\.table\.filters\.Layer\.kind"),
    ("[view.graph]\nlog_x = 1\n", r"view\.graph\.log_x"),
])
def test_bad_view_table_is_refused(tmp_path, snippet, match):
    with pytest.raises(PlanError, match=match):
        load_problem(write(tmp_path, BASE + "\n" + snippet))
