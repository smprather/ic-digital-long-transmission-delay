from dataclasses import replace

import pytest
from helpers import fake_tech

from longhaul.errors import PlanError
from longhaul.model import default_route
from longhaul.optimize_spec import (
    KnobRange,
    check_problem,
    dump_problem,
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
over_layer = "top"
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


def test_an_off_grid_lock_is_refused_with_its_key(pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)
    problem = load_problem(write(tmp_path, BASE))
    broken = replace(problem, locked={**problem.locked, "width_factor": 1.3})
    with pytest.raises(PlanError, match=r"lock\.width_factor"):
        check_problem(broken, tech)


def test_a_knob_in_both_lock_and_free_is_refused(tmp_path):
    text = BASE.replace('family = "buf"', 'family = "buf"\nlayer = "Metal2"')
    with pytest.raises(PlanError, match="layer is in both lock and free"):
        load_problem(write(tmp_path, text))


def test_all_zero_weights_are_refused(tmp_path):
    text = BASE.replace("delay = 1.0", "delay = 0.0")
    with pytest.raises(PlanError, match="not all 0"):
        load_problem(write(tmp_path, text))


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


def test_round_trip_writes_a_runnable_file(pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)
    problem = load_problem(write(tmp_path, BASE))
    again = load_problem(write(tmp_path, dump_problem(problem), "again.toml"))
    assert again.locked == problem.locked and again.free == problem.free
    assert again.weights == problem.weights and again.caps == problem.caps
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
