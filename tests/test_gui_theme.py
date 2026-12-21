"""Selectable GUI themes: registry, contrast, config/CLI wiring and View > Theme."""

from __future__ import annotations

import dataclasses
import hashlib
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
from longhaul.gui.theme import (
    BODY_TEXT,
    CONTRAST_MINIMUM,
    DECORATION,
    LARGE_TEXT_OR_GRAPHIC,
    SLOT_CLASSES,
    SLOT_SURFACES,
    THEMES,
    SchematicColors,
    current_theme,
)
from longhaul.sweep_plot import PlotStyle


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


def _theme_slots(theme) -> dict[str, tuple[str, ...]]:
    """Every colour slot a theme declares, flattening PlotStyle/SchematicColors."""
    out: dict[str, tuple[str, ...]] = {}
    for field in dataclasses.fields(theme):
        if field.name in ("name", "label", "plot", "schematic"):
            continue
        value = getattr(theme, field.name)
        if field.name == "heat_stops":
            out["heat_stops"] = tuple(value)
        elif isinstance(value, str):
            out[field.name] = (value,)
    for field in dataclasses.fields(PlotStyle):
        value = getattr(theme.plot, field.name)
        if field.name in ("series", "trace_text"):
            out[f"plot.{field.name}"] = tuple(value)
        elif isinstance(value, str):
            out[f"plot.{field.name}"] = (value,)
    for field in dataclasses.fields(SchematicColors):
        if field.name == "is_dark":
            continue
        value = getattr(theme.schematic, field.name)
        if isinstance(value, QColor):
            out[f"schematic.{field.name}"] = (value.name(),)
    return out


def _surface_colour(theme, path: str) -> str:
    value = theme
    for part in path.split("."):
        value = getattr(value, part)
    return value.name() if isinstance(value, QColor) else value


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


def test_longhaul_tokens_and_stylesheet_are_unchanged():
    from longhaul.gui.theme import _stylesheet

    longhaul = THEMES["longhaul"]
    expected = {
        "window": "#101826", "base": "#0c1421", "panel": "#162235",
        "control": "#202e44", "hover": "#2a3c56", "border": "#405472",
        "indicator_border": "#6d84a2", "grid": "#293a50", "ink": "#e6edf7",
        "muted": "#a8bbd2", "disabled": "#8595ac", "accent": "#73ead3",
        "accent_hover": "#a3f4e4", "accent_pressed": "#4fcbb6",
        "on_accent": "#0a2825", "selection": "#28536e",
        "warning": "#f4c474", "error": "#ff8c9e",
    }
    assert {key: getattr(longhaul, key) for key in expected} == expected
    assert longhaul.heading_bold is False
    assert longhaul.plot.trace_text == longhaul.plot.series
    assert longhaul.heat_stops == (
        "#4b6bff", "#9b5de5", "#f15bb5", "#ff924c", "#fee440")
    assert longhaul.plot == PlotStyle(
        figure="#101826", surface="#0c1421", ink="#e6edf7", muted="#a8bbd2",
        grid="#293a50", accent="#73ead3",
        series=("#62d9f4", "#f4c474", "#b7a2ff", "#73ead3",
                "#fa99be", "#ff9b79", "#b6d980", "#93b8ff"),
        failed="#ff8c9e", reference="#a8bbd2",
        trace_text=("#62d9f4", "#f4c474", "#b7a2ff", "#73ead3",
                    "#fa99be", "#ff9b79", "#b6d980", "#93b8ff"))
    # Semantic slots carry the colour Longhaul used before the split.
    assert longhaul.heading == longhaul.accent
    assert longhaul.tab_selected == longhaul.panel
    assert longhaul.tab_selected_fg == longhaul.accent
    assert longhaul.tab_selected_hover == longhaul.panel
    assert longhaul.tab_selected_border == longhaul.accent
    assert (longhaul.tab_selected_focus_bg, longhaul.tab_selected_focus_fg) == (
        longhaul.accent, longhaul.on_accent)
    assert (longhaul.tab_hover, longhaul.tab_hover_fg) == (
        longhaul.hover, longhaul.ink)
    assert longhaul.slider_handle == longhaul.accent
    assert longhaul.slider_groove == longhaul.border
    assert longhaul.slider_groove_active == longhaul.border
    assert longhaul.check_indicator == longhaul.accent
    assert (longhaul.focus_ring, longhaul.focus_text) == (
        longhaul.accent, longhaul.accent)
    assert longhaul.scrollbar_hover == longhaul.muted
    assert longhaul.menu_selection == longhaul.selection
    assert longhaul.result_value == longhaul.accent
    assert (longhaul.link, longhaul.link_visited) == (
        longhaul.accent, longhaul.plot.series[2])
    assert longhaul.log_info == longhaul.accent
    assert (longhaul.scatter_best, longhaul.scatter_front) == (
        longhaul.accent, longhaul.accent)
    assert longhaul.status_running == longhaul.ink
    assert longhaul.splitter_hover == longhaul.accent
    assert (longhaul.padlock_locked, longhaul.padlock_unlocked) == (
        "#12a594", "#12a594")
    assert longhaul.plot.reference == longhaul.muted
    assert longhaul.schematic.panel_border.name() == "#73ead3"
    assert longhaul.schematic.heading.name() == "#73ead3"
    assert longhaul.schematic.driver.name() == "#73ead3"
    assert longhaul.schematic.highlight.name() == "#73ead3"
    # The expanded Longhaul stylesheet is byte-identical to before semantic slots.
    assert hashlib.sha256(_stylesheet(longhaul).encode()).hexdigest() == (
        "55acf6ce0b2deb9a534d709e39c7838709b014553e0519a17b5289962347f4fd")


def test_every_slot_declares_a_contrast_class_and_surfaces():
    classes = {BODY_TEXT, LARGE_TEXT_OR_GRAPHIC, DECORATION}
    for theme in THEMES.values():
        slots = _theme_slots(theme)
        assert set(SLOT_CLASSES) == set(slots)
        for slot, klass in SLOT_CLASSES.items():
            assert klass in classes, (slot, klass)
            if klass == DECORATION:
                continue
            assert klass in CONTRAST_MINIMUM
            surfaces = SLOT_SURFACES.get(slot)
            assert surfaces, f"{slot} has class {klass} but no surfaces"
            for surface in surfaces:
                if "." in surface:
                    head, _, tail = surface.partition(".")
                    nested = getattr(theme, head, None)
                    assert hasattr(nested, tail), (slot, surface)
                else:
                    assert hasattr(theme, surface), (slot, surface)
                    assert isinstance(getattr(theme, surface), str), (slot, surface)


@pytest.mark.parametrize("name", sorted(THEMES))
def test_every_theme_slot_meets_its_contrast_class(name):
    theme = THEMES[name]
    slots = _theme_slots(theme)
    for slot, klass in SLOT_CLASSES.items():
        if klass == DECORATION:
            continue
        threshold = CONTRAST_MINIMUM[klass]
        for foreground in slots[slot]:
            for surface_path in SLOT_SURFACES[slot]:
                ratio = _contrast(foreground, _surface_colour(theme, surface_path))
                # WCAG reports 3.0 for Racing red on control #18264f (2.9977).
                assert round(ratio, 2) >= threshold, (
                    name, slot, klass, foreground, surface_path, ratio)


def test_plot_data_is_fixed_and_identical_across_themes():
    from longhaul.gui.theme import PLOT_DATA

    series = ("#62d9f4", "#f4c474", "#b7a2ff", "#73ead3",
              "#fa99be", "#ff9b79", "#b6d980", "#93b8ff")
    assert PLOT_DATA.series == series
    assert PLOT_DATA.heat_stops == ("#4b6bff", "#9b5de5", "#f15bb5",
                                    "#ff924c", "#fee440")
    assert PLOT_DATA.failed == "#ff8c9e"
    assert (PLOT_DATA.scatter_best, PLOT_DATA.scatter_front) == ("#73ead3", "#73ead3")
    assert PLOT_DATA.trace_text == series
    for theme in THEMES.values():
        assert theme.plot.series == series
        assert theme.plot.trace_text == series
        assert theme.plot.failed == "#ff8c9e"
        assert theme.plot.accent == "#73ead3"
        assert theme.heat_stops == PLOT_DATA.heat_stops
        assert (theme.scatter_best, theme.scatter_front) == ("#73ead3", "#73ead3")
        assert theme.plot.reference == theme.muted
    assert len(set(series)) == 8


def test_plot_data_filters_for_a_synthetic_light_surface():
    from longhaul.gui.theme import PlotData, resolve_plot_data

    data = PlotData(
        series=("#0b7a6b", "#f4c474", "#2354b5", "#fee440"),
        heat_stops=("#4b6bff", "#fee440"),
        failed="#c53030",
        scatter_best="#0b7a6b",
        scatter_front="#2354b5",
        trace_text=("#f4c474", "#0b7a6b"),
    )
    resolved = resolve_plot_data("#ffffff", "#f4f7fb", "#141e2e", data)
    # Low-contrast series/heat entries are dropped in order, never replaced.
    assert resolved.series == ("#0b7a6b", "#2354b5")
    assert resolved.heat_stops == ("#4b6bff",)
    # Only the trace-text entry that fails 4.5:1 falls back to ink.
    assert resolved.trace_text == ("#141e2e", "#0b7a6b")
    assert (resolved.scatter_best, resolved.scatter_front, resolved.failed) == (
        "#0b7a6b", "#2354b5", "#c53030")


@pytest.mark.parametrize("field", ["scatter_best", "scatter_front", "failed"])
def test_a_failing_plot_mark_raises_instead_of_substituting(field):
    from longhaul.gui.theme import PLOT_DATA, resolve_plot_data

    data = dataclasses.replace(PLOT_DATA, **{field: "#111111"})
    role = field.replace("_", " ")
    with pytest.raises(ValueError, match=role):
        resolve_plot_data("#0a1128", "#0b1430", "#f1f5ff", data)


def test_plot_slot_metadata_covers_both_plot_surfaces():
    for slot in ("plot.series", "heat_stops", "plot.failed", "plot.trace_text"):
        assert set(SLOT_SURFACES[slot]) == {"plot.surface", "plot.figure"}


def test_exports_keep_their_fixed_plot_styles():
    from longhaul.gui.theme import LIGHT_PLOT_STYLE
    from longhaul.sweep_plot import static_style

    series = ("#0b7a6b", "#c05621", "#2354b5", "#6b46c1",
              "#b83280", "#2f855a", "#975a16", "#2b6cb0")
    assert LIGHT_PLOT_STYLE == PlotStyle(
        figure="#ffffff", surface="#f4f7fb", ink="#141e2e", muted="#47576e",
        grid="#cbd5e1", accent="#0b7a6b", series=series,
        failed="#c53030", reference="#47576e", trace_text=series)
    dark, light = static_style(True), static_style(False)
    assert dark.series == ("#338ced", "#e76624", "#00a888", "#d28e05",
                           "#e24d8b", "#0aac23", "#9887ef", "#eb6263")
    assert light.series == ("#257de0", "#f47230", "#00b894", "#f2a600",
                            "#ee7fac", "#008a17", "#6a4ce2", "#ec4647")
    assert dark.trace_text == dark.series and light.trace_text == light.series
    assert dark.reference == dark.muted and light.reference == light.muted


def test_plot_series_and_error_roles():
    for theme in THEMES.values():
        assert len(theme.plot.series) == 8
        assert len(set(theme.plot.series)) == 8
    longhaul = THEMES["longhaul"]
    racing = THEMES["racing"]
    assert longhaul.plot.failed == longhaul.error
    assert racing.plot.failed == "#ff8c9e"
    assert _rgb_distance(racing.error, racing.accent) > 100
    assert _rgb_distance(racing.error, racing.warning) > 100
    assert _rgb_distance(racing.error, "#e30118") > 100
    assert _rgb_distance(racing.warning, "#e30118") > 100


def test_racing_uses_red_in_semantic_slots():
    from longhaul.gui.theme import _stylesheet

    racing = THEMES["racing"]
    red = "#e30118"
    assert racing.accent == "#fdd900"  # primary button stays yellow
    assert racing.result_value == racing.link == racing.log_info == "#fdd900"
    assert racing.slider_handle == "#fdd900"
    assert racing.focus_text == "#fdd900"
    assert racing.heading == red and racing.heading_bold is True
    assert racing.tab_selected == red
    assert racing.tab_selected_fg == "#ffffff"
    assert racing.tab_selected_hover == "#e81329"
    assert racing.tab_selected_border == red
    assert racing.tab_selected_focus_bg == red
    assert racing.tab_selected_focus_fg == "#ffffff"
    assert racing.tab_hover == "#e81329" and racing.tab_hover_fg == "#ffffff"
    assert racing.slider_groove_active == red
    assert racing.check_indicator == racing.focus_ring == red
    assert racing.scrollbar_hover == racing.splitter_hover == red
    assert racing.menu_selection == "#3a1530"
    assert racing.scatter_best == racing.scatter_front == "#73ead3"
    assert racing.plot.series[1] == "#f4c474"
    assert racing.plot.reference == racing.muted
    assert racing.status_running == red
    assert racing.padlock_locked == red
    assert racing.padlock_unlocked == "#c0bfbf"
    assert racing.schematic.victim.name() == "#fdd900"
    for field in ("panel_border", "heading", "driver", "highlight"):
        assert getattr(racing.schematic, field).name() == red, field
    css = _stylesheet(racing)
    assert "QTabBar::tab:selected:hover { color: #ffffff; background: #e81329; }" in css
    assert f"QTabBar::tab:selected {{ color: #ffffff; background: {red};" in css
    assert "QLabel[role=\"heading\"] { color: #e30118; font-weight: 700; }" in css
    assert "QPushButton:focus, QToolButton:focus { border-color: #e30118; }" in css
    assert "QScrollBar::handle:hover { background: #e30118; }" in css
    assert "QLabel[role=\"heading\"] { color: #73ead3; font-weight: 600; }" in _stylesheet(
        THEMES["longhaul"])


def test_low_contrast_headings_are_bold():
    for name, theme in THEMES.items():
        ratios = [_contrast(theme.heading, _surface_colour(theme, surface))
                  for surface in SLOT_SURFACES["heading"]]
        if min(ratios) < 4.5:
            assert theme.heading_bold, name
        if name == "racing":
            assert theme.heading_bold is True
            assert max(ratios) >= 3.0
        if name == "longhaul":
            assert theme.heading_bold is False
            assert min(ratios) >= 4.5


def test_waveform_trace_text_slot_is_body_text():
    for name, theme in THEMES.items():
        text = theme.plot.trace_text
        assert text is not None and len(text) == len(theme.plot.series)
        for colour in text:
            for surface in SLOT_SURFACES["plot.trace_text"]:
                assert _contrast(colour, _surface_colour(theme, surface)) >= 4.5, (
                    name, colour, surface)
    longhaul = THEMES["longhaul"]
    racing = THEMES["racing"]
    assert longhaul.plot.trace_text == longhaul.plot.series
    assert racing.plot.trace_text == racing.plot.series == longhaul.plot.series
    racing_text = racing.plot.trace_text
    assert racing_text is not None
    # Fall annotation text also sits over the 8%-alpha fall-window shading.
    fall_shade = tuple(
        round(0.08 * fg + 0.92 * bg)
        for fg, bg in zip(
            (int(racing.plot.series[1][i:i + 2], 16)
             for i in (1, 3, 5)),
            (int(racing.plot.surface[i:i + 2], 16)
             for i in (1, 3, 5))))
    shade_hex = "#" + "".join(f"{channel:02x}" for channel in fall_shade)
    assert _contrast(racing_text[1], shade_hex) >= 4.5


def test_racing_padlock_locked_red_and_unlocked_silver(qapp):
    from longhaul.gui.optimize_tab import _padlock_icon
    from longhaul.gui.theme import install_theme

    install_theme(qapp, "racing")
    locked = _padlock_icon(False).pixmap(48).toImage().pixelColor(17, 38)
    unlocked = _padlock_icon(True).pixmap(48).toImage().pixelColor(17, 38)
    assert locked.name() == "#e30118"
    assert unlocked.name() == "#c0bfbf"


def test_running_indicator_uses_theme_slot(qapp):
    from PyQt6.QtWidgets import QLabel

    from longhaul.gui.theme import install_theme
    from longhaul.gui.widgets import set_running_indicator

    label = QLabel("running")
    install_theme(qapp, "racing")
    set_running_indicator(label, True)
    assert "color: #e30118" in label.styleSheet()
    set_running_indicator(label, False)
    assert label.styleSheet() == ""
    install_theme(qapp, "longhaul")
    set_running_indicator(label, True)
    assert "color: #e6edf7" in label.styleSheet()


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
