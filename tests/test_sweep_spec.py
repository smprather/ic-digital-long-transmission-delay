# tests/test_sweep_spec.py
import tomllib
from dataclasses import replace

import pytest

from longhaul import outputs
from longhaul.errors import PlanError
from longhaul.sweep_spec import (
    Axis,
    Provenance,
    dump_sweep,
    load_sweep,
    parse_sweep,
    value_from_text,
)

EXAMPLE = '''
[sweep]
name = "drive-vs-length"
max_points = 200
x = { param = "length_um", from = 1000.0, to = 20000.0 }
group_by = [
  { param = "drive", values = [1, 4, 16] },
  { param = "layer", values = ["Metal3", "TopMetal1"] },
]
below = "one_below"
above = "one_above"
outputs = "all"

[sweep.fixed]
family = "buf"
max_tran_ns = 0.5
'''


def test_older_files_load_inactive():
    from longhaul.sides import SideRoutes

    assert parse_sweep(tomllib.loads(EXAMPLE)).sides == SideRoutes()


def test_the_active_key_is_refused_in_a_sweep_file():
    from longhaul.errors import PlanError

    doc = tomllib.loads(EXAMPLE + "\n[sides]\nactive = true\n")
    with pytest.raises(PlanError, match=r"sides\.active was removed in 0\.10\.0"):
        parse_sweep(doc)


def test_sides_round_trip_through_the_dump():
    from longhaul.sides import SideRoutes

    spec = parse_sweep(tomllib.loads(EXAMPLE))
    active = replace(spec, sides=SideRoutes(period_ns=5.0, mode="same",
                                            phase_deg=30.0, stagger=0.1))
    text = dump_sweep(active)
    assert "[sides]" in text
    assert parse_sweep(tomllib.loads(text)).sides == active.sides
    # Dumps always write the table, even for the inactive default.
    assert "[sides]" in dump_sweep(spec)


def test_inactive_study_keeps_the_settings_in_its_file():
    from longhaul.sides import SideRoutes

    entered = SideRoutes(7.0, mode="same", phase_deg=30.0, stagger=0.2)
    spec = replace(parse_sweep(tomllib.loads(EXAMPLE)), sides=entered)
    again = parse_sweep(tomllib.loads(dump_sweep(spec)))
    assert again.sides == entered  # as entered, not collapsed to the default


def test_parses_the_spec_example():
    spec = parse_sweep(tomllib.loads(EXAMPLE))
    assert (spec.name, spec.max_points) == ("drive-vs-length", 200)
    assert spec.x == Axis("length_um", start=1000.0, stop=20000.0)
    assert spec.group_by == (Axis("drive", values=(1, 4, 16)),
                             Axis("layer", values=("Metal3", "TopMetal1")))
    assert (spec.below, spec.above) == ("one_below", "one_above")
    assert spec.outputs == outputs.plottable_names()
    assert spec.fixed == {"family": "buf", "max_tran_ns": 0.5}


def test_defaults():
    spec = parse_sweep({"sweep": {"x": {"param": "drive"}}})
    assert (spec.name, spec.max_points, spec.below, spec.above, spec.group_by, spec.fixed) == (
        "sweep", 200, "one_below", "one_above", (), {})


def test_a_numeric_group_by_range_takes_five_values_by_default():
    spec = parse_sweep({"sweep": {"x": {"param": "drive"}, "group_by": [
        {"param": "length_um", "from": 1000.0, "to": 5000.0}]}})
    assert spec.group_by[0].count == 5


def test_fixed_values_take_their_field_types():
    spec = parse_sweep({"sweep": {"x": {"param": "drive"},
                                  "fixed": {"length_um": 5000, "drive": 4, "shielded": True}}})
    assert spec.fixed == {"length_um": 5000.0, "drive": 4, "shielded": True}
    assert type(spec.fixed["length_um"]) is float


def test_dump_round_trips():
    spec = parse_sweep(tomllib.loads(EXAMPLE))
    assert parse_sweep(tomllib.loads(dump_sweep(spec))) == spec
    recorded = replace(spec, provenance=Provenance(
        config="/c.toml", version="0.4.0", sweep_id="20261205-120000-x",
        settings={"pvt": "ab12", "reduce": "cd34"}, x_values=(1000.0, 2000.0),
        curves=("drive=1, layer=Metal3",), skipped=("drive=16: no such cell",)))
    assert parse_sweep(tomllib.loads(dump_sweep(recorded))) == recorded


@pytest.mark.parametrize("param, text, expected", [
    ("drive", "4", 4), ("shielded", "false", False), ("length_um", "5e3", 5000.0),
    ("layer", " Metal3 ", "Metal3"),
])
def test_value_from_text(param, text, expected):
    assert value_from_text(param, text, "k") == expected


def test_value_from_text_names_the_key():
    with pytest.raises(PlanError, match=r"^fixed\.drive"):
        value_from_text("drive", "four", "fixed.drive")


X = {"param": "drive"}


@pytest.mark.parametrize("doc, key", [
    ({"sweep": {}}, r"sweep\.x"),
    ({"sweep": {"x": {"param": "colour"}}}, r"sweep\.x\.param"),
    ({"sweep": {"x": X, "group_by": [{"param": "drive", "values": [1]}]}}, r"sweep\.group_by\[0\]\.param"),
    ({"sweep": {"x": X, "group_by": [{"param": "vth"}, {"param": "vth"}]}}, r"sweep\.group_by\[1\]\.param"),
    ({"sweep": {"x": X, "group_by": [{"param": p} for p in ("vth", "family", "layer", "end_load")]}},
     r"sweep\.group_by"),
    ({"sweep": {"x": {"param": "length_um", "from": 1.0}}}, r"sweep\.x"),
    ({"sweep": {"x": {"param": "length_um", "values": [1.0], "from": 1.0, "to": 2.0}}}, r"sweep\.x"),
    ({"sweep": {"x": {"param": "layer", "from": 1.0, "to": 2.0}}}, r"sweep\.x"),
    ({"sweep": {"x": {"param": "length_um", "from": 1.0, "to": 2.0,
                      "count": 3, "step": 0.5}}}, r"sweep\.x: give either count or step"),
    ({"sweep": {"x": X, "group_by": [{"param": "length_um", "from": 1.0, "to": 2.0, "count": 1}]}},
     r"sweep\.group_by\[0\]\.count"),
    ({"sweep": {"x": {"param": "drive", "values": ["big"]}}}, r"sweep\.x\.values"),
    ({"sweep": {"x": X, "max_points": 0}}, r"sweep\.max_points"),
    ({"sweep": {"x": X, "outputs": ["delay_base_s", "polarity_fix"]}}, r"sweep\.outputs"),
    ({"sweep": {"x": X, "fixed": {"colour": "red"}}}, r"sweep\.fixed\.colour"),
    ({"sweep": {"x": X, "fixed": {"drive": "four"}}}, r"sweep\.fixed\.drive"),
    ({"sweep": {"x": X, "unknown": 1}}, r"sweep\.unknown"),
])
def test_bad_sweep_files_name_the_key(doc, key):
    with pytest.raises(PlanError, match=key):
        parse_sweep(doc)


def test_load_sweep_names_a_file_that_is_not_toml(tmp_path):
    bad = tmp_path / "s.toml"
    bad.write_text("[sweep\n")
    with pytest.raises(PlanError, match="s.toml"):
        load_sweep(bad)


def test_empty_outputs_are_refused():
    with pytest.raises(PlanError, match="sweep.outputs.*at least one"):
        parse_sweep({"sweep": {"x": {"param": "drive", "values": [1, 4]}, "outputs": []}})


def test_a_sweep_file_naming_gap_um_still_loads():
    spec = parse_sweep({
        "sweep": {
            "x": {"param": "drive", "values": [1, 4]},
            "outputs": ["gap_um"],
        }
    })
    assert spec.outputs == ("space_um",)
    assert outputs.by_name("gap_um") is outputs.by_name("space_um")
    assert "space_um" in dump_sweep(spec)


def test_load_sweep_turns_a_non_utf8_file_into_a_plan_error(tmp_path):
    bad = tmp_path / "s.toml"
    bad.write_bytes(b'[sweep]\nname = "\xff\xfe"\n')
    with pytest.raises(PlanError, match="s.toml"):
        load_sweep(bad)


@pytest.mark.parametrize("key, value", [
    ("step", float("inf")), ("step", float("nan")),
    ("from", float("inf")), ("to", float("nan")),
])
def test_nonfinite_axis_values_are_refused(key, value):
    raw = {"param": "length_um", "from": 1000.0, "to": 2000.0,
           "step": 100.0}
    raw.pop("step", None)
    raw[key] = value
    with pytest.raises(PlanError, match=rf"sweep\.x\.{key}.*finite"):
        parse_sweep({"sweep": {"x": raw}})


def test_a_step_axis_round_trips_through_a_sweep_file():
    spec = parse_sweep({"sweep": {
        "x": {"param": "length_um", "from": 1000.0, "to": 2000.0, "step": 100.0}}})
    assert spec.x.step == 100.0 and spec.x.count is None
    again = parse_sweep(tomllib.loads(dump_sweep(spec)))
    assert again.x == spec.x


def test_shielded_and_spacing_factor_are_sweepable():
    from longhaul.sweep_spec import CATEGORICAL, NUMERIC

    assert "shielded" in CATEGORICAL and "spacing_factor" in NUMERIC
    spec = parse_sweep({"sweep": {
        "x": {"param": "shielded", "values": [False, True]},
        "group_by": [{"param": "spacing_factor", "values": [1.0, 2.0]}],
    }})
    assert spec.x.values == (False, True)
    assert spec.group_by[0].values == (1.0, 2.0)
    again = parse_sweep(tomllib.loads(dump_sweep(spec)))
    assert again.x == spec.x and again.group_by == spec.group_by
    with pytest.raises(PlanError, match=r"sweep\.x\.values.*shielded"):
        parse_sweep({"sweep": {"x": {"param": "shielded", "values": ["yes"]}}})
    assert value_from_text("shielded", "true", "fixed.shielded") is True
    assert value_from_text("shielded", "false", "fixed.shielded") is False


def test_sweep_fixed_accepts_shielded():
    spec = parse_sweep({"sweep": {
        "x": {"param": "drive", "values": [1, 2]},
        "fixed": {"shielded": True},
    }})
    assert spec.fixed == {"shielded": True}


def test_sweep_old_sides_identical_warns_once_and_dumps_symmetric(caplog):
    import logging

    text = EXAMPLE + ('\n[sides]\nperiod_ns = 5.0\n'
                      'left = { mode = "same", phase_deg = 30.0, stagger = 0.1 }\n'
                      'right = { mode = "same", phase_deg = 30.0, stagger = 0.1 }\n')
    with caplog.at_level(logging.WARNING, logger="longhaul"):
        spec = parse_sweep(tomllib.loads(text))
    warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(warnings) == 1 and "one symmetric setting" in warnings[0]
    assert spec.sides.mode == "same" and spec.sides.phase_deg == 30.0
    dumped = dump_sweep(spec)
    assert "left = " not in dumped and 'mode = "same"' in dumped
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="longhaul"):
        parse_sweep(tomllib.loads(dumped))
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_sweep_old_sides_both_shield_sets_fixed_shielded_true(caplog):
    import logging

    doc = {"sweep": {"x": {"param": "drive", "values": [1, 2]}},
           "sides": {"left": {"mode": "shield"}, "right": {"mode": "shield"}}}
    with caplog.at_level(logging.WARNING, logger="longhaul"):
        spec = parse_sweep(doc)
    assert spec.fixed["shielded"] is True
    warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(warnings) == 1 and "shielded = true" in warnings[0]
    doc_bad = {"sweep": {"x": {"param": "drive", "values": [1, 2]},
                         "fixed": {"shielded": False}},
               "sides": {"left": {"mode": "shield"}, "right": {"mode": "shield"}}}
    with pytest.raises(PlanError, match="conflicts with old \\[sides\\]"):
        parse_sweep(doc_bad)


def test_sweep_old_sides_different_and_one_sided_shield_fail():
    with pytest.raises(PlanError, match="old left and right neighbors differ"):
        parse_sweep({"sweep": {"x": {"param": "drive", "values": [1]}},
                     "sides": {"left": {"mode": "same"}, "right": {"mode": "opposite"}}})
    with pytest.raises(PlanError, match="one-sided shield"):
        parse_sweep({"sweep": {"x": {"param": "drive", "values": [1]}},
                     "sides": {"left": {"mode": "shield"}, "right": {"mode": "same"}}})


def test_predriver_is_supported_in_sweep_fixed_and_axis(pdk):
    from longhaul.sweep import full_values, plan_sweep

    spec = parse_sweep({
        "sweep": {
            "x": {"param": "predriver", "values": ["sg13cmos5l_buf_4", "sg13cmos5l_inv_2"]},
            "outputs": ["delay_late_s"],
            "fixed": {"length_um": 2000.0},
        }
    })
    assert spec.x.param == "predriver"
    assert spec.x.values == ("sg13cmos5l_buf_4", "sg13cmos5l_inv_2")
    assert "sg13cmos5l_inv_2" in full_values("predriver", pdk.cfg, pdk.catalog, pdk.stack)

    plan = plan_sweep(spec, pdk.cfg, pdk.catalog, pdk.stack, pdk.th)
    assert [pt.route.predriver for pt in plan.routes] == [
        "sg13cmos5l_buf_4", "sg13cmos5l_inv_2"]

    fixed_spec = parse_sweep({
        "sweep": {
            "x": {"param": "length_um", "values": [1000.0, 2000.0]},
            "outputs": ["delay_late_s"],
            "fixed": {"predriver": "sg13cmos5l_inv_2"},
        }
    })
    fixed_plan = plan_sweep(fixed_spec, pdk.cfg, pdk.catalog, pdk.stack, pdk.th)
    assert all(pt.route.predriver == "sg13cmos5l_inv_2" for pt in fixed_plan.routes)
