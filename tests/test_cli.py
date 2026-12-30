import _thread
import csv
import dataclasses
import json
import sys
import time
import tomllib
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import CONFIG
from helpers import canned_result, fake_tech

from longhaul import outputs
from longhaul.cli import _print_summary, main
from longhaul.config import LsfSettings
from longhaul.deck import Deck
from longhaul.errors import ConfigError, SimulationFailed
from longhaul.ngspice import ngspice_identity, run_deck
from longhaul.sweep_spec import load_sweep


def enable_lsf(tech, tmp_path, enabled=True, *, pilot_idle_min: float | None = None):
    """Give a test tech an [execution.lsf] table without touching the PDK config."""
    settings = LsfSettings(
        enabled=enabled, queue="example-batch", project=None,
        max_jobs=2, memory_mb=64, timeout_s=10.0)
    if pilot_idle_min is not None:
        settings = replace(settings, pilot_idle_min=pilot_idle_min)
    tech.cfg = replace(tech.cfg, execution_lsf=settings)
    return tech


@pytest.mark.slow
def test_check_lists_catalog(capsys):
    assert main(["check", "--config", str(CONFIG)]) == 0
    out = capsys.readouterr().out
    assert "PVT: SS 1.08 V 125.0 C" in out and "std buf 4 sg13cmos5l_buf_4" in out and "TopMetal1" in out
    assert "Wire RC: magic" in out and "ngspice" in out and "magicrc" in out
    assert "bsub command:" not in out


def test_check_prints_sample_bsub_when_lsf_enabled(pdk, tmp_path, monkeypatch, capsys):
    import shlex

    from longhaul.doctor import JOB_NAME_PLACEHOLDER
    from longhaul.lsf import job_spec, submit_argv

    tech = enable_lsf(fake_tech(pdk, tmp_path), tmp_path, enabled=True)
    tech.farm_dir = tmp_path / "run" / "farm"
    monkeypatch.setattr("longhaul.cli._load", lambda *_a, **_kw: tech)

    assert main(["check", "--config", str(CONFIG)]) == 0
    out = capsys.readouterr().out
    shown = job_spec(
        tech.cfg.execution_lsf, name=JOB_NAME_PLACEHOLDER,
        command=("/bin/sh", "<job script>"),
        directory=tech.farm_dir / JOB_NAME_PLACEHOLDER,
        timeout_s=tech.cfg.execution_lsf.timeout_s,
    )
    assert f"bsub command: {shlex.join(submit_argv(shown))}" in out
    assert "lsf pilots: 2 slot(s), idle exit after pilot_idle_min = 10 min" in out


def test_check_omits_sample_bsub_when_lsf_disabled(pdk, tmp_path, monkeypatch, capsys):
    tech = enable_lsf(fake_tech(pdk, tmp_path), tmp_path, enabled=False)
    monkeypatch.setattr("longhaul.cli._load", lambda *_a, **_kw: tech)

    assert main(["check", "--config", str(CONFIG)]) == 0
    assert "bsub command:" not in capsys.readouterr().out


@pytest.mark.parametrize("command", ["solve", "gui"])
def test_the_removed_fast_seed_flag_is_unknown(command, capsys):
    with pytest.raises(SystemExit) as caught:
        main([command, "--config", "config.toml", "--fast-seed"])
    assert caught.value.code == 2
    assert "--fast-seed" in capsys.readouterr().err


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
def test_solve_set_vdd_boost_keeps_json_valid_without_extrapolation_warning(
        capsys, tmp_path):
    code = main(["solve", "--config", str(_fast_config(tmp_path)),
                 "--set", "length_um=2000", "--set", "vdd_boost_pct=6", "--json"])
    assert code == 0
    captured = capsys.readouterr()
    doc = json.loads(captured.out)  # stdout is still one JSON document
    assert doc["route"]["vdd_boost_pct"] == 6.0
    assert doc["vdd_v"] == pytest.approx(1.08 * 1.06, rel=1e-9)
    assert "extrapolat" not in captured.err.lower()
    assert "warning:" not in captured.err.lower()


@pytest.mark.slow
def test_solve_set_vdd_boost_out_of_range_fails(capsys, tmp_path):
    code = main(["solve", "--config", str(_fast_config(tmp_path)),
                 "--set", "length_um=2000", "--set", "vdd_boost_pct=50"])
    assert code == 2
    err = capsys.readouterr().err
    assert "vdd_boost_pct" in err and "lies outside" in err
    assert "extrapolat" not in err.lower()


@pytest.mark.slow
def test_solve_reports_the_cuts_chosen_for_an_implicit_default(capsys):
    args = ["solve", "--config", str(CONFIG), "--set", "length_um=50",
            "--set", "width_factor=10", "--json"]
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out)["route"]["via_cuts"] == 2
    assert main([*args, "--set", "via_cuts=1"]) == 2
    assert "via_cuts: 1 is below the 2 needed" in capsys.readouterr().err


def _canned_comparison(route, max_tran_ns):
    from longhaul.accurate import AccurateComparison

    current = canned_result(route, max_tran_ns, n_stages=5)
    accurate = canned_result(route, max_tran_ns, n_stages=5)
    accurate = replace(accurate, probe=replace(accurate.probe,
                                               delay_rise_s=accurate.probe.delay_rise_s * 1.1))
    return AccurateComparison(current, accurate, None,
                              {"algorithm": "ideal-cell", "mesh": "auto",
                               "min_mesh_pieces": 0},
                              {"algorithm": "none", "mesh": "auto",
                               "min_mesh_pieces": 10})


def _stub_accurate(monkeypatch, seen):
    def accurate_solve(tech, route, max_tran_ns, cancel=None, sigma=None,
                       progress=None):
        seen.append(route.length_um)
        return _canned_comparison(route, max_tran_ns)

    monkeypatch.setattr("longhaul.cli.accurate_solve", accurate_solve)


@pytest.mark.usefixtures("fake_tool_identities")
def test_solve_accurate_prints_comparison(capsys, monkeypatch, tmp_path):
    seen = []
    _stub_accurate(monkeypatch, seen)
    code = main(["solve", "--config", str(CONFIG), "--root", str(tmp_path),
                 "--set", "length_um=2000", "--accurate"])
    assert code == 0 and seen == [2000.0]
    out = capsys.readouterr().out
    assert ("Current: ideal-cell, mesh auto · Accurate: none, mesh auto "
            "(>= 10 pieces/stage)") in out
    assert "Δ abs" in out and "Rise delay" in out and "+10.0%" in out


@pytest.mark.usefixtures("fake_tool_identities")
def test_solve_accurate_json(capsys, monkeypatch, tmp_path):
    _stub_accurate(monkeypatch, [])
    code = main(["solve", "--config", str(CONFIG), "--root", str(tmp_path),
                 "--set", "length_um=2000", "--accurate", "--json"])
    assert code == 0
    captured = capsys.readouterr()
    doc = json.loads(captured.out)  # stdout is one JSON document; the table is on stderr
    assert doc["settings"]["accurate"]["algorithm"] == "none"
    assert any(row["name"] == "delay_rise_s" for row in doc["rows"])
    assert "Δ abs" in captured.err


def _fast_config(tmp_path: Path, *, local_max_jobs: int | None = None) -> Path:
    # Two mesh pieces per stage: these tests check CLI plumbing (labels,
    # registry, sweep files), not wire accuracy, and two pieces per stage is
    # far fewer mesh nodes; the presence/status/sorted-order assertions survive.
    text = CONFIG.read_text().replace('mesh = "auto"', "mesh = 10000.0", 1)
    assert "mesh = 10000.0" in text
    if local_max_jobs is not None:
        execution = "[execution]\nabort_on_failure = false"
        assert execution in text
        text = text.replace(
            execution, f"{execution}\nlocal_max_jobs = {local_max_jobs}", 1)
    # The demo config's asset paths are relative to its own directory.
    for name in ("ihp-sg13cmos5l", "bin"):
        link = tmp_path / name
        if not link.exists():
            link.symlink_to(CONFIG.parent / name, target_is_directory=True)
    path = tmp_path / "demo-fast.toml"
    path.write_text(text)
    return path


@pytest.mark.slow
def test_summary_has_the_headline_metrics(capsys, tmp_path):
    assert main(["solve", "--config", str(_fast_config(tmp_path)),
                 "--set", "length_um=2000"]) == 0
    out = capsys.readouterr().out
    for label in ("Rise delay", "Worst nominal delay", "Late variation delay / length",
                  "Worst transition", "Stages",
                  "Energy / cycle, incl. leakage", "Energy vs ideal"):
        assert label in out


@pytest.mark.slow
def test_json_carries_every_registry_name(capsys, tmp_path):
    assert main(["solve", "--config", str(_fast_config(tmp_path)),
                 "--set", "length_um=2000", "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert set(outputs.names()) <= set(doc)


def test_set_sides_names_the_solve_file():
    from longhaul.cli import _parse_sets
    from longhaul.errors import RouteError

    with pytest.raises(RouteError, match="sides cannot be set with --set; neighbor "
                                         "settings come from a solve, sweep or "
                                         "optimize file"):
        _parse_sets(["sides=x"])


SOLVE_FILE = '''
[solve]
length_um = 1234.0
layer = "Metal3"
max_tran_ns = 0.4
sigma = 2.5

[sides]
period_ns = 5.0
mode = "same"
phase_deg = 0.0
stagger = 0.0
'''


@pytest.fixture
def fake_solve_cli(pdk, tmp_path, monkeypatch):
    from helpers import fake_tech

    tech = fake_tech(pdk, tmp_path / "cache")
    monkeypatch.setattr("longhaul.cli.load_tech", lambda *a, **k: tech)
    calls = []

    def fake(tech_, route_, max_tran_ns, cancel=None, progress=None, sweep_id=None,
             sigma=None):
        calls.append((route_, max_tran_ns, sigma))
        return canned_result(route_, max_tran_ns, sweep_id=sweep_id)

    monkeypatch.setattr("longhaul.cli.solve", fake)
    solve_file = tmp_path / "solve.toml"
    solve_file.write_text(SOLVE_FILE)
    return SimpleNamespace(tech=tech, calls=calls, solve_file=solve_file)


def test_cli_solve_reads_a_solve_file(fake_solve_cli):
    assert main(["solve", "--config", str(CONFIG), "--solve",
                 str(fake_solve_cli.solve_file)]) == 0
    assert len(fake_solve_cli.calls) == 1
    route_, max_tran_ns, sigma = fake_solve_cli.calls[0]
    assert route_.layer == "Metal3"
    assert route_.sides.period_ns == 5.0 and route_.sides.left.mode == "same"
    assert max_tran_ns == 0.4
    assert sigma == 2.5


@pytest.mark.parametrize("json_mode", [False, True], ids=["text", "json"])
def test_cli_solve_says_what_it_is_doing_while_it_runs(
        fake_solve_cli, monkeypatch, capsys, json_mode):
    """A long solve is not silent: the log path comes first, then progress on stderr."""
    printed_before = []

    def fake(tech_, route_, max_tran_ns, cancel=None, progress=None, sweep_id=None,
             sigma=None):
        printed_before.append(capsys.readouterr())
        assert progress is not None
        progress("simulating N=1..4")
        return canned_result(route_, max_tran_ns, sweep_id=sweep_id)

    monkeypatch.setattr("longhaul.cli.solve", fake)
    argv = ["solve", "--config", str(CONFIG)] + (["--json"] if json_mode else [])
    assert main(argv) == 0
    before, = printed_before
    assert "log: " in (before.err if json_mode else before.out)
    out, err = capsys.readouterr()
    assert "simulating N=1..4\n" in err
    assert "simulating" not in out
    if json_mode:
        json.loads(out)


def test_cli_summary_does_not_claim_a_search_that_never_ran(
        fake_solve_cli, monkeypatch, capsys):
    why = "no stage count can meet 0.001 ns: one stage with 78 um of wire already takes 0.14 ns"

    def fake(tech_, route_, max_tran_ns, cancel=None, progress=None, sweep_id=None,
             sigma=None):
        from longhaul.solve import FastSeedEvaluation

        unsearched = FastSeedEvaluation(
            seed_n=None, coarse_probes=1, fallback=None, configured_met=None,
            configured_min_n=None, decision="below_one_stage")
        result = canned_result(route_, max_tran_ns, status="cannot_meet")
        return dataclasses.replace(result, best_n=None, warnings=(why,),
                                   fast_seed=unsearched)

    monkeypatch.setattr("longhaul.cli.solve", fake)
    assert main(["solve", "--config", str(CONFIG)]) == 0
    out = capsys.readouterr().out
    assert f"warning: {why}\n" in out
    assert "best: not searched\n" in out


def test_cli_set_overrides_the_solve_file(fake_solve_cli):
    assert main(["solve", "--config", str(CONFIG), "--solve",
                 str(fake_solve_cli.solve_file),
                 "--set", "length_um=4321", "--max-tran-ns", "0.9"]) == 0
    route_, max_tran_ns, _sigma = fake_solve_cli.calls[0]
    assert route_.length_um == 4321.0
    assert max_tran_ns == 0.9


def test_cli_unshielding_uses_the_files_switching_settings(fake_solve_cli):
    study = fake_solve_cli.solve_file
    for flag in ("true", "false"):
        study.write_text(f"""[solve]
shielded = {flag}
[sides]
period_ns = 5.0
mode = "same"
phase_deg = 15.0
stagger = 0.25
""")
        assert main(["solve", "--config", str(CONFIG), "--solve", str(study),
                     "--set", "shielded=false"]) == 0
    overridden, direct = (call[0] for call in fake_solve_cli.calls)
    assert overridden == direct
    assert not overridden.shielded
    sides = overridden.sides
    assert (sides.mode, sides.phase_deg, sides.stagger) == ("same", 15, 0.25)


def _rule_cfg(tech, layer="Metal2"):
    """The fake tech's config with relative plane rules on `layer`."""
    tech.cfg = replace(tech.cfg, layer=layer, below_layer="one_below",
                       above_layer="one_above")


def test_cli_solve_file_layer_resolves_the_config_plane_rules(fake_solve_cli, tmp_path):
    _rule_cfg(fake_solve_cli.tech)
    solve = tmp_path / "layer.toml"
    solve.write_text('[solve]\nlayer = "Metal3"\n')
    assert main(["solve", "--config", str(CONFIG), "--solve", str(solve)]) == 0
    route_, _max_tran, _sigma = fake_solve_cli.calls[0]
    assert (route_.layer, route_.below_layer, route_.above_layer) == ("Metal3", "Metal2", "Metal4")


def test_cli_solve_file_explicit_plane_is_not_re_resolved(fake_solve_cli, tmp_path):
    _rule_cfg(fake_solve_cli.tech)
    solve = tmp_path / "layer.toml"
    solve.write_text('[solve]\nlayer = "Metal3"\nbelow_layer = "FOX"\n')
    assert main(["solve", "--config", str(CONFIG), "--solve", str(solve)]) == 0
    route_, _max_tran, _sigma = fake_solve_cli.calls[0]
    assert (route_.below_layer, route_.above_layer) == ("FOX", "Metal4")


def test_cli_set_layer_and_relative_above_resolve_together(fake_solve_cli):
    _rule_cfg(fake_solve_cli.tech)
    assert main(["solve", "--config", str(CONFIG),
                 "--set", "layer=Metal3", "--set", "above_layer=one_above"]) == 0
    route_, _max_tran, _sigma = fake_solve_cli.calls[0]
    assert (route_.layer, route_.below_layer, route_.above_layer) == ("Metal3", "Metal2", "Metal4")


def test_cli_refuses_a_bad_solve_file_before_loading_the_tech(monkeypatch, tmp_path,
                                                              capsys):
    monkeypatch.setattr("longhaul.cli.load_tech",
                        lambda *a, **k: pytest.fail("loaded the tech"))
    bad = tmp_path / "solve.toml"
    bad.write_text('[solve]\ndrive = "x"\n')
    assert main(["solve", "--config", str(CONFIG), "--solve", str(bad)]) == 2
    assert "solve.drive" in capsys.readouterr().err


def test_summary_prints_the_geometry_for_met_and_cannot_meet(result, pdk, capsys):
    from longhaul.model import track_geometry

    geometry = track_geometry(pdk.stack, result.route)
    block = ("geometry:\n  Requested space: 0.210 um\n  Actual space: 0.280 um\n"
             "  Signal pitch: 0.480 um/bit\n  Tracks / bit: 1\n  Track pitch: 0.480 um\n")
    _print_summary(replace(result, geometry=geometry))
    assert block in capsys.readouterr().out
    unmet = replace(result, geometry=geometry, status="cannot_meet", probe=None,
                    n_stages=None)
    _print_summary(unmet)
    assert block in capsys.readouterr().out


def test_summary_shows_the_polarity_fix_only_when_one_was_applied(result, capsys):
    # A buffer route, and an inverter whose smallest N was already even, carry no fix.
    _print_summary(result)
    assert "olarity" not in capsys.readouterr().out
    fixed = replace(result, polarity_fix="even", polarity_delay_even_s=3.4e-10,
                    polarity_delay_restorer_s=3.6e-10)
    _print_summary(fixed)
    out = capsys.readouterr().out
    assert "\nPolarity:\n  Polarity fix: even\n  Alternative fix delay: 360 ps\n" in out


SWEEP = '''
[sweep]
name = "t"
max_points = 3
x = { param = "length_um", from = 1000.0, to = 3000.0 }
outputs = ["delay_base_s", "n_stages"]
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


@pytest.mark.parametrize("missing,flags", [("matplotlib", []), ("plotly", ["--html"])])
def test_sweep_requires_the_plotting_packages_before_loading_tools(
        monkeypatch, tmp_path, capsys, missing, flags):
    monkeypatch.setitem(sys.modules, missing, None)
    monkeypatch.setattr("longhaul.cli.load_tech", lambda *a, **k: pytest.fail("loaded tools"))
    sweep = tmp_path / "sweep.toml"
    sweep.write_text(SWEEP)
    out = tmp_path / "out"
    assert main(["sweep", "--config", str(CONFIG), "--sweep", str(sweep),
                 "--out", str(out), *flags]) == 2
    err = capsys.readouterr().err
    assert missing in err and "longhaul[plots]" in err
    assert not out.exists()


def test_an_unwritable_root_exits_2_without_a_traceback(tmp_path, capsys):
    from longhaul.run_dir import RunPaths, current_run_paths, set_run_paths

    previous = RunPaths(root=tmp_path / "previous", run_id="previous-run")
    set_run_paths(previous)
    root_file = tmp_path / "root-is-a-file"
    root_file.write_text("x")
    try:
        code = main(["check", "--config", str(CONFIG), "--root", str(root_file)])
    finally:
        restored = current_run_paths()
        set_run_paths(None)

    assert code == 2
    err = capsys.readouterr().err
    assert err.startswith("error: cannot read or write")
    assert "Traceback" not in err
    assert restored is previous


def test_sweep_and_optimize_help_describe_the_run_defaults(capsys):
    for command, expected in (("sweep", "sweeps directory"),
                              ("optimize", "optimizations directory")):
        with pytest.raises(SystemExit) as exited:
            main([command, "--help"])
        assert exited.value.code == 0
        out = capsys.readouterr().out
        assert expected in out
        assert "under the cache" not in out


def _save_gui_app_state(app):
    from PyQt6.QtCore import Qt

    return {
        "palette": app.palette(),
        "stylesheet": app.styleSheet(),
        "style": app.style().objectName(),
        "font": app.font(),
        "native_dialogs": app.testAttribute(
            Qt.ApplicationAttribute.AA_DontUseNativeDialogs),
    }


def _restore_gui_app_state(app, state):
    from PyQt6.QtCore import Qt

    app.setStyleSheet(state["stylesheet"])
    app.styleHints().unsetColorScheme()
    app.setAttribute(
        Qt.ApplicationAttribute.AA_DontUseNativeDialogs, state["native_dialogs"])
    app.setStyle(state["style"])
    app.setPalette(state["palette"])
    app.setFont(state["font"])


@pytest.fixture(autouse=True)
def _preserve_gui_app_state(qapp):
    """Undo QApplication-wide state left by in-process `longhaul gui` calls."""
    state = _save_gui_app_state(qapp)
    yield
    _restore_gui_app_state(qapp, state)


def test_demo_gui_passes_the_demo_log_path_to_the_session(qtbot, tmp_path, monkeypatch):
    from PyQt6.QtWidgets import QApplication

    captured = {}

    class FakeSession:
        def __init__(self, config, **kwargs):
            captured["config"] = config
            captured.update(kwargs)
            self.log_path = kwargs.get("log_path")
            self.startup_error = None

        def start(self):
            from PyQt6.QtCore import QTimer

            QTimer.singleShot(0, lambda: QApplication.exit(0))

        def close(self):
            captured["closed"] = True

    monkeypatch.setattr("longhaul.gui.session.GuiSession", FakeSession)
    root = tmp_path / "umbrella"

    assert main(["demo", "--gui", "--root", str(root)]) == 0

    run = captured["run"]
    assert captured["log_path"] == run.logs_dir / "demo.log"
    assert captured.get("closed") is True


def test_an_in_process_gui_call_restores_the_application_state(
        tmp_path, monkeypatch, qapp):
    class FakeSession:
        def __init__(self, config, **kwargs):
            self.startup_error = None

        def start(self):
            from PyQt6.QtCore import QTimer
            from PyQt6.QtWidgets import QApplication

            QTimer.singleShot(0, lambda: QApplication.exit(0))

        def close(self):
            pass

    monkeypatch.setattr("longhaul.gui.session.GuiSession", FakeSession)
    state = _save_gui_app_state(qapp)
    try:
        assert main(["demo", "--gui", "--root", str(tmp_path / "umb")]) == 0
        assert qapp.styleSheet() != state["stylesheet"]
    finally:
        _restore_gui_app_state(qapp, state)
    assert qapp.styleSheet() == state["stylesheet"] == ""
    assert qapp.palette() == state["palette"]
    assert qapp.style().objectName() == state["style"]
    assert qapp.font() == state["font"]


def test_gui_reports_the_missing_gui_extra(monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "PyQt6", None)
    monkeypatch.setitem(sys.modules, "PyQt6.QtWidgets", None)
    assert main(["gui", "--config", str(CONFIG)]) == 2
    err = capsys.readouterr().err
    assert "PyQt6" in err and "longhaul[gui]" in err


def test_a_sweep_writes_its_files(fake_cli, capsys):
    assert main(["sweep", "--config", str(CONFIG), "--sweep", str(fake_cli.sweep),
                 "--out", str(fake_cli.out), "--html"]) == 0
    out = fake_cli.out
    assert load_sweep(out / "sweep.toml").provenance.sweep_id == "out"
    assert len(list(csv.DictReader((out / "points.csv").open()))) == 3
    assert (out / "delay_base_s.png").exists() and (out / "n_stages.png").exists()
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


def test_a_sweep_layer_axis_with_a_concrete_plane_exits_2_with_the_fix(
        fake_cli, tmp_path, capsys):
    sweep = tmp_path / "plane.toml"
    sweep.write_text('[sweep]\nx = { param = "layer", values = ["Metal1", "Metal2"] }\n'
                     'below = "Metal1"\n')
    assert main(["sweep", "--config", str(CONFIG), "--sweep", str(sweep),
                 "--out", str(tmp_path / "out")]) == 2
    err = capsys.readouterr().err
    assert "Routing layer is free but Metal below is fixed to Metal1" in err
    assert "Metal1 dropped" in err and "lock the layer" in err
    assert fake_cli.calls == [] and not (tmp_path / "out").exists()


def test_a_sweep_exceeding_its_budget_exits_2_before_running(fake_cli, tmp_path, capsys):
    sweep = tmp_path / "budget.toml"
    sweep.write_text('[sweep]\nmax_points = 2\n'
                     'x = { param = "length_um", from = 1000.0, to = 2000.0, count = 11 }\n')
    assert main(["sweep", "--config", str(CONFIG), "--sweep", str(sweep),
                 "--out", str(fake_cli.out)]) == 2
    err = capsys.readouterr().err
    assert "11" in err and "max_points = 2" in err
    assert fake_cli.calls == [] and not fake_cli.out.exists()


def test_an_out_dir_that_holds_a_sweep_is_refused(fake_cli):
    fake_cli.out.mkdir()
    (fake_cli.out / "points.csv").write_text("x\n")
    assert main(["sweep", "--config", str(CONFIG), "--sweep", str(fake_cli.sweep),
                 "--out", str(fake_cli.out)]) == 2


def test_ctrl_c_cancels_and_keeps_the_partial_results(fake_cli, monkeypatch, capsys):
    fake_cli.tech.cfg = replace(fake_cli.tech.cfg, local_max_jobs=1)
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
    assert (fake_cli.out / "delay_base_s.png").exists()
    captured = capsys.readouterr()
    assert "stopped after 1 of 3 points" in captured.out
    assert "stopping (Ctrl-C again to quit now)" in captured.err


@pytest.mark.slow
def test_cli_sweep_end_to_end(tmp_path):
    sweep = tmp_path / "s.toml"
    # 500..1000 um at a 12 ns period (half-window 6 ns): every point's delay
    # (~5.3 ns worst, drive=1 at 1000 um) settles inside it, so all six meet;
    # cannot-meet sweep rows are covered by the fake-solver sweep tests.
    sweep.write_text('[sweep]\nname = "e2e"\nmax_points = 6\n'
                     'x = { param = "length_um", from = 500.0, to = 1000.0 }\n'
                     'group_by = [{ param = "drive", values = [1, 4] }]\n'
                     '[sweep.fixed]\nmax_tran_ns = 0.5\n'
                     '\n[sides]\nperiod_ns = 12.0\n')
    out = tmp_path / "out"
    # Six points at a 6-way local cap: the points share one run's simulator
    # slots instead of visiting the sweep sequentially. The sequential path
    # stays covered by the fake-solver sweep tests (local_max_jobs stays 0).
    assert main(["sweep", "--config", str(_fast_config(tmp_path, local_max_jobs=6)),
                 "--sweep", str(sweep), "--out", str(out), "--html"]) == 0
    rows = list(csv.DictReader((out / "points.csv").open()))
    assert len(rows) == 6 and {r["status"] for r in rows} == {"met"}
    for drive in ("1", "4"):
        delays = [float(r["delay_worst_s"]) for r in sorted(
            (r for r in rows if r["drive"] == drive and r["status"] == "met"),
            key=lambda r: float(r["length_um"]))]
        assert delays == sorted(delays)
    assert {p.stem for p in out.glob("*.png")} == set(outputs.plottable_names())
    assert (out / "index.html").exists()


def test_cli_sweep_runs_a_sides_file(fake_cli):
    fake_cli.sweep.write_text(SWEEP + "\n[sides]\nperiod_ns = 5.0\n")

    assert main(["sweep", "--config", str(CONFIG), "--sweep", str(fake_cli.sweep),
                 "--out", str(fake_cli.out)]) == 0
    assert fake_cli.calls
    assert all(route.sides.period_ns == 5.0 for route in fake_cli.calls)


def test_out_dot_names_the_sweep_after_the_directory(fake_cli, monkeypatch):
    run = fake_cli.out
    run.mkdir()
    monkeypatch.chdir(run)
    assert main(["sweep", "--config", str(CONFIG), "--sweep", str(fake_cli.sweep),
                 "--out", "."]) == 0
    assert load_sweep(run / "sweep.toml").provenance.sweep_id == "out"


# --- Task 5: dependable output, setup errors and strict replay ----------------


def _fake_tool(tmp_path, monkeypatch, name: str, body: str) -> None:
    """Put an executable named `name` alone on the PATH."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    script = bin_dir / name
    script.write_text("#!/bin/sh\n" + body)
    script.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir))


def test_a_tool_that_fails_at_startup_names_it_and_its_stderr(tmp_path, monkeypatch):
    _fake_tool(tmp_path, monkeypatch, "ngspice",
               "echo 'ngspice: cannot find the model library' >&2\nexit 42\n")
    with pytest.raises(ConfigError) as e:
        ngspice_identity()
    message = str(e.value)
    assert "ngspice" in message and "42" in message
    assert "cannot find the model library" in message


def test_the_startup_stderr_excerpt_is_bounded(tmp_path, monkeypatch):
    _fake_tool(tmp_path, monkeypatch, "ngspice",
               "yes 'a line of noise that says nothing' | head -n 20000 >&2\nexit 42\n")
    with pytest.raises(ConfigError) as e:
        ngspice_identity()
    assert len(str(e.value)) < 4000


def test_a_failed_deck_names_the_exit_status_and_a_bounded_stderr_excerpt(tmp_path,
                                                                          monkeypatch):
    _fake_tool(tmp_path, monkeypatch, "ngspice",
               "echo 'ngspice: model library not found' >&2\nexit 42\n")
    work = tmp_path / "w"
    work.mkdir()
    with pytest.raises(SimulationFailed) as e:
        run_deck(Deck("* x\n", "rise", 1, 1e-9, ("delay",), 1.0), work, None)
    message = str(e.value)
    assert "status 42" in message and "model library not found" in message
    assert work / "rise.log" in e.value.log_paths


def test_a_nonpositive_max_points_override_is_refused_before_any_output(fake_cli, capsys):
    assert main(["sweep", "--config", str(CONFIG), "--sweep", str(fake_cli.sweep),
                 "--max-points", "0", "--out", str(fake_cli.out)]) == 2
    assert "--max-points" in capsys.readouterr().err
    assert not fake_cli.out.exists() and fake_cli.calls == []


def test_a_run_opens_one_technology_revision(fake_cli):
    calls = []
    fake_cli.tech.begin_run = lambda *a, **k: calls.append((a, k))
    assert main(["sweep", "--config", str(CONFIG), "--sweep", str(fake_cli.sweep),
                 "--out", str(fake_cli.out)]) == 0
    assert calls == [((), {})]


# --- executor policy at the CLI entry points ----------------------------------


def test_the_solve_command_selects_the_run_executor(fake_cli, tmp_path, monkeypatch):
    from types import SimpleNamespace

    from longhaul.solve import solve as real_solve

    enable_lsf(fake_cli.tech, tmp_path, pilot_idle_min=0)
    closed = []
    sentinel = SimpleNamespace(max_jobs=2, close=lambda: closed.append(True))
    monkeypatch.setattr("longhaul.execution.run_executor", lambda tech: sentinel)
    seen = []

    def fake_impl(tech, route, max_tran_ns, **kwargs):
        seen.append(kwargs.get("executor"))
        return canned_result(route, max_tran_ns)

    monkeypatch.setattr("longhaul.solve._solve_impl", fake_impl)
    monkeypatch.setattr("longhaul.cli.solve", real_solve)
    assert main(["solve", "--config", str(CONFIG), "--set", "length_um=2000"]) == 0
    assert seen and all(executor is sentinel for executor in seen)
    assert closed == [True]


def test_the_check_command_needs_no_scheduler(fake_cli, tmp_path, monkeypatch):
    enable_lsf(fake_cli.tech, tmp_path)
    monkeypatch.setattr("longhaul.lsf.LsfScheduler",
                        lambda *a, **k: pytest.fail("check built a scheduler"))
    assert main(["check", "--config", str(CONFIG)]) == 0


def test_the_sweep_command_selects_the_study_executor(fake_cli, tmp_path, monkeypatch):
    from longhaul.lsf import LsfExecutor

    enable_lsf(fake_cli.tech, tmp_path, pilot_idle_min=0)
    seen = []

    def fake(tech, route, max_tran_ns, cancel=None, progress=None, sweep_id=None,
             executor=None):
        seen.append(executor)
        return canned_result(route, max_tran_ns, sweep_id=sweep_id)

    monkeypatch.setattr("longhaul.cli.solve", fake)
    assert main(["sweep", "--config", str(CONFIG), "--sweep", str(fake_cli.sweep),
                 "--out", str(fake_cli.out)]) == 0
    assert seen and all(isinstance(executor, LsfExecutor) for executor in seen)


def test_the_sweep_command_stays_local_without_the_table(fake_cli, monkeypatch):
    seen = []

    def fake(tech, route, max_tran_ns, cancel=None, progress=None, sweep_id=None,
             **extra):
        seen.append(extra)
        return canned_result(route, max_tran_ns, sweep_id=sweep_id)

    monkeypatch.setattr("longhaul.cli.solve", fake)
    assert main(["sweep", "--config", str(CONFIG), "--sweep", str(fake_cli.sweep),
                 "--out", str(fake_cli.out)]) == 0
    assert seen and all("executor" not in extra for extra in seen)


def test_strict_refuses_a_replay_whose_stage_scan_changed(fake_cli, capsys):
    assert main(["sweep", "--config", str(CONFIG), "--sweep", str(fake_cli.sweep),
                 "--out", str(fake_cli.out)]) == 0
    fake_cli.tech.cfg = replace(fake_cli.tech.cfg, max_stages=8)
    replay = fake_cli.out / "sweep.toml"
    args = ["sweep", "--config", str(CONFIG), "--sweep", str(replay)]
    assert main([*args, "--strict", "--out", str(fake_cli.out.parent / "o2")]) == 2
    assert "run_fingerprint" in capsys.readouterr().err
    assert main([*args, "--out", str(fake_cli.out.parent / "o3")]) == 0


def test_strict_refuses_a_replay_whose_prebuilt_source_changed(fake_cli, tmp_path, capsys):
    import shutil

    from longhaul.cache import input_file_hashes, technology_revision

    prebuilt = tmp_path / "prebuilt"
    shutil.copytree(CONFIG.parent / "ihp-sg13cmos5l/lpe", prebuilt)
    fake_cli.tech.cfg = replace(fake_cli.tech.cfg, lpe_prebuilt=(prebuilt,))
    fake_cli.tech.file_hashes = input_file_hashes(fake_cli.tech.cfg)
    fake_cli.tech.revision = technology_revision(fake_cli.tech)
    assert main(["sweep", "--config", str(CONFIG), "--sweep", str(fake_cli.sweep),
                 "--out", str(fake_cli.out)]) == 0

    source = prebuilt / "sg13cmos5l_buf_4.spice"
    source.write_text(source.read_text().replace("C3 VDD X 0.76927f", "C3 VDD X 500f"))
    fake_cli.tech.file_hashes = input_file_hashes(fake_cli.tech.cfg)
    fake_cli.tech.revision = technology_revision(fake_cli.tech)
    replay = fake_cli.out / "sweep.toml"
    args = ["sweep", "--config", str(CONFIG), "--sweep", str(replay)]
    assert main([*args, "--strict", "--out", str(fake_cli.out.parent / "o2")]) == 2
    assert "technology_revision" in capsys.readouterr().err
    assert main([*args, "--out", str(fake_cli.out.parent / "o3")]) == 0


def test_a_study_without_a_fingerprint_gets_an_intelligible_diagnostic(fake_cli, capsys):
    assert main(["sweep", "--config", str(CONFIG), "--sweep", str(fake_cli.sweep),
                 "--out", str(fake_cli.out)]) == 0
    replay = fake_cli.out / "sweep.toml"
    kept = [line for line in replay.read_text().splitlines()
            if not line.startswith('"run_fingerprint"')]
    replay.write_text("\n".join(kept) + "\n")
    args = ["sweep", "--config", str(CONFIG), "--sweep", str(replay)]
    assert main([*args, "--strict", "--out", str(fake_cli.out.parent / "o2")]) == 2
    assert "fingerprint" in capsys.readouterr().err
    # A study written before fingerprints still imports and runs.
    assert main([*args, "--out", str(fake_cli.out.parent / "o3")]) == 0


def test_cli_summary_lists_supply(result, capsys):
    probe = replace(result.probe, stage_ir_out_rise_v=(0.010, 0.030),
                    stage_ir_out_fall_v=(0.020, None))
    r = replace(result, probe=probe,
                facts=replace(result.facts, vdd=1.2))
    _print_summary(r)
    out = capsys.readouterr().out
    assert ("\nSupply:\n  Supply VDD: 1.200 V\n  Minimum dynamic VDD-VSS: 1.170 V\n"
            "  IR drop (worst): 2.50 % of VDD\n  IR drop (worst): 30.0 mV\n") in out
    assert "IR drop, output rise: 2.50 %" in out
    assert "IR drop, output fall: 1.67 %" in out
    assert "IR drop worst stage: 2" in out
    assert "IR drop worst edge: rise" in out


def test_cli_summary_lists_rc(result, capsys):
    _print_summary(result)
    out = capsys.readouterr().out
    assert "\nRC:\n" in out
    for label in ("Raw C, route:", "Effective C, route:",
                  "Raw C / stage:", "Effective C / stage:",
                  "  Coupling, both sides:", "  Below: Metal3 at 30%:",
                  "  Above: TopMetal1 at 30%:", "  Substrate, between the stripes below:",
                  "Load / stage:", "Wire R / stage:", "Via R / stage:"):
        assert label in out, label
    assert "Total wire R" not in out


def test_an_aborted_sweep_exits_1_and_names_the_point(fake_cli, monkeypatch, capsys):
    fake_cli.tech.cfg = replace(fake_cli.tech.cfg, abort_on_failure=True, local_max_jobs=1)
    seen = []

    def fake(tech, route, max_tran_ns, cancel=None, progress=None, sweep_id=None,
             **extra):
        seen.append(route)
        if len(seen) == 2:
            return canned_result(route, max_tran_ns, status="failed")
        return canned_result(route, max_tran_ns)

    monkeypatch.setattr("longhaul.cli.solve", fake)
    assert main(["sweep", "--config", str(CONFIG), "--sweep", str(fake_cli.sweep),
                 "--out", str(fake_cli.out)]) == 1
    out = capsys.readouterr().out
    assert "aborted at the first failure, after 2 of 3 points" in out
    assert "length_um=2000" in out
    assert "boom" in out
    rows = list(csv.DictReader((fake_cli.out / "points.csv").open()))
    assert len(rows) == 2


# --- config update hooks ------------------------------------------------------


def _without(text, dotted):
    import tomlkit

    doc = tomlkit.parse(text)
    parts = dotted.split(".")
    node = doc
    for part in parts[:-1]:
        node = node[part]
    del node[parts[-1]]
    return tomlkit.dumps(doc)


def test_a_complete_config_is_not_touched(fake_cli, tmp_path, monkeypatch, capsys,
                                          _no_config_update):
    from helpers import _demo_text, demo_config_copy

    from longhaul import config_update

    path = demo_config_copy(tmp_path, _demo_text())
    before = path.read_text()
    monkeypatch.setattr(config_update, "report_missing_cli", _no_config_update.cli)
    monkeypatch.setattr(config_update, "apply_update",
                        lambda *a, **k: pytest.fail("wrote a complete config"))
    assert main(["sweep", "--config", str(path), "--sweep", str(fake_cli.sweep),
                 "--out", str(fake_cli.out)]) == 0
    assert path.read_text() == before
    assert not path.with_name(path.name + ".bak").exists()
    assert capsys.readouterr().err == ""


def test_check_update_adds_missing_options_and_says_so(
        tmp_path, monkeypatch, capsys, _no_config_update):
    from helpers import _demo_text, demo_config_copy

    from longhaul import config_update

    text = _without(_demo_text(), "solve.probe_window")
    path = demo_config_copy(tmp_path, text)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    config_update.update_config_cli(path)
    assert "probe_window = 2" in path.read_text()
    backup = path.with_name(path.name + ".bak")
    assert backup.read_text() == text
    out = capsys.readouterr().out
    assert (f"updated {path}: added 1 new option(s) at their defaults "
            f"(backup {backup.name})") in out


def test_check_update_through_the_cli_writes_and_reports(
        fake_cli, tmp_path, capsys):
    from helpers import _demo_text, demo_config_copy

    text = _without(_demo_text(), "solve.probe_window")
    path = demo_config_copy(tmp_path, text)
    assert main(["check", "--config", str(path), "--update"]) == 0
    assert "probe_window = 2" in path.read_text()
    assert path.with_name(path.name + ".bak").exists()
    assert f"updated {path}: added 1 new option(s)" in capsys.readouterr().out


def test_check_update_on_a_complete_config_adds_nothing(
        tmp_path, monkeypatch, capsys, _no_config_update):
    from helpers import _demo_text, demo_config_copy

    from longhaul import config_update

    text = _demo_text()
    path = demo_config_copy(tmp_path, text)
    config_update.update_config_cli(path)
    assert path.read_text() == text
    assert not path.with_name(path.name + ".bak").exists()
    assert f"{path}: no missing options" in capsys.readouterr().out


def test_a_run_reports_missing_options_and_never_writes(
        fake_cli, tmp_path, monkeypatch, capsys, _no_config_update):
    from helpers import _demo_text, demo_config_copy

    from longhaul import config_update

    text = _without(_demo_text(), "solve.probe_window")
    path = demo_config_copy(tmp_path, text)
    monkeypatch.setattr(config_update, "report_missing_cli", _no_config_update.cli)
    assert main(["sweep", "--config", str(path), "--sweep", str(fake_cli.sweep),
                 "--out", str(fake_cli.out)]) == 0
    err = capsys.readouterr().err
    assert "was not updated" in err
    assert "this run uses `solve.probe_window = 2`" in err
    assert f"longhaul check --config {path} --update" in err
    assert path.read_text() == text
    assert not path.with_name(path.name + ".bak").exists()


def test_check_reports_missing_options_and_never_writes(
        fake_cli, tmp_path, capsys):
    from helpers import _demo_text, demo_config_copy

    text = _without(_demo_text(), "solve.probe_window")
    path = demo_config_copy(tmp_path, text)
    assert main(["check", "--config", str(path)]) == 0
    assert path.read_text() == text
    assert not path.with_name(path.name + ".bak").exists()
    err = capsys.readouterr().err
    assert "solve.probe_window = 2" in err
    assert f"longhaul check --config {path} --update" in err


def test_check_reports_and_update_deletes_the_no_longer_used_scan_start(
        fake_cli, tmp_path, capsys):
    from helpers import _demo_text, demo_config_copy

    text = _demo_text().replace(
        "[solve]\n", '[solve]\nscan_start = "liberty"\n', 1)
    path = demo_config_copy(tmp_path, text)
    assert main(["check", "--config", str(path)]) == 0
    err = capsys.readouterr().err
    assert "solve.scan_start is no longer used" in err
    assert f"longhaul check --config {path} --update" in err
    assert path.read_text() == text
    assert main(["check", "--config", str(path), "--update"]) == 0
    out = capsys.readouterr().out
    assert "scan_start" in out and "no-longer-used" in out
    assert "scan_start" not in path.read_text()
    assert path.with_name(path.name + ".bak").read_text() == text


def test_check_reports_and_update_migrates_pi_per_span(
        pdk, tmp_path, monkeypatch, capsys):
    from helpers import _demo_text, demo_config_copy

    from longhaul.config import load_config

    text = _demo_text().replace('mesh = "auto"\n', "pi_per_span = 8\n", 1)
    path = demo_config_copy(tmp_path, text)
    monkeypatch.setattr("longhaul.cli.load_tech",
                        lambda *a, **k: fake_tech(pdk, tmp_path / "cache"))
    assert main(["check", "--config", str(path)]) == 0
    err = capsys.readouterr().err
    assert "path.pi_per_span is no longer used" in err
    assert 'path.mesh = "auto"' in err
    assert f"longhaul check --config {path} --update" in err
    assert path.read_text() == text  # reporting never writes
    assert main(["check", "--config", str(path), "--update"]) == 0
    out = capsys.readouterr().out
    assert "path.pi_per_span" in out and "no-longer-used" in out
    data = tomllib.loads(path.read_text())
    assert data["path"]["mesh"] == "auto"
    assert "pi_per_span" not in data["path"]
    assert load_config(path).mesh == "auto"
    assert path.with_name(path.name + ".bak").read_text() == text


def test_check_update_refuses_a_config_that_does_not_validate(
        tmp_path, capsys):
    from helpers import _demo_text, demo_config_copy

    bad = _demo_text().replace('policy = "auto"', 'policy = "nope"', 1)
    text = _without(bad, "solve.probe_window")
    path = demo_config_copy(tmp_path, text)
    assert main(["check", "--config", str(path), "--update"]) == 1
    assert path.read_text() == text
    assert not path.with_name(path.name + ".bak").exists()
    err = capsys.readouterr().err
    assert "error:" in err
    assert f"run: longhaul check --config {path}   " in err
    assert f"run: longhaul check --config {path} --update   " in err


@pytest.mark.parametrize("mutate", [
    # an unknown key in a known table
    lambda text: text.replace("[[spice.models]]\n", "[[spice.models]]\nbogus_key = 1\n", 1),
    # a removed key
    lambda text: text.replace("[liberty]",
                              "[config]\nprompt_before_overwrite = true\n\n[liberty]", 1),
    # a bad value
    lambda text: text.replace('policy = "auto"', 'policy = "nope"', 1),
])
def test_a_bad_config_ends_with_both_check_commands(tmp_path, capsys, mutate):
    from helpers import _demo_text, demo_config_copy

    path = demo_config_copy(tmp_path, mutate(_demo_text()))
    assert main(["check", "--config", str(path)]) == 1
    err = capsys.readouterr().err
    lines = [line for line in err.splitlines() if line.strip()]
    assert lines[-2] == (f"run: longhaul check --config {path}   "
                         "(lists every problem and the options this config lacks)")
    assert lines[-1] == (f"run: longhaul check --config {path} --update   "
                         "(adds the missing options at their defaults; needs a config "
                         "that otherwise validates)")


@pytest.mark.parametrize("text", [None, "[liberty\n"],
                         ids=["no such file", "not TOML"])
def test_a_config_that_cannot_be_read_suggests_no_check_commands(tmp_path, capsys, text):
    path = tmp_path / "longhaul.toml"
    if text is not None:
        path.write_text(text)
    assert main(["check", "--config", str(path)]) == 1
    err = capsys.readouterr().err
    assert str(path) in err
    assert "run: longhaul check" not in err


@pytest.mark.parametrize("subcmd", ["check", "solve", "sweep", "optimize", "gui", "demo"])
@pytest.mark.parametrize("flag", ["-v", "--verbose", "--debug"])
def test_removed_verbose_and_debug_flags(subcmd, flag):
    from longhaul.cli import _parser

    parser = _parser()
    with pytest.raises(SystemExit):
        parser.parse_args([subcmd, "--config", str(CONFIG), flag])


def test_cli_root_always_writes_verbose_log_and_keeps_json_clean(
        pdk, tmp_path, monkeypatch, capsys):
    import os

    from helpers import fake_tech

    from longhaul import cli
    from longhaul.logging_setup import logger

    umbrella = tmp_path / "umbrella"
    monkeypatch.setattr("longhaul.cli.report_missing_cli" if hasattr(cli, "report_missing_cli") else "longhaul.config_update.report_missing_cli", lambda *a: None)

    seen_roots = []

    def fake_load(cfg_path, **kwargs):
        seen_roots.append(kwargs.get("cache_dir"))
        return fake_tech(pdk, kwargs["cache_dir"])

    def fake_solve(tech, route, max_tran_ns, cancel=None, progress=None, sigma=None):
        logger("test.solve").verbose("verbose trace for %s", route.length_um)
        return canned_result(route, max_tran_ns)

    monkeypatch.setattr("longhaul.cli.load_tech", fake_load)
    monkeypatch.setattr("longhaul.cli.solve", fake_solve)

    assert main(["solve", "--config", str(CONFIG), "--root", str(umbrella),
                 "--set", "length_um=1234", "--json"]) == 0
    captured = capsys.readouterr()
    doc = json.loads(captured.out)
    assert doc["route"]["length_um"] == 1234.0
    assert "log:" in captured.err
    assert "verbose trace for 1234.0" not in captured.err
    assert os.environ["MPLCONFIGDIR"].startswith(str(umbrella))

    assert main(["solve", "--config", str(CONFIG), "--root", str(umbrella),
                 "--set", "length_um=1500", "--json"]) == 0
    _ = capsys.readouterr()

    run_dirs = sorted((umbrella / "runs").iterdir())
    assert len(run_dirs) == 2
    assert len(seen_roots) == 2 and seen_roots[0] != seen_roots[1]
    solve_log = run_dirs[0] / "logs" / "solve.log"
    assert solve_log.is_file()
    assert "verbose trace for 1234.0" in solve_log.read_text()


def test_cli_sweep_defaults_into_run_sweeps_dir_with_log(pdk, tmp_path, monkeypatch, capsys):
    from longhaul.logging_setup import logger

    umbrella = tmp_path / "umbrella"
    monkeypatch.setattr("longhaul.config_update.report_missing_cli", lambda *a: None)

    def fake_load(cfg_path, **kwargs):
        from helpers import fake_tech

        t = fake_tech(pdk, kwargs["cache_dir"])
        t.run = kwargs["run"]
        return t

    def fake_solve(tech, route, max_tran_ns, cancel=None, progress=None, sweep_id=None):
        logger("test.sweep").verbose("sweep verbose length=%s", route.length_um)
        return canned_result(route, max_tran_ns, sweep_id=sweep_id)

    monkeypatch.setattr("longhaul.cli.load_tech", fake_load)
    monkeypatch.setattr("longhaul.cli.solve", fake_solve)

    sweep_file = tmp_path / "s.toml"
    sweep_file.write_text(SWEEP)
    assert main(["sweep", "--config", str(CONFIG), "--sweep", str(sweep_file),
                 "--root", str(umbrella)]) == 0
    out = capsys.readouterr().out
    assert "log:" in out
    (run_dir,) = list((umbrella / "runs").iterdir())
    (sweep_dir,) = list((run_dir / "sweeps").iterdir())
    sweep_log = sweep_dir / "sweep.log"
    assert sweep_log.is_file()
    text = sweep_log.read_text()
    assert "sweep verbose length=" in text
    assert (run_dir / "logs" / "sweep.log").is_file()


def test_check_reports_simulator_args_and_deck_lines(pdk, tmp_path, monkeypatch, capsys):
    from dataclasses import replace

    from helpers import fake_tech

    tech = fake_tech(pdk, tmp_path)
    tech.cfg = replace(
        tech.cfg,
        simulator_args=("+aps", "+mt=2"),
        deck_lines=(".option reltol=1e-4", ".option method=gear"),
        deck_timeout_min=0.0,
    )
    monkeypatch.setattr("longhaul.cli.load_tech", lambda *a, **k: tech)

    assert main(["check", "--config", str(CONFIG)]) == 0
    out = capsys.readouterr().out
    assert "simulator args: +aps +mt=2" in out
    assert "deck lines: 2 line(s)" in out
    assert "deck timeout: 0 min (spice.deck_timeout_min; 0 = no limit)" in out


def test_cancel_on_signals_prints_once_and_a_second_signal_quits_now(capsys):
    import signal

    from longhaul.cli import _QuitNow, cancel_on_signals
    from longhaul.ngspice import CancelToken

    token = CancelToken()
    with pytest.raises(_QuitNow), cancel_on_signals(token, (signal.SIGINT,)):
        signal.raise_signal(signal.SIGINT)
        assert token.cancelled
        assert "cancelling (Ctrl-C again to quit now)" in capsys.readouterr().err
        signal.raise_signal(signal.SIGINT)


def test_check_reports_a_layer_plane_conflict_in_opt_and_sweep(
        pdk, tmp_path, monkeypatch, capsys):
    tech = fake_tech(pdk, tmp_path)
    monkeypatch.setattr("longhaul.cli._load", lambda *a, **k: tech)
    opt = tmp_path / "opt.toml"
    opt.write_text(
        '[optimize]\nname = "conflict"\n[objective]\ndelay = 1.0\n'
        '[lock]\nmax_tran_ns = 0.5\nbelow_layer = "Metal3"\nabove_layer = "one_above"\n'
        '[free]\nlayer = "all"\n')
    assert main(["check", "--config", str(CONFIG), "--opt", str(opt)]) == 2
    err = capsys.readouterr().err
    assert "Routing layer is free but Metal below is fixed to Metal3" in err
    assert "Metal1, Metal2, Metal3, TopMetal1 dropped" in err

    sweep = tmp_path / "sweep.toml"
    sweep.write_text('[sweep]\nx = { param = "layer", values = ["Metal1", "Metal2"] }\n'
                     'below = "Metal1"\n')
    assert main(["check", "--config", str(CONFIG), "--sweep", str(sweep)]) == 2
    err = capsys.readouterr().err
    assert "Routing layer is free but Metal below is fixed to Metal1" in err
    assert "Metal1 dropped" in err


def test_check_opt_update_drops_obsolete_keys_and_round_trips(
        pdk, tmp_path, monkeypatch, capsys):
    from helpers import fake_tech

    tech = fake_tech(pdk, tmp_path)
    monkeypatch.setattr("longhaul.cli._load", lambda *a, **k: tech)
    opt = tmp_path / "old.toml"
    opt.write_text(
        '[optimize]\nname = "old"\n# budget comment\nbudget_sims = 400\n\n'
        '[objective]\ndelay = 1.0\n\n'
        '[lock]\nlength_um = 5000.0\nmax_tran_ns = 0.5\n\n'
        '[free]\ndrive = [4]\n\n'
        '[search]\nseed_max = 8\n# tol comment\ntol = 0.05\nrestarts = 3\n')
    assert main(["check", "--config", str(CONFIG), "--opt", str(opt)]) == 0
    first = capsys.readouterr()
    assert "budget_sims" in first.err and "search.tol" in first.err
    assert "--update --opt" in first.err
    assert main(["check", "--config", str(CONFIG), "--opt", str(opt),
                 "--update"]) == 0
    updated = capsys.readouterr()
    combined = updated.out + updated.err
    assert ("dropped no-longer-used option(s): optimize.budget_sims, "
            "search.tol, search.restarts") in combined
    assert "(backup old.toml.bak)" in combined
    assert "budget_sims" not in opt.read_text()
    assert "# budget comment" not in opt.read_text()
    assert main(["check", "--config", str(CONFIG), "--opt", str(opt)]) == 0
    after = capsys.readouterr()
    assert "no longer used" not in after.err
    assert "no-longer-used" not in after.err


def test_check_reports_and_updates_old_sides_in_study_files(pdk, tmp_path, monkeypatch, capsys):
    from longhaul.optimize_spec import load_problem
    from longhaul.solve_file import load_solve
    from longhaul.sweep_spec import load_sweep

    tech = fake_tech(pdk, tmp_path)
    monkeypatch.setattr("longhaul.cli._load", lambda *a, **k: tech)
    solve = tmp_path / "solve.toml"
    solve.write_text("[solve]\nlength_um = 1000.0\n\n[sides]\nperiod_ns = 5.0\n"
                     'left = { mode = "same", phase_deg = 30.0, stagger = 0.1 }\n'
                     'right = { mode = "same", phase_deg = 30.0, stagger = 0.1 }\n')
    assert main(["check", "--config", str(CONFIG), "--solve", str(solve)]) == 0
    assert "old [sides] left/right form" in capsys.readouterr().err
    assert "left = " in solve.read_text()
    assert main(["check", "--config", str(CONFIG), "--solve", str(solve), "--update"]) == 0
    assert "rewrote old [sides]" in capsys.readouterr().err
    text = solve.read_text()
    assert "left = " not in text and 'mode = "same"' in text
    assert load_solve(solve).sides.mode == "same"

    opt = tmp_path / "opt.toml"
    opt.write_text("[optimize]\nname = 'x'\n[objective]\ndelay = 1.0\n"
                   "[lock]\nmax_tran_ns = 0.5\n\n[sides]\nperiod_ns = 5.0\n"
                   'left = { mode = "shield" }\nright = { mode = "shield" }\n')
    assert main(["check", "--config", str(CONFIG), "--opt", str(opt)]) == 0
    assert "old [sides] left/right form" in capsys.readouterr().err
    assert main(["check", "--config", str(CONFIG), "--opt", str(opt), "--update"]) == 0
    capsys.readouterr()
    problem = load_problem(opt)
    assert problem.locked["shielded"] is True
    assert "left = " not in opt.read_text()

    sweep = tmp_path / "sweep.toml"
    sweep.write_text("[sweep]\nx = { param = 'drive', values = [1, 2] }\n"
                     "[sweep.fixed]\nshielded = false\n"
                     "\n[sides]\nperiod_ns = 5.0\n"
                     'left = { mode = "shield" }\nright = { mode = "shield" }\n')
    assert main(["check", "--config", str(CONFIG), "--sweep", str(sweep), "--update"]) == 2
    capsys.readouterr()
    assert "left = " in sweep.read_text()  # conflicts, so it is not rewritten
    sweep.write_text("[sweep]\nx = { param = 'drive', values = [1, 2] }\n"
                     "\n[sides]\nperiod_ns = 5.0\n"
                     'left = { mode = "shield" }\nright = { mode = "shield" }\n')
    assert main(["check", "--config", str(CONFIG), "--sweep", str(sweep), "--update"]) == 0
    capsys.readouterr()
    assert load_sweep(sweep).fixed["shielded"] is True
