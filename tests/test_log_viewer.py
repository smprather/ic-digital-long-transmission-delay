"""The modeless tabbed log viewer: highlighting, tailing, search, and GUI link wiring."""

from PyQt6.QtCore import Qt

from longhaul.gui.log_viewer import LogViewerWindow
from longhaul.gui.main_window import MainWindow


def _type(viewer, edit, text):
    """Type into a search or filter box and let its debounce fire now."""
    edit.setText(text)
    viewer._flush_query()


def test_log_viewer_highlights_tailing_and_search(qtbot, tmp_path):
    log_path = tmp_path / "run.log"
    log_path.write_text(
        "10:00:01 INFO longhaul.solve: starting route phase=init\n"
        "10:00:02 VERBOSE longhaul.ngspice: running deck n=1\n"
        "10:00:03 WARNING longhaul.solve: high slew observed\n"
        "10:00:04 ERROR longhaul.ngspice: Error: singular matrix on node vp1\n",
        encoding="utf-8",
    )

    viewer = LogViewerWindow()
    qtbot.addWidget(viewer)
    tab = viewer.open_log(log_path)
    with qtbot.waitExposed(viewer):
        viewer.show()

    # Opening the same path reuses its tab cleanly.
    assert viewer.open_log(log_path) is tab
    assert viewer.tabs.count() == 1
    assert "4 lines" in tab.stats_text()

    # Syntax highlighter applies distinct colors to ERROR vs INFO blocks.
    doc = tab.editor.document()
    info_block = doc.findBlockByNumber(0)
    err_block = doc.findBlockByNumber(3)
    assert info_block.layout().formats()
    assert err_block.layout().formats()
    info_colors = {r.format.foreground().color().name()
                   for r in info_block.layout().formats()}
    err_colors = {r.format.foreground().color().name()
                  for r in err_block.layout().formats()}
    assert info_colors != err_colors

    # Search finds multiple matches, highlights via extra selections, and navigates.
    _type(viewer, viewer.search_edit, "longhaul")
    assert viewer.match_label.text() == "1 / 4"
    assert len(tab.editor.extraSelections()) == 4
    viewer.next_button.click()
    assert viewer.match_label.text() == "2 / 4"
    viewer.prev_button.click()
    assert viewer.match_label.text() == "1 / 4"

    # Case-sensitive and regex toggles + invalid regex handling on Search.
    viewer.case_check.setChecked(True)
    _type(viewer, viewer.search_edit, "ERROR")
    assert viewer.match_label.text() == "1 / 1"
    viewer.regex_check.setChecked(True)
    _type(viewer, viewer.search_edit, r"n=\d+")
    assert viewer.match_label.text() == "1 / 1"
    _type(viewer, viewer.search_edit, "[unclosed")
    assert viewer.match_label.text() == "invalid regex"

    # Severity checkboxes filter Info, Warn, Error, and Verbose/Other independently.
    viewer.regex_check.setChecked(False)
    viewer.case_check.setChecked(False)
    _type(viewer, viewer.search_edit, "")
    viewer.other_check.setChecked(False)
    assert tab.editor.blockCount() == 3
    viewer.warn_check.setChecked(False)
    viewer.error_check.setChecked(False)
    assert tab.editor.blockCount() == 1
    assert "starting route" in tab.editor.toPlainText()

    viewer.warn_check.setChecked(True)
    viewer.error_check.setChecked(True)
    viewer.info_check.setChecked(False)
    assert tab.editor.blockCount() == 2

    viewer.info_check.setChecked(True)
    viewer.other_check.setChecked(True)
    assert tab.editor.blockCount() == 4

    # Independent Filter log bar + Invert + Regex + keeping last valid view on invalid regex.
    viewer.regex_check.setChecked(True)
    _type(viewer, viewer.filter_edit, r"slew|singular")
    assert tab.editor.blockCount() == 2
    assert viewer.filter_status_label.text() == ""

    # Incomplete regex keeps the last valid filtered lines instead of blanking/flickering.
    _type(viewer, viewer.filter_edit, r"[unclosed")
    assert viewer.filter_status_label.text() == "invalid regex"
    assert tab.editor.blockCount() == 2

    _type(viewer, viewer.filter_edit, r"slew")
    assert tab.editor.blockCount() == 1
    assert "high slew observed" in tab.editor.toPlainText()

    viewer.invert_check.setChecked(True)
    assert tab.editor.blockCount() == 3
    assert "high slew observed" not in tab.editor.toPlainText()

    # Empty Filter log + Invert does not blank the whole log.
    _type(viewer, viewer.filter_edit, "")
    assert tab.editor.blockCount() == 4
    viewer.invert_check.setChecked(False)
    viewer.regex_check.setChecked(False)

    # Live incremental tailing appends newly written lines while follow_tail is active.
    viewer.follow_check.setChecked(True)
    with open(log_path, "a", encoding="utf-8") as handle:
        handle.write("10:00:05 INFO longhaul.solve: finished status=met\n")
    qtbot.waitUntil(lambda: "finished status=met" in tab.editor.toPlainText(), timeout=5000)
    assert "5 lines" in tab.stats_text()

    # Truncation/rotation resets cleanly from byte 0.
    log_path.write_text("10:01:00 INFO longhaul.solve: rotated log\n", encoding="utf-8")
    qtbot.waitUntil(
        lambda: tab.editor.toPlainText().strip() == "10:01:00 INFO longhaul.solve: rotated log",
        timeout=5000,
    )


def test_gui_log_links_open_in_log_viewer(qtbot, pdk, tmp_path):
    from types import SimpleNamespace
    from helpers import FakeWireRCBackend, fake_solve, keep_alive
    from test_gui_calibrate import instant_calibrate

    sample_log = tmp_path / "study.log"
    sample_log.write_text("10:00:00 INFO longhaul.solve: status=met\n", encoding="utf-8")
    cal_log = tmp_path / "cal.log"
    cal_log.write_text("10:00:01 WARNING longhaul.cal: golden took 12s\n", encoding="utf-8")

    tech = SimpleNamespace(
        cfg=pdk.cfg, catalog=pdk.catalog, stack=pdk.stack,
        pvt=pdk.pvt, th=pdk.th, workers=2, cache_dir=tmp_path / "cache",
        wire_rc_backend=FakeWireRCBackend())
    w = MainWindow(tech, solve_fn=fake_solve, debounce_ms=0,
                   calibrate_fn=instant_calibrate)
    qtbot.addWidget(keep_alive(w))

    assert not w.study_log_label.openExternalLinks()
    w.study_log_label.linkActivated.emit(sample_log.resolve().as_uri())
    viewer = w._log_viewer
    assert viewer is not None and viewer.isVisible()
    assert viewer.tabs.count() == 1
    assert "status=met" in viewer.tabs.widget(0).editor.toPlainText()

    # Clicking a log link inside CalibrateDialog opens into the same viewer as a new tab.
    dlg = w.open_calibrate_dialog()
    assert not dlg.log_label.openExternalLinks()
    dlg.log_label.linkActivated.emit(cal_log.resolve().as_uri())
    assert viewer.tabs.count() == 2
    assert "golden took 12s" in viewer.tabs.currentWidget().editor.toPlainText()


def test_verbose_lines_with_status_met_stay_in_verbose_bucket(qtbot, tmp_path):
    log_path = tmp_path / "solve.log"
    log_path.write_text(
        "11:09:21 INFO longhaul.solve: done: met, N=17\n"
        "11:09:21 VERBOSE longhaul.gui.solve: solve finished status=met\n"
        "11:09:22 DEBUG longhaul.ngspice: previous run aborted retry=1\n",
        encoding="utf-8",
    )

    viewer = LogViewerWindow()
    qtbot.addWidget(viewer)
    tab = viewer.open_log(log_path)
    viewer.other_check.setChecked(False)

    assert tab.editor.toPlainText().splitlines() == [
        "11:09:21 INFO longhaul.solve: done: met, N=17"
    ]


def test_log_viewer_partial_lines_form_feed_utf8_eviction_and_invert_errors(qtbot, tmp_path):
    from longhaul.gui.log_viewer import MAX_BLOCKS

    log_path = tmp_path / "stream.log"
    viewer = LogViewerWindow()
    qtbot.addWidget(viewer)

    # 1. Opening a non-existent file shows a placeholder; stats report 0 shown lines;
    # once created, the placeholder is replaced cleanly without remaining in the buffer.
    tab = viewer.open_log(log_path)
    assert "not found yet" in tab.editor.toPlainText()
    assert "0 lines" in tab.stats_text()

    log_path.write_text("10:00:00 INFO start", encoding="utf-8")
    assert tab.poll()
    assert "not found yet" not in tab.editor.toPlainText()
    assert tab.editor.toPlainText() == "10:00:00 INFO start"

    # 2. Completing a partial line across two polls does not duplicate it.
    with open(log_path, "ab") as h:
        h.write(b"ed\n10:00:01 INFO page1\x0cpage2\n")
    assert tab.poll()
    lines = tab.editor.toPlainText().split("\n")
    assert lines == ["10:00:00 INFO started", "10:00:01 INFO page1\x0cpage2"]

    # 3. Multi-byte UTF-8 sequence split across two polls decodes cleanly without U+FFFD.
    mu_bytes = "10:00:02 INFO cap=10 µF\n".encode("utf-8")
    split = mu_bytes.index("µ".encode("utf-8")) + 1
    with open(log_path, "ab") as h:
        h.write(mu_bytes[:split])
    assert tab.poll()
    with open(log_path, "ab") as h:
        h.write(mu_bytes[split:])
    assert tab.poll()
    assert "\ufffd" not in tab.editor.toPlainText()
    assert "cap=10 µF" in tab.editor.toPlainText()

    # 4. Empty/0-match filter reports 0 / N lines cleanly.
    _type(viewer, viewer.filter_edit, "NOMATCH")
    assert tab.editor.toPlainText() == ""
    assert "0 / 3 lines" in tab.stats_text()

    # 5. Toggling Invert while Filter regex is invalid still applies once regex becomes valid.
    viewer.regex_check.setChecked(True)
    _type(viewer, viewer.filter_edit, "started")
    assert tab.editor.blockCount() == 1
    _type(viewer, viewer.filter_edit, "[broken")
    viewer.invert_check.setChecked(True)
    _type(viewer, viewer.filter_edit, "started")
    assert tab.editor.blockCount() == 2
    assert "10:00:00 INFO started" not in tab.editor.toPlainText()

    # 6. MAX_BLOCKS eviction during poll() updates filtered views instead of leaving stale matches.
    viewer.invert_check.setChecked(False)
    viewer.regex_check.setChecked(False)
    _type(viewer, viewer.filter_edit, "OLD_MATCH")
    with open(log_path, "w", encoding="utf-8") as h:
        h.write("10:00:00 INFO OLD_MATCH\n")
        for i in range(MAX_BLOCKS - 1):
            h.write(f"10:00:01 INFO filler_{i}\n")
    tab.reload()
    assert "OLD_MATCH" in tab.editor.toPlainText()
    with open(log_path, "a", encoding="utf-8") as h:
        for i in range(5):
            h.write(f"10:00:02 INFO extra_{i}\n")
    assert tab.poll()
    assert "OLD_MATCH" not in tab.editor.toPlainText()
    assert f"0 / {MAX_BLOCKS:,} lines" in tab.stats_text()



def test_reload_accounts_for_bytes_appended_during_read(qtbot, tmp_path, monkeypatch):
    from longhaul.gui import log_viewer

    log_path = tmp_path / "live.log"
    log_path.write_text("first\n", encoding="utf-8")
    viewer = LogViewerWindow()
    qtbot.addWidget(viewer)
    tab = viewer.open_log(log_path)
    original_fstat = log_viewer.os.fstat

    def append_after_stat(fd):
        before = original_fstat(fd)
        with log_path.open("a", encoding="utf-8") as handle:
            handle.write("appended é\n")
        return before

    with monkeypatch.context() as patch:
        patch.setattr(log_viewer.os, "fstat", append_after_stat)
        tab.reload()
    assert not tab.poll()
    assert tab.editor.toPlainText().splitlines() == ["first", "appended é"]


def test_invalid_filter_keeps_active_polarity_on_poll(qtbot, tmp_path):
    log_path = tmp_path / "live.log"
    log_path.write_text("keep first\ndrop first\n", encoding="utf-8")
    viewer = LogViewerWindow()
    qtbot.addWidget(viewer)
    tab = viewer.open_log(log_path)
    viewer.regex_check.setChecked(True)
    _type(viewer, viewer.filter_edit, "keep")
    _type(viewer, viewer.filter_edit, "[")
    viewer.invert_check.setChecked(True)
    with log_path.open("a", encoding="utf-8") as handle:
        handle.write("keep second\ndrop second\n")
    assert tab.poll()
    assert tab.editor.toPlainText().splitlines() == ["keep first", "keep second"]


# --- Issue #70: bounded poll, debounced queries, capped highlights ------------


def test_a_poll_past_the_tail_bound_rereads_the_bounded_tail(qtbot, tmp_path, monkeypatch):
    import longhaul.gui.log_viewer as lv

    log = tmp_path / "run.log"
    log.write_text("first\n")
    viewer = LogViewerWindow()
    qtbot.addWidget(viewer)
    tab = viewer.open_log(log)
    monkeypatch.setattr(lv, "MAX_TAIL_READ_BYTES", 4096)
    reads = []
    real_open = open

    def spy(path, mode="r", *args, **kwargs):
        handle = real_open(path, mode, *args, **kwargs)
        if "b" in mode:
            real_read = handle.read

            def read(*a):
                data = real_read(*a)
                reads.append(len(data))
                return data
            handle.read = read
        return handle

    with real_open(log, "a") as f:
        f.write("".join(f"line {i:06d}\n" for i in range(5000)))  # ~60 KiB
    monkeypatch.setattr("builtins.open", spy)
    assert tab.poll()
    assert reads and max(reads) <= 4096
    assert "line 004999" in tab.editor.toPlainText()


def test_typing_a_search_is_debounced(qtbot, tmp_path, monkeypatch):
    log = tmp_path / "run.log"
    log.write_text("alpha\nbeta\n")
    viewer = LogViewerWindow()
    qtbot.addWidget(viewer)
    viewer.open_log(log)
    applied = []
    real = viewer._apply_query
    monkeypatch.setattr(viewer, "_apply_query", lambda *, jump: (applied.append(jump), real(jump=jump)))
    for text in ("a", "al", "alp"):
        viewer.search_edit.setText(text)
    assert applied == []
    qtbot.waitUntil(lambda: applied == [True], timeout=2000)


def test_highlights_are_capped_around_the_current_match(qtbot, tmp_path, monkeypatch):
    import longhaul.gui.log_viewer as lv

    monkeypatch.setattr(lv, "MAX_HIGHLIGHTS", 50)
    log = tmp_path / "run.log"
    log.write_text("".join(f"event {i}\n" for i in range(400)))
    viewer = LogViewerWindow()
    qtbot.addWidget(viewer)
    tab = viewer.open_log(log)
    _type(viewer, viewer.search_edit, "e")
    assert len(tab._matches) >= 400
    assert len(tab.editor.extraSelections()) == 50
    for _ in range(300):
        tab.next_match()
    sels = tab.editor.extraSelections()
    assert len(sels) == 50
    start, _length = tab._matches[tab._match_idx]
    assert any(sel.cursor.selectionStart() == start for sel in sels)
