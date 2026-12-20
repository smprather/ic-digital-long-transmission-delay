import csv
import json
import sys
from pathlib import Path

import pytest
from conftest import CONFIG
from helpers import fake_tech
from helpers import route as make_route

from longhaul import cli
from longhaul.cli import main
from longhaul.errors import Cancelled
from longhaul.optimize import CandidateRow, OptimizeResult
from longhaul.optimize_spec import load_problem

PROBLEM = """
[optimize]
name = "demo"

[objective]
delay = 1.0

[lock]
length_um = 5000.0
max_tran_ns = 0.5
spacing_factor = 1.0
below_layer = "one_below"
above_layer = "one_above"
family = "buf"
end_load = true
supply_pin_ohms = 50.0
below_scale = 1.0
above_scale = 1.0
via_cuts = 1

[free]
layer = "all"
drive = [1, 2]
width_factor = { min = 1.0, max = 2.0, step = 0.5 }
"""


def write(tmp_path, text=PROBLEM):
    path = tmp_path / "opt.toml"
    path.write_text(text)
    return path


def a_result(pdk, stopped="converged", best=True):
    route = make_route(pdk, drive=2)
    row = CandidateRow(route=route, status="met", max_tran_ns=0.5, n_stages=3,
                       delay_late_s=2e-9, window_s=0.0,
                       delay_worst_s=2e-9, worst_tran_s=1e-10, energy_cycle_j=2e-12,
                       area_um2=100.0)
    return OptimizeResult(rows=[row], best=row if best else None,
                          refs={"delay": 2e-9}, waves=2, simulated=4, cached=1,
                          stopped=stopped)


@pytest.fixture
def run_under(pdk, tmp_path, monkeypatch):
    tech = fake_tech(pdk, tmp_path)
    monkeypatch.setattr(cli, "load_tech", lambda *a, **k: tech)
    return tech


def test_the_cli_writes_the_run_directory_and_prints_the_best(
        pdk, tmp_path, run_under, monkeypatch, capsys):
    def fake(schedule, problem, **kwargs):
        result = a_result(pdk)
        for row in result.rows:
            kwargs["on_row"](row)
        return result

    monkeypatch.setattr(cli, "search", fake)
    out_dir = tmp_path / "run"
    assert main(["optimize", "--config", str(CONFIG), "--opt", str(write(tmp_path)),
                 "--out", str(out_dir)]) == 0
    out = capsys.readouterr().out
    assert "best: N=3" in out and "pareto: 1 designs" in out
    assert "wrote" in out
    assert list(csv.DictReader((out_dir / "candidates.csv").open()))
    assert (out_dir / "best.json").exists() and (out_dir / "optimize.toml").exists()
    assert (out_dir / "pareto.csv").exists()


def test_the_optimizer_writes_data_without_plotting_extras(
        pdk, tmp_path, run_under, monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "matplotlib", None)
    monkeypatch.setitem(sys.modules, "matplotlib.backends.backend_agg", None)
    monkeypatch.setitem(sys.modules, "plotly", None)
    monkeypatch.setattr(cli, "search", lambda *a, **k: a_result(pdk))
    out_dir = tmp_path / "run"
    assert main(["optimize", "--config", str(CONFIG), "--opt", str(write(tmp_path)),
                 "--out", str(out_dir), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["n_stages"] == 3
    assert {p.name for p in out_dir.iterdir()} >= {
        "best.json", "optimize.toml", "candidates.csv", "pareto.csv"}
    assert not (out_dir / "pareto.png").exists()


def test_explicit_optimizer_html_requires_plotly_before_loading_tools(
        tmp_path, monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "plotly", None)
    monkeypatch.setattr(cli, "load_tech", lambda *a, **k: pytest.fail("loaded tools"))
    out_dir = tmp_path / "run"
    assert main(["optimize", "--config", str(CONFIG), "--opt", str(write(tmp_path)),
                 "--out", str(out_dir), "--html"]) == 2
    err = capsys.readouterr().err
    assert "plotly" in err and "longhaul[plots]" in err
    assert not out_dir.exists()


def test_the_cli_exits_1_when_nothing_is_feasible(
        pdk, tmp_path, run_under, monkeypatch, capsys):
    monkeypatch.setattr(cli, "search", lambda *a, **k: a_result(pdk, best=False))
    assert main(["optimize", "--config", str(CONFIG), "--opt", str(write(tmp_path)),
                 "--out", str(tmp_path / "run")]) == 1
    assert "no feasible design" in capsys.readouterr().out


def test_the_cli_exits_130_on_cancel(pdk, tmp_path, run_under, monkeypatch):
    monkeypatch.setattr(cli, "search",
                        lambda *a, **k: a_result(pdk, stopped="cancelled"))
    assert main(["optimize", "--config", str(CONFIG), "--opt", str(write(tmp_path)),
                 "--out", str(tmp_path / "run")]) == 130


def test_the_cli_exits_2_on_a_bad_problem_file(pdk, tmp_path, run_under, capsys):
    assert main(["optimize", "--config", str(CONFIG),
                 "--opt", str(write(tmp_path, "not toml"))]) == 2
    assert "error:" in capsys.readouterr().err


def test_a_free_layer_with_a_concrete_plane_exits_2_with_the_fix(
        pdk, tmp_path, run_under, capsys):
    text = PROBLEM.replace('below_layer = "one_below"', 'below_layer = "Metal3"')
    out_dir = tmp_path / "run"
    assert main(["optimize", "--config", str(CONFIG),
                 "--opt", str(write(tmp_path, text)), "--out", str(out_dir)]) == 2
    err = capsys.readouterr().err
    assert "Routing layer is free but Metal below is fixed to Metal3" in err
    assert "Metal1, Metal2, Metal3, TopMetal1 dropped" in err
    assert "lock the layer" in err
    assert not out_dir.exists()


def test_the_cli_prints_the_best_json(pdk, tmp_path, run_under, monkeypatch, capsys):
    monkeypatch.setattr(cli, "search", lambda *a, **k: a_result(pdk))
    assert main(["optimize", "--config", str(CONFIG), "--opt", str(write(tmp_path)),
                 "--out", str(tmp_path / "run"), "--json"]) == 0
    out = capsys.readouterr().out
    doc = json.loads(out[out.index("{"):])
    assert doc["n_stages"] == 3 and doc["route"]["layer"]


def test_the_cli_refuses_an_occupied_out_directory(
        pdk, tmp_path, run_under, monkeypatch, capsys):
    out_dir = tmp_path / "run"
    out_dir.mkdir()
    (out_dir / "candidates.csv").write_text("")
    monkeypatch.setattr(cli, "search", lambda *a, **k: pytest.fail("should not run"))
    assert main(["optimize", "--config", str(CONFIG), "--opt", str(write(tmp_path)),
                 "--out", str(out_dir)]) == 2
    assert "already holds" in capsys.readouterr().err


def test_overrides_replace_the_file_jobs(pdk, tmp_path, run_under, monkeypatch):
    seen = {}

    def fake(schedule, problem, **kwargs):
        seen["jobs"], seen["name"] = problem.jobs, problem.name
        return a_result(pdk)

    monkeypatch.setattr(cli, "search", fake)
    assert main(["optimize", "--config", str(CONFIG), "--opt", str(write(tmp_path)),
                 "--out", str(tmp_path / "run"), "--jobs", "3"]) == 0
    assert (seen["jobs"], seen["name"]) == (3, "demo")


# --- Task 5: one JSON document, dependable cancellation and typed overrides ---


def test_optimize_json_stdout_parses_as_one_document(
        pdk, tmp_path, run_under, monkeypatch, capsys):
    def fake(schedule, problem, **kwargs):
        kwargs["progress"]("wave 1 (reference): 1 candidates, 0 new probes")
        for row in a_result(pdk).rows:
            kwargs["on_row"](row)
        return a_result(pdk)

    monkeypatch.setattr(cli, "search", fake)
    assert main(["optimize", "--config", str(CONFIG), "--opt", str(write(tmp_path)),
                 "--out", str(tmp_path / "run"), "--json"]) == 0
    captured = capsys.readouterr()
    doc = json.loads(captured.out)
    assert doc["n_stages"] == 3 and doc["route"]["layer"]
    assert "wave 1 (reference)" in captured.err and "best: N=3" in captured.err


def test_cancelled_json_run_without_a_winner_exits_130(
        pdk, tmp_path, run_under, monkeypatch, capsys):
    monkeypatch.setattr(cli, "search",
                        lambda *a, **k: a_result(pdk, stopped="cancelled", best=False))
    assert main(["optimize", "--config", str(CONFIG), "--opt", str(write(tmp_path)),
                 "--out", str(tmp_path / "run"), "--json"]) == 130
    captured = capsys.readouterr()
    assert captured.out.strip() == ""
    assert "the run was stopped" in captured.err
    assert "stopped: cancelled" in captured.err


@pytest.mark.parametrize("flag,value", [("--jobs", "0"), ("--jobs", "-2")])
def test_optimize_rejects_nonpositive_cli_overrides(
        pdk, tmp_path, run_under, monkeypatch, capsys, flag, value):
    monkeypatch.setattr(cli, "search", lambda *a, **k: pytest.fail("should not run"))
    out_dir = tmp_path / "run"
    assert main(["optimize", "--config", str(CONFIG), "--opt", str(write(tmp_path)),
                 flag, value, "--out", str(out_dir)]) == 2
    assert flag in capsys.readouterr().err
    assert not out_dir.exists()


def test_an_optimize_run_opens_one_technology_revision(pdk, tmp_path, run_under,
                                                       monkeypatch):
    calls = []
    run_under.begin_run = lambda *a, **k: calls.append((a, k))
    monkeypatch.setattr(cli, "search", lambda *a, **k: a_result(pdk))
    assert main(["optimize", "--config", str(CONFIG), "--opt", str(write(tmp_path)),
                 "--out", str(tmp_path / "run")]) == 0
    assert calls == [((), {})]


def test_a_study_without_a_fingerprint_gets_an_intelligible_diagnostic(
        pdk, tmp_path, run_under, monkeypatch, capsys):
    monkeypatch.setattr(cli, "search", lambda *a, **k: a_result(pdk))
    out_dir = tmp_path / "run"
    args = ["optimize", "--config", str(CONFIG)]
    assert main([*args, "--opt", str(write(tmp_path)), "--out", str(out_dir)]) == 0
    recorded = out_dir / "optimize.toml"
    kept = [line for line in recorded.read_text().splitlines()
            if not line.lstrip('"').startswith("run_fingerprint")]
    recorded.write_text("\n".join(kept) + "\n")
    assert main([*args, "--strict", "--opt", str(recorded),
                 "--out", str(tmp_path / "replay")]) == 2
    assert "fingerprint" in capsys.readouterr().err


# --- Task 7: the published run describes the same scored candidates ------------


WEIGHTED_PROBLEM = PROBLEM.replace("delay = 1.0\n", "delay = 1.0\nenergy = 0.5\n")


def a_candidate(pdk, **kw):
    return CandidateRow(route=make_route(pdk), status="met", n_stages=3,
                        delay_worst_s=2e-9, delay_late_s=2e-9, window_s=0.0,
                        sigma_early_s=0.0, sigma_late_s=0.0,
                        worst_tran_s=1e-10, energy_cycle_j=2e-12,
                        area_um2=100.0, max_tran_ns=0.5, **kw)


def test_the_final_csv_is_scored_with_the_final_references(
        pdk, tmp_path, run_under, monkeypatch):
    def fake(schedule, problem, **kwargs):
        row = a_candidate(pdk)
        kwargs["on_row"](row)  # journaled while no normaliser exists yet
        refs = kwargs["refs"]
        refs.update({"delay": 2e-9, "energy": 2e-12})
        return OptimizeResult(rows=[row], best=row, refs=refs, waves=1, simulated=1,
                              cached=0, stopped="converged")

    monkeypatch.setattr(cli, "search", fake)
    out_dir = tmp_path / "run"
    assert main(["optimize", "--config", str(CONFIG),
                 "--opt", str(write(tmp_path, WEIGHTED_PROBLEM)),
                 "--out", str(out_dir)]) == 0
    rows = list(csv.DictReader((out_dir / "candidates.csv").open()))
    # 1.0 * delay/ref + 0.5 * energy/ref, both at the reference's own values.
    assert float(rows[0]["objective"]) == 1.5


def test_cli_text_output_reports_points_and_overall_slot_use(
        pdk, tmp_path, run_under, monkeypatch, capsys):
    def fake(schedule, problem, **kwargs):
        row = a_candidate(pdk, simulated=2, cached=0)
        return OptimizeResult(rows=[row], best=row, refs={"delay": 2e-9}, waves=1,
                              simulated=2, cached=0, stopped="exhausted",
                              elapsed_s=10.0, slot_seconds=64.0,
                              capacity_seconds=100.0)

    monkeypatch.setattr(cli, "search", fake)
    out_dir = tmp_path / "run"
    assert main(["optimize", "--config", str(CONFIG), "--opt", str(write(tmp_path)),
                 "--out", str(out_dir)]) == 0
    out = capsys.readouterr().out
    assert "1 point solved" in out
    assert "10.0 s/point" in out and "1 wave" in out
    assert "slots 64% busy" in out
    assert "probe" not in out


def test_an_interrupted_run_still_publishes_the_rows_it_finished(
        pdk, tmp_path, run_under, monkeypatch, capsys):
    def fake(schedule, problem, **kwargs):
        kwargs["on_row"](a_candidate(pdk))
        raise Cancelled("stopped")

    monkeypatch.setattr(cli, "search", fake)
    out_dir = tmp_path / "run"
    assert main(["optimize", "--config", str(CONFIG), "--opt", str(write(tmp_path)),
                 "--out", str(out_dir)]) == 130
    assert "stopped" in capsys.readouterr().err
    rows = list(csv.DictReader((out_dir / "candidates.csv").open()))
    assert len(rows) == 1 and rows[0]["status"] == "met"
    # No normaliser was ever frozen, so the score is unavailable, not zero.
    assert rows[0]["objective"] == ""


def test_the_journal_header_exists_before_the_first_row(
        pdk, tmp_path, run_under, monkeypatch):
    from longhaul.optimize_io import RAW_COLUMNS

    seen = {}

    def fake(schedule, problem, **kwargs):
        result = a_result(pdk)
        seen["header"] = (tmp_path / "run" / "candidates.csv").read_text().splitlines()[0]
        for row in result.rows:
            kwargs["on_row"](row)
        return result

    monkeypatch.setattr(cli, "search", fake)
    out_dir = tmp_path / "run"
    assert main(["optimize", "--config", str(CONFIG), "--opt", str(write(tmp_path)),
                 "--out", str(out_dir)]) == 0
    assert seen["header"].split(",") == list(RAW_COLUMNS)


def test_a_run_failing_before_its_first_row_leaves_no_journal(
        pdk, tmp_path, run_under, monkeypatch):
    def boom(schedule, problem, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(cli, "search", boom)
    out_dir = tmp_path / "run"
    with pytest.raises(RuntimeError, match="boom"):
        main(["optimize", "--config", str(CONFIG), "--opt", str(write(tmp_path)),
              "--out", str(out_dir)])
    assert not (out_dir / "candidates.csv").exists()

    def good(schedule, problem, **kwargs):
        result = a_result(pdk)
        for row in result.rows:
            kwargs["on_row"](row)
        return result

    monkeypatch.setattr(cli, "search", good)
    assert main(["optimize", "--config", str(CONFIG), "--opt", str(write(tmp_path)),
                 "--out", str(out_dir)]) == 0
    assert (out_dir / "candidates.csv").exists()


def test_an_interrupted_run_before_its_first_row_leaves_no_journal(
        pdk, tmp_path, run_under, monkeypatch):
    def fake(schedule, problem, **kwargs):
        raise Cancelled("stopped")

    monkeypatch.setattr(cli, "search", fake)
    out_dir = tmp_path / "run"
    assert main(["optimize", "--config", str(CONFIG), "--opt", str(write(tmp_path)),
                 "--out", str(out_dir)]) == 130
    assert not (out_dir / "candidates.csv").exists()


def test_a_bounded_search_without_a_feasible_design_says_so(
        pdk, tmp_path, run_under, monkeypatch, capsys):
    monkeypatch.setattr(cli, "search",
                        lambda *a, **k: a_result(pdk, stopped="no_feasible", best=False))
    assert main(["optimize", "--config", str(CONFIG), "--opt", str(write(tmp_path)),
                 "--out", str(tmp_path / "run")]) == 1
    out = capsys.readouterr().out
    assert "no feasible design was found before the search stopped" in out


def test_an_exhausted_domain_is_reported_differently(
        pdk, tmp_path, run_under, monkeypatch, capsys):
    monkeypatch.setattr(cli, "search",
                        lambda *a, **k: a_result(pdk, stopped="infeasible", best=False))
    assert main(["optimize", "--config", str(CONFIG), "--opt", str(write(tmp_path)),
                 "--out", str(tmp_path / "run")]) == 1
    out = capsys.readouterr().out
    assert "every candidate in the domain was evaluated" in out
    assert "before the search stopped" not in out


def test_the_json_document_names_the_stop_reason(
        pdk, tmp_path, run_under, monkeypatch, capsys):
    monkeypatch.setattr(cli, "search", lambda *a, **k: a_result(pdk, stopped="converged"))
    assert main(["optimize", "--config", str(CONFIG), "--opt", str(write(tmp_path)),
                 "--out", str(tmp_path / "run"), "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["stopped"] == "converged"
    assert doc["objective"] == 1.0


def test_the_optimize_command_selects_the_study_executor(
        pdk, tmp_path, run_under, monkeypatch):
    from dataclasses import replace

    from helpers import canned_result

    from longhaul.config import LsfSettings
    from longhaul.lsf import LsfExecutor
    from longhaul.optimize import search as real_search

    run_under.cfg = replace(run_under.cfg, execution_lsf=LsfSettings(
        enabled=True, queue="example-batch", project=None,
        max_jobs=2, memory_mb=64,
        timeout_s=10.0, pilot_idle_min=0))
    seen = []

    def fake_solve(tech, route, limit, cancel=None, batch=None, ledger=None,
                   executor=None, progress=None):
        seen.append(executor)
        return canned_result(route, limit)

    def wrapped(schedule, problem, **kwargs):
        # The CLI's own search path, with simulation faked: selection is real.
        return real_search(schedule, problem, solve_fn=fake_solve, **kwargs)

    monkeypatch.setattr(cli, "search", wrapped)
    out_dir = tmp_path / "run"
    assert main(["optimize", "--config", str(CONFIG), "--opt", str(write(tmp_path)),
                 "--out", str(out_dir)]) == 0
    assert seen and all(isinstance(executor, LsfExecutor) for executor in seen)


def test_the_cli_uses_the_problems_sigma(pdk, tmp_path, run_under, monkeypatch):
    seen = []

    def fake(schedule, problem, **kwargs):
        seen.append(kwargs.get("sigma"))
        return a_result(pdk)

    monkeypatch.setattr(cli, "search", fake)
    text = PROBLEM.replace('[optimize]\nname = "demo"\n',
                           '[optimize]\nname = "demo"\nsigma = 1.5\n')
    assert main(["optimize", "--config", str(CONFIG), "--opt", str(write(tmp_path, text)),
                 "--out", str(tmp_path / "run")]) == 0
    assert seen == [1.5]


def _aborted_result(pdk):
    good = a_result(pdk)
    failed = CandidateRow(route=make_route(pdk, drive=2), status="failed",
                          max_tran_ns=0.5, wave=2, reason="probe boom")
    return OptimizeResult(rows=[good.rows[0], failed], best=good.best, refs=good.refs,
                          waves=2, simulated=4, cached=1, stopped="aborted",
                          aborted_by=failed)


def test_an_aborted_run_exits_1_and_names_the_failing_row(
        pdk, tmp_path, run_under, monkeypatch, capsys):
    monkeypatch.setattr(cli, "search", lambda *a, **k: _aborted_result(pdk))
    out_dir = tmp_path / "run"
    assert main(["optimize", "--config", str(CONFIG), "--opt", str(write(tmp_path)),
                 "--out", str(out_dir)]) == 1
    out = capsys.readouterr().out
    assert "a candidate failed and [execution] abort_on_failure is set" in out
    assert "aborted by:" in out
    assert "probe boom" in out
    assert "best: N=3" in out  # the best evaluated so far is still reported
    assert (out_dir / "candidates.csv").exists()


def test_an_aborted_json_run_prints_the_best_with_stopped_aborted(
        pdk, tmp_path, run_under, monkeypatch, capsys):
    monkeypatch.setattr(cli, "search", lambda *a, **k: _aborted_result(pdk))
    assert main(["optimize", "--config", str(CONFIG), "--opt", str(write(tmp_path)),
                 "--out", str(tmp_path / "run"), "--json"]) == 1
    doc = json.loads(capsys.readouterr().out)
    assert doc["stopped"] == "aborted" and doc["n_stages"] == 3


def test_search_flag_overrides_the_problem_search_mode(
        pdk, tmp_path, run_under, monkeypatch, capsys):
    seen = []

    def fake(schedule, problem, **kwargs):
        seen.append(problem.search)
        return a_result(pdk)

    monkeypatch.setattr(cli, "search", fake)
    out_dir = tmp_path / "run"
    assert main(["optimize", "--config", str(CONFIG), "--opt", str(write(tmp_path)),
                 "--out", str(out_dir), "--search", "batch"]) == 0
    assert seen == ["batch"]
    assert load_problem(out_dir / "optimize.toml").search == "batch"
    for bad in ("fast", "Batch", ""):
        assert main(["optimize", "--config", str(CONFIG),
                     "--opt", str(write(tmp_path)), "--search", bad,
                     "--out", str(tmp_path / "bad")]) == 2
        assert "search" in capsys.readouterr().err
    assert not (tmp_path / "bad").exists()


def test_max_minutes_flag_overrides_the_problem_and_rejects_bad_values(
        pdk, tmp_path, run_under, monkeypatch, capsys):
    seen = []

    def fake(schedule, problem, **kwargs):
        seen.append(problem.max_minutes)
        return a_result(pdk)

    monkeypatch.setattr(cli, "search", fake)
    out_dir = tmp_path / "run"
    assert main(["optimize", "--config", str(CONFIG), "--opt", str(write(tmp_path)),
                 "--out", str(out_dir), "--max-minutes", "2.5"]) == 0
    assert seen == [2.5]
    for bad in ("0", "-1", "nan", "inf"):
        assert main(["optimize", "--config", str(CONFIG), "--opt", str(write(tmp_path)),
                     "--out", str(tmp_path / "bad"), "--max-minutes", bad]) == 2
        assert "--max-minutes" in capsys.readouterr().err
    assert not (tmp_path / "bad").exists()


SUBPROCESS_FAKE = r'''
import sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])  # tests directory
from conftest import DEMO_CONFIG, Pdk
from longhaul.config import load_config
from longhaul.liberty import load_libraries
from longhaul.catalog import build_catalog
from longhaul.techlef import read_tech_lef
from longhaul.magic_rules import read_magic_rules
from helpers import canned_result, fake_tech
from longhaul import cli
from longhaul.errors import Cancelled
from longhaul.optimize import search as real_search

cfg = load_config(DEMO_CONFIG)
libs, pvt, th = load_libraries(cfg)
pdk = Pdk(cfg, pvt, th, build_catalog(cfg, libs), read_tech_lef(cfg.lef_files[0]),
          read_magic_rules(cfg.magic_tech, cfg.magic_style))
root = Path(sys.argv[2])
tech = fake_tech(pdk, root / "cache")
cli.load_tech = lambda *a, **k: tech
ignore_cancel = sys.argv[3] == "ignore"
calls = [0]

def solve_fn(tech_, route, limit, cancel=None, batch=None, ledger=None, **kwargs):
    calls[0] += 1
    if calls[0] == 1:
        return canned_result(route, limit)
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if not ignore_cancel and cancel is not None and cancel.cancelled:
            raise Cancelled("cancelled")
        time.sleep(0.01)
    raise Cancelled("cancelled")

def fake_search(schedule, problem, **kwargs):
    return real_search(schedule, problem, solve_fn=solve_fn, **kwargs)

cli.search = fake_search
sys.exit(cli.main(["optimize", "--config", str(DEMO_CONFIG),
                   "--opt", sys.argv[4], "--out", sys.argv[5],
                   "--root", str(root)]))
'''

PROBLEM_SMALL = """
[optimize]
name = "small"
jobs = 1

[objective]
delay = 1.0

[lock]
length_um = 5000.0
max_tran_ns = 0.5
spacing_factor = 1.0
below_layer = "one_below"
above_layer = "one_above"
family = "buf"
end_load = true
supply_pin_ohms = 50.0
below_scale = 1.0
above_scale = 1.0
via_cuts = 1
drive = 2
layer = "Metal4"

[free]
width_factor = [1.0, 2.0]
"""


def _start_optimize_subprocess(tmp_path, mode="cancel"):
    import os
    import signal
    import subprocess
    import time

    root = tmp_path / "root"
    opt = write(tmp_path, PROBLEM_SMALL)
    out = tmp_path / "run"
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen")
    tests_dir = Path(__file__).parent.as_posix()
    prefix = (
        "import sys\n"
        f"sys.argv = ['longhaul_sub', {tests_dir!r}, {str(root)!r}, {mode!r}, {str(opt)!r}, {str(out)!r}]\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", prefix + SUBPROCESS_FAKE],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
    journal = out / "candidates.csv"
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if journal.exists() and len(journal.read_text().splitlines()) >= 2:
            break
        if proc.poll() is not None:
            break
        time.sleep(0.05)
    assert proc.stdout is not None
    assert journal.exists() and len(journal.read_text().splitlines()) >= 2, (
        proc.poll(), proc.stdout.read() if proc.poll() is not None else "")
    proc.send_signal(signal.SIGINT)
    return proc, out


def test_optimize_ctrl_c_writes_finished_rows_and_exits_130(tmp_path):
    import csv

    proc, out = _start_optimize_subprocess(tmp_path, mode="cancel")
    stdout, stderr = proc.communicate(timeout=20)
    assert proc.returncode == 130, (stdout, stderr)
    assert "stopping (Ctrl-C again to quit now)" in stderr
    assert "the run was stopped" in stdout
    assert "\nstopped\n" in stdout
    assert (out / "best.json").exists() and (out / "pareto.csv").exists()
    rows = list(csv.DictReader((out / "candidates.csv").open()))
    assert rows and all(row["status"] == "met" for row in rows)
    assert not any(row["status"] == "cancelled" for row in rows)


def test_optimize_second_ctrl_c_exits_at_once_and_keeps_the_journal(tmp_path):
    import csv
    import signal
    import time

    import threading

    proc, out = _start_optimize_subprocess(tmp_path, mode="ignore")
    # Send the second signal only once the first one has been handled (its
    # "stopping" line is out), so host load cannot merge the two.
    assert proc.stderr is not None and proc.stdout is not None
    err_lines: list[str] = []
    first_handled = threading.Event()

    def read_stderr() -> None:
        assert proc.stderr is not None
        for line in proc.stderr:
            err_lines.append(line)
            if "Ctrl-C again to quit now" in line:
                first_handled.set()

    reader = threading.Thread(target=read_stderr, daemon=True)
    reader.start()
    assert first_handled.wait(20), "".join(err_lines)
    start = time.monotonic()
    proc.send_signal(signal.SIGINT)
    stdout = proc.stdout.read()
    proc.wait(timeout=10)
    reader.join(5)
    stderr = "".join(err_lines)
    elapsed = time.monotonic() - start
    # The fake solve ignores cancellation for 10 s; quitting well before that
    # proves the second Ctrl-C did not wait for it.
    assert elapsed < 7.0, f"second Ctrl-C waited {elapsed:.1f}s"
    assert proc.returncode == 130, (stdout, stderr)
    assert "stopping (Ctrl-C again to quit now)" in stderr
    rows = list(csv.DictReader((out / "candidates.csv").open()))
    assert rows and all(row["status"] == "met" for row in rows)
    assert not any(row["status"] == "cancelled" for row in rows)
