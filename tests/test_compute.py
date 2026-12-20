import logging
import os
import subprocess
import threading
import time

import pytest

from longhaul import ngspice
from longhaul.compute import (
    DEFAULT_NICE,
    FARM,
    LOCAL,
    PREPARATION,
    ComputeBudget,
    window_budget,
)
from longhaul.errors import Cancelled
from longhaul.ngspice import CancelToken


def _wait_until(predicate, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.005)
    raise AssertionError("timed out waiting for condition")


def _waiters(budget, pool):
    return len(budget._waiters[pool])


def _hold(client, pool, count):
    managers = [client.slot(pool) for _ in range(count)]
    for manager in managers:
        manager.__enter__()
    return managers


def _release(managers):
    while managers:
        managers.pop().__exit__(None, None, None)


def _contender(client, pool, label, order, errors, granted=None, release=None):
    entered = granted if granted is not None else threading.Event()
    stay = release if release is not None else threading.Event()

    def run():
        try:
            with client.slot(pool):
                order.append(label)
                entered.set()
                stay.wait(timeout=5)
        except BaseException as exc:  # noqa: BLE001 - reported to the asserting thread
            errors.append(exc)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, entered, stay


def _join(thread):
    thread.join(timeout=5)
    assert not thread.is_alive()


def test_an_interactive_client_is_granted_over_capacity():
    budget = ComputeBudget(local=1)
    study = budget.client("study", interactive=False)
    interactive = budget.client("solve", interactive=True)
    held = _hold(study, LOCAL, 1)
    try:
        with interactive.slot(LOCAL):
            assert budget.in_use(LOCAL) == 2
            assert interactive.held(LOCAL) == 1
        assert budget.in_use(LOCAL) == 1
    finally:
        _release(held)


def test_explicit_local_limit_applies_to_solve_and_can_change_in_place():
    budget = window_budget(8, 6, local_max_jobs=1)
    study = budget.client("study", interactive=False)
    solve = budget.client("solve", interactive=True)
    held = _hold(study, LOCAL, 1)
    order, errors = [], []
    study_waiter, _, study_stay = _contender(study, LOCAL, "study", order, errors)
    solve_waiter, granted, solve_stay = _contender(solve, LOCAL, "solve", order, errors)
    try:
        _wait_until(lambda: _waiters(budget, LOCAL) == 2)
        assert not granted.is_set()
        assert budget.in_use(LOCAL) == 1
        budget.set_launch_limits(local=2, farm=4, hard_local=True)
        assert granted.wait(timeout=2)
        assert order == ["solve"]
        assert budget.in_use(LOCAL) == 2
        assert budget.capacity(FARM) == 4
    finally:
        solve_stay.set()
        study_stay.set()
        _release(held)
        _join(study_waiter)
        _join(solve_waiter)
    assert errors == []
    assert budget.in_use(LOCAL) == 0


def test_a_study_waits_while_the_pool_is_full():
    budget = ComputeBudget(local=2)
    interactive = budget.client("solve", interactive=True)
    study = budget.client("study", interactive=False)
    held = _hold(interactive, LOCAL, 2)
    order, errors = [], []
    thread, granted, stay = _contender(study, LOCAL, "study", order, errors)
    try:
        _wait_until(lambda: _waiters(budget, LOCAL) == 1)
        assert not granted.wait(timeout=0.05)
        assert study.held(LOCAL) == 0
        held.pop().__exit__(None, None, None)
        assert granted.wait(timeout=2)
        assert budget.in_use(LOCAL) == 2
        assert study.held(LOCAL) == 1
    finally:
        stay.set()
        _release(held)
        _join(thread)
    assert errors == []
    assert budget.in_use(LOCAL) == 0


def test_studies_converge_to_an_equal_split():
    budget = ComputeBudget(local=4)
    study_a = budget.client("a", interactive=False)
    study_b = budget.client("b", interactive=False)
    held_a = _hold(study_a, LOCAL, 3)
    order, errors = [], []
    threads, stays = [], []
    try:
        # B queues first and takes the one free slot; then A queues behind it.
        for _ in range(3):
            thread, _, stay = _contender(study_b, LOCAL, "b", order, errors)
            threads.append(thread)
            stays.append(stay)
        _wait_until(lambda: study_b.held(LOCAL) == 1 and _waiters(budget, LOCAL) == 2)
        for _ in range(3):
            thread, _, stay = _contender(study_a, LOCAL, "a", order, errors)
            threads.append(thread)
            stays.append(stay)
        _wait_until(lambda: _waiters(budget, LOCAL) == 5)
        assert order == ["b"]

        held_a.pop().__exit__(None, None, None)
        _wait_until(lambda: len(order) == 2)
        assert order == ["b", "b"]
        assert study_a.held(LOCAL) == 2
        assert study_b.held(LOCAL) == 2

        held_a.pop().__exit__(None, None, None)
        _wait_until(lambda: len(order) == 3)
        assert order == ["b", "b", "a"]
        assert study_a.held(LOCAL) == 2
        assert study_b.held(LOCAL) == 2
    finally:
        for stay in stays:
            stay.set()
        _release(held_a)
        for thread in threads:
            _join(thread)
    assert errors == []


def test_a_study_that_needs_little_leaves_the_rest():
    budget = ComputeBudget(local=4)
    study_a = budget.client("a", interactive=False)
    study_b = budget.client("b", interactive=False)
    held_a = _hold(study_a, LOCAL, 3)
    order, errors = [], []
    b_thread, b_granted, b_stay = _contender(study_b, LOCAL, "b", order, errors)
    a_thread, a_granted, a_stay = _contender(study_a, LOCAL, "a", order, errors)
    try:
        assert b_granted.wait(timeout=2)
        _wait_until(lambda: _waiters(budget, LOCAL) == 1)
        assert study_a.held(LOCAL) == 3
        assert study_b.held(LOCAL) == 1
        assert not a_granted.is_set()

        b_stay.set()
        _join(b_thread)
        assert a_granted.wait(timeout=2)
        assert study_a.held(LOCAL) == 4
    finally:
        a_stay.set()
        _release(held_a)
        _join(a_thread)
    assert errors == []


def test_a_cancelled_wait_raises_without_taking_a_slot():
    budget = ComputeBudget(local=1)
    holder = budget.client("holder", interactive=False)
    waiter = budget.client("waiter", interactive=False)
    held = _hold(holder, LOCAL, 1)
    cancel = CancelToken()
    errors = []

    def run():
        try:
            with waiter.slot(LOCAL, cancel):
                pass
        except BaseException as exc:  # noqa: BLE001 - reported to the asserting thread
            errors.append(exc)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    try:
        _wait_until(lambda: _waiters(budget, LOCAL) == 1)
        started = time.monotonic()
        cancel.cancel()
        thread.join(timeout=2)
        assert not thread.is_alive()
        assert time.monotonic() - started < 0.5
        assert len(errors) == 1 and isinstance(errors[0], Cancelled)
        assert waiter.held(LOCAL) == 0
        assert budget.in_use(LOCAL) == 1
    finally:
        _release(held)


def test_a_slot_is_released_when_the_block_raises():
    budget = ComputeBudget(local=1)
    client = budget.client("study", interactive=False)
    with pytest.raises(RuntimeError, match="boom"), client.slot(LOCAL):
        assert client.held(LOCAL) == 1
        raise RuntimeError("boom")
    assert client.held(LOCAL) == 0
    assert budget.in_use(LOCAL) == 0


def test_closing_a_client_that_holds_slots_releases_and_warns(caplog):
    budget = ComputeBudget(local=4)
    client = budget.client("leaky", interactive=False)
    held = []
    with caplog.at_level(logging.WARNING, logger="longhaul"):
        held = _hold(client, LOCAL, 2)
        client.close()
        assert client.held(LOCAL) == 0
        assert budget.in_use(LOCAL) == 0
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1
        assert "leaky" in warnings[0].getMessage()
        caplog.clear()
        client.close()
        assert [r for r in caplog.records if r.levelno == logging.WARNING] == []
    _release(held)
    assert budget.in_use(LOCAL) == 0


def test_unlimited_capacity_never_waits():
    budget = ComputeBudget(local=None)
    client = budget.client("study", interactive=False)
    held = _hold(client, LOCAL, 8)
    try:
        assert client.held(LOCAL) == 8
        assert budget.in_use(LOCAL) == 8
        assert budget.capacity(LOCAL) is None
    finally:
        _release(held)
    assert budget.in_use(LOCAL) == 0


def test_the_default_client_is_a_lazy_singleton():
    budget = ComputeBudget(local=2, study_nice=19)
    first = budget.default_client
    assert first is budget.default_client
    assert first.name == "default"
    assert first.interactive is False
    assert first.nice == 19
    assert ComputeBudget().default_client.nice == DEFAULT_NICE


def test_window_budget_values():
    budget = window_budget(24, 40)
    assert budget.capacity(LOCAL) == 24
    assert budget.capacity(FARM) == 40
    assert budget.capacity(PREPARATION) == 12
    assert budget.client("study", interactive=False).nice == 19
    assert budget.client("solve", interactive=True).nice == 10

    small = window_budget(1, None)
    assert small.capacity(LOCAL) == 1
    assert small.capacity(FARM) is None
    assert small.capacity(PREPARATION) == 1


def test_a_slot_sets_the_child_nice_level(monkeypatch):
    calls = []
    monkeypatch.setattr(ngspice.os, "setpriority",
                        lambda which, pid, prio: calls.append((which, pid, prio)))
    proc = subprocess.Popen(["sleep", "30"], start_new_session=True)
    pid = proc.pid
    budget = ComputeBudget(local=None, study_nice=19)
    study = budget.client("study", interactive=False)
    interactive = budget.client("solve", interactive=True)
    try:
        ngspice._lower_priority(proc)
        assert calls == [(os.PRIO_PGRP, pid, 10)]

        calls.clear()
        with study.slot(LOCAL):
            ngspice._lower_priority(proc)
        assert calls == [(os.PRIO_PGRP, pid, 19)]

        calls.clear()
        with interactive.slot(LOCAL):
            ngspice._lower_priority(proc)
        assert calls == [(os.PRIO_PGRP, pid, 10)]

        calls.clear()
        ngspice._lower_priority(proc)
        assert calls == [(os.PRIO_PGRP, pid, 10)]
    finally:
        proc.kill()
        proc.wait()


def test_a_client_reports_active_simulations_and_ignores_preparation():
    budget = ComputeBudget(local=4, farm=2)
    client = budget.client("study", interactive=False)
    seen = []
    callback = seen.append
    client.add_listener(callback)
    try:
        assert client.active_simulations() == 0
        with client.slot(LOCAL), client.slot(LOCAL), client.slot(FARM):
            assert client.active_simulations() == 3
            with client.slot(PREPARATION):
                assert client.active_simulations() == 3
                assert seen == [1, 2, 3]
        assert client.active_simulations() == 0
        assert seen == [1, 2, 3, 2, 1, 0]
        client.remove_listener(callback)
        with client.slot(LOCAL):
            pass
        assert seen == [1, 2, 3, 2, 1, 0]
    finally:
        client.remove_listener(callback)
