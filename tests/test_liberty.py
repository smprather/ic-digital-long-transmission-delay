import threading

import liberty_tools
import pytest
from conftest import CONFIG
from helpers import config_with, config_with_source_regex, write_synthetic_lib

from longhaul.config import load_config
from longhaul.errors import ConfigError
from longhaul.liberty import LoadedLibrary, Pvt, library_units, load_libraries


def test_synthetic_lib_parses(tmp_path):
    p = write_synthetic_lib(tmp_path, "x_slow_1p08V_125C")
    doc = liberty_tools.parse_file(p)
    assert doc.library_name == "x_slow_1p08V_125C"
    assert doc.nom_voltage == 1.08
    assert doc.get("slew_upper_threshold_pct_rise") == "80"


def test_reference_config_finds_one_ss_library():
    libs, pvt, th = load_libraries(load_config(CONFIG))
    assert [l.path.name for l in libs] == ["sg13cmos5l_stdcell_slow_1p08V_125C.lib"]
    assert pvt == Pvt("SS", 1.08, 125.0)
    assert (th.slew_lower_rise, th.slew_upper_rise, th.slew_derate) == (20.0, 80.0, 1.0)
    assert (th.input_rise, th.output_fall, th.time_unit_s) == (50.0, 50.0, 1e-9)


def test_mixed_voltage_rejected_naming_both(tmp_path):
    from helpers import config_with, write_synthetic_lib

    libs = tmp_path / "libs"
    libs.mkdir()
    write_synthetic_lib(libs, "cell_slow_1p08V_125C")
    write_synthetic_lib(libs, "cell_slow_1p35V_125C", nom_voltage=1.35)
    cfg = config_with(tmp_path, search_paths=[libs], source_regex=r"_slow_.*\.lib$")
    with pytest.raises(ConfigError) as e:
        load_libraries(cfg)
    assert "slow_1p08V_125C" in str(e.value) and "slow_1p35V_125C" in str(e.value)


def test_no_match_rejected(tmp_path):
    cfg = config_with_source_regex(tmp_path, r"nothing_matches_this$")
    with pytest.raises(ConfigError):
        load_libraries(cfg)


def test_threshold_disagreement_rejected(tmp_path):
    write_synthetic_lib(tmp_path, "a_slow_1p08V_125C")
    write_synthetic_lib(
        tmp_path, "b_slow_1p08V_125C", slew_upper_threshold_pct_rise=90)
    cfg = config_with(
        tmp_path, search_paths=[tmp_path], source_regex=r"\.lib$")
    with pytest.raises(ConfigError, match="slew_upper_rise") as e:
        load_libraries(cfg)
    assert "a_slow" in str(e.value) and "b_slow" in str(e.value)


def test_name_vs_nom_mismatch_rejected(tmp_path):
    libdir = tmp_path / "libs"
    libdir.mkdir()
    write_synthetic_lib(libdir, "a_slow_1p08V_125C", nom_voltage=1.2)
    cfg = config_with(tmp_path, search_paths=[libdir], source_regex=r"\.lib$")
    with pytest.raises(ConfigError, match="nom_voltage") as e:
        load_libraries(cfg)
    assert "a_slow_1p08V_125C" in str(e.value)


def _two_libs_config(tmp_path, **second):
    write_synthetic_lib(tmp_path, "a_slow_1p08V_125C")
    write_synthetic_lib(tmp_path, "b_slow_1p08V_125C", **second)
    return config_with(tmp_path, search_paths=[tmp_path], source_regex=r"\.lib$")


def test_time_unit_disagreement_rejected(tmp_path):
    cfg = _two_libs_config(tmp_path, time_unit="1ps")
    with pytest.raises(ConfigError, match="time_unit_s") as e:
        load_libraries(cfg)
    assert str(tmp_path / "a_slow_1p08V_125C.lib") in str(e.value)
    assert str(tmp_path / "b_slow_1p08V_125C.lib") in str(e.value)


def test_slew_derate_disagreement_rejected(tmp_path):
    cfg = _two_libs_config(tmp_path, slew_derate_from_library=0.5)
    with pytest.raises(ConfigError, match="slew_derate"):
        load_libraries(cfg)


def test_omitted_derate_defaults_to_one(tmp_path):
    write_synthetic_lib(tmp_path, "a_slow_1p08V_125C")
    write_synthetic_lib(tmp_path, "b_slow_1p08V_125C", slew_derate_from_library=1.0)
    cfg = config_with(tmp_path, search_paths=[tmp_path], source_regex=r"\.lib$")
    _, _, th = load_libraries(cfg)
    assert th.slew_derate == 1.0


def _units(path):
    return library_units(LoadedLibrary(path, "std", liberty_tools.parse_file(path)))


def test_library_units(tmp_path):
    ff = write_synthetic_lib(tmp_path, "a_slow_1p08V_125C", time_unit="1ps",
                             capacitive_load_unit="ff")
    assert _units(ff) == (1e-12, 1e-15)
    pf = write_synthetic_lib(tmp_path, "b_slow_1p08V_125C", capacitive_load_unit="pf")
    assert _units(pf) == (1e-9, 1e-12)


@pytest.mark.parametrize("unit", [None, "nf"])
def test_library_units_missing_or_unknown_cap_unit(tmp_path, unit):
    path = write_synthetic_lib(tmp_path, "a_slow_1p08V_125C", capacitive_load_unit=unit)
    with pytest.raises(ConfigError, match="capacitive_load_unit"):
        _units(path)


def test_multiple_libraries_parsed_in_parallel_preserving_order(tmp_path, monkeypatch):
    cfg = _two_libs_config(tmp_path)
    real_parse = liberty_tools.parse_file
    both_entered = threading.Barrier(2, timeout=5)
    second_done = threading.Event()

    def tracked_parse(path, **kwargs):
        both_entered.wait()
        doc = real_parse(path, **kwargs)
        if path.name.startswith("a_"):
            assert second_done.wait(timeout=5)
        else:
            second_done.set()
        return doc

    monkeypatch.setattr(liberty_tools, "parse_file", tracked_parse)
    libs, pvt, _ = load_libraries(cfg, workers=2)
    assert [lib.path.name for lib in libs] == [
        "a_slow_1p08V_125C.lib",
        "b_slow_1p08V_125C.lib",
    ]
    assert pvt == Pvt("SS", 1.08, 125.0)


def test_single_worker_or_single_library_parses_inline(tmp_path, monkeypatch):
    real_parse = liberty_tools.parse_file
    caller = threading.current_thread()
    seen_threads = []

    def tracked_parse(path, **kwargs):
        seen_threads.append(threading.current_thread())
        return real_parse(path, **kwargs)

    monkeypatch.setattr(liberty_tools, "parse_file", tracked_parse)

    # Single library stays on the calling thread even when workers > 1.
    one_dir = tmp_path / "one"
    one_dir.mkdir()
    write_synthetic_lib(one_dir, "a_slow_1p08V_125C")
    cfg_one = config_with(tmp_path, search_paths=[one_dir], source_regex=r"\.lib$")
    load_libraries(cfg_one, workers=4)
    assert seen_threads == [caller]

    # Multiple libraries with workers=1 stay on the calling thread.
    seen_threads.clear()
    two_dir = tmp_path / "two"
    two_dir.mkdir()
    cfg_two = _two_libs_config(two_dir)
    load_libraries(cfg_two, workers=1)
    assert seen_threads == [caller, caller]


def test_parallel_parse_error_propagates_first_in_order(tmp_path, monkeypatch):
    cfg = _two_libs_config(tmp_path)
    both_entered = threading.Barrier(2, timeout=5)
    second_failed = threading.Event()

    def failing_parse(path, **kwargs):
        both_entered.wait()
        if path.name.startswith("a_"):
            assert second_failed.wait(timeout=5)
            raise RuntimeError("boom-a")
        second_failed.set()
        raise RuntimeError("boom-b")

    monkeypatch.setattr(liberty_tools, "parse_file", failing_parse)
    with pytest.raises(RuntimeError, match="boom-a"):
        load_libraries(cfg, workers=2)


def test_metadata_forwards_workers_to_load_libraries(monkeypatch):
    from longhaul import tech

    seen = []
    real_load = tech.load_libraries

    def spy(cfg, workers=None, cache=None, progress=None, cancel=None,
            index_dir=None, **kwargs):
        seen.append(workers)
        return real_load(cfg, workers=workers, cache=cache, progress=progress,
                         cancel=cancel, index_dir=index_dir, **kwargs)

    monkeypatch.setattr(tech, "load_libraries", spy)
    tech._metadata(load_config(CONFIG))
    assert seen == [None]  # [liberty] workers / memory decide the pool, not compute workers


def _counting_parse(monkeypatch):
    from pathlib import Path as _P

    calls = []
    real = liberty_tools.parse_file

    def counting(path, **kwargs):
        calls.append(_P(path))
        return real(path, **kwargs)

    monkeypatch.setattr(liberty_tools, "parse_file", counting)
    return calls


def test_cache_second_load_parses_nothing(monkeypatch):
    from longhaul.liberty import LibertyCache

    calls = _counting_parse(monkeypatch)
    cfg = load_config(CONFIG)
    cache = LibertyCache()
    libs1, _pvt, _th = load_libraries(cfg, cache=cache)
    assert len(calls) == 1
    libs2, _pvt, _th = load_libraries(cfg, cache=cache)
    assert len(calls) == 1
    assert libs2[0].doc is libs1[0].doc
    # Without a cache every call parses.
    load_libraries(cfg)
    assert len(calls) == 2


def test_cache_reparses_only_the_touched_file(monkeypatch, tmp_path):
    import os

    from longhaul.liberty import LibertyCache

    libs = tmp_path / "libs"
    libs.mkdir()
    write_synthetic_lib(libs, "alpha_slow_1p08V_125C")
    touched = write_synthetic_lib(libs, "beta_slow_1p08V_125C")
    cfg = config_with(tmp_path, search_paths=[libs], source_regex=r"_slow_.*\.lib$")
    calls = _counting_parse(monkeypatch)
    cache = LibertyCache()
    load_libraries(cfg, cache=cache)
    assert len(calls) == 2

    st = touched.stat()
    os.utime(touched, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
    load_libraries(cfg, cache=cache)
    assert len(calls) == 3
    assert calls[-1].name == touched.name


def test_cache_drops_files_the_current_load_did_not_request(monkeypatch, tmp_path):
    from longhaul.liberty import LibertyCache

    libs = tmp_path / "libs"
    libs.mkdir()
    write_synthetic_lib(libs, "alpha_slow_1p08V_125C")
    write_synthetic_lib(libs, "beta_slow_1p08V_125C")
    both = config_with(tmp_path, search_paths=[libs], source_regex=r"_slow_.*\.lib$")
    only_alpha = config_with(tmp_path, search_paths=[libs],
                             source_regex=r"alpha_slow_.*\.lib$")
    calls = _counting_parse(monkeypatch)
    cache = LibertyCache()
    load_libraries(both, cache=cache)
    assert len(calls) == 2
    load_libraries(only_alpha, cache=cache)
    assert len(calls) == 2  # alpha was a hit; beta's entry is dropped now
    load_libraries(both, cache=cache)
    assert len(calls) == 3  # beta must be parsed again
    assert calls[-1].name == "beta_slow_1p08V_125C.lib"


def _add_extra_cell(path):
    """Duplicate the synthetic cell under a name the demo regex misses."""
    import re

    text = path.read_text()
    match = re.search(r"(?ms)^  cell \(synthetic_cell\) \{.*?^  \}", text)
    assert match is not None
    block = match.group(0).replace("synthetic_cell", "other_cell", 1)
    path.write_text(text[:match.end()] + "\n" + block + text[match.end():])


def test_every_parse_gets_the_anchored_cell_regex(monkeypatch):
    from longhaul.liberty import liberty_cell_pattern

    cfg = load_config(CONFIG)
    seen = []
    real = liberty_tools.parse_file

    def spy(path, **kwargs):
        seen.append(kwargs.get("cell_regex"))
        return real(path, **kwargs)

    monkeypatch.setattr(liberty_tools, "parse_file", spy)
    load_libraries(cfg)
    assert seen == [liberty_cell_pattern(cfg)]


def test_liberty_cell_pattern_anchors_the_cell_regex():
    from dataclasses import replace

    from longhaul.liberty import liberty_cell_pattern

    cfg = replace(load_config(CONFIG), boundary_regex="")
    assert liberty_cell_pattern(cfg) == f"^(?:{cfg.cell_regex})$"
    union = liberty_cell_pattern(load_config(CONFIG))
    assert union.startswith("^(?:(?:") and ")(?:|" not in union and "|" in union
    assert "(?P<" not in union
    assert liberty_cell_pattern(cfg, cells=["a.1", "b"]) == r"^(?:a\.1|b)$"
    assert liberty_cell_pattern(cfg, cells=[]) == r"^$"


def test_the_cell_filter_keeps_only_matching_cells(tmp_path):
    from dataclasses import replace

    libs = tmp_path / "libs"
    libs.mkdir()
    path = write_synthetic_lib(libs, "alpha_slow_1p08V_125C")
    _add_extra_cell(path)
    cfg = replace(config_with(tmp_path, search_paths=[libs],
                              source_regex=r"alpha_slow_.*\.lib$"),
                  cell_regex="synthetic_cell")
    loaded, _pvt, _th = load_libraries(cfg, workers=1)
    assert loaded[0].doc.cells() == ["synthetic_cell"]
    assert sorted(liberty_tools.parse_file(path).cells()) == [
        "other_cell", "synthetic_cell"]


def test_a_gz_library_filters_like_its_plain_twin(tmp_path):
    import gzip
    from dataclasses import replace

    libs = tmp_path / "libs"
    libs.mkdir()
    plain = write_synthetic_lib(libs, "alpha_slow_1p08V_125C")
    _add_extra_cell(plain)
    gz = libs / "alpha_slow_1p08V_125C.lib.gz"
    with plain.open("rb") as src, gzip.open(gz, "wb") as dst:
        dst.write(src.read())
    cfg = replace(config_with(tmp_path, search_paths=[libs],
                              source_regex=r"alpha_slow_.*\.lib\.gz$"),
                  cell_regex="synthetic_cell")
    loaded, _pvt, _th = load_libraries(cfg, workers=1)
    assert loaded[0].path == gz
    assert loaded[0].doc.cells() == ["synthetic_cell"]


def test_a_look_around_regex_is_widened_by_the_parser(tmp_path, caplog):
    """The parser widens look-around itself (open-eda-file-tools#45): no unfiltered
    re-parse, and only the cells the widened prefilter keeps are loaded."""
    import logging
    from dataclasses import replace

    libs = tmp_path / "libs"
    libs.mkdir()
    write_synthetic_lib(libs, "alpha_slow_1p08V_125C")
    write_synthetic_lib(libs, "beta_slow_1p08V_125C")
    _add_extra_cell(libs / "alpha_slow_1p08V_125C.lib")
    cfg = replace(config_with(tmp_path, search_paths=[libs],
                              source_regex=r"_slow_.*\.lib$"),
                  cell_regex=r"(?!.*_other)synthetic_cell")
    import warnings

    with warnings.catch_warnings(record=True) as escaped, \
            caplog.at_level(logging.WARNING, logger="longhaul.liberty"):
        warnings.simplefilter("always")
        loaded, _pvt, _th = load_libraries(cfg, workers=2)
    by_name = {lib.path.name: sorted(lib.doc.cells()) for lib in loaded}
    assert by_name["alpha_slow_1p08V_125C.lib"] == ["synthetic_cell"]
    assert by_name["beta_slow_1p08V_125C.lib"] == ["synthetic_cell"]
    assert not [r for r in caplog.records if "unfiltered" in r.getMessage()]
    logged = [r for r in caplog.records if "look-around" in r.getMessage()]
    assert len(logged) == 1  # once per load, through the Longhaul logger
    assert not [w for w in escaped if issubclass(w.category, UserWarning)]


def test_cache_keys_documents_by_the_cell_pattern(monkeypatch, tmp_path):
    from longhaul.liberty import LibertyCache

    libs = tmp_path / "libs"
    libs.mkdir()
    path = write_synthetic_lib(libs, "alpha_slow_1p08V_125C").resolve()
    _add_extra_cell(path)
    calls = _counting_parse(monkeypatch)
    cache = LibertyCache()
    first = cache.parse([path], workers=1, cell_regex="^(?:synthetic_cell)$")
    again = cache.parse([path], workers=1, cell_regex="^(?:synthetic_cell)$")
    assert len(calls) == 1 and again[0] is first[0]
    other = cache.parse([path], workers=1, cell_regex="^(?:other_cell)$")
    assert len(calls) == 2 and other[0] is not first[0]
    assert other[0].cells() == ["other_cell"]


def test_lookaround_pattern_is_forwarded_and_never_parsed_unfiltered(
        tmp_path, monkeypatch):
    from dataclasses import replace

    cfg = replace(_two_libs_config(tmp_path),
                  cell_regex=r"(?!.*_other)synthetic_cell",
                  boundary_regex="")
    seen = []
    real = liberty_tools.parse_file

    def spy(path, **kwargs):
        seen.append(kwargs.get("cell_regex"))
        return real(path, **kwargs)

    monkeypatch.setattr(liberty_tools, "parse_file", spy)
    load_libraries(cfg)
    assert seen == [r"^(?:(?!.*_other)synthetic_cell)$"] * 2


def _sparse(tmp_path, name, size):
    path = tmp_path / name
    with path.open("wb") as handle:
        handle.truncate(size)
    return path


def test_pool_plan_fits_peaks_in_eighty_percent_of_available(tmp_path, monkeypatch):
    from longhaul import liberty

    monkeypatch.setattr(liberty, "available_memory", lambda: 100_000_000)
    monkeypatch.setattr(liberty, "_process_rss", lambda: 0)
    paths = [_sparse(tmp_path, f"{c}.lib", 10_000_000) for c in "abc"]
    plan = liberty.liberty_pool_plan(paths, None)
    assert plan.largest_peak == 36_000_000
    assert plan.pool == 2  # two 36 MB peaks fit in 80 MB; three do not
    assert plan.ceiling == 90_000_000
    assert plan.available == 100_000_000


def _gzipped(tmp_path, name, size):
    """A real gzip file of `size` decompressed bytes (it compresses ~1000x)."""
    import gzip

    path = tmp_path / name
    path.write_bytes(gzip.compress(b"\0" * size, compresslevel=1))
    return path


def test_pool_plan_sizes_gzip_by_its_decompressed_text_and_honours_the_pin(
        tmp_path, monkeypatch):
    from longhaul import liberty

    monkeypatch.setattr(liberty, "available_memory", lambda: 1_000_000_000)
    paths = [_gzipped(tmp_path, f"{c}.lib.gz", 80_000_000) for c in "ab"]
    plan = liberty.liberty_pool_plan(paths, None)
    assert plan.largest_peak == 288_000_000  # 3.6x the text, from the trailer
    assert plan.pool == 2
    assert liberty.liberty_pool_plan(paths, 1).pool == 1
    assert liberty.liberty_pool_plan(paths, 99).pool == 2


def test_pool_plan_without_memory_reads_falls_back_to_cpus(
        tmp_path, monkeypatch):
    import os

    from longhaul import liberty

    monkeypatch.setattr(liberty, "available_memory", lambda: None)
    paths = [_sparse(tmp_path, f"{c}.lib", 10_000_000) for c in "abc"]
    plan = liberty.liberty_pool_plan(paths, None)
    assert plan.pool == min(3, os.cpu_count() or 1)
    assert plan.ceiling is None


def test_every_parse_gets_the_memory_ceiling(tmp_path, monkeypatch):
    from longhaul import liberty

    monkeypatch.setattr(liberty, "available_memory", lambda: 100_000_000)
    monkeypatch.setattr(liberty, "_process_rss", lambda: 0)
    seen = []

    def fake(path, **kwargs):
        seen.append(kwargs.get("max_memory_bytes"))
        return object()

    monkeypatch.setattr(liberty_tools, "parse_file", fake)
    paths = [_sparse(tmp_path, f"{c}.lib", 10_000_000) for c in "ab"]
    liberty._parse_files(paths, None)
    assert seen == [90_000_000, 90_000_000]


def test_a_memory_error_becomes_a_config_error_naming_the_remedies(
        tmp_path, monkeypatch):
    from longhaul import liberty

    monkeypatch.setattr(liberty, "available_memory", lambda: 100_000_000)
    monkeypatch.setattr(liberty, "_process_rss", lambda: 0)

    def boom(path, **kwargs):
        raise MemoryError("RSS above ceiling")

    monkeypatch.setattr(liberty_tools, "parse_file", boom)
    path = _sparse(tmp_path, "a.lib", 10_000_000)
    with pytest.raises(ConfigError, match=r"\[liberty\] workers") as excinfo:
        liberty._parse_files([path], None)
    message = str(excinfo.value)
    assert str(path) in message
    assert "90000000" in message
    assert "cells.regex" in message
    assert "workers cannot help" in message  # pool 1: the pin is not the knob


def test_a_memory_error_in_a_parallel_pool_suggests_fewer_workers(
        tmp_path, monkeypatch):
    from longhaul import liberty

    monkeypatch.setattr(liberty, "available_memory", lambda: 10**12)

    def boom(path, **kwargs):
        raise MemoryError("RSS above ceiling")

    monkeypatch.setattr(liberty_tools, "parse_file", boom)
    paths = [_sparse(tmp_path, f"{c}.lib", 10) for c in "ab"]
    with pytest.raises(ConfigError, match=r"lower \[liberty\] workers"):
        liberty._parse_files(paths, None)


def test_the_ceiling_adds_back_the_memory_the_process_holds(
        tmp_path, monkeypatch):
    from longhaul import liberty

    monkeypatch.setattr(liberty, "available_memory", lambda: 100_000_000)
    monkeypatch.setattr(liberty, "_process_rss", lambda: 7_000_000)
    plan = liberty.liberty_pool_plan([_sparse(tmp_path, "a.lib", 10)], None)
    assert plan.held == 7_000_000
    assert plan.ceiling == 97_000_000  # the parser's limit is whole-process RSS
    assert plan.growth == 90_000_000


def test_process_rss_reads_this_process():
    from longhaul import liberty

    assert liberty._process_rss() > 1_000_000


def test_skip_kinds_lower_the_estimate_only_when_they_cover_the_defaults(
        tmp_path):
    from longhaul import liberty
    from longhaul.config import DEFAULT_LIBERTY_SKIP_KINDS

    plain = _sparse(tmp_path, "a.lib", 10_000_000)
    gz = _gzipped(tmp_path, "b.lib.gz", 80_000_000)
    assert liberty._file_peak(plain).upper == 36_000_000
    assert liberty._file_peak(plain, DEFAULT_LIBERTY_SKIP_KINDS).upper == 22_000_000
    # The default set includes cell_delay and transition; missing either is partial.
    for missing in ("cell_delay", "transition"):
        partial = tuple(k for k in DEFAULT_LIBERTY_SKIP_KINDS if k != missing)
        assert liberty._file_peak(plain, partial).upper == 36_000_000
    assert liberty._file_peak(plain, ("ccsn",)).upper == 36_000_000
    assert liberty._file_peak(plain).floor == 10_000_000  # held whole
    assert liberty._file_peak(gz, DEFAULT_LIBERTY_SKIP_KINDS).upper == 176_000_000
    # The text plus the compressed bytes, exactly (liberty_tools.input_info).
    assert liberty._file_peak(gz).floor == 80_000_000 + gz.stat().st_size


def test_a_file_whose_floor_cannot_fit_streams_instead_of_being_refused(
        tmp_path, monkeypatch, caplog):
    import logging

    from longhaul import liberty

    monkeypatch.setattr(liberty, "available_memory", lambda: 10_000_000)
    monkeypatch.setattr(liberty, "_process_rss", lambda: 0)
    calls = []
    monkeypatch.setattr(liberty_tools, "parse_file",
                        lambda path, **kwargs: calls.append((path, kwargs)))
    small = _sparse(tmp_path, "small.lib", 1_000)
    big = _sparse(tmp_path, "big.lib", 50_000_000)  # floor 50 MB > 9 MB
    plan = liberty.liberty_pool_plan([small, big], None)
    assert [f.path for f in plan.streamed] == [big]
    with caplog.at_level(logging.INFO, logger="longhaul.liberty"):
        liberty._parse_files([small, big], None, cell_regex="^INV$")
    # Every ceilinged parse lets the parser choose: big streams at parse time.
    assert [path for path, _ in calls] == [small, big]
    assert all(kw["memory"] == "auto" and kw["max_memory_bytes"] == 9_000_000
               for _, kw in calls)
    assert any("big.lib streams" in r.getMessage() for r in caplog.records)


def test_filtered_parses_keep_their_index_in_index_dir(tmp_path, monkeypatch):
    from longhaul import liberty

    monkeypatch.setattr(liberty, "available_memory", lambda: 10**12)
    calls = []
    monkeypatch.setattr(liberty_tools, "parse_file",
                        lambda path, **kwargs: calls.append(kwargs))
    path = _sparse(tmp_path, "a.lib", 1_000)
    index_dir = tmp_path / "idx"
    liberty._parse_files([path], None, cell_regex="^INV$", index_dir=index_dir)
    liberty._parse_files([path], None, index_dir=index_dir)  # unfiltered
    assert calls[0]["index_dir"] == index_dir
    assert "index_dir" not in calls[1]


def test_a_changed_cells_regex_reads_the_index_and_matches_a_full_parse(
        pdk, tmp_path):
    """A real library through the index: a pattern change reloads from it."""
    from longhaul import liberty

    cfg = pdk.cfg
    paths = [path for path, _vth in liberty.find_libraries(cfg)]
    pattern = liberty.liberty_cell_pattern(cfg)
    full = [liberty_tools.parse_file(path, cell_regex=pattern) for path in paths]
    one = full[0].cells()[0]
    index_dir = tmp_path / "idx"
    cache = liberty.LibertyCache()
    first = cache.parse(paths, None, cell_regex=f"^(?:{one})$", index_dir=index_dir)
    assert first[0].cells() == [one]
    assert len(list(index_dir.iterdir())) == len(paths)
    indexed = cache.parse(paths, None, cell_regex=pattern, index_dir=index_dir)
    assert [doc.cells() for doc in indexed] == [doc.cells() for doc in full]
    assert [doc.digest for doc in indexed] == [doc.digest for doc in full]


def test_a_pin_above_the_memory_fit_is_warned(tmp_path, monkeypatch, caplog):
    import logging

    from longhaul import liberty

    monkeypatch.setattr(liberty, "available_memory", lambda: 50_000_000)
    monkeypatch.setattr(liberty, "_process_rss", lambda: 0)
    monkeypatch.setattr(liberty_tools, "parse_file", lambda path, **kw: object())
    paths = [_sparse(tmp_path, f"{c}.lib", 10_000_000) for c in "abc"]
    assert liberty.liberty_pool_plan(paths, 3).fitted == 1
    with caplog.at_level(logging.WARNING, logger="longhaul.liberty"):
        liberty._parse_files(paths, 3)
    assert any("cannot raise it" in r.getMessage() for r in caplog.records)


def test_the_pool_reduction_is_logged_once(tmp_path, monkeypatch, caplog):
    import logging

    from longhaul import liberty

    monkeypatch.setattr(liberty, "available_memory", lambda: 50_000_000)

    def fake(path, **kwargs):
        return object()

    monkeypatch.setattr(liberty_tools, "parse_file", fake)
    paths = [_sparse(tmp_path, f"{c}.lib", 10_000_000) for c in "abc"]
    with caplog.at_level(logging.WARNING, logger="longhaul.liberty"):
        liberty._parse_files(paths, None)
    lowered = [r for r in caplog.records if "lowered" in r.getMessage()]
    assert len(lowered) == 1


def test_memory_readers_parse_meminfo_and_cgroup_texts():
    from longhaul.liberty import _cgroup_headroom_bytes, _mem_available_bytes

    assert _mem_available_bytes("MemTotal: 1 kB\nMemAvailable:   1234 kB\n") == 1234 * 1024
    assert _mem_available_bytes("MemTotal: 1 kB\n") is None
    assert _cgroup_headroom_bytes("max", "100") is None
    assert _cgroup_headroom_bytes("1000", "250") == 750
    assert _cgroup_headroom_bytes("1000", "1500") == 0
    assert _cgroup_headroom_bytes("junk", "250") is None


def _cgroup_tree(tmp_path, entries):
    """A fake cgroup root + /proc/self/cgroup, from {relpath: {name: text}}."""
    root = tmp_path / "cgroup"
    for relpath, files in entries.items():
        directory = root / relpath
        directory.mkdir(parents=True, exist_ok=True)
        for name, text in files.items():
            (directory / name).write_text(text)
    return root


def test_cgroup_v2_headroom_walks_to_the_tightest_ancestor(tmp_path):
    from longhaul.liberty import _cgroup_headroom

    root = _cgroup_tree(tmp_path, {
        "": {"memory.max": "10000", "memory.current": "1000"},
        "user.slice": {"memory.max": "4000", "memory.current": "1500"},
        "user.slice/job.scope": {"memory.max": "max", "memory.current": "500"},
    })
    proc = tmp_path / "self-cgroup"
    proc.write_text("0::/user.slice/job.scope\n")
    # Root leaves 9000, the slice leaves 2500, the scope is unconstrained.
    assert _cgroup_headroom(proc, root) == 2500


def test_cgroup_v1_headroom_reads_the_memory_subtree(tmp_path):
    from longhaul.liberty import _cgroup_headroom

    root = _cgroup_tree(tmp_path, {
        "memory": {"memory.limit_in_bytes": str(1 << 62),
                   "memory.usage_in_bytes": "100"},
        "memory/docker": {"memory.limit_in_bytes": "8000",
                          "memory.usage_in_bytes": "3000"},
        "memory/docker/abc": {"memory.limit_in_bytes": str((1 << 60) + 5),
                              "memory.usage_in_bytes": "999999"},
    })
    proc = tmp_path / "self-cgroup"
    proc.write_text("7:memory:/docker/abc\n0::/docker/abc\n")
    # The >= 2**60 sentinels are unlimited; only docker's 5000 constrains.
    # (The v2 line finds no memory.max under the fake root and adds nothing.)
    assert _cgroup_headroom(proc, root) == 5000


def test_cgroup_headroom_skips_blank_and_malformed_lines(tmp_path):
    from longhaul.liberty import _cgroup_headroom

    # A root limit exists (9000 of headroom) but no well-formed line names
    # it: blank/garbage lines must not be read as a v2 root entry.
    root = _cgroup_tree(tmp_path, {
        "": {"memory.max": "10000", "memory.current": "1000"},
    })
    proc = tmp_path / "self-cgroup"
    proc.write_text("\nnot-a-cgroup-line\nsingle:colon\n")
    assert _cgroup_headroom(proc, root) is None


def test_cgroup_headroom_is_none_when_unconstrained_or_unreadable(tmp_path):
    from longhaul.liberty import _cgroup_headroom

    root = _cgroup_tree(tmp_path, {
        "": {"memory.max": "max", "memory.current": "10"},
    })
    proc = tmp_path / "self-cgroup"
    proc.write_text("0::/\n")
    assert _cgroup_headroom(proc, root) is None
    assert _cgroup_headroom(tmp_path / "missing-proc", root) is None


def test_pool_plan_zero_available_still_enforces_a_ceiling(tmp_path, monkeypatch):
    from longhaul import liberty

    monkeypatch.setattr(liberty, "available_memory", lambda: 0)
    monkeypatch.setattr(liberty, "_process_rss", lambda: 0)
    paths = [_sparse(tmp_path, f"{c}.lib", 10_000_000) for c in "abc"]
    plan = liberty.liberty_pool_plan(paths, None)
    assert plan.available == 0
    assert plan.ceiling == 1  # minimal positive, never unbounded None
    assert plan.pool == 1
    assert len(plan.streamed) == 3  # no room to hold any file whole


def test_parse_pool_propagates_contextvars(tmp_path, monkeypatch):
    import contextvars

    from longhaul import liberty

    tag = contextvars.ContextVar("longhaul-test-tag")
    seen = []

    def recording(path, **kwargs):
        seen.append(tag.get("unset"))
        return object()

    monkeypatch.setattr(liberty_tools, "parse_file", recording)
    monkeypatch.setattr(liberty, "available_memory", lambda: 10**12)
    paths = [_sparse(tmp_path, f"{c}.lib", 10) for c in "ab"]
    # Two threads + pool 2 (huge fake memory): parse_one runs off-thread and
    # must still see the caller's contextvar.
    token = tag.set("study-7")
    try:
        # workers=2 pins the pool at the path count here.
        liberty._parse_files(paths, 2)
    finally:
        tag.reset(token)
    assert seen == ["study-7", "study-7"]


def test_liberty_workers_config_pins_the_pool(tmp_path, monkeypatch):
    from dataclasses import replace

    cfg = replace(_two_libs_config(tmp_path), liberty_workers=1)
    caller = threading.current_thread()
    seen_threads = []
    real = liberty_tools.parse_file

    def tracked(path, **kwargs):
        seen_threads.append(threading.current_thread())
        return real(path, **kwargs)

    monkeypatch.setattr(liberty_tools, "parse_file", tracked)
    load_libraries(cfg)
    assert seen_threads == [caller, caller]


DEFAULT_SKIP_KINDS = ["ccsn", "output_current", "driver_waveform", "internal_power",
                      "constraint", "ccst", "ccsp", "retaining",
                      "receiver_capacitance", "electromigration", "dynamic_current",
                      "cell_delay", "transition"]


def test_every_parse_gets_the_default_skip_kinds(monkeypatch):
    cfg = load_config(CONFIG)
    seen = []
    real = liberty_tools.parse_file

    def spy(path, **kwargs):
        seen.append(kwargs.get("skip_kinds"))
        return real(path, **kwargs)

    monkeypatch.setattr(liberty_tools, "parse_file", spy)
    load_libraries(cfg)
    assert seen == [DEFAULT_SKIP_KINDS]


def test_an_empty_skip_list_loads_everything(monkeypatch):
    from dataclasses import replace

    cfg = replace(load_config(CONFIG), liberty_skip_kinds=())
    seen = []
    real = liberty_tools.parse_file

    def spy(path, **kwargs):
        seen.append(kwargs.get("skip_kinds"))
        return real(path, **kwargs)

    monkeypatch.setattr(liberty_tools, "parse_file", spy)
    load_libraries(cfg)
    assert seen == [None]


def test_the_catalog_is_identical_with_and_without_skipping(monkeypatch):
    from dataclasses import replace

    from longhaul.catalog import build_catalog

    cfg = load_config(CONFIG)
    skipped, _pvt, _th = load_libraries(cfg)
    unskipped, _pvt2, _th2 = load_libraries(replace(cfg, liberty_skip_kinds=()))
    assert build_catalog(cfg, skipped).cells == build_catalog(cfg, unskipped).cells


def test_the_cache_keys_documents_by_skip_kinds(monkeypatch, tmp_path):
    from longhaul.liberty import LibertyCache

    libs = tmp_path / "libs"
    libs.mkdir()
    path = write_synthetic_lib(libs, "alpha_slow_1p08V_125C").resolve()
    calls = _counting_parse(monkeypatch)
    cache = LibertyCache()
    cache.parse([path], workers=1, cell_regex="^(?:synthetic_cell)$", skip_kinds=())
    cache.parse([path], workers=1, cell_regex="^(?:synthetic_cell)$", skip_kinds=())
    assert len(calls) == 1
    cache.parse([path], workers=1, cell_regex="^(?:synthetic_cell)$",
                skip_kinds=("ccsn",))
    assert len(calls) == 2


def test_unrelated_warnings_are_reemitted_while_lookaround_is_logged_once(
        tmp_path, monkeypatch, caplog):
    import logging
    import warnings

    from longhaul import liberty

    def fake(path, **kwargs):
        warnings.warn("look-around narrowed upstream", UserWarning, stacklevel=2)
        warnings.warn("some unrelated parse oddity", UserWarning, stacklevel=2)
        return object()

    monkeypatch.setattr(liberty_tools, "parse_file", fake)
    paths = [_sparse(tmp_path, f"{c}.lib", 10) for c in "ab"]
    with warnings.catch_warnings(record=True) as escaped, \
            caplog.at_level(logging.WARNING, logger="longhaul.liberty"):
        warnings.simplefilter("always")
        liberty._parse_files(paths, None)
    unrelated = [w for w in escaped if "unrelated" in str(w.message)]
    assert len(unrelated) == 2  # one per file, re-emitted not swallowed
    logged = [r for r in caplog.records if "look-around" in r.getMessage()]
    assert len(logged) == 1
    assert not [w for w in escaped if "look-around" in str(w.message)]
