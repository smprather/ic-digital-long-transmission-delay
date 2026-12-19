"""index_dir: selective parses through a persistent cell-range index (#57)."""

from __future__ import annotations

import gzip
import os
from pathlib import Path
from typing import Any

import pytest

import liberty_tools as lt
from tests.test_liberty_streaming import ASAP7, TRICKY
from tests.test_parallel_liberty import _generate_library, _snapshot


def _write(path: Path, text: str) -> Path:
    data = text.encode()
    path.write_bytes(
        gzip.compress(data, compresslevel=6) if path.suffix == ".gz" else data
    )
    return path


def _same(path: Path, index_dir: Path, **select: Any) -> lt.LibertyDocument:
    want = lt.parse_file(path, **select)
    got = lt.parse_file(path, index_dir=index_dir, **select)
    assert _snapshot(got) == _snapshot(want)
    assert got.digest == want.digest
    assert got.scaled_cells() == want.scaled_cells()
    return got


@pytest.mark.parametrize("name", ["tricky.lib", "tricky.lib.gz"])
def test_index_parses_equal_full_parses(tmp_path: Path, name: str) -> None:
    path = _write(tmp_path / name, TRICKY)
    index_dir = tmp_path / "idx"
    for select in [
        {"cells": ["BUF_X2"]},
        {"cell_regex": r"^INV"},
        {"cells": ["INV_X1", "DROP_ME"]},
        {"cells": []},
    ]:
        _same(path, index_dir, **select)
    assert len(list(index_dir.iterdir())) == 1


@pytest.mark.parametrize("name", ["big.lib", "big.lib.gz"])
def test_index_reads_cells_across_a_large_file(tmp_path: Path, name: str) -> None:
    path = _write(tmp_path / name, _generate_library(30_000))
    index_dir = tmp_path / "idx"
    for select in [
        {"cell_regex": r"^CELL_(00001|15000|29999)$"},
        {"cell_regex": r"^CELL_2999[0-9]$"},
        {"cells": ["CELL_12345"]},
    ]:
        _same(path, index_dir, skip_tables=True, **select)


def test_indexed_documents_write_the_same_edited_source(tmp_path: Path) -> None:
    path = _write(tmp_path / "tricky.lib.gz", TRICKY)
    index_dir = tmp_path / "idx"
    lt.parse_file(path, cells=["BUF_X2"], index_dir=index_dir)  # build
    docs = [
        lt.parse_file(path, cells=["BUF_X2"]),
        lt.parse_file(path, cells=["BUF_X2"], index_dir=index_dir),  # hit
    ]
    for doc in docs:
        doc.cell("BUF_X2").set_attribute("area", 3.25)
    assert docs[1].to_string() == docs[0].to_string()


def test_a_changed_file_rebuilds_its_index(tmp_path: Path) -> None:
    path = _write(tmp_path / "lib.lib.gz", TRICKY)
    index_dir = tmp_path / "idx"
    lt.parse_file(path, cells=["BUF_X2"], index_dir=index_dir)
    _write(path, TRICKY.replace("area : 2.5;", "area : 4.5;"))
    os.utime(path, ns=(1, 1))
    doc = _same(path, index_dir, cells=["BUF_X2"])
    assert doc.cell("BUF_X2").area == 4.5


def test_no_index_without_a_selection_or_for_unindexable_files(tmp_path: Path) -> None:
    index_dir = tmp_path / "idx"
    plain = _write(tmp_path / "tricky.lib", TRICKY)
    _same(plain, index_dir)
    assert not index_dir.exists()
    two = tmp_path / "two.lib.gz"
    half = len(TRICKY) // 2
    two.write_bytes(
        gzip.compress(TRICKY[:half].encode()) + gzip.compress(TRICKY[half:].encode())
    )
    _same(two, index_dir, cells=["BUF_X2"])
    assert not index_dir.exists() or not any(index_dir.iterdir())


def test_an_unwritable_index_dir_is_skipped(tmp_path: Path) -> None:
    path = _write(tmp_path / "tricky.lib.gz", TRICKY)
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("")
    _same(path, blocker / "idx", cells=["BUF_X2"])


def test_parse_files_passes_the_index_dir(tmp_path: Path) -> None:
    paths = [_write(tmp_path / f"l{i}.lib.gz", TRICKY) for i in range(2)]
    index_dir = tmp_path / "idx"
    docs = lt.parse_files(paths, cells=["INV_X1"], index_dir=index_dir)
    assert [doc.cells() for doc in docs] == [["INV_X1"], ["INV_X1"]]
    assert len(list(index_dir.iterdir())) == 2


@pytest.mark.skipif(not ASAP7.exists(), reason="ASAP7 CCS fixture not present")
def test_index_matches_full_parse_on_asap7_ccs(tmp_path: Path) -> None:
    for select in [{"cell_regex": r"^AO2"}, {"cell_regex": r"^AO33"}]:
        _same(ASAP7, tmp_path / "idx", skip_kinds=["ccsn", "output_current"], **select)
