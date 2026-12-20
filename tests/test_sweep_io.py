# tests/test_sweep_io.py
import csv
from datetime import datetime

import pytest
from helpers import fake_tech, small_plan, three_points

from longhaul.sweep_io import (
    CSV_COLUMNS,
    PointsCsv,
    changed_settings,
    lacks_fingerprint,
    new_sweep_dir,
    provenance_settings,
    replay_changes,
    replay_report,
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


def test_sweep_provenance_uses_and_replays_its_fixed_sigma(pdk, tmp_path):
    from dataclasses import replace

    tech = fake_tech(pdk, tmp_path)
    plan = small_plan(pdk)
    planned = replace(plan, spec=replace(plan.spec, fixed={**plan.spec.fixed, "sigma": 4.0}))
    spec = load_sweep(write_sweep_toml(tmp_path, planned, tech, "local"))
    assert spec.provenance.settings["variation_sigma"] == "4"
    assert replay_changes(spec, tech) == []


def test_sweep_unicode_name_round_trips(pdk, tmp_path):
    from longhaul.sweep import plan_sweep
    from longhaul.sweep_spec import dump_sweep, parse_sweep

    name = 'Rocket 🚀 "quoted" \\path\x7f'
    spec = parse_sweep({"sweep": {
        "name": name, "max_points": 3,
        "x": {"param": "length_um", "from": 1000.0, "to": 2000.0, "count": 3}}})
    saved = tmp_path / "saved.toml"
    saved.write_text(dump_sweep(spec))
    assert load_sweep(saved).name == name

    tech = fake_tech(pdk, tmp_path)
    plan = plan_sweep(spec, pdk.cfg, pdk.catalog, pdk.stack, pdk.th)
    run = tmp_path / "run"
    run.mkdir()
    recorded = write_sweep_toml(run, plan, tech, "unicode")
    loaded = load_sweep(recorded)
    assert loaded.name == name
    assert loaded.provenance.sweep_id == "unicode"
    text = recorded.read_text()
    assert "🚀" in text and "\\ud83d" not in text.lower()


def test_changed_settings_names_added_and_removed_keys():
    assert changed_settings({"a": "1", "b": "2"}, {"a": "1", "b": "3", "c": "4"}) == ["b", "c"]
    assert changed_settings({"a": "1"}, {}) == ["a"]


# --- Task 5: a versioned run fingerprint beside the probe identity ------------


def test_provenance_records_a_run_fingerprint(pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)
    recorded = provenance_settings(tech)
    assert recorded["run_fingerprint"] and len(recorded["run_fingerprint"]) == 64
    assert "files_sha256" in recorded and "ngspice_id" in recorded
    plan = small_plan(pdk)
    spec = load_sweep(write_sweep_toml(tmp_path, plan, tech, "s1"))
    assert spec.provenance.settings["run_fingerprint"] == recorded["run_fingerprint"]


def test_a_stage_scan_change_breaks_replay_and_keeps_the_probe_key(pdk, tmp_path):
    from dataclasses import replace

    from helpers import route as make_route
    from longhaul.cache import probe_key

    tech = fake_tech(pdk, tmp_path)
    spec = load_sweep(write_sweep_toml(tmp_path, small_plan(pdk), tech, "s1"))
    assert replay_changes(spec, tech) == []
    r = make_route(pdk)
    key = probe_key(tech, r, 3)
    tech.cfg = replace(pdk.cfg, max_stages=32)
    assert replay_changes(spec, tech) == ["run_fingerprint"]
    # The probe identity follows the decks, which never named the scan bound.
    assert probe_key(tech, r, 3) == key


def test_a_study_without_a_fingerprint_is_reported_and_still_imports(pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)
    path = write_sweep_toml(tmp_path, small_plan(pdk), tech, "s1")
    kept = [line for line in path.read_text().splitlines()
            if not line.startswith('"run_fingerprint"')]
    path.write_text("\n".join(kept) + "\n")
    spec = load_sweep(path)
    assert lacks_fingerprint(spec.provenance.settings)
    changed, pre_fingerprint = replay_report(spec.provenance.settings, tech)
    assert changed == [] and pre_fingerprint
    assert replay_changes(spec, tech) == []


# --- Task 11: an export carries the run's own recorded files --------------------


def test_copy_run_files_takes_the_recorded_inputs_and_points(pdk, tmp_path):
    from longhaul.sweep_io import copy_run_files

    tech = fake_tech(pdk, tmp_path)
    run = new_sweep_dir(tmp_path / "sweeps", "demo")
    write_sweep_toml(run, small_plan(pdk), tech, run.name)
    (run / "points.csv").write_text("sweep_id\n")
    out = tmp_path / "export"
    out.mkdir()
    assert sorted(p.name for p in copy_run_files(run, out)) == ["points.csv", "sweep.toml"]
    assert load_sweep(out / "sweep.toml").provenance.sweep_id == run.name


def test_copy_run_files_leaves_out_what_the_run_never_wrote(pdk, tmp_path):
    from longhaul.sweep_io import copy_run_files

    run = new_sweep_dir(tmp_path / "sweeps", "demo")
    out = tmp_path / "export"
    out.mkdir()
    assert copy_run_files(run, out) == []


def test_a_variation_sigma_change_breaks_replay_and_keeps_the_probe_key(pdk, tmp_path):
    from dataclasses import replace

    from helpers import canned_result
    from helpers import route as make_route
    from longhaul.cache import probe_key

    tech = fake_tech(pdk, tmp_path)
    path = write_sweep_toml(tmp_path, small_plan(pdk), tech, "s1", sigma=2.0)
    spec = load_sweep(path)
    assert spec.provenance.settings["variation_sigma"] == "2"
    # Recording at sigma=2 differs from the default config sigma=3.
    assert replay_changes(spec, tech) == ["run_fingerprint", "variation_sigma"]

    r = make_route(pdk)
    key = probe_key(tech, r, 3)
    tech.cfg = replace(pdk.cfg, variation_sigma=2.0)
    assert replay_changes(spec, tech) == []
    assert probe_key(tech, r, 3) == key

    pr = replace(three_points(pdk)[0],
                 result=replace(canned_result(r, 0.5), sigma_multiplier=2.0))
    csv_path = tmp_path / "points.csv"
    with PointsCsv(csv_path) as out:
        out.write(pr, "s1")
    assert next(csv.DictReader(csv_path.open()))["sigma_multiplier"] == "2.0"


def test_points_csv_lists_signal_pitch_and_shielded(pdk, tmp_path):
    from dataclasses import replace

    from helpers import canned_result
    from helpers import route as make_route

    from longhaul.model import track_geometry
    from longhaul.sweep import Point, PointResult

    assert "um_per_bit" in CSV_COLUMNS and "shielded" in CSV_COLUMNS
    r = make_route(pdk, shielded=True)
    result = replace(canned_result(r, 0.5),
                     geometry=track_geometry(pdk.stack, r))
    point = PointResult(r, Point(0.5, 1000.0, ()), result)
    path = tmp_path / "points.csv"
    with PointsCsv(path) as out:
        out.write(point, "sweep-id")
    row = next(csv.DictReader(path.open()))
    assert row["shielded"] == "true"
    assert float(row["um_per_bit"]) == pytest.approx(
        track_geometry(pdk.stack, r).um_per_bit)
