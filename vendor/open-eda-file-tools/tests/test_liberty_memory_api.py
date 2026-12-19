"""Pre-parse input facts and batch parsing under one memory budget (#56)."""

from __future__ import annotations

import gzip
from pathlib import Path
from typing import Any

import pytest

import liberty_tools as lt


def _library(cells: int, *, name: str = "mem_lib") -> str:
    body = "".join(
        f"  cell (C{i:04d}) {{\n    area : {i}.5;\n"
        f'    pin (A) {{ direction : input; capacitance : 0.{i % 9 + 1}; }}\n'
        f'    pin (Y) {{ direction : output; function : "!A"; }}\n  }}\n'
        for i in range(cells)
    )
    return f"library ({name}) {{\n  time_unit : \"1ns\";\n{body}}}\n"


def test_input_info_reports_plain_and_gzip_sizes(tmp_path: Path) -> None:
    text = _library(300).encode()
    plain = tmp_path / "a.lib"
    plain.write_bytes(text)
    packed = tmp_path / "a.lib.gz"
    packed.write_bytes(gzip.compress(text))

    info = lt.input_info(plain)
    assert isinstance(info, lt.InputInfo)
    assert (info.format, info.file_bytes, info.text_bytes) == ("plain", len(text), len(text))
    assert info.text_bytes_exact
    assert info.floor_bytes == len(text)
    assert info.estimated_peak_bytes() == len(text) + int(len(text) * 2.5 + 0.999)
    assert info.estimated_peak_bytes(skip_tables=True) == 2 * len(text)

    info = lt.input_info(str(packed))
    assert (info.format, info.text_bytes) == ("gzip", len(text))
    assert info.file_bytes == packed.stat().st_size
    assert info.floor_bytes == len(text) + packed.stat().st_size
    assert "gzip" in repr(info)


def test_input_info_raises_for_a_missing_file(tmp_path: Path) -> None:
    with pytest.raises(OSError):
        lt.input_info(tmp_path / "missing.lib")


def test_growth_limit_is_relative_to_the_current_rss(tmp_path: Path) -> None:
    path = tmp_path / "a.lib"
    path.write_text(_library(50))
    doc = lt.parse_file(path, max_memory_growth_bytes=1024**3)
    assert len(doc.cells()) == 50
    # One byte of growth cannot hold the input buffer.
    with pytest.raises(MemoryError):
        lt.parse_file(path, max_memory_growth_bytes=1)
    with pytest.raises(ValueError, match="max_memory_growth_bytes"):
        lt.parse_file(path, max_memory_growth_bytes=0)


def test_parse_files_keeps_path_order_and_reports_progress(tmp_path: Path) -> None:
    paths = []
    for i, cells in enumerate((40, 400, 4)):
        path = tmp_path / f"lib{i}.lib"
        path.write_text(_library(cells, name=f"lib{i}"))
        paths.append(path)
    seen: dict[Path, list[int]] = {}
    docs = lt.parse_files(
        paths,
        cell_regex=r"^C000[0-3]$",
        max_memory_growth_bytes=1024**3,
        progress=lambda path, done, _total: seen.setdefault(path, []).append(done),
    )
    assert [doc.library_name for doc in docs] == ["lib0", "lib1", "lib2"]
    assert [len(doc.cells()) for doc in docs] == [4, 4, 4]
    assert set(seen) == set(paths)
    assert lt.parse_files([]) == []


def test_parse_files_in_fast_mode_refuses_a_file_whose_floor_cannot_fit(tmp_path: Path) -> None:
    small = tmp_path / "small.lib"
    small.write_text(_library(2))
    big = tmp_path / "big.lib"
    big.write_text(_library(3000))
    with pytest.raises(MemoryError, match="big.lib") as excinfo:
        lt.parse_files(
            [small, big], cells=["C0001"], max_memory_growth_bytes=50_000, memory="fast"
        )
    assert "small.lib" not in str(excinfo.value)


class _FakeInfo:
    floor_bytes = 10

    def estimated_peak_bytes(self, skip_tables: bool = False) -> int:
        return 100


def test_parse_files_admits_parses_by_estimated_peak(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading
    import time

    paths = []
    for i in range(4):
        path = tmp_path / f"lib{i}.lib"
        path.write_text(_library(20, name=f"lib{i}"))
        paths.append(path)
    running = 0
    most = 0
    guard = threading.Lock()
    real = lt.parse_file

    def tracked(path: Path, *args: Any, **kwargs: Any) -> lt.LibertyDocument:
        nonlocal running, most
        with guard:
            running += 1
            most = max(most, running)
        try:
            time.sleep(0.05)  # overlap if admission allowed it
            kwargs.pop("max_memory_bytes", None)  # the fake sizes are not real
            return real(path, *args, **kwargs)
        finally:
            with guard:
                running -= 1

    monkeypatch.setattr(lt, "input_info", lambda _path: _FakeInfo())
    monkeypatch.setattr(lt, "parse_file", tracked)
    # Each estimated peak is 100: a budget of 150 admits one at a time.
    docs = lt.parse_files(paths, max_memory_growth_bytes=150, workers=4)
    assert [doc.library_name for doc in docs] == ["lib0", "lib1", "lib2", "lib3"]
    assert most == 1
    # A budget of 250 admits two.
    most = 0
    lt.parse_files(paths, max_memory_growth_bytes=250, workers=4)
    assert most == 2


def test_parse_files_propagates_a_parse_error(tmp_path: Path) -> None:
    good = tmp_path / "good.lib"
    good.write_text(_library(3))
    bad = tmp_path / "bad.lib"
    bad.write_text("library (x) { cell (A) { area : ; }")
    with pytest.raises(Exception):
        lt.parse_files([good, bad])


def test_parse_files_streams_a_file_whose_floor_cannot_fit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    small = tmp_path / "small.lib"
    small.write_text(_library(2))
    big = tmp_path / "big.lib"
    big.write_text(_library(3000))
    modes: dict[str, str] = {}
    real = lt.parse_file

    def recording(path: Path, *args: Any, **kwargs: Any) -> lt.LibertyDocument:
        modes[Path(path).name] = kwargs["memory"]
        kwargs.pop("max_memory_bytes", None)  # tiny budget, real allocations
        return real(path, *args, **kwargs)

    monkeypatch.setattr(lt, "parse_file", recording)
    docs = lt.parse_files([small, big], cells=["C0001"], max_memory_growth_bytes=50_000)
    assert [doc.cells() for doc in docs] == [["C0001"], ["C0001"]]
    assert modes == {"small.lib": "fast", "big.lib": "low"}
