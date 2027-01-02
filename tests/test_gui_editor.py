from pathlib import Path
from unittest.mock import MagicMock

from longhaul.gui import config_dialog, netlist_window
from longhaul.gui.editor import (
    editor_tooltip,
    open_in_editor,
    open_temp_in_editor,
    resolve_editor_command,
)


def test_resolve_editor_prefers_visual_then_editor_and_splits_flags(tmp_path):
    target = tmp_path / "config.toml"
    cmd, err = resolve_editor_command(
        target, env={"VISUAL": "code --wait", "EDITOR": "nano"}
    )
    assert err is None
    assert cmd == ["code", "--wait", str(target)]

    cmd, err = resolve_editor_command(target, env={"VISUAL": "  ", "EDITOR": "subl -n"})
    assert err is None
    assert cmd == ["subl", "-n", str(target)]

    cmd, err = resolve_editor_command(target, env={})
    assert err is None and cmd is None


def test_resolve_editor_wraps_terminal_editors(tmp_path, monkeypatch):
    target = tmp_path / "deck.sp"
    monkeypatch.setattr(
        "longhaul.gui.editor.shutil.which",
        lambda name: f"/usr/bin/{name}" if name in ("alacritty", "wezterm") else None,
    )
    cmd, err = resolve_editor_command(
        target, env={"EDITOR": "nvim", "TERMINAL": "alacritty"}
    )
    assert err is None
    assert cmd == ["alacritty", "-e", "nvim", str(target)]

    cmd, err = resolve_editor_command(
        target, env={"EDITOR": "vim", "TERMINAL": "wezterm"}
    )
    assert err is None
    assert cmd == ["wezterm", "start", "--", "vim", str(target)]

    cmd, err = resolve_editor_command(target, env={"EDITOR": "emacs -nw"})
    assert err is None
    assert cmd == ["/usr/bin/alacritty", "-e", "emacs", "-nw", str(target)]

    # GUI emacs with DISPLAY does not need a terminal wrapper.
    cmd, err = resolve_editor_command(target, env={"EDITOR": "emacs", "DISPLAY": ":0"})
    assert err is None
    assert cmd == ["emacs", str(target)]

    monkeypatch.setattr("longhaul.gui.editor.shutil.which", lambda _name: None)
    cmd, err = resolve_editor_command(target, env={"EDITOR": "nano"})
    assert cmd is None and err is not None and "terminal" in err.lower()


def test_resolve_editor_rejects_unbalanced_quotes(tmp_path):
    cmd, err = resolve_editor_command(tmp_path / "a.toml", env={"VISUAL": "code 'oops"})
    assert cmd is None and err is not None and "invalid editor command" in err


def test_open_in_editor_launches_command_or_falls_back_to_desktop(tmp_path):
    target = tmp_path / "config.toml"
    target.write_text("[paths]\n")
    popen = MagicMock()
    open_url = MagicMock(return_value=True)

    ok, err = open_in_editor(
        target, env={"VISUAL": "code -r"}, popen=popen, open_url=open_url
    )
    assert ok and err == ""
    assert popen.call_args.args[0] == ["code", "-r", str(target)]
    assert popen.call_args.kwargs["start_new_session"] is True
    open_url.assert_not_called()

    popen.reset_mock()
    ok, err = open_in_editor(target, env={}, popen=popen, open_url=open_url)
    assert ok and err == ""
    popen.assert_not_called()
    assert open_url.call_args.args[0].toLocalFile() == str(target.resolve())

    ok, err = open_in_editor(tmp_path / "missing.toml", env={}, popen=popen, open_url=open_url)
    assert not ok and "does not exist" in err


def test_open_temp_in_editor_writes_deck_and_launches(tmp_path):
    popen = MagicMock()
    ok, err, path = open_temp_in_editor(
        "* test deck\n.end\n",
        "Metal4_buf4_L5000_N3_rise.sp",
        env={"VISUAL": "code"},
        popen=popen,
    )
    assert ok and err == ""
    assert path is not None and path.name == "Metal4_buf4_L5000_N3_rise.sp"
    assert path.read_text(encoding="utf-8") == "* test deck\n.end\n"
    assert popen.call_args.args[0] == ["code", str(path)]


def test_editor_tooltip_names_env_choice():
    assert "code --wait" in editor_tooltip("config.toml", env={"VISUAL": "code --wait"})
    assert "system default" in editor_tooltip("config.toml", env={})


def test_config_dialog_open_editor_button(qtbot, pdk, monkeypatch):
    calls = []
    monkeypatch.setattr(
        config_dialog, "open_in_editor", lambda path: calls.append(Path(path)) or (True, "")
    )
    dlg = config_dialog.ConfigDialog(None, cfg=pdk.cfg)
    qtbot.addWidget(dlg)
    assert dlg.open_editor_button.isEnabled()
    dlg.open_editor_button.click()
    assert calls == [pdk.cfg.path]

    monkeypatch.setattr(
        config_dialog, "open_in_editor", lambda _path: (False, "no editor found")
    )
    dlg.open_editor_button.click()
    assert "no editor found" in dlg.status_label.text()


def test_netlist_view_open_editor_button(qtbot, pdk, tmp_path, monkeypatch):
    from dataclasses import replace

    from helpers import canned, fake_tech
    from helpers import route as make_route

    from longhaul.probe import probe_decks

    calls = []
    monkeypatch.setattr(
        netlist_window,
        "open_temp_in_editor",
        lambda text, filename: calls.append((text, filename)) or (True, "", Path("/tmp/x.sp")),
    )
    view = netlist_window.NetlistView()
    qtbot.addWidget(view)
    assert not view.open_editor_button.isEnabled()

    tech = fake_tech(pdk, tmp_path)
    route = make_route(pdk)
    built = probe_decks(tech, route, 3, end_kind="end_load", max_tran_ns=0.5)
    base = canned(route, 0.5, "met")
    probe = replace(base.probe, key=built.key, n_stages=3, end_kind="end_load")
    result = replace(base, probe=probe, n_stages=3)

    view.set_probe(result, route, built)
    assert view.open_editor_button.isEnabled()
    edge = view._visible_edge()
    expected_text = built.decks[edge].text
    view.open_editor_button.click()
    assert len(calls) == 1
    assert calls[0][0] == expected_text
    assert calls[0][1].endswith(f"_{edge}.sp")

    # Pop-out NetlistWindow exposes the same button.
    win = netlist_window.NetlistWindow(result, route, built)
    qtbot.addWidget(win)
    assert win.open_editor_button is win.view.open_editor_button
    assert win.open_editor_button.isEnabled()
