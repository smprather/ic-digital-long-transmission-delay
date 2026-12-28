import os
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest

from longhaul.run_dir import (
    RunPaths,
    create_run_paths,
    current_run_paths,
    pinned_run_paths,
    reset_run_paths,
    resolve_umbrella,
    set_run_paths,
)


@pytest.fixture(autouse=True)
def _clean_run_state():
    reset_run_paths()
    yield
    reset_run_paths()


def test_resolve_umbrella_priority_root_then_env_then_launch(tmp_path):
    launch = tmp_path / "launch"
    env = {"LONGHAUL_ROOT": str(tmp_path / "from-env")}
    explicit = tmp_path / "explicit"
    assert resolve_umbrella(explicit, launch_dir=launch, environ=env) == explicit.resolve()
    assert resolve_umbrella(None, launch_dir=launch, environ=env) == (
        tmp_path / "from-env").resolve()
    assert resolve_umbrella(None, launch_dir=launch, environ={}) == (
        launch / "longhaul").resolve()


def test_resolve_umbrella_ignores_empty_env_and_xdg(tmp_path):
    launch = tmp_path / "launch"
    env = {"LONGHAUL_ROOT": "", "XDG_CACHE_HOME": str(tmp_path / "xdg")}
    assert resolve_umbrella(None, launch_dir=launch, environ=env) == (
        launch / "longhaul").resolve()


def test_resolve_umbrella_relative_values_anchor_to_launch_dir(tmp_path):
    launch = tmp_path / "launch"
    assert resolve_umbrella("mine", launch_dir=launch, environ={}) == (
        launch / "mine").resolve()
    assert resolve_umbrella(Path("a/../b"), launch_dir=launch, environ={}) == (
        launch / "b").resolve()
    env = {"LONGHAUL_ROOT": "env-root"}
    assert resolve_umbrella(None, launch_dir=launch, environ=env) == (
        launch / "env-root").resolve()


def test_resolve_umbrella_expands_tilde_in_root_and_env(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    launch = tmp_path / "launch"
    assert resolve_umbrella("~/runs", launch_dir=launch, environ={}) == (
        tmp_path / "home" / "runs").resolve()
    assert resolve_umbrella(None, launch_dir=launch,
                            environ={"LONGHAUL_ROOT": "~/env-runs"}) == (
        tmp_path / "home" / "env-runs").resolve()


def test_run_paths_layout(tmp_path):
    paths = RunPaths(root=tmp_path / "umbrella", run_id="run-1")
    assert paths.run_dir == tmp_path / "umbrella" / "runs" / "run-1"
    assert paths.cache_dir == paths.run_dir / "cache"
    assert paths.logs_dir == paths.run_dir / "logs"
    assert paths.tmp_dir == paths.run_dir / "tmp"
    assert paths.assets_dir == paths.run_dir / "assets"
    assert paths.farm_dir == paths.run_dir / "farm"
    assert paths.sweeps_dir == paths.run_dir / "sweeps"
    assert paths.optimizations_dir == paths.run_dir / "optimizations"
    assert paths.mpl_config_dir == paths.run_dir / "tmp" / "matplotlib"


def test_create_run_paths_creates_unique_run_dir_and_activates(tmp_path):
    root = tmp_path / "umbrella"
    paths = create_run_paths(root, now=datetime(2026, 12, 15, 1, 2, 3,
                                                tzinfo=UTC))
    assert paths.run_id == f"20261215-010203-{os.getpid()}"
    assert paths.run_dir.is_dir()
    assert current_run_paths() is paths


def test_a_run_folder_is_named_in_local_time(tmp_path, monkeypatch):
    """As the log lines inside it and the sweep folders are."""
    monkeypatch.setenv("TZ", "Etc/GMT-9")  # UTC+9
    time.tzset()
    try:
        before = datetime.now().replace(microsecond=0)
        run_id = create_run_paths(tmp_path, activate=False).run_id
        after = datetime.now()
    finally:
        monkeypatch.undo()
        time.tzset()
    named = datetime.strptime(run_id.rsplit("-", 1)[0], "%Y%m%d-%H%M%S")
    assert before <= named <= after


def test_create_run_paths_never_collides_in_the_same_second(tmp_path):
    root = tmp_path / "umbrella"
    now = datetime(2026, 12, 15, 1, 2, 3, tzinfo=UTC)
    base = f"20261215-010203-{os.getpid()}"
    (root / "runs" / base).mkdir(parents=True)
    (root / "runs" / f"{base}-1").mkdir(parents=True)

    paths = create_run_paths(root, now=now, activate=False)

    assert paths.run_id == f"{base}-2"
    assert paths.run_dir.is_dir()


def test_current_run_paths_auto_resets_when_longhaul_root_changes(tmp_path, monkeypatch):
    first_root = tmp_path / "first"
    second_root = tmp_path / "second"
    monkeypatch.setenv("LONGHAUL_ROOT", str(first_root))
    first = current_run_paths()
    assert first.root == first_root.resolve()

    monkeypatch.setenv("LONGHAUL_ROOT", str(second_root))
    second = current_run_paths()
    assert second is not first
    assert second.root == second_root.resolve()


def test_set_and_reset_run_paths(tmp_path):
    one = RunPaths(root=tmp_path / "one", run_id="a")
    two = RunPaths(root=tmp_path / "two", run_id="b")
    assert set_run_paths(one) is None
    assert current_run_paths() is one
    assert set_run_paths(two) is one
    assert set_run_paths(None) is two
    reset_run_paths()
    assert current_run_paths() is not two


def test_set_run_paths_never_promotes_the_auto_run_to_pinned(tmp_path, monkeypatch):
    # The restore pattern load_tech uses: set an explicit run, then restore
    # "previous". When nothing was pinned, previous must be None, never the
    # lazily created auto run - otherwise the auto run becomes a permanent
    # pin and LONGHAUL_ROOT changes stop moving the umbrella.
    first_root = tmp_path / "first"
    second_root = tmp_path / "second"
    monkeypatch.setenv("LONGHAUL_ROOT", str(first_root))
    auto = current_run_paths()  # lazily created, not pinned
    explicit = RunPaths(root=tmp_path / "explicit", run_id="x")
    previous = set_run_paths(explicit)
    assert previous is None
    assert set_run_paths(previous) is explicit
    monkeypatch.setenv("LONGHAUL_ROOT", str(second_root))
    moved = current_run_paths()
    assert moved is not auto and moved is not explicit
    assert moved.root == second_root.resolve()


def test_pinned_run_paths_restores_the_prior_pin(tmp_path):
    one = RunPaths(root=tmp_path / "one", run_id="a")
    two = RunPaths(root=tmp_path / "two", run_id="b")
    set_run_paths(one)
    with pinned_run_paths(two):
        assert current_run_paths() is two
    assert current_run_paths() is one
    with pinned_run_paths(None):
        assert current_run_paths() is one


def test_pinned_run_paths_are_isolated_across_concurrent_threads(tmp_path):
    # Two threads inside pinned_run_paths at once (barrier-synchronised, so
    # their entries and exits overlap): each must see only its own run, and
    # neither exit may clear the other's pin or leak into the process-wide
    # pin. A global-_pinned implementation fails all three observations.
    from longhaul import run_dir

    one = RunPaths(root=tmp_path / "one", run_id="a")
    two = RunPaths(root=tmp_path / "two", run_id="b")
    barrier = threading.Barrier(2)
    seen: dict[int, RunPaths] = {}
    errors: list[BaseException] = []

    def worker(paths):
        try:
            with pinned_run_paths(paths):
                barrier.wait(timeout=10)  # both threads inside at once
                seen[paths.run_id] = current_run_paths()
                barrier.wait(timeout=10)  # still inside after the other saw its run
                assert current_run_paths() is paths
        except BaseException as exc:  # noqa: BLE001 - reported below
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(p,)) for p in (one, two)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(15)
        assert not thread.is_alive()
    assert not errors
    assert seen == {"a": one, "b": two}
    # The process-wide pin was never touched by the context pins.
    assert run_dir._pinned is None
    assert current_run_paths() not in (one, two)


def test_pinned_run_paths_nest_and_restore_in_one_thread(tmp_path):
    one = RunPaths(root=tmp_path / "one", run_id="a")
    two = RunPaths(root=tmp_path / "two", run_id="b")
    with pinned_run_paths(one):
        assert current_run_paths() is one
        with pinned_run_paths(two):
            assert current_run_paths() is two
        assert current_run_paths() is one
    assert current_run_paths() is not one


def test_configure_matplotlib_env_sets_run_local_dir(tmp_path):
    paths = RunPaths(root=tmp_path / "umbrella", run_id="run-1")
    environ = {}

    got = paths.configure_matplotlib_env(environ)

    assert got == paths.mpl_config_dir
    assert environ["MPLCONFIGDIR"] == str(paths.mpl_config_dir)
    assert paths.mpl_config_dir.is_dir()


def test_configure_matplotlib_env_keeps_a_dir_inside_the_run(tmp_path):
    paths = RunPaths(root=tmp_path / "umbrella", run_id="run-1")
    inside = paths.run_dir / "custom-mpl"
    other = paths.root / "shared-mpl"
    for kept in (inside, other):
        environ = {"MPLCONFIGDIR": str(kept)}
        got = paths.configure_matplotlib_env(environ)
        assert environ["MPLCONFIGDIR"] == str(kept)
        assert got == kept


def test_configure_matplotlib_env_replaces_a_dir_outside_the_run(tmp_path):
    paths = RunPaths(root=tmp_path / "umbrella", run_id="run-1")
    environ = {"MPLCONFIGDIR": str(tmp_path / "elsewhere")}

    got = paths.configure_matplotlib_env(environ)

    assert got == paths.mpl_config_dir
    assert environ["MPLCONFIGDIR"] == str(paths.mpl_config_dir)
