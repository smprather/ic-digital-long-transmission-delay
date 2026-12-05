# tests/test_sweep_io.py
import csv
from datetime import datetime

import pytest
from helpers import fake_tech, small_plan, three_points

from longhaul.sweep_io import (
    CSV_COLUMNS,
    PointsCsv,
    changed_settings,
    new_sweep_dir,
    replay_changes,
    safe_name,
    write_sweep_toml,
)
from longhaul.sweep_spec import load_sweep


@pytest.mark.parametrize("name, safe", [
    ("drive vs length/new", "drive-vs-length-new"), ("../../etc", "etc"), ("", "sweep"),
    ("ok_name-1.2", "ok_name-1.2"), ("  ..  ", "sweep"),
])
def test_safe_name(name, safe):
    assert safe_name(name) == safe


def test_new_sweep_dirs_never_collide(tmp_path):
    now = datetime(2026, 12, 5, 12, 0, 0)
    a = new_sweep_dir(tmp_path, "x y", now)
    b = new_sweep_dir(tmp_path, "x y", now)
    assert (a.name, b.name) == ("20261205-120000-x-y", "20261205-120000-x-y-2")
    assert a.is_dir() and b.is_dir() and a.parent == tmp_path


def test_points_csv_schema_and_rows(pdk, tmp_path):
    path = tmp_path / "points.csv"
    with PointsCsv(path) as out:
        for pr in three_points(pdk):
            out.write(pr, "s1")
    rows = list(csv.DictReader(path.open()))
    assert tuple(rows[0]) == CSV_COLUMNS
    assert [r["status"] for r in rows] == ["met", "cannot_meet", "failed"]
    assert rows[0]["delay_worst_s"] != "" and rows[1]["delay_worst_s"] == ""
    assert rows[1]["best_n"] == "8" and rows[2]["error"] == "boom"
    assert rows[0]["end_load"] in ("true", "false") and rows[0]["sweep_id"] == "s1"


def test_points_csv_lists_the_probe_keys_of_a_real_solve(pdk, tmp_path):
    from dataclasses import replace

    from helpers import canned_result
    pr = three_points(pdk)[0]
    keys = ({"n": 1, "key": "k1", "cached": True}, {"n": 2, "key": "k2", "cached": False})
    pr = replace(pr, result=canned_result(pr.route, 0.5, probe_keys=keys))
    path = tmp_path / "points.csv"
    with PointsCsv(path) as out:
        out.write(pr, "s1")
    assert next(iter(csv.DictReader(path.open())))["probe_keys"] == "k1;k2"


def test_sweep_toml_records_provenance_and_round_trips(pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)
    plan = small_plan(pdk)
    path = write_sweep_toml(tmp_path, plan, tech, "s1")
    spec = load_sweep(path)
    assert spec.provenance.sweep_id == "s1" and spec.provenance.x_values == plan.x_values
    assert replay_changes(spec, tech) == []
    tech.ngspice_id = "ngspice-other"
    assert replay_changes(spec, tech) == ["ngspice_id"]


def test_changed_settings_names_added_and_removed_keys():
    assert changed_settings({"a": "1", "b": "2"}, {"a": "1", "b": "3", "c": "4"}) == ["b", "c"]
    assert changed_settings({"a": "1"}, {}) == ["a"]
