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


def _with_prompt(text):
    assert "prompt_before_overwrite = false" in text
    return text.replace("prompt_before_overwrite = false",
                        "prompt_before_overwrite = true", 1)


def _fake_loaded(pdk, tmp_path):
    return (fake_tech(pdk, tmp_path / "tech"), None, None, None)


def _gui_update_enabled(monkeypatch, hooks, wrapper=None):
    from longhaul import config_update

    real = hooks.gui
    if wrapper is not None:
        def hooked(path, parent=None):
            return wrapper(path, parent, real)
        monkeypatch.setattr(config_update, "update_config_gui", hooked)
    else:
        monkeypatch.setattr(config_update, "update_config_gui", real)


def test_the_gui_updates_a_writable_config_silently_and_says_so(
        qtbot, pdk, tmp_path, monkeypatch, _no_config_update):
    import tomllib

    text = _without_key((_DEMO_DIR / "demo.toml").read_text(), "solve.probe_window")
    path = _demo_copy(tmp_path, text)
    order = []
    _gui_update_enabled(monkeypatch, _no_config_update,
                        lambda p, parent, real: (order.append("update"), real(p, parent))[1])
    monkeypatch.setattr(QMessageBox, "warning",
                        staticmethod(lambda *a, **k: pytest.fail("warned on a writable config")))
    from longhaul import config_update
    monkeypatch.setattr(config_update, "_ask_update",
                        lambda *a, **k: pytest.fail("asked with the prompt off"))
    loaded = _fake_loaded(pdk, tmp_path)
    session = GuiSession(path)
    monkeypatch.setattr(session, "load",
                        lambda *a, **k: (order.append("load"), loaded)[1])
    window = session.open_window(solve_fn=fake_solve, debounce_ms=0)
    keep_alive(window)
    assert order == ["update", "load"]
    assert tomllib.loads(path.read_text())["solve"]["probe_window"] == 2
    backup = path.with_name(path.name + ".bak")
    assert backup.read_text() == text
    assert window.status_text() == (
        f"updated {path.resolve()}: 1 new options added (backup {backup.name})")


def test_the_gui_warns_when_the_config_is_not_writable(
        qtbot, pdk, tmp_path, monkeypatch, _no_config_update):
    text = _without_key((_DEMO_DIR / "demo.toml").read_text(), "solve.probe_window")
    path = _demo_copy(tmp_path, text)
    path.chmod(0o444)
    try:
        _gui_update_enabled(monkeypatch, _no_config_update)
        warnings = []

        def warning(parent, title, message, *a, **k):
            warnings.append((title, message))
            return QMessageBox.StandardButton.Ok

        monkeypatch.setattr(QMessageBox, "warning", staticmethod(warning))
        loaded = _fake_loaded(pdk, tmp_path)
        session = GuiSession(path)
        monkeypatch.setattr(session, "load", lambda *a, **k: loaded)
        window = session.open_window(solve_fn=fake_solve, debounce_ms=0)
        keep_alive(window)
        assert len(warnings) == 1
        title, message = warnings[0]
        assert title == "Config not updated"
        assert "not writable" in message
        assert "this run uses `solve.probe_window = 2`" in message
        assert path.read_text() == text
        assert window is not None  # the load goes on with the defaults
    finally:
        path.chmod(0o644)


def test_the_gui_prompts_and_updates_on_update(
        qtbot, pdk, tmp_path, monkeypatch, _no_config_update):
    text = _with_prompt(_without_key((_DEMO_DIR / "demo.toml").read_text(),
                                     "solve.probe_window"))
    path = _demo_copy(tmp_path, text)
    _gui_update_enabled(monkeypatch, _no_config_update)
    from longhaul import config_update
    asked = []

    def answer(parent, asked_path, missing):
        asked.append((asked_path, [o.key for o in missing.options]))
        return True

    monkeypatch.setattr(config_update, "_ask_update", answer)
    monkeypatch.setattr(QMessageBox, "warning",
                        staticmethod(lambda *a, **k: pytest.fail("warned on a writable config")))
    loaded = _fake_loaded(pdk, tmp_path)
    session = GuiSession(path)
    monkeypatch.setattr(session, "load", lambda *a, **k: loaded)
    window = session.open_window(solve_fn=fake_solve, debounce_ms=0)
    keep_alive(window)
    assert asked == [(path.resolve(), ["solve.probe_window"])]
    assert "probe_window = 2" in path.read_text()
    assert path.with_name(path.name + ".bak").exists()
    assert window.status_text().startswith(f"updated {path.resolve()}: ")


def test_the_gui_not_now_keeps_the_file_and_asks_again_on_reload(
        qtbot, pdk, tmp_path, monkeypatch, _no_config_update):
    text = _with_prompt(_without_key((_DEMO_DIR / "demo.toml").read_text(),
                                     "solve.probe_window"))
    path = _demo_copy(tmp_path, text)
    _gui_update_enabled(monkeypatch, _no_config_update)
    from longhaul import config_update
    asked = []

    def answer(parent, asked_path, missing):
        asked.append(asked_path)
        return False

    monkeypatch.setattr(config_update, "_ask_update", answer)
    loaded = _fake_loaded(pdk, tmp_path)
    session = GuiSession(path)
    monkeypatch.setattr(session, "load", lambda *a, **k: loaded)
    window = session.open_window(solve_fn=fake_solve, debounce_ms=0)
    keep_alive(window)
    assert len(asked) == 1
    assert path.read_text() == text
    assert not path.with_name(path.name + ".bak").exists()
    assert not window.status_text().startswith("updated ")

    _reload_action(window).trigger()
    new = _reloaded(qtbot, session, window)
    keep_alive(new)
    assert len(asked) == 2
    assert path.read_text() == text


def test_a_second_reload_after_an_update_shows_nothing(
        qtbot, pdk, tmp_path, monkeypatch, _no_config_update):
    text = _without_key((_DEMO_DIR / "demo.toml").read_text(), "solve.probe_window")
    path = _demo_copy(tmp_path, text)
    results = []
    _gui_update_enabled(
        monkeypatch, _no_config_update,
        lambda p, parent, real: (results.append(real(p, parent)), results[-1])[1])
    monkeypatch.setattr(QMessageBox, "warning",
                        staticmethod(lambda *a, **k: pytest.fail("showed a warning")))
    from longhaul import config_update
    monkeypatch.setattr(config_update, "_ask_update",
                        lambda *a, **k: pytest.fail("asked again after the update"))
    loaded = _fake_loaded(pdk, tmp_path)
    session = GuiSession(path)
    monkeypatch.setattr(session, "load", lambda *a, **k: loaded)
    window = session.open_window(solve_fn=fake_solve, debounce_ms=0)
    keep_alive(window)
    updated = path.read_text()
    assert results[0] and results[0].startswith(f"updated {path.resolve()}: ")
    assert window.status_text().startswith("updated ")

    _reload_action(window).trigger()
    new = _reloaded(qtbot, session, window)
    keep_alive(new)
    assert results == [results[0], None]
    assert path.read_text() == updated
    assert not new.status_text().startswith("updated ")


def test_the_update_question_lists_the_options_with_update_and_not_now(
        tmp_path, monkeypatch, _no_config_update):
    from longhaul import config_update

    path = _demo_copy(tmp_path, _without_key(
        (_DEMO_DIR / "demo.toml").read_text(), "solve.probe_window"))
    from longhaul.config_update import missing_options

    missing = missing_options(path)
    created = []

    class _Button:
        def __init__(self, label):
            self.label = label

    class _Box:
        Icon = type("Icon", (), {"Question": object()})
        ButtonRole = type("ButtonRole", (), {"AcceptRole": object(), "RejectRole": object()})

        def __init__(self, parent):
            self.parent = parent
            self.buttons = []
            created.append(self)

        def setIcon(self, icon):
            self.icon = icon

        def setWindowTitle(self, title):
            self.title = title

        def setText(self, text):
            self.text = text

        def setInformativeText(self, text):
            self.info = text

        def addButton(self, label, role):
            button = _Button(label)
            self.buttons.append(button)
            return button

        def setDefaultButton(self, button):
            self.default = button

        def exec(self):
            return 0

        def clickedButton(self):
            return self.buttons[0]

    import PyQt6.QtWidgets as widgets

    monkeypatch.setattr(widgets, "QMessageBox", _Box)
    assert config_update._ask_update(None, path.resolve(), missing) is True
    box = created[0]
    assert box.title == "Update config"
    assert box.text == f"Add 1 new option to {path.resolve()}?"
    assert "solve.probe_window = 2" in box.info
    assert [b.label for b in box.buttons] == ["Update", "Not now"]
    assert box.default is box.buttons[1]
