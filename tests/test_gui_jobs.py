"""The GUI job coordinator: one slot per mode, a compute client per job."""

import logging
from types import SimpleNamespace

import pytest
from PyQt6.QtCore import QThread

from longhaul.compute import FARM, LOCAL, ComputeBudget
from longhaul.gui.jobs import OPTIMIZE, SOLVE, SWEEP, Job, JobCoordinator


def _tech(budget):
    return SimpleNamespace(
        compute=budget,
        for_run=lambda cancel=None, client=None: SimpleNamespace(client=client))


def test_each_mode_has_its_own_slot(qtbot):
    jobs = JobCoordinator()
    sweep = jobs.acquire(SWEEP)
    optimize = jobs.acquire(OPTIMIZE)
    solve = jobs.acquire(SOLVE)

    assert sweep is not None and optimize is not None and solve is not None
    assert [job.mode for job in jobs.jobs()] == [SOLVE, SWEEP, OPTIMIZE]
    assert jobs.job(SWEEP) is sweep and jobs.job(SOLVE) is solve
    assert jobs.busy
    assert jobs.acquire(SWEEP) is None
    assert jobs.acquire(OPTIMIZE) is None

    assert jobs.report(optimize.id, "wave 2") is True
    assert optimize.progress == "wave 2"
    assert jobs.release(solve.id) is True
    assert jobs.job(SOLVE) is None and jobs.busy
    assert [job.mode for job in jobs.jobs()] == [SWEEP, OPTIMIZE]


def test_a_study_never_cancels_a_solve(qtbot):
    jobs = JobCoordinator()
    solve = jobs.acquire(SOLVE)
    optimize = jobs.acquire(OPTIMIZE)

    assert solve is not None and optimize is not None
    assert not solve.token.cancelled
    assert jobs.owns(solve.id) and jobs.owns(optimize.id)


def test_a_new_solve_supersedes_the_old_one(qtbot):
    jobs = JobCoordinator()
    old = jobs.acquire(SOLVE)
    assert old is not None
    worker = QThread()
    old.worker = worker

    new = jobs.acquire(SOLVE)

    assert new is not None and new is not old
    assert old.token.cancelled and old.cancelling
    assert not jobs.owns(old.id)
    assert jobs.owns(new.id)
    assert new.predecessor is worker
    assert jobs.release(old.id) is False
    assert jobs.job(SOLVE) is new


def test_a_superseded_solves_client_is_closed_when_its_worker_finishes(qtbot, caplog):
    budget = ComputeBudget(local=4)
    tech = _tech(budget)
    jobs = JobCoordinator()
    first = jobs.acquire(SOLVE)
    assert first is not None
    first.technology(tech)
    assert first.client is not None
    # The superseded worker's decks are done: its slot was taken and given
    # back on its own thread before the finish path runs.
    with first.client.slot(LOCAL):
        assert first.client.held(LOCAL) == 1
    assert first.client.held(LOCAL) == 0

    second = jobs.acquire(SOLVE)
    assert second is not None
    assert jobs.release(first.id) is False  # the late finish frees no slot

    with caplog.at_level(logging.WARNING, logger="longhaul"):
        first.finish()
    assert first.client.held(LOCAL) == 0 and budget.in_use(LOCAL) == 0
    assert [r for r in caplog.records if r.levelno == logging.WARNING] == []
    with pytest.raises(RuntimeError, match="closed"), first.client.slot(LOCAL):
        pass
    first.finish()  # idempotent


def test_close_cancels_every_job(qtbot):
    jobs = JobCoordinator()
    acquired = [jobs.acquire(mode) for mode in (SOLVE, SWEEP, OPTIMIZE)]
    assert all(job is not None for job in acquired)

    jobs.close()

    assert jobs.closing
    for job in acquired:
        assert job is not None and job.token.cancelled
    assert jobs.acquire(SOLVE) is None


def test_job_technology_creates_a_client_named_by_mode(qtbot):
    budget = ComputeBudget(local=4, study_nice=19)
    tech = _tech(budget)
    solve_job = Job(1, SOLVE)
    sweep_job = Job(2, SWEEP)

    solve_run = solve_job.technology(tech)
    sweep_run = sweep_job.technology(tech)

    assert solve_run.client is solve_job.client
    assert solve_job.client.name == SOLVE and solve_job.client.interactive
    assert solve_job.client.nice == 10
    assert sweep_run.client is sweep_job.client
    assert sweep_job.client.name == SWEEP and not sweep_job.client.interactive
    assert sweep_job.client.nice == 19


def _window(qtbot, pdk, tmp_path, **kwargs):
    from helpers import fake_solve, fake_tech, keep_alive

    from longhaul.gui.main_window import MainWindow

    kwargs.setdefault("solve_fn", fake_solve)
    w = MainWindow(fake_tech(pdk, tmp_path), debounce_ms=0, **kwargs)
    qtbot.addWidget(keep_alive(w))
    qtbot.waitUntil(lambda: not w.jobs.busy, timeout=5000)
    return w


def _hold_slots(client, pool, count):
    managers = [client.slot(pool) for _ in range(count)]
    for manager in managers:
        manager.__enter__()
    return managers


def _release_slots(managers):
    while managers:
        managers.pop().__exit__(None, None, None)


def test_the_activity_line_lists_every_running_job(qtbot, pdk, tmp_path):
    w = _window(qtbot, pdk, tmp_path)
    solve = w.jobs.acquire(SOLVE)
    optimize = w.jobs.acquire(OPTIMIZE)
    assert solve is not None and optimize is not None
    budget = w.tech.compute
    solve.client = budget.client(SOLVE, interactive=True)
    optimize.client = budget.client(OPTIMIZE, interactive=False)
    held = _hold_slots(solve.client, LOCAL, 2) + _hold_slots(optimize.client, FARM, 3)
    try:
        assert w.jobs.report(solve.id, "N=14") is True
        assert w.jobs.report(optimize.id, "wave 3") is True
        assert w.activity_text == (
            "solve running · N=14 (2 sims) | optimize running · wave 3 (3 sims)")
    finally:
        _release_slots(held)
        for job in (solve, optimize):
            job.finish()
            w.jobs.release(job.id)


def test_a_farm_study_counts_farm_jobs(qtbot, pdk, tmp_path):
    w = _window(qtbot, pdk, tmp_path)
    sweep = w.jobs.acquire(SWEEP)
    assert sweep is not None
    sweep.client = w.tech.compute.client(SWEEP, interactive=False)
    held = _hold_slots(sweep.client, FARM, 2)
    try:
        assert w.activity_text == "sweep running (2 sims)"
        held.pop().__exit__(None, None, None)
        assert w.activity_text == "sweep running (1 sim)"
    finally:
        _release_slots(held)
        sweep.finish()
        w.jobs.release(sweep.id)


def test_the_footer_cancel_targets_the_front_tab(qtbot, pdk, tmp_path):
    w = _window(qtbot, pdk, tmp_path)
    optimize = w.jobs.acquire(OPTIMIZE)
    sweep = w.jobs.acquire(SWEEP)
    assert optimize is not None and sweep is not None

    w.main_tabs.setCurrentIndex(1)
    assert not w.cancel_button.isHidden()
    assert w.cancel_button.text() == "Stop sweep"
    w.cancel_button.click()
    assert sweep.token.cancelled and not optimize.token.cancelled
    assert w.cancel_button.text() == "Stopping…"
    assert sweep.progress == "sweep stopping…"
    assert w.activity_text == "sweep stopping… | optimize running"

    w.main_tabs.setCurrentIndex(0)
    assert w.cancel_button.isHidden()
    for job in (optimize, sweep):
        job.finish()
        w.jobs.release(job.id)


@pytest.mark.parametrize(("mode", "tab_index", "label", "stopping"), [
    (SOLVE, 0, "Cancel solve", "Cancelling…"),
    (SWEEP, 1, "Stop sweep", "Stopping…"),
    (OPTIMIZE, 2, "Stop optimization", "Stopping…"),
])
def test_the_footer_button_names_the_front_mode(
        qtbot, pdk, tmp_path, mode, tab_index, label, stopping):
    w = _window(qtbot, pdk, tmp_path)
    job = w.jobs.acquire(mode)
    assert job is not None
    w.main_tabs.setCurrentIndex(tab_index)
    try:
        assert not w.cancel_button.isHidden()
        assert w.cancel_button.text() == label
        w.cancel_button.click()
        assert job.token.cancelled
        assert w.cancel_button.text() == stopping
        assert not w.cancel_button.isEnabled()
        word = "stopping" if mode in (SWEEP, OPTIMIZE) else "cancelling"
        assert job.progress == f"{mode} {word}…"
        assert w.activity_text == f"{mode} {word}…"
    finally:
        job.finish()
        w.jobs.release(job.id)


def test_closing_while_a_study_waits_for_a_slot_does_not_hang(qtbot, pdk, tmp_path):
    import time

    from helpers import canned_result
    from test_gui_sweep import configure

    budget_holder = {}

    def study(tech, route, max_tran_ns, cancel=None, progress=None, sweep_id=None):
        # The study's decks wait for a local slot, as a real local study does.
        client = budget_holder["budget"].client("study", interactive=False)
        with client.slot(LOCAL, cancel):
            return canned_result(route, max_tran_ns, sweep_id=sweep_id)

    w = _window(qtbot, pdk, tmp_path, sweep_solve_fn=study)
    budget = w.tech.compute
    budget_holder["budget"] = budget
    interactive = budget.client(SOLVE, interactive=True)
    capacity = budget.capacity(LOCAL)
    assert capacity is not None
    holds = _hold_slots(interactive, LOCAL, capacity)
    try:
        w.main_tabs.setCurrentIndex(1)
        configure(w.sweep_tab)
        w.sweep_tab.run_button.click()
        deadline = time.monotonic() + 5
        while not budget._waiters[LOCAL] and time.monotonic() < deadline:
            time.sleep(0.005)
        assert budget._waiters[LOCAL]  # the study is blocked in slot()
        worker = w.sweep_tab.worker
        assert worker is not None

        w.close()

        assert not worker.isRunning()
        qtbot.waitUntil(lambda: not w.jobs.busy, timeout=5000)
    finally:
        _release_slots(holds)
