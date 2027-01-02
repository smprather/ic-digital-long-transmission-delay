"""GUI session persistence and `longhaul gui --resume <run-directory>`."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from helpers import canned_result, fake_tech, keep_alive
from test_gui_sweep import configure as configure_sweep

import longhaul
from longhaul.cli import main
from longhaul.errors import ConfigError
from longhaul.gui.main_window import MainWindow
from longhaul.gui.session import GuiSession
from longhaul.gui.state import (
    GUI_STATE_FILENAME,
    GUI_STATE_VERSION,
    find_last_resumable_run,
    load_gui_state,
    save_gui_state,
)
from longhaul.gui.table_filter import Excluded
from longhaul.gui.table_filter import Range as FilterRange
from longhaul.optimize import CandidateRow, OptimizeResult
from longhaul.optimize import apply as apply_knob
from longhaul.run_dir import create_run_paths, open_run_paths

CONFIG = Path(__file__).parents[1] / "src/longhaul/demo/demo.toml"


def test_candidate_row_state_round_trip_keeps_its_solve_result(pdk, tmp_path):
    # A resumed session's Solve best must stay the instant cache hit it was
    # live: the row's result (probe run_dir included) survives the state codec.
    from dataclasses import replace as dc_replace

    from helpers import route as make_route

    from longhaul.gui.state import candidate_row_from_json, candidate_row_to_json

    route = make_route(pdk)
    result = canned_result(route, 0.5)
    result = dc_replace(result, probe=dc_replace(
        result.probe, run_dir=tmp_path / "probe"))
    row = dc_replace(_row(route), result=result)
    restored = candidate_row_from_json(candidate_row_to_json(row))
    assert restored == row
    assert restored.result is not None
    assert restored.result.probe is not None
    assert restored.result.probe.run_dir == tmp_path / "probe"
    assert restored.result.route == route


def _row(route, *, delay=2e-9, energy=2e-12, area=100.0, max_tran_ns=0.5, n_stages=3):
    return CandidateRow(
        route=route,
        status="met",
        n_stages=n_stages,
        delay_worst_s=delay,
        delay_base_s=delay,
        delay_late_s=delay,
        window_s=0.0,
        worst_tran_s=1e-10,
        energy_cycle_j=energy,
        area_um2=area,
        wave=1,
        max_tran_ns=max_tran_ns,
    )


def _fake_search(schedule, problem, *, cancel=None, progress=None, solve_fn=None,
                 on_wave=None, on_row=None, refs=None):
    tech = schedule.tech
    base = problem.base_route(tech.cfg, tech.catalog, tech.stack)
    m2 = apply_knob(problem, tech.stack, base, layer="Metal2")
    m3 = apply_knob(problem, tech.stack, base, layer="Metal3")
    rows = [
        _row(base, delay=2.5e-9, energy=2.5e-12, area=120.0, max_tran_ns=problem.max_tran_ns),
        _row(m2, delay=2.0e-9, energy=1.8e-12, area=90.0, max_tran_ns=problem.max_tran_ns),
        _row(m3, delay=1.4e-9, energy=1.2e-12, area=60.0, max_tran_ns=problem.max_tran_ns),
    ]
    scale = {"delay": 2.5e-9, "energy": 2.5e-12, "area": 120.0}
    if refs is not None:
        refs.update(scale)
    if on_row is not None:
        for row in rows:
            on_row(row)
    return OptimizeResult(
        rows=rows,
        best=rows[2],
        refs=scale,
        waves=1,
        simulated=3,
        cached=0,
        stopped="converged",
    )


# -- state codec & validation --------------------------------------------------


def test_load_gui_state_validates_presence_and_exact_version(tmp_path):
    with pytest.raises(ConfigError, match="does not exist"):
        load_gui_state(tmp_path / "missing")

    empty = tmp_path / "empty_run"
    empty.mkdir()
    with pytest.raises(ConfigError, match=GUI_STATE_FILENAME):
        load_gui_state(empty)

    save_gui_state(empty, {"config_path": str(CONFIG)})
    loaded = load_gui_state(empty)
    assert loaded["longhaul_version"] == longhaul.__version__
    assert loaded["format_version"] == GUI_STATE_VERSION
    assert loaded["config_path"] == str(CONFIG)

    state_file = empty / GUI_STATE_FILENAME
    doc = json.loads(state_file.read_text())
    doc["longhaul_version"] = "0.0.1-old"
    state_file.write_text(json.dumps(doc))
    with pytest.raises(ConfigError, match="0.0.1-old"):
        load_gui_state(empty)

    doc["longhaul_version"] = longhaul.__version__
    doc["format_version"] = 999
    state_file.write_text(json.dumps(doc))
    with pytest.raises(ConfigError, match="format"):
        load_gui_state(empty)


# -- full GUI save & resume round-trip -----------------------------------------


def test_clean_shutdown_saves_and_resume_restores_all_tabs_and_cache(qtbot, pdk, tmp_path):
    run = create_run_paths(root=tmp_path / "umbrella", activate=False)
    tech = fake_tech(pdk, run.cache_dir)
    tech.run = run
    tech.revision = "rev-1"
    session = GuiSession(CONFIG, run=run)
    solve_calls: list = []

    def counting_solve(t, route, max_tran_ns, **kwargs):
        solve_calls.append(route)
        return canned_result(route, max_tran_ns, sweep_id=kwargs.get("sweep_id"))

    try:
        w = session.open_window(
            loaded=(tech, None, None, None),
            solve_fn=counting_solve,
            debounce_ms=0,
            optimize_search_fn=_fake_search,
        )
        qtbot.addWidget(keep_alive(w))

        # 1. Solve tab: customize controls and wait for the solve to settle.
        w.length_edit.setText("3000")
        w.vdd_boost_slider.setValue(4.0)
        qtbot.waitUntil(
            lambda: w.last_result is not None and w.last_result.route.length_um == 3000.0,
            timeout=5000,
        )

        # 2. Sweep tab: run a small sweep so SweepTab has points and plots.
        w.main_tabs.setCurrentIndex(1)
        sweep = w.sweep_tab
        configure_sweep(sweep)
        sweep.run_button.click()
        qtbot.waitUntil(lambda: not sweep.running and len(sweep.points) > 0, timeout=5000)
        sweep_point_count = len(sweep.points)
        sweep.results_table.set_column_filter("status", Excluded(frozenset({"failed"})))
        sweep.results_table.set_column_filter("length_um", FilterRange(lo=0))
        assert sweep.results_table.select_point(sweep.points[0])
        selected_point = sweep.points[0].point
        sweep_filters = sweep.results_table.column_filters()

        # 3. Optimize tab: run optimization, apply a filter, change plot choices,
        #    and select a row.
        w.main_tabs.setCurrentIndex(2)
        opt = w.optimize_tab
        opt._set_free("layer", True)
        opt.below_combo.setCurrentText("one_below")
        opt.above_combo.setCurrentText("one_above")
        opt.run_button.click()
        qtbot.waitUntil(lambda: not opt.running and opt.result is not None, timeout=5000)
        area_header = next(c.header for c in opt._specs() if c.header.startswith("Area"))
        opt.set_column_filter("Routing layer", Excluded(frozenset({"Metal4"})))
        opt.set_column_filter(area_header, FilterRange(lo=None, hi=100.0))
        opt.log_x.setChecked(True)
        opt.results.setCurrentCell(1, 0)
        selected_layer = opt.selected_candidate().route.layer
        assert opt.apply_button.isEnabled()
        assert opt.apply_selected_button.isEnabled()

        # 4. Clean shutdown saves gui_state.json inside the run directory.
        w.close()
        qtbot.waitUntil(lambda: not w.isVisible(), timeout=5000)
    finally:
        session.close()

    snapshot = load_gui_state(run.run_dir)
    assert snapshot["window"]["current_tab"] == 2
    assert snapshot["optimize"]["run"] is not None
    assert snapshot["sweep"]["run"] is not None

    # 5. Resume into the exact same run directory!
    resumed_run = open_run_paths(run.run_dir, activate=False)
    assert resumed_run.cache_dir == run.cache_dir
    resumed_tech = fake_tech(pdk, resumed_run.cache_dir)
    resumed_tech.run = resumed_run
    resumed_tech.revision = tech.revision
    resumed_calls: list = []

    def resumed_solve(t, route, max_tran_ns, **kwargs):
        resumed_calls.append(route)
        return canned_result(route, max_tran_ns, sweep_id=kwargs.get("sweep_id"))

    session2 = GuiSession(CONFIG, run=resumed_run, resume_state=snapshot)
    try:
        w2 = session2.open_window(
            loaded=(resumed_tech, None, None, None),
            solve_fn=resumed_solve,
            debounce_ms=0,
            optimize_search_fn=_fake_search,
        )
        qtbot.addWidget(keep_alive(w2))
        qtbot.wait(30)

        # Active tab and Solve state restored immediately with no redundant solve!
        assert w2.main_tabs.currentIndex() == 2
        assert w2.route().length_um == 3000.0
        assert w2.route().vdd_boost_pct == 4.0
        assert w2.last_result is not None
        assert w2.last_result.route.length_um == 3000.0
        assert resumed_calls == []

        # Optimize tab: rows, filters, plot log toggle, selection, and Apply buttons intact!
        opt2 = w2.optimize_tab
        assert len(opt2.rows) == 3
        assert opt2.result is not None and opt2.result.stopped == "converged"
        assert opt2.column_filters()["Routing layer"] == Excluded(frozenset({"Metal4"}))
        assert opt2.column_filters()[area_header] == FilterRange(lo=None, hi=100.0)
        assert opt2.log_x.isChecked()
        assert opt2.selected_candidate() is not None
        assert opt2.selected_candidate().route.layer == selected_layer
        assert opt2.apply_button.isEnabled()
        assert opt2.apply_selected_button.isEnabled()

        # Sweep tab: points, plots, and export button intact!
        sweep2 = w2.sweep_tab
        assert len(sweep2.points) == sweep_point_count
        assert sweep2.export_button.isEnabled()
        assert bool(sweep2.plot_panels)
        assert sweep2.results_table.selected_point().point == selected_point
        assert sweep2.results_table.column_filters() == sweep_filters
        for panel in sweep2.plot_panels.values():
            assert len(panel._selection_ring.getData()[0]) == 1

        # Applying best from the resumed Optimize tab works right away.
        opt2.apply_button.click()
        assert w2.main_tabs.currentIndex() == 0
        assert w2.route().layer == "Metal3"

        w2.close()
        qtbot.waitUntil(lambda: not w2.isVisible(), timeout=5000)
    finally:
        session2.close()


def test_resume_preserves_partial_cancelled_optimize_rows(qtbot, pdk, tmp_path):
    run = create_run_paths(root=tmp_path / "umbrella", activate=False)
    tech = fake_tech(pdk, run.cache_dir)
    tech.run = run
    tech.revision = "rev-1"

    def simple_solve(t, route, max_tran_ns, **kwargs):
        return canned_result(route, max_tran_ns, sweep_id=kwargs.get("sweep_id"))

    w = MainWindow(tech, solve_fn=simple_solve, debounce_ms=0,
                   optimize_search_fn=_fake_search)
    qtbot.addWidget(keep_alive(w))
    w.main_tabs.setCurrentIndex(2)
    opt = w.optimize_tab
    opt._set_free("layer", True)
    opt.below_combo.setCurrentText("one_below")
    opt.above_combo.setCurrentText("one_above")
    problem = opt.problem()
    base = problem.base_route(tech.cfg, tech.catalog, tech.stack)
    opt._problem = problem
    opt.rows = [_row(base, delay=2.1e-9, max_tran_ns=problem.max_tran_ns)]
    opt._refs = {"delay": 2.1e-9}
    opt.result = None  # simulates a cancelled mid-run state
    opt._refresh()
    opt.status_label.setText("stopped: 1 candidate kept")
    opt.run_label.setText("run 'optimize': stopped")

    snapshot = w.capture_state()
    w.close()

    w2 = MainWindow(tech, solve_fn=simple_solve, debounce_ms=0,
                    optimize_search_fn=_fake_search)
    qtbot.addWidget(keep_alive(w2))
    w2.restore_state(snapshot)
    assert len(w2.optimize_tab.rows) == 1
    assert w2.optimize_tab.result is None
    assert w2.optimize_tab.status_label.text() == "stopped: 1 candidate kept"
    assert w2.optimize_tab.apply_button.isEnabled()
    w2.close()


# -- CLI --resume wiring -------------------------------------------------------


def test_cli_gui_resume_argument_validation(tmp_path, capsys):
    with pytest.raises(SystemExit) as exc:
        main(["gui"])
    assert exc.value.code == 2
    assert "--config" in capsys.readouterr().err

    with pytest.raises(SystemExit) as exc:
        main(["gui", "--resume", str(tmp_path), "--root", str(tmp_path)])
    assert exc.value.code == 2
    assert "--root" in capsys.readouterr().err


def test_cli_gui_resume_rejects_version_mismatch_without_creating_new_run(tmp_path, capsys):
    run_dir = tmp_path / "runs" / "20261216-000000-1"
    save_gui_state(run_dir, {"config_path": str(CONFIG)})
    sf = run_dir / GUI_STATE_FILENAME
    doc = json.loads(sf.read_text())
    doc["longhaul_version"] = "0.1.0"
    sf.write_text(json.dumps(doc))

    code = main(["gui", "--resume", str(run_dir)])
    assert code == 1
    err = capsys.readouterr().err
    assert "0.1.0" in err and longhaul.__version__ in err
    # No extra run directories created beside the resumed one.
    assert [p.name for p in (tmp_path / "runs").iterdir()] == ["20261216-000000-1"]


def test_cli_gui_resume_reuses_run_dir_and_config(tmp_path, monkeypatch):
    run_dir = tmp_path / "umbrella" / "runs" / "20261216-000000-42"
    save_gui_state(run_dir, {"config_path": str(CONFIG), "window": {"current_tab": 2}})

    captured: dict = {}

    def fake_gui(args):
        captured["config"] = args.config
        captured["run_dir"] = args._run.run_dir
        captured["resume_state"] = args._resume_state
        return 0

    monkeypatch.setattr("longhaul.cli._gui", fake_gui)
    # _parser() binds _gui at build time, so patch the default handler via _parser.
    orig_parser = longhaul.cli._parser

    def patched_parser():
        parser = orig_parser()
        for action in parser._subparsers._actions:
            if hasattr(action, "choices") and action.choices and "gui" in action.choices:
                action.choices["gui"].set_defaults(handler=fake_gui)
        return parser

    monkeypatch.setattr("longhaul.cli._parser", patched_parser)

    assert main(["gui", "--resume", str(run_dir)]) == 0
    assert captured["config"] == CONFIG
    assert captured["run_dir"] == run_dir.resolve()
    assert captured["resume_state"]["window"]["current_tab"] == 2
    assert (run_dir / "logs" / "gui.log").is_file()

    # Optional --config override works too (e.g. if config file was relocated).
    other_cfg = tmp_path / "other.toml"
    assert main(["gui", "--resume", str(run_dir), "--config", str(other_cfg)]) == 0
    assert captured["config"] == other_cfg


def test_restore_state_skips_corrupt_or_partial_sections_without_crashing(
    qtbot, pdk, tmp_path, caplog,
):
    run = create_run_paths(root=tmp_path / "umbrella", activate=False)
    tech = fake_tech(pdk, run.cache_dir)
    tech.run = run
    tech.revision = "rev-1"

    def simple_solve(t, route, max_tran_ns, **kwargs):
        return canned_result(route, max_tran_ns, sweep_id=kwargs.get("sweep_id"))

    w = MainWindow(tech, solve_fn=simple_solve, debounce_ms=0,
                   optimize_search_fn=_fake_search)
    qtbot.addWidget(keep_alive(w))

    corrupt_snapshot = {
        "config_path": str(CONFIG),
        "technology_revision": "rev-1",
        "window": "not-a-dict",
        "solve": {
            "solve_toml": "[broken",
            "current_path": 123,
            "results_tab": True,
            "accepted_result": {"route": "bad"},
        },
        "sweep": {
            "setup_spec_toml": "[broken",
            "current_path": 456,
            "run": {
                "spec_toml": "x_param = 'length_um'\nx_values = [1000.0]\n",
                # Missing 'directory' and corrupt 'points'/'elapsed'
                "points": "not-a-list",
                "elapsed": "nan-bad",
            },
        },
        "optimize": {
            "setup_problem_toml": "[broken",
            "sigma": "not-a-float",
            "current_path": 789,
            "ui": "not-a-dict",
            "run": {
                "problem_toml": "[broken",
            },
        },
    }

    with caplog.at_level("WARNING", logger="longhaul.gui"):
        w.restore_state(corrupt_snapshot)

    assert w._accepted is None
    assert w.sweep_tab._run is None
    assert w.optimize_tab.rows == []
    assert w.optimize_tab.result is None
    assert any("ignoring" in rec.message for rec in caplog.records)

    # Valid problem_toml paired with corrupt sort/rows/refs also skips cleanly
    # without leaving partial Optimize state.
    w.optimize_tab.copy_from_main()
    w.optimize_tab.below_combo.setCurrentText("one_below")
    w.optimize_tab.above_combo.setCurrentText("one_above")
    w.optimize_tab._set_free("layer", True)
    valid_problem_toml = w.optimize_tab.capture_state()["setup_problem_toml"]
    assert isinstance(valid_problem_toml, str) and valid_problem_toml
    caplog.clear()
    with caplog.at_level("WARNING", logger="longhaul.gui"):
        w.optimize_tab.restore_state({
            "run": {
                "problem_toml": valid_problem_toml,
                "rows": ["bad-row"],
            },
            "ui": {"sort": {"user_sorted": True, "section": "bad"}},
        })
    assert w.optimize_tab.rows == []
    assert any("ignoring invalid optimize run state" in rec.message for rec in caplog.records)
    w.close()


def test_restore_state_with_changed_technology_revision_drops_stale_runs(
    qtbot, pdk, tmp_path, caplog,
):
    run = create_run_paths(root=tmp_path / "umbrella", activate=False)
    tech = fake_tech(pdk, run.cache_dir)
    tech.run = run
    tech.revision = "rev-1"

    def simple_solve(t, route, max_tran_ns, **kwargs):
        return canned_result(route, max_tran_ns, sweep_id=kwargs.get("sweep_id"))

    w = MainWindow(tech, solve_fn=simple_solve, debounce_ms=0,
                   optimize_search_fn=_fake_search)
    qtbot.addWidget(keep_alive(w))
    w.run_button.click()
    qtbot.waitUntil(lambda: w.last_result is not None, timeout=5000)

    # Populate Sweep run
    w.main_tabs.setCurrentIndex(1)
    configure_sweep(w.sweep_tab)
    w.sweep_tab.run_button.click()
    qtbot.waitUntil(lambda: w.sweep_tab.export_button.isEnabled(), timeout=10000)

    # Populate Optimize run
    w.main_tabs.setCurrentIndex(2)
    opt = w.optimize_tab
    opt.below_combo.setCurrentText("one_below")
    opt.above_combo.setCurrentText("one_above")
    opt._set_free("layer", True)
    opt.run_button.click()
    qtbot.waitUntil(lambda: opt.result is not None, timeout=10000)

    snapshot = w.capture_state()
    w.close()

    # Resume under a different technology_revision: draft controls restore, but
    # Solve, Sweep, and Optimize simulation runs are NOT restored.
    other_tech = fake_tech(pdk, run.cache_dir)
    other_tech.run = run
    other_tech.revision = "rev-2"

    w2 = MainWindow(other_tech, solve_fn=simple_solve, debounce_ms=0,
                    optimize_search_fn=_fake_search)
    qtbot.addWidget(keep_alive(w2))
    w2.restore_state(snapshot)

    assert w2._accepted is None
    assert w2.sweep_tab._run is None
    assert not w2.sweep_tab.export_button.isEnabled()
    assert w2.optimize_tab.rows == []
    assert w2.optimize_tab.result is None
    # Draft controls still restore when compatible with the new tech.
    assert w2.optimize_tab._free("layer")

    # Even if technology_revision matches, an Optimize run whose problem_toml
    # fails check_problem() against self.tech is rejected cleanly.
    bad_opt = dict(snapshot["optimize"])
    bad_run = dict(bad_opt["run"])
    assert 'family = "' in bad_run["problem_toml"]
    bad_run["problem_toml"] = bad_run["problem_toml"].replace(
        f'family = "{w.route().family}"', 'family = "NonExistentFamily99"',
    )
    bad_opt["run"] = bad_run
    caplog.clear()
    with caplog.at_level("WARNING", logger="longhaul.gui"):
        w2.optimize_tab.restore_state(bad_opt, restore_run=True)
    assert w2.optimize_tab.rows == []
    assert w2.optimize_tab.result is None
    assert any("ignoring invalid optimize run state" in rec.message for rec in caplog.records)
    w2.close()


def test_restore_state_ignores_a_legacy_fast_seed_key(qtbot, pdk, tmp_path):
    run = create_run_paths(root=tmp_path / "umbrella", activate=False)
    tech = fake_tech(pdk, run.cache_dir)
    tech.run = run
    tech.revision = "rev-1"

    def simple_solve(t, route, max_tran_ns, **kwargs):
        return canned_result(route, max_tran_ns, sweep_id=kwargs.get("sweep_id"))

    w = MainWindow(tech, solve_fn=simple_solve, debounce_ms=0,
                   optimize_search_fn=_fake_search)
    qtbot.addWidget(keep_alive(w))
    w.length_edit.setText("3000")
    w.run_button.click()
    qtbot.waitUntil(lambda: w.last_result is not None, timeout=5000)
    snapshot = w.capture_state()
    # Older snapshots may carry the removed --fast-seed switch as an extra key.
    snapshot["fast_seed"] = True
    snapshot["window"]["fast_seed"] = True
    snapshot["solve"]["fast_seed"] = True
    w.close()

    w2 = MainWindow(tech, solve_fn=simple_solve, debounce_ms=0,
                    optimize_search_fn=_fake_search)
    qtbot.addWidget(keep_alive(w2))
    w2.restore_state(snapshot)
    assert w2.length_edit.text() == "3000.0"
    assert w2.last_result is not None and w2.last_result.route.length_um == 3000.0
    w2.close()


def test_restore_state_loads_a_legacy_budget_key(qtbot, pdk, tmp_path, caplog):
    import logging

    exact = ("optimize.budget_sims is no longer used: the search restarts until "
             "the domain is exhausted, cancelled, or max_minutes elapses; run "
             "longhaul check --update --opt <file> to remove it")

    def with_legacy(text):
        assert "budget_sims" not in text
        return text.replace("[optimize]\n", "[optimize]\nbudget_sims = 400\n", 1)

    run = create_run_paths(root=tmp_path / "umbrella", activate=False)
    tech = fake_tech(pdk, run.cache_dir)
    tech.run = run
    tech.revision = "rev-1"

    def simple_solve(t, route, max_tran_ns, **kwargs):
        return canned_result(route, max_tran_ns, sweep_id=kwargs.get("sweep_id"))

    w = MainWindow(tech, solve_fn=simple_solve, debounce_ms=0,
                   optimize_search_fn=_fake_search)
    qtbot.addWidget(keep_alive(w))
    w.main_tabs.setCurrentIndex(2)
    opt = w.optimize_tab
    opt.jobs.setText("3")
    opt.below_combo.setCurrentText("one_below")
    opt.above_combo.setCurrentText("one_above")
    opt._set_free("layer", True)
    opt.run_button.click()
    qtbot.waitUntil(lambda: opt.result is not None, timeout=10000)
    snapshot = w.capture_state()
    opt_state = snapshot["optimize"]
    assert opt_state["setup_problem_toml"] and opt_state["run"]["problem_toml"]
    # An older session wrote budget_sims into both saved problem files.
    opt_state["setup_problem_toml"] = with_legacy(opt_state["setup_problem_toml"])
    opt_state["run"]["problem_toml"] = with_legacy(opt_state["run"]["problem_toml"])
    w.close()

    w2 = MainWindow(tech, solve_fn=simple_solve, debounce_ms=0,
                    optimize_search_fn=_fake_search)
    qtbot.addWidget(keep_alive(w2))
    with caplog.at_level(logging.WARNING, logger="longhaul"):
        w2.restore_state(snapshot)
    messages = [r.getMessage() for r in caplog.records if exact in r.getMessage()]
    assert messages == [exact, exact]
    restored = w2.optimize_tab
    assert restored.problem().jobs == 3
    assert restored._free("layer")
    assert len(restored.rows) == 3 and restored.result is not None
    w2.close()


# -- CLI --resume-last ---------------------------------------------------------


def test_find_last_resumable_run_picks_latest_and_skips_non_gui_runs(tmp_path):
    with pytest.raises(ConfigError, match="no resumable GUI session"):
        find_last_resumable_run(tmp_path)

    runs_dir = tmp_path / "runs"
    (runs_dir / "20261217-999999-99").mkdir(parents=True)  # CLI / crashed run without gui_state.json
    old_run = runs_dir / "20261215-010000-1"
    newer_run = runs_dir / "20261216-010000-2"
    save_gui_state(old_run, {"config_path": str(CONFIG)})
    save_gui_state(newer_run, {"config_path": str(CONFIG)})
    # Ensure deterministic saved_at ordering even within the same microsecond.
    for run_dir, stamp in ((old_run, "2026-12-15T01:00:00+00:00"),
                           (newer_run, "2026-12-16T01:00:00+00:00")):
        sf = run_dir / GUI_STATE_FILENAME
        doc = json.loads(sf.read_text())
        doc["saved_at"] = stamp
        sf.write_text(json.dumps(doc))

    assert find_last_resumable_run(tmp_path) == newer_run


def test_cli_gui_resume_last_validation_and_launch(tmp_path, monkeypatch, capsys):
    for bad in (
        ["gui", "--resume-last", "--resume", str(tmp_path)],
        ["gui", "--resume-last", "--solve", str(tmp_path / "s.toml")],
        ["gui", "--resume-last", "--sweep", str(tmp_path / "w.toml")],
        ["gui", "--resume-last", "--opt", str(tmp_path / "o.toml")],
    ):
        with pytest.raises(SystemExit) as exc:
            main(bad)
        assert exc.value.code == 2

    # Missing resumable session exits cleanly with an error without creating a new run directory.
    assert main(["gui", "--resume-last", "--root", str(tmp_path)]) == 1
    assert "no resumable GUI session" in capsys.readouterr().err
    assert not (tmp_path / "runs").exists()

    older = tmp_path / "runs" / "20261215-000000-1"
    latest = tmp_path / "runs" / "20261216-120000-2"
    (tmp_path / "runs" / "20261217-120000-3").mkdir(parents=True)  # CLI run: ignored
    save_gui_state(older, {"config_path": str(CONFIG), "window": {"current_tab": 0}})
    save_gui_state(latest, {"config_path": str(CONFIG), "window": {"current_tab": 2}})
    for run_dir, stamp in ((older, "2026-12-15T00:00:00+00:00"),
                           (latest, "2026-12-16T12:00:00+00:00")):
        sf = run_dir / GUI_STATE_FILENAME
        doc = json.loads(sf.read_text())
        doc["saved_at"] = stamp
        sf.write_text(json.dumps(doc))

    captured: dict = {}

    def fake_gui(args):
        captured["config"] = args.config
        captured["run_dir"] = args._run.run_dir
        captured["resume_state"] = args._resume_state
        return 0

    orig_parser = longhaul.cli._parser

    def patched_parser():
        parser = orig_parser()
        for action in parser._subparsers._actions:
            if hasattr(action, "choices") and action.choices and "gui" in action.choices:
                action.choices["gui"].set_defaults(handler=fake_gui)
        return parser

    monkeypatch.setattr("longhaul.cli._parser", patched_parser)

    assert main(["gui", "--resume-last", "--root", str(tmp_path)]) == 0
    assert captured["config"] == CONFIG
    assert captured["run_dir"] == latest.resolve()
    assert captured["resume_state"]["window"]["current_tab"] == 2
    assert (latest / "logs" / "gui.log").is_file()

    # Optional --config override works with --resume-last too.
    other_cfg = tmp_path / "other.toml"
    assert main(["gui", "--resume-last", "--root", str(tmp_path), "--config", str(other_cfg)]) == 0
    assert captured["config"] == other_cfg


# -- old state migration -------------------------------------------------------


def test_route_from_json_restores_old_sides_by_the_same_rules(pdk):
    from conftest import CONFIG as _CONFIG  # noqa: F401
    from helpers import route as make_route

    from longhaul.errors import PlanError
    from longhaul.gui.state import route_from_json, route_to_json
    from longhaul.sides import SideRoutes

    base = route_to_json(make_route(pdk))
    assert "shielded" in base and "left" not in base["sides"]

    old = dict(base)
    old.pop("shielded")
    old["sides"] = {"period_ns": 9.0, "timing": "launched",
                    "left": {"mode": "same", "phase_deg": 30.0, "stagger": 0.1},
                    "right": {"mode": "same", "phase_deg": 30.0, "stagger": 0.1}}
    restored = route_from_json(old)
    assert restored.shielded is False
    assert restored.sides == SideRoutes(period_ns=9.0, mode="same",
                                        phase_deg=30.0, stagger=0.1)

    shields = dict(old)
    shields["sides"] = {"period_ns": 9.0,
                        "left": {"mode": "shield"},
                        "right": {"mode": "shield"}}
    restored = route_from_json(shields)
    assert restored.shielded is True
    assert restored.sides == SideRoutes(period_ns=9.0)

    different = dict(old)
    different["sides"] = {"left": {"mode": "same"}, "right": {"mode": "opposite"}}
    with pytest.raises(PlanError, match="old left and right neighbors differ"):
        route_from_json(different)
    one = dict(old)
    one["sides"] = {"left": {"mode": "shield"}, "right": {"mode": "same"}}
    with pytest.raises(PlanError, match="one-sided shield"):
        route_from_json(one)


def test_resume_loads_old_sides_in_the_saved_problem(qtbot, pdk, tmp_path, caplog):
    import logging

    run = create_run_paths(root=tmp_path / "umbrella", activate=False)
    tech = fake_tech(pdk, run.cache_dir)
    tech.run = run
    tech.revision = "rev-1"

    def simple_solve(t, route, max_tran_ns, **kwargs):
        return canned_result(route, max_tran_ns, sweep_id=kwargs.get("sweep_id"))

    w = MainWindow(tech, solve_fn=simple_solve, debounce_ms=0,
                   optimize_search_fn=_fake_search)
    qtbot.addWidget(keep_alive(w))
    w.main_tabs.setCurrentIndex(2)
    snapshot = w.capture_state()
    old_sides = (
        '\n[sides]\nperiod_ns = 7.0\n'
        'left = { mode = "same", phase_deg = 30.0, stagger = 0.1 }\n'
        'right = { mode = "same", phase_deg = 30.0, stagger = 0.1 }\n'
    )
    for key in ("setup_problem_toml",):
        snapshot["optimize"][key] = snapshot["optimize"][key].split("\n[sides]")[0] \
            + old_sides
    w2 = MainWindow(tech, solve_fn=simple_solve, debounce_ms=0,
                    optimize_search_fn=_fake_search)
    qtbot.addWidget(keep_alive(w2))
    with caplog.at_level(logging.WARNING, logger="longhaul"):
        w2.restore_state(snapshot)
    assert w2.optimize_tab.problem().sides == \
        __import__("longhaul.sides", fromlist=["SideRoutes"]).SideRoutes(
            period_ns=7.0, mode="same", phase_deg=30.0, stagger=0.1)
    warnings = [r.getMessage() for r in caplog.records
                if r.levelno >= logging.WARNING and "one symmetric setting" in r.getMessage()]
    assert len(warnings) == 1
    w2.close()


def test_restore_state_rejects_malformed_optimize_weight_metadata(
        qtbot, pdk, tmp_path, caplog):
    """A damaged weight_changes/weights value drops the saved run with a
    warning instead of escaping the Qt startup slot (review finding 10)."""
    import logging

    run = create_run_paths(root=tmp_path / "umbrella", activate=False)
    tech = fake_tech(pdk, run.cache_dir)
    tech.run = run
    tech.revision = "rev-1"

    def simple_solve(t, route, max_tran_ns, **kwargs):
        return canned_result(route, max_tran_ns, sweep_id=kwargs.get("sweep_id"))

    w = MainWindow(tech, solve_fn=simple_solve, debounce_ms=0,
                   optimize_search_fn=_fake_search)
    qtbot.addWidget(keep_alive(w))
    w.main_tabs.setCurrentIndex(2)
    opt = w.optimize_tab
    opt._set_free("layer", True)
    opt.below_combo.setCurrentText("one_below")
    opt.above_combo.setCurrentText("one_above")
    problem = opt.problem()
    opt._problem = problem
    base = problem.base_route(tech.cfg, tech.catalog, tech.stack)
    opt.rows = [_row(base, delay=2.1e-9, max_tran_ns=problem.max_tran_ns)]
    opt._refs = {"delay": 2.1e-9}
    opt.result = None
    opt._refresh()
    snapshot = w.capture_state()
    assert snapshot["optimize"]["run"] is not None
    w.close()

    for label, corrupt in (
        ("weight_changes", [{"after_points": "not-an-int"}]),
        ("weight_changes", [{"after_points": 1, "weights": {"delay": -1.0}}]),
        ("weight_changes", [{"after_points": 1, "weights": {"delay": 10 ** 400}}]),
        ("weights", {"delay": "not-a-float"}),
        ("weights", {"delay": -2.0}),
        ("weights", {"delay": float("inf")}),
        ("weights", {"delay": 10 ** 400}),
    ):
        bad = json.loads(json.dumps(snapshot))
        bad["optimize"]["run"][label] = corrupt
        w2 = MainWindow(tech, solve_fn=simple_solve, debounce_ms=0,
                        optimize_search_fn=_fake_search)
        qtbot.addWidget(keep_alive(w2))
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="longhaul.gui"):
            w2.restore_state(bad)  # must not raise
        restored = w2.optimize_tab
        assert restored.rows == []
        assert restored.result is None
        assert restored._problem is None
        assert restored._weight_changes == []
        assert restored._weight_history_owned is False
        assert any("ignoring invalid optimize run state" in record.message
                   for record in caplog.records), label
        w2.close()


def test_missing_state_error_mentions_cache_from_recovery(tmp_path):
    crashed = tmp_path / "crashed_run"
    crashed.mkdir()
    with pytest.raises(ConfigError, match="--cache-from"):
        load_gui_state(crashed)


def test_open_window_writes_initial_checkpoint_and_recovers_interrupted_runs(
        qtbot, pdk, tmp_path):
    run = create_run_paths(root=tmp_path / "umbrella", activate=False)
    tech = fake_tech(pdk, run.cache_dir)
    tech.run = run
    tech.revision = "rev-1"
    session = GuiSession(CONFIG, run=run)

    def simple_solve(t, route, max_tran_ns, **kwargs):
        return canned_result(route, max_tran_ns, sweep_id=kwargs.get("sweep_id"))

    w = session.open_window(
        loaded=(tech, None, None, None),
        solve_fn=simple_solve,
        debounce_ms=600000,
        optimize_search_fn=_fake_search,
    )
    qtbot.addWidget(keep_alive(w))
    # Immediately after open_window (before any study or closeEvent), a valid
    # checkpoint already exists on disk.
    initial = load_gui_state(run.run_dir)
    assert initial["config_path"] == str(CONFIG.resolve())

    # Throttled checkpoint timer is armed and fires once.
    w.schedule_session_state_save(delay_ms=10)
    assert w._state_save_timer.isActive()
    qtbot.waitUntil(lambda: not w._state_save_timer.isActive(), timeout=2000)

    # Simulate mid-run Optimize and Sweep checkpoints ("running:" status, not finished).
    w.main_tabs.setCurrentIndex(2)
    opt = w.optimize_tab
    opt._set_free("layer", True)
    opt.below_combo.setCurrentText("one_below")
    opt.above_combo.setCurrentText("one_above")
    problem = opt.problem()
    opt._problem = problem
    base = problem.base_route(tech.cfg, tech.catalog, tech.stack)
    opt.rows = [_row(base, delay=1.9e-9, max_tran_ns=problem.max_tran_ns)]
    opt._refs = {"delay": 1.9e-9}
    opt.result = None
    opt.status_label.setText("running: 1 point solved · 1 point in flight")
    opt._set_run_label("running 'optimize'...")
    opt._refresh()

    w.main_tabs.setCurrentIndex(1)
    sw = w.sweep_tab
    sw.x_combo.setCurrentIndex(sw.x_combo.findData("drive"))
    sw._x.values.setText("1, 2")
    plan = sw._build_plan()
    assert plan is not None
    from longhaul.gui.sweep_tab import RunSnapshot
    from longhaul.sweep import PointResult

    sw_dir = tmp_path / "sw"
    sw_dir.mkdir()
    planned = plan.routes[0]
    pt = planned.points[0]
    snap = RunSnapshot(plan=plan, spec=plan.spec, directory=sw_dir, finished=False)
    snap.points.append(
        PointResult(
            route=planned.route,
            point=pt,
            result=canned_result(planned.route, pt.max_tran_ns),
        )
    )
    sw._run = sw._shown = snap
    sw.status_label.setText("running: 1 of 2 points · 1/4 simulations")

    w.save_session_state()
    w.close()

    resumed_session = GuiSession(CONFIG, run=run, resume_state=load_gui_state(run.run_dir))
    w2 = resumed_session.open_window(
        loaded=(tech, None, None, None),
        solve_fn=simple_solve,
        debounce_ms=600000,
        optimize_search_fn=_fake_search,
    )
    qtbot.addWidget(keep_alive(w2))
    assert len(w2.optimize_tab.rows) == 1
    assert w2.optimize_tab.result is None
    assert "interrupted run recovered: 1 point kept" in w2.optimize_tab.status_label.text()
    assert "interrupted (recovered)" in w2.optimize_tab.run_label.text()
    assert len(w2.sweep_tab.points) == 1
    assert "interrupted run recovered: 1 of 2 points kept" in w2.sweep_tab.status_label.text()
    w2.close()
