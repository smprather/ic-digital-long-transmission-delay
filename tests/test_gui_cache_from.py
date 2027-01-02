"""`gui --cache-from`: CLI parsing/resume, session load and status-bar label."""

import json
import logging
from pathlib import Path

from conftest import DEMO_CONFIG
from helpers import fake_solve, fake_tech, keep_alive

from longhaul.cache import run_settings
from longhaul.cache_from import AttachedRun, CacheFromReport
from longhaul.cli import main
from longhaul.gui import session as session_module
from longhaul.gui.main_window import MainWindow
from longhaul.gui.session import GuiSession
from longhaul.gui.state import save_gui_state
from longhaul.run_dir import create_run_paths


def test_cache_from_flag_parses_repeated_and_unquoted_values():
    from longhaul.cli import _parser

    parser = _parser()
    args = parser.parse_args([
        "gui", "--config", "c.toml", "--cache-from", "a", "b",
        "--cache-from", "c",
    ])
    assert args.cache_from == ["a", "b", "c"]
    assert parser.parse_args(["gui", "--config", "c.toml"]).cache_from is None


def _install_fake_session(monkeypatch):
    captured: dict = {}

    class FakeSession:
        def __init__(self, config, **kwargs):
            captured["config"] = config
            captured.update(kwargs)
            self.log_path = kwargs.get("log_path")
            self.startup_error = None

        def start(self):
            from PyQt6.QtCore import QTimer
            from PyQt6.QtWidgets import QApplication

            app = QApplication.instance()
            assert app is not None

            def quit_app():
                app.exit(0)

            QTimer.singleShot(0, quit_app)

        def close(self):
            captured["closed"] = True

    monkeypatch.setattr("longhaul.gui.session.GuiSession", FakeSession)
    return captured


def test_resume_uses_stored_patterns_and_flag_replaces_them(
        qtbot, tmp_path, monkeypatch):
    umbrella = tmp_path / "umbrella"
    run_dir = umbrella / "runs" / "20261216-000000-1"
    save_gui_state(run_dir, {
        "config_path": str(DEMO_CONFIG),
        "cache_from": ["old/*", "older/*"],
        "window": {"current_tab": 0},
    })
    captured = _install_fake_session(monkeypatch)

    assert main(["gui", "--resume", str(run_dir)]) == 0
    assert list(captured["cache_from"]) == ["old/*", "older/*"]

    captured.clear()
    assert main([
        "gui", "--resume", str(run_dir), "--cache-from", "new/*",
    ]) == 0
    assert list(captured["cache_from"]) == ["new/*"]


def test_resume_without_stored_patterns_and_old_state_without_key(
        qtbot, tmp_path, monkeypatch):
    umbrella = tmp_path / "umbrella"
    run_dir = umbrella / "runs" / "20261216-000000-2"
    save_gui_state(run_dir, {"config_path": str(DEMO_CONFIG)})
    captured = _install_fake_session(monkeypatch)

    assert main(["gui", "--resume", str(run_dir)]) == 0
    assert tuple(captured.get("cache_from", ())) == ()


def test_resume_last_uses_stored_patterns(qtbot, tmp_path, monkeypatch):
    umbrella = tmp_path / "umbrella"
    run_dir = umbrella / "runs" / "20261216-000000-3"
    save_gui_state(run_dir, {
        "config_path": str(DEMO_CONFIG),
        "cache_from": ["from-state/*"],
    })
    captured = _install_fake_session(monkeypatch)

    assert main(["gui", "--resume-last", "--root", str(umbrella)]) == 0
    assert list(captured["cache_from"]) == ["from-state/*"]


def test_gui_prints_cache_from_summary_once_to_stderr(
        qtbot, tmp_path, monkeypatch, capsys):
    from PyQt6.QtCore import QTimer

    report = CacheFromReport(
        patterns=("longhaul/runs/*",), matched=1,
        attached=(AttachedRun(Path("/runs/a"), Path("/runs/a/cache"), 3, 0),),
        skipped=(), empty_patterns=())

    class FakeSession:
        def __init__(self, config, **kwargs):
            self.startup_error = None
            self.on_cache_from_report = None

        def start(self):
            from PyQt6.QtWidgets import QApplication

            app = QApplication.instance()
            assert app is not None
            callback = self.on_cache_from_report
            assert callback is not None
            callback(report)
            callback(report)

            def quit_app():
                app.exit(0)

            QTimer.singleShot(0, quit_app)

        def close(self):
            pass

    monkeypatch.setattr("longhaul.gui.session.GuiSession", FakeSession)
    root = tmp_path / "umb-echo"
    assert main([
        "gui", "--config", str(DEMO_CONFIG), "--root", str(root),
        "--cache-from", "longhaul/runs/*",
    ]) == 0
    err = capsys.readouterr().err
    assert err.count(report.summary()) == 1


def test_session_load_attaches_caches_and_logs(
        pdk, tmp_path, monkeypatch, caplog):
    run = create_run_paths(root=tmp_path / "umb", activate=False)
    tech = fake_tech(pdk, run.cache_dir)
    attached = tmp_path / "other-run"
    attached_cache = attached / "cache"
    attached_cache.mkdir(parents=True)
    (attached_cache / "probes.jsonl").write_text(
        json.dumps({"settings": run_settings(tech)}) + "\n", encoding="utf-8")
    monkeypatch.setattr(session_module, "load_tech", lambda *a, **k: tech)
    session = GuiSession(
        DEMO_CONFIG, run=run, cache_from=(str(attached),))
    try:
        with caplog.at_level(logging.DEBUG, logger="longhaul.gui"):
            loaded = session.load()
        loaded_tech, solve_file, sweep, problem = loaded
        assert loaded_tech is tech
        assert solve_file is None and sweep is None and problem is None
        assert session.cache_from_report is not None
        assert len(session.cache_from_report.attached) == 1
        assert tech.cache_from == (attached_cache.resolve(),)
        summary = session.cache_from_report.summary()
        assert any(record.levelno == logging.INFO
                   and record.getMessage() == summary
                   for record in caplog.records)
        assert any(record.levelno == logging.DEBUG
                   and str(attached) in record.getMessage()
                   for record in caplog.records)
    finally:
        session.close()


def test_session_load_logs_warning_when_nothing_attached(
        pdk, tmp_path, monkeypatch, caplog):
    run = create_run_paths(root=tmp_path / "umb2", activate=False)
    tech = fake_tech(pdk, run.cache_dir)
    monkeypatch.setattr(session_module, "load_tech", lambda *a, **k: tech)
    session = GuiSession(
        DEMO_CONFIG, run=run, cache_from=(str(tmp_path / "no-match-*"),))
    try:
        with caplog.at_level(logging.WARNING, logger="longhaul.gui"):
            session.load()
        assert session.cache_from_report is not None
        warning = session.cache_from_report.warning()
        assert warning is not None
        assert any(record.levelno == logging.WARNING
                   and record.getMessage() == warning
                   for record in caplog.records)
        assert tech.cache_from == ()
    finally:
        session.close()


def _label_report(*, warning: bool = False):
    if warning:
        return CacheFromReport(
            patterns=("longhaul/runs/*",), matched=0, attached=(),
            skipped=(), empty_patterns=("longhaul/runs/*",))
    return CacheFromReport(
        patterns=("longhaul/runs/*",), matched=3,
        attached=(
            AttachedRun(Path("/runs/a"), Path("/runs/a/cache"), 10, 2),
            AttachedRun(Path("/runs/b"), Path("/runs/b/cache"), 5, 0),
        ),
        skipped=((Path("/runs/s"), "empty cache"),),
        empty_patterns=())


def test_window_shows_cache_from_label_and_tooltip(qtbot, pdk, tmp_path):
    from PyQt6.QtWidgets import QLabel

    run = create_run_paths(root=tmp_path / "umb3", activate=False)
    tech = fake_tech(pdk, run.cache_dir)
    session = GuiSession(DEMO_CONFIG, run=run, cache_from=("longhaul/runs/*",))
    report = _label_report()
    session.cache_from_report = report
    try:
        window = MainWindow(tech, session=session, solve_fn=fake_solve,
                            debounce_ms=0)
        qtbot.addWidget(keep_alive(window))
        label = window.cache_from_label
        assert label is not None
        assert label.text() == "cache-from: 2 runs"
        assert label.toolTip() == report.summary() + "\n" + report.details()
        assert label.property("role") != "warning"
        status_bar = window.statusBar()
        assert status_bar is not None
        assert label in status_bar.findChildren(QLabel)
    finally:
        session.close()


def test_window_cache_from_label_warns_when_nothing_attached(
        qtbot, pdk, tmp_path):
    run = create_run_paths(root=tmp_path / "umb4", activate=False)
    tech = fake_tech(pdk, run.cache_dir)
    session = GuiSession(
        DEMO_CONFIG, run=run, cache_from=("longhaul/runs/*",))
    report = _label_report(warning=True)
    session.cache_from_report = report
    try:
        window = MainWindow(tech, session=session, solve_fn=fake_solve,
                            debounce_ms=0)
        qtbot.addWidget(keep_alive(window))
        label = window.cache_from_label
        assert label is not None
        assert label.text() == "cache-from: 0 runs"
        assert label.property("role") == "warning"
        assert label.toolTip() == report.summary() + "\n" + report.details()
    finally:
        session.close()


def test_window_has_no_cache_from_label_without_flag(qtbot, pdk, tmp_path):
    from PyQt6.QtWidgets import QLabel

    run = create_run_paths(root=tmp_path / "umb5", activate=False)
    tech = fake_tech(pdk, run.cache_dir)
    session = GuiSession(DEMO_CONFIG, run=run)
    try:
        window = MainWindow(tech, session=session, solve_fn=fake_solve,
                            debounce_ms=0)
        qtbot.addWidget(keep_alive(window))
        assert window.cache_from_label is None
        status_bar = window.statusBar()
        assert status_bar is not None
        assert not [
            label for label in status_bar.findChildren(QLabel)
            if "cache-from" in label.text()]
    finally:
        session.close()


def test_capture_state_stores_cache_from_patterns(qtbot, pdk, tmp_path):
    run = create_run_paths(root=tmp_path / "umb6", activate=False)
    tech = fake_tech(pdk, run.cache_dir)
    session = GuiSession(
        DEMO_CONFIG, run=run, cache_from=("a/*", "b/*"))
    try:
        window = MainWindow(tech, session=session, solve_fn=fake_solve,
                            debounce_ms=0)
        qtbot.addWidget(keep_alive(window))
        state = window.capture_state()
        assert state["cache_from"] == ["a/*", "b/*"]
    finally:
        session.close()
