from dataclasses import replace
from typing import Any

import pytest
from helpers import fake_tech

from longhaul.catalog import Catalog
from longhaul.errors import PlanError, RouteError
from longhaul.model import default_route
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
budget_sims = 20

[objective]
delay = 1.0

[lock]
length_um = 5000.0
max_tran_ns = 0.5
spacing_factor = 1.0
ground_plane = "one_below"
over_layer = "one_above"
family = "buf"
end_load = true
supply_pin_ohms = 50.0
cap_multiplier = 1.1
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


def test_problem_candidates_carry_the_sides(pdk, tmp_path):
    from longhaul.sides import Aggressor, SideRoutes

    tech = fake_tech(pdk, tmp_path)
    text = BASE + '\n[sides]\nactive = true\nperiod_ns = 5.0\n' \
        'left = { mode = "same", phase_deg = 30.0, stagger = 0.1 }\n'
    problem = load_problem(write(tmp_path, text))
    check_problem(problem, tech)
    base = problem.base_route(tech.cfg, tech.catalog, tech.stack)
    assert problem.sides == SideRoutes(active=True, period_ns=5.0,
                                       left=Aggressor("same", 30.0, 0.1))
    assert base.sides == problem.sides.effective()


def test_inactive_study_keeps_the_settings_in_its_file(tmp_path):
    from longhaul.sides import Aggressor, SideRoutes

    entered = SideRoutes(False, 7.0, Aggressor("same", 30.0, 0.2))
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


def test_the_plane_and_over_rules_follow_the_layer(pdk):
    stack = pdk.stack
    names = stack.names()
    route = replace(default_route(pdk.cfg, pdk.catalog, stack), layer=names[2],
                    ground_plane="one_below", over_layer="top")
    resolved = resolve_rules(route, stack)
    assert resolved.ground_plane == names[1]
    # "top" is the topmost routing layer, not the next one up.
    assert resolved.over_layer == names[-1]
    assert resolve_rules(replace(route, layer=names[0]), stack).ground_plane == "FOX"
    assert resolve_rules(replace(route, layer=names[-1]), stack).over_layer == "none"
    assert resolve_rules(replace(route, ground_plane="two_below"), stack).ground_plane \
        == names[0]
    assert resolve_rules(replace(route, over_layer="two_above"), stack).over_layer \
        == names[4]


def test_the_rules_clip_at_both_ends_of_the_stack(pdk):
    stack = pdk.stack
    names = stack.names()
    base = replace(default_route(pdk.cfg, pdk.catalog, stack), layer=names[0])
    # Anything below Metal1 is the substrate; anything above the top is open.
    for rule in ("two_below", "three_below", "four_below"):
        assert resolve_rules(replace(base, ground_plane=rule), stack).ground_plane == "FOX"
    top = replace(base, layer=names[-1])
    for rule in ("one_above", "two_above", "three_above", "four_above"):
        assert resolve_rules(replace(top, over_layer=rule), stack).over_layer == "none"
    # And every resolved value is a legal RouteInputs value for that layer.
    from longhaul.model import validate_route
    for layer in names:
        for plane in ("one_below", "two_below", "three_below", "fox"):
            for over in ("one_above", "two_above", "top", "none"):
                route = resolve_rules(replace(base, layer=layer, ground_plane=plane,
                                              over_layer=over), stack)
                validate_route(pdk.cfg, pdk.catalog, stack, route)


# --- Task 3: one parser and one reference-limit rule ---------------------------


def test_the_shared_parser_agrees_with_the_cli():
    from longhaul import cli
    from longhaul.errors import RouteError

    for key, text in (("length_um", "3000"), ("length_um", "1e3"),
                      ("width_factor", "1.5"), ("spacing_factor", "2"),
                      ("drive", "4"), ("via_cuts", "2"), ("end_load", "true"),
                      ("end_load", "0"), ("layer", "Metal4"), ("vth", "std")):
        assert parse_value(key, text) == cli._parse_sets([f"{key}={text}"])[key], key
    for key, text in (("drive", "x"), ("end_load", "maybe"), ("length_um", "abc")):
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


def test_a_plane_only_some_free_layers_can_serve_is_not_a_problem_error(pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)
    # Metal2 is a real layer, so it is a valid lock; it is only unusable as an
    # over layer for the default Metal4 route, which the free layer can avoid.
    text = BASE.replace('over_layer = "one_above"', 'over_layer = "Metal2"')
    check_problem(load_problem(write(tmp_path, text, "plane.toml")), tech)
    # With the layer locked too, nothing can avoid it: that is a real problem.
    locked = text.replace('layer = "all"\n', "").replace(
        "max_tran_ns = 0.5\n", 'max_tran_ns = 0.5\nlayer = "Metal4"\n')
    with pytest.raises(RouteError, match="over_layer"):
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


def test_relative_planes_accept_one_step_and_top(pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)
    check_problem(load_problem(write(tmp_path, BASE)), tech)  # one_below / one_above
    with pytest.raises(PlanError, match="ground_plane"):
        check_problem(load_problem(write(
            tmp_path, BASE.replace('ground_plane = "one_below"',
                                   'ground_plane = "two_below"'))), tech)
    with pytest.raises(PlanError, match="over_layer"):
        check_problem(load_problem(write(
            tmp_path, BASE.replace('over_layer = "one_above"',
                                   'over_layer = "two_above"'))), tech)
    # `top` is the documented explicit rule: it resolves to the stack's top
    # layer (or none when the candidate already is that layer).
    top = load_problem(write(tmp_path, BASE.replace(
        'over_layer = "one_above"', 'over_layer = "top"')))
    check_problem(top, tech)
    assert top.locked["over_layer"] == "top"
    dumped = write(tmp_path, dump_problem(top), "top.toml")
    assert load_problem(dumped).locked["over_layer"] == "top"


def test_inherited_rules_survive_until_the_candidate_layer_is_known(pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)
    # No explicit plane locks: the config's raw rules are inherited.
    text = BASE.replace('ground_plane = "one_below"\n', "").replace(
        'over_layer = "one_above"\n', "")
    problem = load_problem(write(tmp_path, text))
    assert problem.rules(tech.cfg) == {
        "ground_plane": tech.cfg.ground_plane,
        "over_layer": tech.cfg.over_layer}
    base = problem.base_route(tech.cfg, tech.catalog, tech.stack)
    assert (base.layer, base.over_layer) == ("Metal4", "TopMetal1")
    # The concrete ground plane still bounds the searchable layers, while the
    # "top" over rule itself bounds nothing: every layer has a valid over layer.
    assert problem.grid(tech, "layer").values == ("Metal4", "TopMetal1")


def test_a_backend_without_plane_support_refuses_top(pdk, tmp_path):
    from longhaul.wire_rc import AnalyticalWireRCBackend

    tech = fake_tech(pdk, tmp_path)
    tech.wire_rc_backend = AnalyticalWireRCBackend()
    problem = load_problem(write(tmp_path, BASE.replace(
        'ground_plane = "one_below"', 'ground_plane = "FOX"').replace(
        'over_layer = "one_above"', 'over_layer = "top"')))
    with pytest.raises(PlanError, match=r"over_layer.*models no planes"):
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


def test_a_concrete_plane_bounds_the_layer_grid(pdk, tmp_path):
    from longhaul.optimize_spec import Problem

    tech = fake_tech(pdk, tmp_path)
    names = tech.stack.names()
    base: dict[str, Any] = dict(name="t", free={"layer": "all"}, weights={"delay": 1.0},
                                max_tran_ns=0.5)
    concrete = Problem(locked={"ground_plane": names[1], "over_layer": names[3]},
                       **base)
    assert concrete.grid(tech, "layer").values == names[2:3]
    # A relative plane follows the layer, so it bounds nothing; nor do FOX/none.
    relative = Problem(locked={"ground_plane": "one_below", "over_layer": "one_above"},
                       **base)
    assert relative.grid(tech, "layer").values == names
    unbounded = Problem(locked={"ground_plane": "FOX", "over_layer": "none"}, **base)
    assert unbounded.grid(tech, "layer").values == names
    # A plane above every layer leaves nothing to search.
    empty = Problem(locked={"ground_plane": names[-1], "over_layer": "none"}, **base)
    with pytest.raises(PlanError, match="no layer between"):
        empty.grid(tech, "layer")


def test_the_window_weight_round_trips(pdk, tmp_path):
    text = BASE.replace("[objective]\ndelay = 1.0\n",
                        "[objective]\ndelay = 1.0\nwindow = 0.5\n")
    problem = load_problem(write(tmp_path, text))
    assert problem.weights == {"delay": 1.0, "window": 0.5, "energy": 0.0, "area": 0.0}
    again = load_problem(write(tmp_path, dump_problem(problem), "window-again.toml"))
    assert again.weights == problem.weights


def test_spacing_is_always_locked(tmp_path):
    text = BASE.replace("[free]\n", "[free]\nspacing_factor = [1, 2]\n")
    with pytest.raises(PlanError, match="spacing is always locked"):
        load_problem(write(tmp_path, text))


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
