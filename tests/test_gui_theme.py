"""Selectable GUI themes: registry, contrast, config/CLI wiring and View > Theme."""

from __future__ import annotations

import logging
import re
import tomllib
from pathlib import Path

import pytest
from conftest import CONFIG
from PyQt6.QtCore import Qt
from PyQt6.QtGui import QColor, QPalette
from PyQt6.QtWidgets import QApplication, QMessageBox

from longhaul.config import ConfigError, load_config
from longhaul.gui.main_window import MainWindow
from longhaul.gui.session import GuiSession
from longhaul.gui.theme import THEMES, current_theme


@pytest.fixture(autouse=True)
def _restore_theme(qapp):
    original_palette = qapp.palette()
    original_stylesheet = qapp.styleSheet()
    original_style = qapp.style().objectName()
    native_dialogs = qapp.testAttribute(Qt.ApplicationAttribute.AA_DontUseNativeDialogs)
    try:
        yield
    finally:
        qapp.setStyleSheet(original_stylesheet)
        qapp.styleHints().unsetColorScheme()
        qapp.setAttribute(Qt.ApplicationAttribute.AA_DontUseNativeDialogs, native_dialogs)
        qapp.setStyle(original_style)
        qapp.setPalette(original_palette)


@pytest.fixture
def _sessions(qtbot, monkeypatch):
    created: list[GuiSession] = []
    real_init = GuiSession.__init__

    def tracking_init(self, *args, **kwargs):
        real_init(self, *args, **kwargs)
        created.append(self)

    monkeypatch.setattr(GuiSession, "__init__", tracking_init)
    yield created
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


def _relative_luminance(hex_colour: str) -> float:
    value = hex_colour.lstrip("#")
    channels = [int(value[i:i + 2], 16) / 255.0 for i in (0, 2, 4)]
    linear = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4
              for c in channels]
    return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]


def _contrast(a: str, b: str) -> float:
    high, low = sorted((_relative_luminance(a), _relative_luminance(b)), reverse=True)
    return (high + 0.05) / (low + 0.05)


def _rgb_distance(a: str, b: str) -> float:
    ca, cb = QColor(a), QColor(b)
    return ((ca.red() - cb.red()) ** 2 + (ca.green() - cb.green()) ** 2
            + (ca.blue() - cb.blue()) ** 2) ** 0.5


def test_theme_registry_and_default(qapp):
    from longhaul.gui.theme import DEFAULT_THEME, Theme, _stylesheet, install_theme

    assert DEFAULT_THEME == "longhaul"
    assert list(THEMES) == ["longhaul", "racing"]
    assert all(isinstance(theme, Theme) for theme in THEMES.values())
    longhaul = THEMES["longhaul"]
    assert (longhaul.window, longhaul.base, longhaul.accent) == (
        "#101826", "#0c1421", "#73ead3")
    assert longhaul.plot.series[0] == "#62d9f4"
    racing = THEMES["racing"]
    assert racing.label == "Racing"
    assert racing.window.startswith("#0b") and racing.accent == "#fdd900"
    assert racing.warning == "#ff9f43"  # orange: yellow is the accent
    assert racing.error != racing.accent

    # No install: Longhaul is the default active theme.
    assert current_theme() is longhaul
    install_theme(qapp)
    assert current_theme() is longhaul
    assert qapp.palette().color(QPalette.ColorRole.Window).name() == longhaul.window
    install_theme(qapp, "racing")
    assert current_theme() is racing
    assert qapp.palette().color(QPalette.ColorRole.Window).name() == racing.window
    assert qapp.styleSheet() == _stylesheet(racing)


@pytest.mark.parametrize("name", sorted(THEMES))
def test_every_theme_meets_contrast_targets(name):
    theme = THEMES[name]
    surfaces = (theme.window, theme.base, theme.panel, theme.control)
    for surface in surfaces:
        for ink in (theme.ink, theme.muted):
            assert _contrast(ink, surface) >= 4.5, (name, ink, surface)
        assert _contrast(theme.disabled, surface) >= 3.0, (name, "disabled", surface)
        assert _contrast(theme.indicator_border, surface) >= 3.0, (
            name, "indicator_border", surface)
        assert _contrast(theme.accent, surface) >= 3.0, (name, "accent", surface)
    assert _contrast(theme.on_accent, theme.accent) >= 4.5, name
    assert _contrast(theme.ink, theme.selection) >= 4.5, name


def test_plot_series_and_error_roles():
    for theme in THEMES.values():
        assert len(theme.plot.series) == 8
        assert len(set(theme.plot.series)) == 8
        assert theme.plot.failed == theme.error
    racing = THEMES["racing"]
    assert _rgb_distance(racing.error, racing.accent) > 100
    assert _rgb_distance(racing.error, racing.warning) > 100
    # The Racing plot palette leads with yellow and holds no red: yellow, silver and a light blue.
    assert "#fdd900" in racing.plot.series
    assert "#c7d0e4" in racing.plot.series
    assert "#4da3ff" in racing.plot.series
    assert racing.plot.series[0] == racing.accent == "#fdd900"
    assert racing.warning != racing.accent


def test_gui_theme_config_parses_default_and_valid(tmp_path):
    from helpers import _demo_text

    assert load_config(CONFIG).theme == "longhaul"
    path = tmp_path / "theme.toml"
    path.write_text(_demo_text() + '\n[gui]\ntheme = "racing"\n')
    assert load_config(path).theme == "racing"


def test_gui_theme_config_unknown_warns_and_uses_default(tmp_path, caplog):
    from helpers import _demo_text

    path = tmp_path / "theme.toml"
    path.write_text(_demo_text() + '\n[gui]\ntheme = "bogus"\n')
    with caplog.at_level(logging.WARNING, logger="longhaul"):
        assert load_config(path).theme == "longhaul"
    warnings = [record.getMessage() for record in caplog.records
                if record.levelno == logging.WARNING
                and record.name.startswith("longhaul")]
    assert any("bogus" in message and "longhaul" in message
               and "racing" in message for message in warnings)


def test_gui_theme_config_rejects_non_string(tmp_path):
    from helpers import _demo_text

    path = tmp_path / "theme.toml"
    path.write_text(_demo_text() + "\n[gui]\ntheme = 3\n")
    with pytest.raises(ConfigError, match=r"gui\.theme"):
        load_config(path)


def test_update_gui_theme_saves_comments_and_numbers_backups(tmp_path):
    from helpers import _demo_text

    from longhaul.config_update import update_gui_theme

    original = _demo_text()
    path = tmp_path / "theme.toml"
    path.write_text(original)
    update_gui_theme(path, "racing")
    assert load_config(path).theme == "racing"
    text = path.read_text()
    assert 'theme = "racing"' in text and "# " in text
    assert path.with_name(path.name + ".bak").read_text() == original
    second = text
    update_gui_theme(path, "longhaul")
    assert load_config(path).theme == "longhaul"
    assert path.with_name(path.name + ".bak").read_text() == original
    assert path.with_name(path.name + ".bak.1").read_text() == second


def test_no_hex_colours_outside_theme_definitions():
    gui_dir = Path(__file__).resolve().parents[1] / "src" / "longhaul" / "gui"
    hex_colour = re.compile(r"#[0-9a-fA-F]{6}(?![0-9a-fA-F])")
    offenders = []
    for path in sorted(gui_dir.rglob("*.py")):
        if path.name == "theme.py":
            continue
        for line_no, line in enumerate(path.read_text().splitlines(), 1):
            if hex_colour.search(line):
                offenders.append(f"{path.relative_to(gui_dir)}:{line_no}: {line.strip()}")
    assert not offenders, "hex colours outside theme.py:\n" + "\n".join(offenders)


def test_gui_theme_cli_flag_choices_and_startup(qapp, tmp_path, monkeypatch):
    from helpers import fake_app_exec

    from longhaul.cli import _parser, main

    args = _parser().parse_args(["gui", "--config", str(CONFIG), "--theme", "racing"])
    assert args.theme == "racing"
    with pytest.raises(SystemExit):
        _parser().parse_args(["gui", "--config", str(CONFIG), "--theme", "bogus"])

    seen: dict = {}

    class FakeSession:
        def __init__(self, config_path, **kwargs):
            seen["config"] = config_path
            seen["theme_arg"] = kwargs.get("theme")
            self.on_cache_from_report = None
            self.startup_error = None

        def start(self):
            seen["started_theme"] = current_theme().name
            app = QApplication.instance()
            assert isinstance(app, QApplication)
            seen["window_color"] = app.palette().color(
                QPalette.ColorRole.Window).name()

        def close(self):
            seen["closed"] = True

    monkeypatch.setattr("longhaul.gui.session.GuiSession", FakeSession)
    fake_app_exec(monkeypatch, lambda: "started_theme" in seen)
    assert main(["gui", "--config", str(CONFIG), "--theme", "racing"]) == 0
    assert seen["theme_arg"] == "racing"
    assert seen["started_theme"] == "racing"
    assert seen["window_color"] == THEMES["racing"].window
    assert seen["closed"] is True

    # Without --theme the config's [gui] theme is installed before the session.
    cfg = tmp_path / "startup-theme.toml"
    cfg.write_text('[gui]\ntheme = "racing"\n')
    seen.clear()
    fake_app_exec(monkeypatch, lambda: "started_theme" in seen)
    assert main(["gui", "--config", str(cfg)]) == 0
    assert seen["theme_arg"] is None
    assert seen["started_theme"] == "racing"


def _theme_action(window, label):
    menu_bar = window.menuBar()
    view = next(a.menu() for a in menu_bar.actions() if a.text() == "View")
    theme_menu = next(a.menu() for a in view.actions() if a.text() == "Theme")
    return next(a for a in theme_menu.actions() if a.text() == label)


def _session_window(qtbot, pdk, tmp_path, monkeypatch, text):
    from helpers import fake_solve, fake_tech, keep_alive

    cfg_path = tmp_path / "theme.toml"
    cfg_path.write_text(text)
    session = GuiSession(cfg_path)

    def load(*args, **kwargs):
        tech = fake_tech(pdk, tmp_path)
        tech.cfg = load_config(cfg_path)
        return tech, None, None, None

    monkeypatch.setattr(session, "load", load)
    window = session.open_window(solve_fn=fake_solve, debounce_ms=0)
    keep_alive(window)
    window.show()
    qtbot.waitUntil(lambda: not window.jobs.busy, timeout=5000)
    return session, window, cfg_path


def test_view_theme_switches_palette_and_saves_config(
        qtbot, pdk, tmp_path, monkeypatch, qapp, _sessions):
    from helpers import _demo_text, keep_alive

    original = _demo_text()
    session, window, cfg_path = _session_window(
        qtbot, pdk, tmp_path, monkeypatch, original)
    menu_bar = window.menuBar()
    assert [action.text() for action in menu_bar.actions()] == [
        "File", "View", "Tools", "Help"]
    assert current_theme().name == "longhaul"
    assert not _theme_action(window, "Racing").isChecked()
    assert _theme_action(window, "Longhaul").isChecked()

    _theme_action(window, "Racing").trigger()
    qtbot.waitUntil(
        lambda: session.window is not None and session.window is not window,
        timeout=20000)
    new = session.window
    keep_alive(new)
    assert isinstance(new, MainWindow)
    assert current_theme().name == "racing"
    assert qapp.palette().color(QPalette.ColorRole.Window).name() == (
        THEMES["racing"].window)
    assert _theme_action(new, "Racing").isChecked()
    data = tomllib.loads(cfg_path.read_text())
    assert data["gui"]["theme"] == "racing"
    assert cfg_path.with_name(cfg_path.name + ".bak").read_text() == original
    assert load_config(cfg_path).theme == "racing"


def test_view_theme_busy_cancel_keeps_theme_and_config(
        qtbot, pdk, tmp_path, monkeypatch, _sessions):
    from helpers import _demo_text

    original = _demo_text()
    _session, window, cfg_path = _session_window(
        qtbot, pdk, tmp_path, monkeypatch, original)
    asked = []
    monkeypatch.setattr(window, "_busy_for_reload", lambda: True)
    monkeypatch.setattr(
        QMessageBox, "question",
        staticmethod(lambda *args, **kwargs: (asked.append(args),
                                              QMessageBox.StandardButton.Cancel)[1]))
    _theme_action(window, "Racing").trigger()
    assert asked
    assert asked[0][1] == "Reload config"
    assert window._reload_worker is None
    assert current_theme().name == "longhaul"
    assert cfg_path.read_text() == original
    assert not cfg_path.with_name(cfg_path.name + ".bak").exists()
    assert _theme_action(window, "Longhaul").isChecked()
    assert not _theme_action(window, "Racing").isChecked()


def test_switching_back_to_longhaul_uses_the_default_palette(
        qtbot, pdk, tmp_path, monkeypatch, qapp, _sessions):
    from helpers import _demo_text

    text = _demo_text() + '\n[gui]\ntheme = "racing"\n'
    session, window, cfg_path = _session_window(
        qtbot, pdk, tmp_path, monkeypatch, text)
    assert current_theme().name == "racing"
    assert _theme_action(window, "Racing").isChecked()

    _theme_action(window, "Longhaul").trigger()
    qtbot.waitUntil(
        lambda: session.window is not None and session.window is not window,
        timeout=20000)
    assert current_theme().name == "longhaul"
    assert qapp.palette().color(QPalette.ColorRole.Window).name() == (
        THEMES["longhaul"].window)
    assert tomllib.loads(cfg_path.read_text())["gui"]["theme"] == "longhaul"
    assert cfg_path.with_name(cfg_path.name + ".bak").read_text() == text
