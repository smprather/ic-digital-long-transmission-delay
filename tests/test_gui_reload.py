"""File > Reload config: restart semantics over the session's LibertyCache."""

from pathlib import Path

import liberty_tools
from helpers import fake_solve, fake_tech, keep_alive
from PyQt6.QtWidgets import QMessageBox

from longhaul.gui.jobs import SOLVE
from longhaul.gui.main_window import MainWindow
from longhaul.gui.session import GuiSession
from longhaul.ngspice import CancelToken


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
    return session, window


def _reload_action(window):
    file_menu = window.menuBar().actions()[0].menu()
    return next(a for a in file_menu.actions() if a.text().startswith("Reload config"))


def _reloaded(qtbot, session, old):
    qtbot.waitUntil(lambda: session.window is not None and session.window is not old,
                    timeout=20000)
    return session.window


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
    assert not window.isVisible()
    assert calls == []  # unchanged Liberty files are not re-parsed


def test_reload_keeps_geometry_and_current_tab(qtbot, tmp_path):
    session, window = _open(qtbot, tmp_path)
    window.resize(900, 700)
    window.main_tabs.setCurrentIndex(1)

    _reload_action(window).trigger()
    new = _reloaded(qtbot, session, window)
    assert new.size() == window.size()
    assert new.main_tabs.currentIndex() == 1
    assert not window.isVisible()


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


def test_reload_twice_destroys_both_replaced_windows(qtbot, tmp_path):
    session, first = _open(qtbot, tmp_path)
    destroyed = []
    first.destroyed.connect(lambda *_a: destroyed.append(first))

    _reload_action(first).trigger()
    second = _reloaded(qtbot, session, first)
    second.destroyed.connect(lambda *_a: destroyed.append(second))

    _reload_action(second).trigger()
    third = _reloaded(qtbot, session, second)
    qtbot.waitUntil(lambda: len(destroyed) == 2, timeout=20000)
    assert destroyed == [first, second]
    assert session._retired == []
    assert session.window is third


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


def test_reload_action_disabled_without_a_session(qtbot, pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path / "cache")
    window = MainWindow(tech, solve_fn=fake_solve, debounce_ms=0)
    qtbot.addWidget(keep_alive(window))
    assert not _reload_action(window).isEnabled()
