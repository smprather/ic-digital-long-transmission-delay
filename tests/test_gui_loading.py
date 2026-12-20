"""GUI launch loading window and reload overlay (load progress)."""

import threading
import time
from pathlib import Path

import pytest
from helpers import fake_solve, keep_alive
from PyQt6.QtCore import QCoreApplication
from PyQt6.QtWidgets import QApplication, QMessageBox

from longhaul.errors import Cancelled, ConfigError
from longhaul.gui.loading import LoadingWindow, LoadProgressPanel, QtLoadProgress
from longhaul.gui.main_window import MainWindow
from longhaul.gui.session import GuiSession
from longhaul.load_progress import LibertyFile


@pytest.fixture(autouse=True)
def _close_sessions_after_test(qtbot, monkeypatch):
    """Close every GuiSession window and wait out its threads before GC runs."""
    created: list[GuiSession] = []
    real_init = GuiSession.__init__

    def tracking_init(self, *args, **kwargs):
        real_init(self, *args, **kwargs)
        created.append(self)

    monkeypatch.setattr(GuiSession, "__init__", tracking_init)
    yield
    for session in reversed(created):
        if session._cancel_token is not None:
            session._cancel_token.cancel()
        if session._load_worker is not None and session._load_worker.isRunning():
            session._load_worker.wait(5000)
        for w in [session.window, *session._retired]:
            if w is not None:
                reload_worker = getattr(w, "_reload_worker", None)
                if reload_worker is not None and reload_worker.isRunning():
                    reload_worker.wait(5000)
                w.close()
        if session.window is not None or session._retired:
            qtbot.waitUntil(
                lambda s=session: not s._retired
                and (s.window is None or not s.window.jobs.busy),
                timeout=10000,
            )
        session.close()


def _demo_copy(tmp_path):
    demo_dir = Path(__file__).resolve().parent.parent / "src" / "longhaul" / "demo"
    cfg = tmp_path / "loading.toml"
    cfg.write_text((demo_dir / "demo.toml").read_text())
    for name in ("ihp-sg13cmos5l", "bin"):
        link = tmp_path / name
        if not link.exists():
            link.symlink_to(demo_dir / name, target_is_directory=True)
    return cfg


def _gate_load(monkeypatch, gate):
    real_load = GuiSession.load

    def gated(self, progress=None, cancel=None):
        gate.wait(30)
        return real_load(self, progress=progress, cancel=cancel)

    monkeypatch.setattr(GuiSession, "load", gated)


def _find_loading():
    return next(w for w in QApplication.topLevelWidgets()
                if isinstance(w, LoadingWindow))


@pytest.mark.usefixtures("fake_tool_identities")
def test_loading_window_then_the_main_window(qtbot, tmp_path, monkeypatch):
    gate = threading.Event()
    _gate_load(monkeypatch, gate)
    session = GuiSession(_demo_copy(tmp_path))
    session.start(solve_fn=fake_solve, debounce_ms=0)
    try:
        loading = _find_loading()
        assert loading.isVisible()
        assert "loading" in loading.windowTitle()
        loading.resize(1400, 900)
        gate.set()
        qtbot.waitUntil(
            lambda: isinstance(session.window, MainWindow) and session.window.isVisible(),
            timeout=20000)
        assert session.window.size() == loading.size()
        assert not loading.isVisible()
    finally:
        gate.set()


def test_loading_failure_shows_the_error_and_records_it(qtbot, tmp_path, monkeypatch):
    shown = []

    def fail(self, progress=None, cancel=None):
        raise ConfigError("boom-load")

    exits = []
    monkeypatch.setattr(QCoreApplication, "exit", lambda self, code=0: exits.append(code))
    monkeypatch.setattr(GuiSession, "load", fail)
    monkeypatch.setattr("longhaul.gui.show_startup_error", shown.append)
    config = _demo_copy(tmp_path)
    session = GuiSession(config)
    session.start()
    loading = _find_loading()  # captured now: the session drops its ref at failure
    qtbot.waitUntil(lambda: bool(shown), timeout=20000)
    expected = ("boom-load\n"
                f"run: longhaul check --config {config}   "
                "(lists every problem and the options this config lacks)\n"
                f"run: longhaul check --config {config} --update   "
                "(adds the missing options at their defaults; needs a config "
                "that otherwise validates)")
    assert shown == [expected]
    assert session.startup_error == expected
    assert exits == [1]  # patched: the real exit() needs a running event loop
    assert not loading.isVisible()


def test_panel_slots_move_the_bar(qtbot, tmp_path):
    panel = LoadProgressPanel()
    keep_alive(panel)
    progress = QtLoadProgress()
    progress.phase_changed.connect(panel.on_phase)
    progress.liberty_listed.connect(panel.on_liberty_started)
    progress.file_begun.connect(panel.on_file_started)
    progress.file_progressed.connect(panel.on_file_progress)
    progress.file_ended.connect(panel.on_file_done)

    first = LibertyFile(tmp_path / "alpha.lib", 1000, False)
    second = LibertyFile(tmp_path / "beta.lib", 3000, True)
    progress.phase("Reading Liberty")
    progress.liberty_started([first, second])
    assert panel.bar.value() == 75  # the reused file counts at once
    progress.liberty_file_started(first.path)
    assert first.path.name in panel.detail.text()
    progress.liberty_file_progress(first.path, 5, 10)
    assert panel.bar.value() == 87  # half of the first file's 25 %
    progress.liberty_file_progress(first.path, 10, 10)
    assert panel.bar.value() == 100
    progress.liberty_file_done(first.path)
    assert panel.bar.value() == 100  # done, not double counted
    progress.phase("Building the cell catalog")
    assert panel.bar.maximum() == 0  # busy outside Liberty
    assert "cell catalog" in panel.phase_label.text()


@pytest.mark.parametrize("cancels", ["button", "close"])
def test_cancelling_a_launch_exits_130_without_an_error_box(
        qtbot, tmp_path, monkeypatch, cancels):
    shown, exits = [], []
    monkeypatch.setattr(QCoreApplication, "exit", lambda self, code=0: exits.append(code))
    monkeypatch.setattr("longhaul.gui.show_startup_error", shown.append)

    def gated(self, progress=None, cancel=None):
        assert cancel is not None
        while not cancel.cancelled:  # the worker thread: no Qt waits here
            time.sleep(0.005)
        raise Cancelled("cancelled")

    monkeypatch.setattr(GuiSession, "load", gated)
    session = GuiSession(_demo_copy(tmp_path))
    session.start()
    loading = _find_loading()
    assert loading.cancel_button.text() == "Cancel"
    if cancels == "button":
        loading.cancel_button.click()
    else:
        loading.close()
        # The close is the Cancel, not the end: the window stays (the only
        # top-level window, so accepting would end the loop with 0) until
        # the load has unwound and the session exits with 130.
        assert loading.isVisible()
        assert "Cancelling" in loading.panel.heading_label.text()

    qtbot.waitUntil(lambda: bool(exits), timeout=20000)
    assert exits == [130]
    assert shown == []
    assert session.startup_error is None
    assert not loading.isVisible()


def _answer_yes(monkeypatch):
    # The initial solve may still be finishing when the reload triggers;
    # never leave a real modal dialog unanswered in a test.
    monkeypatch.setattr(QMessageBox, "question",
                        staticmethod(lambda *a, **k: QMessageBox.StandardButton.Yes))


@pytest.mark.usefixtures("fake_tool_identities")
def test_reload_overlay_shows_then_clears(qtbot, tmp_path, monkeypatch):
    session = GuiSession(_demo_copy(tmp_path))
    window = session.open_window(solve_fn=fake_solve, debounce_ms=0)
    keep_alive(window)
    window.show()
    _answer_yes(monkeypatch)
    gate = threading.Event()
    _gate_load(monkeypatch, gate)
    try:
        action = next(a for a in window.menuBar().actions()[0].menu().actions()
                      if a.text().startswith("Reload config"))
        action.trigger()
        qtbot.waitUntil(
            lambda: any(c.isVisible() for c in window.findChildren(LoadProgressPanel)),
            timeout=20000)
        assert session.window is window
        gate.set()
        qtbot.waitUntil(lambda: session.window is not window, timeout=20000)
        new = session.window
        assert not any(c.isVisible() for c in new.findChildren(LoadProgressPanel))
    finally:
        gate.set()


@pytest.mark.usefixtures("fake_tool_identities")
def test_reload_overlay_failure_keeps_the_window(qtbot, tmp_path, monkeypatch):
    session = GuiSession(_demo_copy(tmp_path))
    window = session.open_window(solve_fn=fake_solve, debounce_ms=0)
    keep_alive(window)
    window.show()
    shown = []

    def warning(parent, title, text, *args, **kwargs):
        shown.append(text)
        return QMessageBox.StandardButton.Ok

    monkeypatch.setattr(QMessageBox, "warning", staticmethod(warning))
    _answer_yes(monkeypatch)
    monkeypatch.setattr(GuiSession, "load",
                        lambda self, progress=None, cancel=None: (_ for _ in ()).throw(
                            ConfigError("boom-reload")))
    action = next(a for a in window.menuBar().actions()[0].menu().actions()
                  if a.text().startswith("Reload config"))
    action.trigger()
    qtbot.waitUntil(lambda: bool(shown), timeout=20000)
    assert "boom-reload" in shown[0]
    assert session.window is window
    assert not any(c.isVisible() for c in window.findChildren(LoadProgressPanel))


def test_closing_the_loading_window_after_the_load_asks_no_cancel(qtbot):
    window = LoadingWindow("longhaul")
    qtbot.addWidget(window)
    cancels = []
    window.cancel_requested.connect(lambda: cancels.append(True))
    window.show()
    window.close_finished()
    assert cancels == []
    # A close while the load runs is still the user's Cancel.
    other = LoadingWindow("longhaul")
    qtbot.addWidget(other)
    other.cancel_requested.connect(lambda: cancels.append(True))
    other.show()
    other.close()
    assert cancels == [True]


def test_the_load_worker_is_joined_before_it_is_released(qtbot, tmp_path, monkeypatch):
    from longhaul.gui.session import LoadWorker

    joined = []
    original = LoadWorker.wait

    def spy(self, *args):
        joined.append(args)
        return original(self, *args)

    monkeypatch.setattr(LoadWorker, "wait", spy)
    exits = []
    monkeypatch.setattr(QCoreApplication, "exit", lambda self, code=0: exits.append(code))

    def cancelled(self, progress=None, cancel=None):
        raise Cancelled("cancelled")

    monkeypatch.setattr(GuiSession, "load", cancelled)
    session = GuiSession(_demo_copy(tmp_path))
    session.start()
    qtbot.waitUntil(lambda: bool(exits), timeout=20000)
    assert () in joined  # an unbounded wait() in _on_start_finished
    assert session._load_worker is None
