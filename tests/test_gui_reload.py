"""File > Reload config: restart semantics over the session's LibertyCache."""

from pathlib import Path

import liberty_tools
import pytest
from helpers import fake_solve, fake_tech, keep_alive
from PyQt6.QtWidgets import QMessageBox

from longhaul.gui.jobs import SOLVE
from longhaul.gui.main_window import MainWindow
from longhaul.gui.session import GuiSession
from longhaul.ngspice import CancelToken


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


def _demo_copy(tmp_path, text=None):
    demo_dir = Path(__file__).resolve().parent.parent / "src" / "longhaul" / "demo"
    if text is None:
        text = (demo_dir / "demo.toml").read_text()
    cfg = tmp_path / "reload.toml"
    cfg.write_text(text)
    for name in ("ihp-sg13cmos5l", "bin"):
        link = tmp_path / name
        if not link.exists():
            link.symlink_to(demo_dir / name, target_is_directory=True)
    return cfg


def _counting_parse(monkeypatch):
    calls = []
    real = liberty_tools.parse_file

    def counting(path, **kwargs):
        calls.append(Path(path))
        return real(path, **kwargs)

    monkeypatch.setattr(liberty_tools, "parse_file", counting)
    return calls


def _open(qtbot, tmp_path):
    # Not qtbot.addWidget: a reload deletes the replaced window
    # (WA_DeleteOnClose), and pytest-qt's teardown would re-close it.
    session = GuiSession(_demo_copy(tmp_path))
    window = session.open_window(solve_fn=fake_solve, debounce_ms=0)
    keep_alive(window)
    window.show()
    qtbot.waitUntil(lambda: not window.jobs.busy, timeout=5000)
    return session, window


def _reload_action(window):
    file_menu = window.menuBar().actions()[0].menu()
    return next(a for a in file_menu.actions() if a.text().startswith("Reload config"))


def _reloaded(qtbot, session, old):
    qtbot.waitUntil(lambda: session.window is not None and session.window is not old,
                    timeout=20000)
    return session.window


@pytest.mark.usefixtures("fake_tool_identities")
def test_reload_rereads_the_config_without_reparsing_liberty(qtbot, tmp_path, monkeypatch):
    calls = _counting_parse(monkeypatch)
    session, window = _open(qtbot, tmp_path)
    assert window.route().length_um == 5000.0
    assert len(calls) >= 1

    cfg = session.config_path
    text = cfg.read_text().replace("default_length_um = 5000.0",
                                    "default_length_um = 2000.0")
    assert text != cfg.read_text()
    cfg.write_text(text)
    calls.clear()

    _reload_action(window).trigger()
    new = _reloaded(qtbot, session, window)
    assert new.route().length_um == 2000.0
    qtbot.waitUntil(lambda: not session._retired, timeout=20000)
    assert calls == []  # unchanged Liberty files are not re-parsed


@pytest.mark.usefixtures("fake_tool_identities")
def test_reload_keeps_geometry_and_current_tab(qtbot, tmp_path):
    session, window = _open(qtbot, tmp_path)
    window.resize(900, 700)
    window.main_tabs.setCurrentIndex(1)
    expected_size = window.size()
    expected_tab = window.main_tabs.currentIndex()

    _reload_action(window).trigger()
    new = _reloaded(qtbot, session, window)
    assert new.size() == expected_size
    assert new.main_tabs.currentIndex() == expected_tab
    qtbot.waitUntil(lambda: not session._retired, timeout=20000)


@pytest.mark.usefixtures("fake_tool_identities")
def test_a_broken_config_keeps_the_old_window(qtbot, tmp_path, monkeypatch):
    session, window = _open(qtbot, tmp_path)
    shown = []

    def warning(parent, title, text, *args, **kwargs):
        shown.append(text)
        return QMessageBox.StandardButton.Ok

    monkeypatch.setattr(QMessageBox, "warning", staticmethod(warning))
    session.config_path.write_text("this is [not toml\n")

    _reload_action(window).trigger()
    qtbot.waitUntil(lambda: bool(shown), timeout=20000)
    assert session.window is window
    assert window.isVisible()
    assert _reload_action(window).isEnabled()
    assert window.route().length_um == 5000.0  # still usable


@pytest.mark.usefixtures("fake_tool_identities")
def test_reload_cancelled_while_busy_stops_nothing(qtbot, tmp_path, monkeypatch):
    session, window = _open(qtbot, tmp_path)
    job = window.jobs.acquire(SOLVE)
    assert job is not None and window.jobs.busy
    try:
        asked = []

        def question(parent, title, text, *args, **kwargs):
            asked.append(text)
            return QMessageBox.StandardButton.Cancel

        monkeypatch.setattr(QMessageBox, "question", staticmethod(question))
        _reload_action(window).trigger()
        assert asked and "stops the running jobs" in asked[0]
        assert session.window is window
        assert not job.token.cancelled
    finally:
        job.finish()
        window.jobs.release(job.id)


@pytest.mark.usefixtures("fake_tool_identities")
def test_reload_twice_destroys_both_replaced_windows(qtbot, tmp_path):
    session, first = _open(qtbot, tmp_path)
    destroyed = []
    first.destroyed.connect(lambda *_a: destroyed.append(first))

    _reload_action(first).trigger()
    second = _reloaded(qtbot, session, first)
    second.destroyed.connect(lambda *_a: destroyed.append(second))
    qtbot.waitUntil(lambda: not second.jobs.busy, timeout=5000)

    _reload_action(second).trigger()
    third = _reloaded(qtbot, session, second)
    qtbot.waitUntil(lambda: len(destroyed) == 2, timeout=20000)
    assert destroyed == [first, second]
    assert session._retired == []
    assert session.window is third


@pytest.mark.usefixtures("fake_tool_identities")
def test_the_swap_waits_for_the_load_thread_to_finish(qtbot, tmp_path, monkeypatch):
    import threading

    from longhaul.gui.session import LoadWorker

    session, window = _open(qtbot, tmp_path)
    gate = threading.Event()
    emitted = threading.Event()

    def held_run(self):
        self.done.emit(self._session.load())
        emitted.set()
        gate.wait(30)

    monkeypatch.setattr(LoadWorker, "run", held_run)
    _reload_action(window).trigger()
    qtbot.waitUntil(emitted.is_set, timeout=20000)
    qtbot.wait(300)  # done is delivered, but the thread has not returned
    assert session.window is window
    gate.set()
    _reloaded(qtbot, session, window)


@pytest.mark.usefixtures("fake_tool_identities")
def test_a_replaced_window_survives_its_threads(qtbot, tmp_path, monkeypatch):
    import threading

    from PyQt6.QtCore import QThread

    class Blocked(QThread):
        def __init__(self, gate):
            super().__init__()
            self._gate = gate
            self.token = CancelToken()

        def run(self):
            self._gate.wait(30)

    session, window = _open(qtbot, tmp_path)
    destroyed = []
    window.destroyed.connect(lambda *_a: destroyed.append(window))
    monkeypatch.setattr("longhaul.gui.main_window.SHUTDOWN_TIMEOUT_S", 0.2)
    monkeypatch.setattr(QMessageBox, "question",
                        staticmethod(lambda *a, **k: QMessageBox.StandardButton.Yes))
    gate = threading.Event()
    blocked = Blocked(gate)
    window._workers.append(blocked)
    blocked.start()
    try:
        _reload_action(window).trigger()
        qtbot.waitUntil(lambda: session.window is not window, timeout=20000)
        qtbot.wait(500)  # several drain retries pass; close is not accepted
        assert window in session._retired
        assert destroyed == []
    finally:
        gate.set()
        blocked.wait(10000)
    qtbot.waitUntil(lambda: destroyed == [window], timeout=20000)
    assert window not in session._retired


@pytest.mark.usefixtures("fake_tool_identities")
def test_reload_reopens_the_file_loaded_in_the_tab(qtbot, tmp_path, monkeypatch):
    from longhaul.gui import main_window as main_window_module
    from longhaul.solve_file import SolveFile, dump_solve

    session, window = _open(qtbot, tmp_path)
    second = tmp_path / "second.toml"
    second.write_text(dump_solve(SolveFile({"length_um": 4321.0})))
    monkeypatch.setattr(main_window_module.QFileDialog, "getOpenFileName",
                        staticmethod(lambda *a, **k: (str(second), "")))
    window.load_button.click()
    assert session.solve_path == second.resolve()
    assert window.current_path == second.resolve()
    _reload_action(window).trigger()
    new = _reloaded(qtbot, session, window)
    assert new.route().length_um == 4321.0
    assert new.current_path == second.resolve()
    assert new.save_now_button.isEnabled()


def test_reload_action_disabled_without_a_session(qtbot, pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path / "cache")
    window = MainWindow(tech, solve_fn=fake_solve, debounce_ms=0)
    qtbot.addWidget(keep_alive(window))
    assert not _reload_action(window).isEnabled()


@pytest.mark.usefixtures("fake_tool_identities")
def test_closing_during_a_reload_defers_until_the_worker_finishes(
        qtbot, tmp_path, monkeypatch):
    import threading

    from longhaul.gui.session import LoadWorker

    session, window = _open(qtbot, tmp_path)
    gate = threading.Event()
    emitted = threading.Event()
    close_calls = []
    real_close = session.close
    monkeypatch.setattr(
        session, "close",
        lambda: (close_calls.append(1), real_close())[1])

    def held_run(self):
        self.done.emit(self._session.load())
        emitted.set()
        gate.wait(30)

    monkeypatch.setattr(LoadWorker, "run", held_run)
    monkeypatch.setattr("longhaul.gui.main_window.SHUTDOWN_TIMEOUT_S", 0.2)
    _reload_action(window).trigger()
    qtbot.waitUntil(emitted.is_set, timeout=20000)
    qtbot.wait(200)
    assert window._reload_worker is not None and window._reload_worker.isRunning()
    assert getattr(window, "_reload_cancel", None) is not None

    window.close()

    # The close was refused while the reload load was still in flight, and
    # the session was not closed out from under the worker.
    assert window.isVisible()
    assert close_calls == []
    assert window._reload_cancel.cancelled

    gate.set()
    qtbot.waitUntil(lambda: not window.isVisible(), timeout=10000)
    assert close_calls


@pytest.mark.usefixtures("fake_tool_identities")
def test_closing_twice_during_a_reload_never_crashes_on_reconnect(
        qtbot, tmp_path, monkeypatch):
    import threading

    from longhaul.gui.session import LoadWorker

    _session, window = _open(qtbot, tmp_path)
    gate = threading.Event()
    emitted = threading.Event()

    def held_run(self):
        self.done.emit(self._session.load())
        emitted.set()
        gate.wait(30)

    monkeypatch.setattr(LoadWorker, "run", held_run)
    monkeypatch.setattr("longhaul.gui.main_window.SHUTDOWN_TIMEOUT_S", 0.2)
    _reload_action(window).trigger()
    qtbot.waitUntil(emitted.is_set, timeout=20000)
    qtbot.wait(200)
    assert window._reload_worker is not None and window._reload_worker.isRunning()

    window.close()
    window.close()

    assert window.isVisible()
    gate.set()
    qtbot.waitUntil(lambda: not window.isVisible(), timeout=10000)


@pytest.mark.usefixtures("fake_tool_identities")
def test_session_close_defers_log_detach_while_a_retired_window_drains(
        qtbot, tmp_path, monkeypatch):
    import logging
    import threading

    from PyQt6.QtCore import QThread

    from longhaul.logging_setup import logger as _logger

    class Blocked(QThread):
        def __init__(self, gate):
            super().__init__()
            self._gate = gate
            self.token = CancelToken()

        def run(self):
            self._gate.wait(30)

    session, window = _open(qtbot, tmp_path)
    gate = threading.Event()
    blocked = Blocked(gate)
    window._workers.append(blocked)
    blocked.start()
    monkeypatch.setattr(QMessageBox, "question",
                        staticmethod(lambda *a, **k: QMessageBox.StandardButton.Yes))
    monkeypatch.setattr("longhaul.gui.main_window.SHUTDOWN_TIMEOUT_S", 0.2)
    try:
        _reload_action(window).trigger()
        qtbot.waitUntil(lambda: session.window is not window, timeout=20000)
        qtbot.wait(300)
        assert window in session._retired

        session.close()

        handlers = [h for h in _logger().handlers
                    if isinstance(h, logging.FileHandler)
                    and Path(h.baseFilename) == session.log_path.resolve()]
        assert handlers, "gui.log handler detached while a retired window drains"
        assert session._detach_log is not None
    finally:
        gate.set()
        blocked.wait(10000)
    qtbot.waitUntil(lambda: not session._retired, timeout=20000)
    assert session._detach_log is None
    handlers = [h for h in _logger().handlers
                if isinstance(h, logging.FileHandler)
                and Path(h.baseFilename) == session.log_path.resolve()]
    assert handlers == []


# --- config updates on open and reload ----------------------------------------

_DEMO_DIR = Path(__file__).resolve().parent.parent / "src" / "longhaul" / "demo"


def _without_key(text, dotted):
    import tomlkit

    doc = tomlkit.parse(text)
    parts = dotted.split(".")
    node = doc
    for part in parts[:-1]:
        node = node[part]
    del node[parts[-1]]
    return tomlkit.dumps(doc)


def _fake_loaded(pdk, tmp_path):
    return (fake_tech(pdk, tmp_path / "tech"), None, None, None)


def _gui_notice_enabled(monkeypatch, hooks, wrapper=None):
    from longhaul import config_update

    real = hooks.gui
    if wrapper is not None:
        def hooked(path):
            return wrapper(path, real)
        monkeypatch.setattr(config_update, "config_notice_gui", hooked)
    else:
        monkeypatch.setattr(config_update, "config_notice_gui", real)


def test_the_gui_reports_missing_options_and_never_writes(
        qtbot, pdk, tmp_path, monkeypatch, _no_config_update):
    text = _without_key((_DEMO_DIR / "demo.toml").read_text(), "solve.probe_window")
    path = _demo_copy(tmp_path, text)
    order = []
    _gui_notice_enabled(monkeypatch, _no_config_update,
                        lambda p, real: (order.append("notice"), real(p))[1])
    monkeypatch.setattr(QMessageBox, "warning",
                        staticmethod(lambda *a, **k: pytest.fail("warned instead of reporting")))
    loaded = _fake_loaded(pdk, tmp_path)
    session = GuiSession(path)
    monkeypatch.setattr(session, "load",
                        lambda *a, **k: (order.append("load"), loaded)[1])
    window = session.open_window(solve_fn=fake_solve, debounce_ms=0)
    keep_alive(window)
    assert order == ["notice", "load"]
    assert path.read_text() == text
    assert not path.with_name(path.name + ".bak").exists()
    status = window.status_text()
    assert f"{path.resolve()} was not updated" in status
    assert "this run uses `solve.probe_window = 2`" in status
    assert f"longhaul check --config {path.resolve()} --update" in status


def test_the_gui_reports_missing_options_when_not_writable(
        qtbot, pdk, tmp_path, monkeypatch, _no_config_update):
    text = _without_key((_DEMO_DIR / "demo.toml").read_text(), "solve.probe_window")
    path = _demo_copy(tmp_path, text)
    path.chmod(0o444)
    try:
        _gui_notice_enabled(monkeypatch, _no_config_update)
        monkeypatch.setattr(QMessageBox, "warning",
                            staticmethod(lambda *a, **k: pytest.fail("warned instead of reporting")))
        loaded = _fake_loaded(pdk, tmp_path)
        session = GuiSession(path)
        monkeypatch.setattr(session, "load", lambda *a, **k: loaded)
        window = session.open_window(solve_fn=fake_solve, debounce_ms=0)
        keep_alive(window)
        assert "was not updated" in window.status_text()
        assert "this run uses `solve.probe_window = 2`" in window.status_text()
        assert path.read_text() == text
    finally:
        path.chmod(0o644)


def test_the_gui_reports_missing_options_again_on_reload(
        qtbot, pdk, tmp_path, monkeypatch, _no_config_update):
    text = _without_key((_DEMO_DIR / "demo.toml").read_text(), "solve.probe_window")
    path = _demo_copy(tmp_path, text)
    results = []
    _gui_notice_enabled(
        monkeypatch, _no_config_update,
        lambda p, real: (results.append(real(p)), results[-1])[1])
    monkeypatch.setattr(QMessageBox, "warning",
                        staticmethod(lambda *a, **k: pytest.fail("warned instead of reporting")))
    loaded = _fake_loaded(pdk, tmp_path)
    session = GuiSession(path)
    monkeypatch.setattr(session, "load", lambda *a, **k: loaded)
    window = session.open_window(solve_fn=fake_solve, debounce_ms=5000)
    keep_alive(window)
    assert results[0] and "was not updated" in results[0]
    assert "was not updated" in window.status_text()

    _reload_action(window).trigger()
    new = _reloaded(qtbot, session, window)
    keep_alive(new)
    assert len(results) == 2 and results[1] == results[0]
    assert path.read_text() == text
    assert not path.with_name(path.name + ".bak").exists()
    assert "was not updated" in new.status_text()


def test_a_bad_config_startup_error_names_the_check_commands(
        tmp_path, monkeypatch):
    from PyQt6.QtCore import QCoreApplication

    from longhaul.errors import ConfigError

    shown = []
    monkeypatch.setattr(QCoreApplication, "exit", lambda *_a: None)
    monkeypatch.setattr("longhaul.gui.show_startup_error", shown.append)
    (tmp_path / "cfg.toml").write_text("bogus = true\n")
    session = GuiSession(tmp_path / "cfg.toml")
    session._fail_start(ConfigError("bogus"), None)
    assert shown == [session.startup_error]
    lines = session.startup_error.splitlines()
    assert lines[0] == "bogus"
    assert lines[1] == (f"run: longhaul check --config {tmp_path / 'cfg.toml'}   "
                        "(lists every problem and the options this config lacks)")
    assert lines[2] == (f"run: longhaul check --config {tmp_path / 'cfg.toml'} --update   "
                        "(adds the missing options at their defaults; needs a config "
                        "that otherwise validates)")


def test_the_gui_notice_lists_the_options_the_run_uses(
        tmp_path, _no_config_update, monkeypatch):
    from longhaul import config_update

    path = _demo_copy(tmp_path, _without_key(
        (_DEMO_DIR / "demo.toml").read_text(), "solve.probe_window"))
    monkeypatch.setattr(config_update, "config_notice_gui", _no_config_update.gui)

    notice = config_update.config_notice_gui(path)

    assert notice is not None
    assert "this run uses `solve.probe_window = 2`" in notice
    assert "prompt_before_overwrite" not in notice
    assert f"longhaul check --config {path.resolve()} --update" in notice
    assert "probe_window = 2" not in path.read_text()


@pytest.mark.usefixtures("fake_tool_identities")
def test_the_reload_worker_is_joined_before_it_is_released(qtbot, tmp_path, monkeypatch):
    from longhaul.gui.session import LoadWorker

    joined = []
    original = LoadWorker.wait

    def spy(self, *args):
        joined.append(args)
        return original(self, *args)

    session, window = _open(qtbot, tmp_path)
    monkeypatch.setattr(LoadWorker, "wait", spy)
    _reload_action(window).trigger()
    _reloaded(qtbot, session, window)
    assert () in joined
    assert window._reload_worker is None
