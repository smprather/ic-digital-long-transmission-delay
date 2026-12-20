"""LoadProgress observer: phases and per-file Liberty events through load_tech."""

import itertools
import threading
from pathlib import Path

import pytest
from conftest import CONFIG
from helpers import config_with_source_regex, write_synthetic_lib

from longhaul.errors import Cancelled, ConfigError
from longhaul.liberty import LibertyCache, find_libraries, load_libraries
from longhaul.load_progress import LoadProgress
from longhaul.ngspice import CancelToken
from longhaul.tech import load_tech


class Recorder(LoadProgress):
    def __init__(self):
        self.events = []
        self._lock = threading.Lock()

    def _add(self, item):
        with self._lock:
            self.events.append(item)

    def phase(self, name):
        self._add(("phase", name))

    def liberty_started(self, files):
        self._add(("liberty_started", list(files)))

    def liberty_file_started(self, path):
        self._add(("started", Path(path)))

    def liberty_file_progress(self, path, done, total):
        self._add(("progress", Path(path), done, total))

    def liberty_file_done(self, path):
        self._add(("done", Path(path)))

    def finished(self):
        self._add(("finished",))

    def kinds(self):
        return [e[0] for e in self.events]


@pytest.mark.usefixtures("fake_tool_identities")
def test_load_tech_reports_phases_and_liberty_files(tmp_path):
    rec = Recorder()
    tech = load_tech(CONFIG, cache_dir=tmp_path / "c", progress=rec)

    phases = [e[1] for e in rec.events if e[0] == "phase"]
    assert phases == ["Reading Liberty", "Building the cell catalog",
                      "Reading the tech LEF", "Identifying tools",
                      "Hashing input files"]

    started = next(e[1] for e in rec.events if e[0] == "liberty_started")
    found = [p for p, _vth in find_libraries(tech.cfg)]
    assert [f.path.name for f in started] == [p.name for p in found]
    assert all(f.size == f.path.stat().st_size for f in started)
    assert all(not f.reused for f in started)

    kinds = rec.kinds()
    assert kinds.count("started") == len(started)
    assert kinds.count("done") == len(started)
    assert kinds.count("finished") == 1 and kinds[-1] == "finished"
    # Liberty events sit between the first two phases.
    liberty_at = kinds.index("liberty_started")
    assert kinds.index("phase") < liberty_at
    building_at = next(i for i, e in enumerate(rec.events)
                       if e == ("phase", "Building the cell catalog"))
    assert liberty_at < building_at
    assert all(liberty_at < i < building_at
               for i, k in enumerate(kinds) if k in ("started", "done"))


@pytest.mark.usefixtures("fake_tool_identities")
def test_reused_files_report_no_started_or_done(tmp_path):
    cache = LibertyCache()
    load_tech(CONFIG, cache_dir=tmp_path / "c1", liberty_cache=cache)
    rec = Recorder()
    load_tech(CONFIG, cache_dir=tmp_path / "c2", liberty_cache=cache, progress=rec)
    started = next(e[1] for e in rec.events if e[0] == "liberty_started")
    assert started and all(f.reused for f in started)
    assert "started" not in rec.kinds() and "done" not in rec.kinds()
    assert rec.kinds().count("finished") == 1


def test_a_failing_load_never_finishes(tmp_path):
    rec = Recorder()
    cfg = config_with_source_regex(tmp_path, r"nomatch.*\.lib$")
    with pytest.raises(ConfigError):
        load_tech(cfg.path, cache_dir=tmp_path / "c", progress=rec)
    assert "finished" not in rec.kinds()


@pytest.mark.usefixtures("fake_tool_identities")
def test_progress_within_each_file_is_reported(tmp_path):
    rec = Recorder()
    load_tech(CONFIG, cache_dir=tmp_path / "c", progress=rec)
    events = [e for e in rec.events if e[0] == "progress"]
    assert events, "the real parser never called back"
    by_file = {}
    for _kind, path, done, total in events:
        assert 0 <= done <= total
        by_file.setdefault(path, []).append((done, total))
    # Every parse ends with done == total, and done never decreases.
    for updates in by_file.values():
        assert updates[-1][0] == updates[-1][1]
        assert all(a[0] <= b[0] for a, b in itertools.pairwise(updates))


def test_cancelling_before_the_parse_raises_and_never_finishes(tmp_path):
    token = CancelToken()
    token.cancel()
    rec = Recorder()
    with pytest.raises(Cancelled):
        load_tech(CONFIG, cache_dir=tmp_path / "c", progress=rec, cancel=token)
    assert "finished" not in rec.kinds()


def test_cancelling_from_the_first_report_stops_the_real_parser(tmp_path):
    token = CancelToken()

    class CancelOnFirstReport(Recorder):
        def liberty_file_progress(self, path, done, total):
            super().liberty_file_progress(path, done, total)
            token.cancel()

    rec = CancelOnFirstReport()
    with pytest.raises(Cancelled):
        load_tech(CONFIG, cache_dir=tmp_path / "c", progress=rec, cancel=token)
    assert token.cancelled
    assert any(e[0] == "progress" for e in rec.events)
    assert "finished" not in rec.kinds()


def test_load_libraries_reports_each_file(tmp_path):
    libs = tmp_path / "libs"
    libs.mkdir()
    write_synthetic_lib(libs, "alpha_slow_1p08V_125C")
    write_synthetic_lib(libs, "beta_slow_1p08V_125C")
    from helpers import config_with

    cfg = config_with(tmp_path, search_paths=[libs], source_regex=r"_slow_.*\.lib$")
    rec = Recorder()
    load_libraries(cfg, workers=2, progress=rec)
    started = next(e[1] for e in rec.events if e[0] == "liberty_started")
    assert {f.path.name for f in started} == {
        "alpha_slow_1p08V_125C.lib", "beta_slow_1p08V_125C.lib"}
    assert {e[1].name for e in rec.events if e[0] == "started"} == {
        f.path.name for f in started}
    assert {e[1].name for e in rec.events if e[0] == "done"} == {
        f.path.name for f in started}
