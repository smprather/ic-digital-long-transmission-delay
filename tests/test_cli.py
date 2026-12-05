import _thread
import csv
import json
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest

from conftest import CONFIG
from helpers import canned_result, fake_tech
from longhaul import outputs
from longhaul.cli import _print_summary, main
from longhaul.sweep_spec import load_sweep


@pytest.mark.slow
def test_check_lists_catalog(capsys):
    assert main(["check", "--config", str(CONFIG)]) == 0
    out = capsys.readouterr().out
    assert "PVT: SS 1.08 V 125.0 C" in out and "std buf 4 sg13cmos5l_buf_4" in out and "TopMetal1" in out


def test_unknown_set_key(capsys):
    assert main(["solve", "--config", str(CONFIG), "--set", "bogus=1"]) == 2
    assert "length_um" in capsys.readouterr().err


def test_bad_set_value_exits_2(capsys):
    assert main(["solve", "--config", str(CONFIG), "--set", "length_um=abc"]) == 2
    assert "length_um" in capsys.readouterr().err
    assert main(["solve", "--config", str(CONFIG), "--set", "end_load=maybe"]) == 2


@pytest.mark.parametrize("value", ["0", "-0.5", "nan", "inf"])
def test_bad_max_tran_exits_2_before_loading_tools(capsys, monkeypatch, value):
    monkeypatch.setenv("PATH", "/nonexistent")
    assert main(["solve", "--config", str(CONFIG), "--max-tran-ns", value]) == 2
    assert "--max-tran-ns" in capsys.readouterr().err


@pytest.mark.slow
def test_bad_route_value_exits_2(capsys):
    assert main(["solve", "--config", str(CONFIG), "--set", "length_um=-5"]) == 2
    assert capsys.readouterr().err.startswith("error:")


@pytest.mark.slow
def test_solve_json(capsys):
    assert main(["solve", "--config", str(CONFIG), "--set", "length_um=2000", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "met"


@pytest.mark.slow
def test_summary_has_the_headline_metrics(capsys):
    assert main(["solve", "--config", str(CONFIG), "--set", "length_um=2000"]) == 0
    out = capsys.readouterr().out
    for label in ("Rise delay", "Worst delay", "Worst transition", "Stages",
                  "Energy per cycle", "Energy vs ideal"):
        assert label in out


@pytest.mark.slow
def test_json_carries_every_registry_name(capsys):
    assert main(["solve", "--config", str(CONFIG), "--set", "length_um=2000", "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert set(outputs.names()) <= set(doc)


def test_summary_shows_the_polarity_fix_only_when_one_was_applied(result, capsys):
    # A buffer route, and an inverter whose smallest N was already even, carry no fix.
    _print_summary(result)
    assert "olarity" not in capsys.readouterr().out
    fixed = replace(result, polarity_fix="even", polarity_delay_even_s=3.4e-10,
                    polarity_delay_restorer_s=3.6e-10)
    _print_summary(fixed)
    out = capsys.readouterr().out
    assert "\npolarity:\n  Polarity fix: even\n  Alternative fix delay: 360 ps\n" in out


SWEEP = '''
[sweep]
name = "t"
max_points = 3
x = { param = "length_um", from = 1000.0, to = 3000.0 }
outputs = ["delay_worst_s", "n_stages"]
'''


@pytest.fixture
def fake_cli(pdk, tmp_path, monkeypatch):
    tech = fake_tech(pdk, tmp_path / "cache")
    monkeypatch.setattr("longhaul.cli.load_tech", lambda *a, **k: tech)
    calls = []

    def fake(tech, route, max_tran_ns, cancel=None, progress=None, sweep_id=None):
        calls.append(route)
        return canned_result(route, max_tran_ns, sweep_id=sweep_id)
    monkeypatch.setattr("longhaul.cli.solve", fake)
    sweep = tmp_path / "s.toml"
    sweep.write_text(SWEEP)
    return SimpleNamespace(tech=tech, calls=calls, sweep=sweep, out=tmp_path / "out")


def test_a_bad_sweep_file_exits_2_without_loading_the_tech(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr("longhaul.cli.load_tech", lambda *a, **k: pytest.fail("loaded"))
    bad = tmp_path / "s.toml"
    bad.write_text('[sweep]\nx = { param = "colour" }\n')
    assert main(["sweep", "--config", str(CONFIG), "--sweep", str(bad)]) == 2
    assert "sweep.x.param" in capsys.readouterr().err


def test_a_sweep_writes_its_files(fake_cli, capsys):
    assert main(["sweep", "--config", str(CONFIG), "--sweep", str(fake_cli.sweep),
                 "--out", str(fake_cli.out), "--html"]) == 0
    out = fake_cli.out
    assert load_sweep(out / "sweep.toml").provenance.sweep_id == "out"
    assert len(list(csv.DictReader((out / "points.csv").open()))) == 3
    assert (out / "delay_worst_s.png").exists() and (out / "n_stages.png").exists()
    assert (out / "index.html").exists()
    printed = capsys.readouterr().out
    assert "[3/3]" in printed and "points: met 3, cannot meet 0, failed 0, cancelled 0" in printed


def test_without_out_the_run_lands_in_the_cache_sweeps_dir(fake_cli):
    assert main(["sweep", "--config", str(CONFIG), "--sweep", str(fake_cli.sweep)]) == 0
    (run,) = (fake_cli.tech.cache_dir / "sweeps").iterdir()
    assert run.name.endswith("-t") and (run / "points.csv").exists()


def test_max_points_overrides_the_file(fake_cli):
    main(["sweep", "--config", str(CONFIG), "--sweep", str(fake_cli.sweep), "--max-points", "2",
          "--out", str(fake_cli.out)])
    assert [r.length_um for r in fake_cli.calls] == [1000.0, 3000.0]


def test_a_failed_point_exits_1(fake_cli, monkeypatch):
    def failing(tech, route, max_tran_ns, cancel=None, progress=None, sweep_id=None):
        return canned_result(route, max_tran_ns, status="failed")
    monkeypatch.setattr("longhaul.cli.solve", failing)
    assert main(["sweep", "--config", str(CONFIG), "--sweep", str(fake_cli.sweep),
                 "--out", str(fake_cli.out)]) == 1


def test_strict_refuses_a_replay_whose_settings_changed(fake_cli, capsys):
    main(["sweep", "--config", str(CONFIG), "--sweep", str(fake_cli.sweep), "--out", str(fake_cli.out)])
    fake_cli.tech.ngspice_id = "ngspice-other"
    replay = fake_cli.out / "sweep.toml"
    args = ["sweep", "--config", str(CONFIG), "--sweep", str(replay)]
    assert main([*args, "--strict", "--out", str(fake_cli.out.parent / "o2")]) == 2
    assert "ngspice_id" in capsys.readouterr().err
    assert main([*args, "--out", str(fake_cli.out.parent / "o3")]) == 0


def test_an_out_dir_that_holds_a_sweep_is_refused(fake_cli):
    fake_cli.out.mkdir()
    (fake_cli.out / "points.csv").write_text("x\n")
    assert main(["sweep", "--config", str(CONFIG), "--sweep", str(fake_cli.sweep),
                 "--out", str(fake_cli.out)]) == 2


def test_ctrl_c_cancels_and_keeps_the_partial_results(fake_cli, monkeypatch, capsys):
    seen = []

    def interrupting(tech, route, max_tran_ns, cancel=None, progress=None, sweep_id=None):
        seen.append(route)
        if len(seen) == 2:
            _thread.interrupt_main()
            deadline = time.monotonic() + 5
            while not cancel.cancelled and time.monotonic() < deadline:
                time.sleep(0.01)
            return canned_result(route, max_tran_ns, status="cancelled")
        return canned_result(route, max_tran_ns)
    monkeypatch.setattr("longhaul.cli.solve", interrupting)
    assert main(["sweep", "--config", str(CONFIG), "--sweep", str(fake_cli.sweep),
                 "--out", str(fake_cli.out)]) == 130
    rows = list(csv.DictReader((fake_cli.out / "points.csv").open()))
    assert [r["status"] for r in rows] == ["met", "cancelled"]
    assert (fake_cli.out / "delay_worst_s.png").exists()
    assert "cancelled after 1 of 3 points" in capsys.readouterr().out


@pytest.mark.slow
def test_cli_sweep_end_to_end(tmp_path):
    sweep = tmp_path / "s.toml"
    sweep.write_text('[sweep]\nname = "e2e"\nmax_points = 6\n'
                     'x = { param = "length_um", from = 1000.0, to = 2000.0 }\n'
                     'group_by = [{ param = "drive", values = [1, 4] }]\n'
                     '[sweep.fixed]\nmax_tran_ns = 0.5\n')
    out = tmp_path / "out"
    assert main(["sweep", "--config", str(CONFIG), "--sweep", str(sweep), "--out", str(out),
                 "--html"]) == 0
    rows = list(csv.DictReader((out / "points.csv").open()))
    assert len(rows) == 6 and {r["status"] for r in rows} == {"met"}
    for drive in ("1", "4"):
        delays = [float(r["delay_worst_s"]) for r in rows if r["drive"] == drive]
        assert delays == sorted(delays)
    assert {p.stem for p in out.glob("*.png")} == set(outputs.plottable_names())
    assert (out / "index.html").exists()


def test_out_dot_names_the_sweep_after_the_directory(fake_cli, monkeypatch):
    run = fake_cli.out
    run.mkdir()
    monkeypatch.chdir(run)
    assert main(["sweep", "--config", str(CONFIG), "--sweep", str(fake_cli.sweep),
                 "--out", "."]) == 0
    assert load_sweep(run / "sweep.toml").provenance.sweep_id == "out"
