"""Remote-display and X11-friendly pacing for the Optimize tab."""

import threading
import time
from dataclasses import replace

from longhaul.gui.desktop import is_remote_display
from longhaul.gui.optimize_tab import PROGRESS_MS, REMOTE_REFRESH_MS


def test_is_remote_display_detection():
    assert is_remote_display({"DISPLAY": ":0"}) is False
    assert is_remote_display({}) is False
    assert is_remote_display(
        {"SSH_CONNECTION": "1.2.3.4 1234 5.6.7.8 22"}) is True
    assert is_remote_display({"SSH_CLIENT": "1.2.3.4 1234 22"}) is True
    assert is_remote_display({"DISPLAY": "localhost:10.0"}) is True
    assert is_remote_display({"DISPLAY": "vm.example:0.0"}) is True
    assert is_remote_display(
        {"SSH_CONNECTION": "x", "LONGHAUL_REMOTE_DISPLAY": "0"}) is False
    assert is_remote_display(
        {"DISPLAY": ":0", "LONGHAUL_REMOTE_DISPLAY": "1"}) is True


def test_optimize_remote_pacing_and_progress_throttling(
        qtbot, pdk, tmp_path, monkeypatch):
    from test_gui_optimize import _burst_window

    monkeypatch.setenv("LONGHAUL_REMOTE_DISPLAY", "1")
    captured, started, release = {}, threading.Event(), threading.Event()
    w = _burst_window(qtbot, pdk, tmp_path, captured, started, release)
    tab = w.optimize_tab
    worker = tab.worker
    assert worker is not None
    try:
        assert tab._next_refresh_delay() >= REMOTE_REFRESH_MS

        # The first progress message repaints immediately because the status
        # label has not been touched for longer than PROGRESS_MS.
        tab._last_status_at = 0.0
        updates = []
        original_set_status = tab._set_status_text

        def record_status(text):
            updates.append(text)
            original_set_status(text)

        monkeypatch.setattr(tab, "_set_status_text", record_status)
        worker.on_progress("LSF job 1")
        qtbot.waitUntil(
            lambda: tab.status_label.text() == "running: LSF job 1",
            timeout=5000)

        # A rapid burst inside PROGRESS_MS is coalesced into one pending
        # message; the label does not repaint for each worker notification.
        updates.clear()
        tab._last_status_at = time.monotonic()
        for index in range(2, 21):
            worker.on_progress(f"LSF job {index}")
        qtbot.waitUntil(
            lambda: tab._pending_progress == "LSF job 20", timeout=5000)
        assert tab.status_label.text() == "running: LSF job 1"
        assert tab._progress_timer.isActive()
        assert updates == []

        # When the throttle timer fires, only the latest message is flushed.
        qtbot.waitUntil(
            lambda: tab.status_label.text() == "running: LSF job 20",
            timeout=5000)
        assert updates == ["running: LSF job 20"]
        assert tab._pending_progress is None
        assert not tab._progress_timer.isActive()
        assert PROGRESS_MS > 0
    finally:
        release.set()
        qtbot.waitUntil(lambda: not tab.running, timeout=5000)


def test_hidden_optimize_tab_defers_live_refresh_until_shown(
        qtbot, pdk, tmp_path, monkeypatch):
    from test_gui_optimize import _burst_window

    captured, started, release = {}, threading.Event(), threading.Event()
    w = _burst_window(qtbot, pdk, tmp_path, captured, started, release)
    tab = w.optimize_tab
    worker = tab.worker
    assert worker is not None
    try:
        assert w.main_tabs.currentIndex() == 2
        w.main_tabs.setCurrentIndex(0)
        assert w.main_tabs.currentIndex() == 0

        worker.on_row(replace(captured["row"], wave=3, simulated=1))
        qtbot.waitUntil(lambda: len(tab.rows) == 3, timeout=5000)
        assert tab._refresh_pending is True
        assert not tab._refresh_timer.isActive()
        assert tab.results.rowCount() == 2

        w.main_tabs.setCurrentIndex(2)
        assert tab._refresh_pending is False
        assert tab.results.rowCount() == 3
    finally:
        release.set()
        qtbot.waitUntil(lambda: not tab.running, timeout=5000)
