"""GUI study logging, clickable log links, and concurrent thread isolation (#28, #29)."""

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from helpers import FakeWireRCBackend, canned_result, fake_solve, fake_tech, keep_alive

from longhaul.gui.calibrate_dialog import CalibrateDialog
from longhaul.gui.main_window import MainWindow
from longhaul.gui.session import GuiSession
from longhaul.logging_setup import logger, study_log_context


def _gui_tech(pdk, cache_dir: Path):
    tech = fake_tech(pdk, cache_dir)
    tech.wire_rc_backend = FakeWireRCBackend()
    return tech


def test_gui_solve_writes_verbose_log_and_displays_tail_on_failure(qtbot, pdk, tmp_path):
    tech = _gui_tech(pdk, tmp_path / "cache")

    def boom_solve(t, route, max_tran_ns, cancel=None, progress=None, sigma=None):
        logger("gui.test").verbose("solve detail before failure route=%s", route.length_um)
        raise RuntimeError("boom in gui solve")

    win = MainWindow(tech, solve_fn=boom_solve, debounce_ms=0)
    qtbot.addWidget(keep_alive(win))
    win.show()
    qtbot.waitUntil(lambda: win._state == "failed", timeout=5000)

    log_path = win._solve_log_path
    assert log_path is not None and log_path.is_file()
    text = log_path.read_text()
    assert "solve detail before failure" in text
    assert "RuntimeError: boom in gui solve" in text
    assert win.study_log_label.isVisible()
    assert "file://" in win.study_log_label.text()
    assert "boom in gui solve" in win.study_log_label.text()


def test_gui_sweep_log_link_and_failure_tail(qtbot, pdk, tmp_path):
    tech = _gui_tech(pdk, tmp_path / "cache")

    def slow_fail(t, route, max_tran_ns, cancel=None, progress=None, sweep_id=None):
        logger("gui.sweep.test").verbose("sweep trace point=%s", route.length_um)
        raise RuntimeError("sweep boom")

    win = MainWindow(tech, solve_fn=slow_fail, debounce_ms=0)
    qtbot.addWidget(keep_alive(win))
    win.show()
    win.main_tabs.setCurrentIndex(1)
    tab = win.sweep_tab
    idx = tab.x_combo.findData("length_um")
    tab.x_combo.setCurrentIndex(idx)
    tab.x_from.setText("1000")
    tab.x_to.setText("2000")
    tab._x.by_count.setChecked(True)
    tab._x.count.setValue(2)
    tab.run_button.click()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)

    assert tab.log_label.isVisible()
    assert "file://" in tab.log_label.text()
    assert "sweep boom" in tab.status_label.text()
    (sweep_dir,) = list((tech.cache_dir / "sweeps").iterdir())
    sweep_log = sweep_dir / "sweep.log"
    assert sweep_log.is_file()
    text = sweep_log.read_text()
    assert "sweep trace point=" in text
    assert "sweep boom" in text


def test_gui_optimize_and_calibrate_write_study_logs(qtbot, pdk, tmp_path):
    from longhaul.calibrate import DriveCalibration, PiCalibration, PiStep

    tech = _gui_tech(pdk, tmp_path / "cache")

    def fake_opt(schedule, problem, cancel=None, on_row=None, progress=None, refs=None, **kw):
        logger("gui.opt.test").verbose("opt trace candidate")
        raise RuntimeError("opt boom")

    def fake_cal(t, route, limit, *, target_pct, golden_um, cancel=None, progress=None):
        logger("gui.cal.test").verbose("cal trace target=%g", target_pct)
        return PiCalibration(
            target_pct=target_pct, golden_um=golden_um, golden_count=10,
            drives=(DriveCalibration(
                drive=route.drive, golden_delay_rise_s=1e-9, golden_delay_fall_s=1e-9,
                golden_tran_rise_s=(1e-10,), golden_tran_fall_s=(1e-10,),
                steps=(PiStep(1, 0.2, 0.2, True),), answer=1),),
            answer=1, length_um=1000.0,
        )

    win = MainWindow(tech, solve_fn=lambda *a, **k: canned_result(a[1], a[2]),
                     optimize_search_fn=fake_opt, calibrate_fn=fake_cal, debounce_ms=0)
    qtbot.addWidget(keep_alive(win))
    win.show()
    win.main_tabs.setCurrentIndex(2)
    opt = win.optimize_tab
    opt._set_free("drive", True)
    opt.run_button.click()
    qtbot.waitUntil(lambda: not opt.running, timeout=5000)

    assert opt.log_label.isVisible()
    assert "file://" in opt.log_label.text()
    assert "opt boom" in opt.log_label.text()
    opt_logs = list((tech.cache_dir / "logs").glob("optimize-*.log"))
    assert len(opt_logs) == 1
    assert "opt trace candidate" in opt_logs[0].read_text()

    dlg = CalibrateDialog(win, tech=tech, jobs=win.jobs, calibrate_fn=fake_cal,
                          route_supplier=win.route, max_tran_supplier=win.max_tran_ns)
    qtbot.addWidget(dlg)
    dlg.show()
    dlg.start_button.click()
    qtbot.waitUntil(lambda: dlg._worker is None, timeout=5000)
    assert dlg.log_label.isVisible()
    assert "file://" in dlg.log_label.text()
    cal_logs = list((tech.cache_dir / "logs").glob("calibrate-*.log"))
    assert len(cal_logs) == 1
    assert "cal trace target=" in cal_logs[0].read_text()


def test_concurrent_studies_isolate_thread_pool_logs(tmp_path):
    import contextvars

    log_a = tmp_path / "study-a.log"
    log_b = tmp_path / "study-b.log"
    barrier = threading.Barrier(2)

    def run_study(log_path: Path, tag: str) -> None:
        with study_log_context(log_path):
            logger("concurrent").verbose("outer-%s", tag)
            barrier.wait(timeout=5)
            with ThreadPoolExecutor(max_workers=2) as pool:
                futs = [
                    pool.submit(contextvars.copy_context().run,
                                logger("concurrent").verbose, f"pool-{tag}-{i}")
                    for i in range(2)
                ]
                for f in futs:
                    f.result()
            time.sleep(0.02)

    t1 = threading.Thread(target=run_study, args=(log_a, "ALPHA"))
    t2 = threading.Thread(target=run_study, args=(log_b, "BETA"))
    t1.start()
    t2.start()
    t1.join(timeout=5)
    t2.join(timeout=5)

    a_text = log_a.read_text()
    b_text = log_b.read_text()
    assert "outer-ALPHA" in a_text and "pool-ALPHA-0" in a_text and "pool-ALPHA-1" in a_text
    assert "BETA" not in a_text
    assert "outer-BETA" in b_text and "pool-BETA-0" in b_text and "pool-BETA-1" in b_text
    assert "ALPHA" not in b_text


def test_failed_render_attributes_the_tail_to_the_simulator_log_and_caches(
        qtbot, pdk, tmp_path, monkeypatch):
    from longhaul.gui import main_window as main_window_module
    from longhaul.logging_setup import log_tail as real_log_tail

    tech = _gui_tech(pdk, tmp_path / "cache")
    cycle_log = tmp_path / "cycle.log"
    cycle_log.write_text("".join(f"cycle line {i}\n" for i in range(30)))
    study_log = tmp_path / "solve.log"
    study_log.write_text("study line\n")

    win = MainWindow(tech, solve_fn=fake_solve, debounce_ms=0)
    qtbot.addWidget(keep_alive(win))
    win.show()
    win._state = "failed"
    win._failure = ("error: boom", (str(cycle_log),))
    win._solve_log_path = study_log

    calls = []

    def counting_tail(path, lines=20):
        calls.append(Path(path))
        return real_log_tail(path, lines)

    monkeypatch.setattr(main_window_module, "log_tail", counting_tail)
    win._render()
    win._render()

    text = win.study_log_label.text()
    assert "cycle.log" in text
    assert "Last lines of" in text
    assert "cycle line 29" in text
    assert "study line" not in text.split("Last lines of", 1)[1]
    assert calls == [cycle_log]


def test_direct_session_with_a_run_attaches_its_gui_log(tmp_path):
    from conftest import CONFIG

    from longhaul.run_dir import RunPaths

    run = RunPaths(root=tmp_path / "umbrella", run_id="direct-session")
    session = GuiSession(CONFIG, run=run)
    try:
        assert session.log_path == run.logs_dir / "gui.log"
        assert session.log_path.is_file()
        logger("gui.test").warning("direct session marker")
        assert "direct session marker" in session.log_path.read_text()
        attached = session._detach_log
        assert attached is not None
        session.close()
        assert session._detach_log is None
        logger("gui.test").warning("after close marker")
        assert "after close marker" not in session.log_path.read_text()
        assert attached is not None
    finally:
        session.close()


def test_gui_session_uses_root_and_passes_run_paths(pdk, tmp_path, monkeypatch):
    import os

    from conftest import CONFIG

    umbrella = tmp_path / "gui-umbrella"
    seen = {}

    def fake_load(cfg_path, **kwargs):
        seen.update(kwargs)
        return _gui_tech(pdk, kwargs["cache_dir"])

    monkeypatch.setattr("longhaul.gui.session.load_tech", fake_load)
    session = GuiSession(CONFIG, root=umbrella)
    try:
        _tech, _solve, _sweep, _opt = session.load()
        assert seen["cache_dir"] == session.run.cache_dir
        assert seen["run"] is session.run
        assert session.run.root == umbrella.resolve()
        assert os.environ["MPLCONFIGDIR"] == str(session.run.mpl_config_dir)
    finally:
        session.close()
