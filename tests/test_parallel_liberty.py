"""Tests for parallel single-file Liberty parsing and set_threads integration."""

from __future__ import annotations

import gc
import gzip
import warnings
import weakref
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import get_ident
from time import monotonic
from typing import Any

import pytest

import liberty_tools as lt
from liberty_tools import _native


@pytest.fixture(autouse=True)
def _restore_threads():
    yield
    lt.set_threads(None)


def _generate_library(num_cells: int = 200, *, lib_name: str = "par_lib") -> str:
    """Generate a >64 KiB Liberty library exercising late templates, LVF, power, and comments."""
    parts = [
        f"library ({lib_name}) {{\n",
        '  delay_model : table_lookup;\n',
        '  voltage_unit : "1V";\n',
        '  current_unit : "1mA";\n',
        "  capacitive_load_unit (1, ff);\n",
        "  operating_conditions (typ) { voltage : 1.0; temperature : 25; }\n",
        "  type (bus2) { base_type : array; data_type : bit; bit_width : 2; bit_from : 1; bit_to : 0; }\n",
        "  cell (EMPTY_CELL) {}\n",
    ]
    for i in range(num_cells):
        v0 = 0.01 + i * 0.0001
        v1 = 0.02 + i * 0.0001
        v2 = 0.03 + i * 0.0001
        v3 = 0.04 + i * 0.0001
        parts.append(
            f"  /* comment with }} brace */ cell (CELL_{i:04d}) {{\n"
            f"    area : {1.0 + i * 0.25:.3f};\n"
            f"    pg_pin (VDD) {{ pg_type : primary_power; }}\n"
            f"    leakage_power () {{ value : {0.1 + i * 0.001:.4f}; when : A'; }}\n"
            f"    pin (A) {{\n"
            f"      direction : input;\n"
            f"      capacitance : {1.5 + (i % 5) * 0.1:.2f};\n"
            f"      internal_power () {{\n"
            f'        rise_power (pwr_1d) {{ index_1 ("0.1, 0.2"); values ("1.0, 2.0"); }}\n'
            f"      }}\n"
            f"    }}\n"
            f"    pin (Y) {{\n"
            f"      direction : output;\n"
            f'      function : "A\'";\n'
            f"      timing () {{\n"
            f'        related_pin : "A";\n'
            f"        timing_sense : negative_unate;\n"
            f"        cell_rise (delay_2x2) {{\n"
            f'          index_1 ("0.05, 0.10");\n'
            f'          index_2 ("1.0, 2.0");\n'
            f'          values ("{v0:.5f}, {v1:.5f}", "{v2:.5f}, {v3:.5f}");\n'
            f"        }}\n"
            f"        ocv_sigma_cell_rise (delay_2x2) {{\n"
            f"          sigma_type : late;\n"
            f'          values ("0.001, 0.002", "0.003, 0.004");\n'
            f"        }}\n"
            f"      }}\n"
            f"    }}\n"
            f"  }}\n"
        )
    # Late-declared unit and templates after all cells.
    parts.append(
        '  time_unit : "1ps";\n'
        "  lu_table_template (delay_2x2) {\n"
        "    variable_1 : input_net_transition;\n"
        "    variable_2 : total_output_net_capacitance;\n"
        '    index_1 ("0.05, 0.10");\n'
        '    index_2 ("1.0, 2.0");\n'
        "  }\n"
        "  power_lut_template (pwr_1d) {\n"
        "    variable_1 : input_transition_time;\n"
        "  }\n"
        "}\n"
    )
    text = "".join(parts)
    assert len(text.encode("utf-8")) > 64 * 1024
    return text


def _snapshot(doc: lt.LibertyDocument) -> dict[str, Any]:
    """Extract a complete deterministic structural + numeric snapshot of a document."""
    cells_snap = []
    for cname in doc.cells():
        cell = doc.cell(cname)
        pins_snap = []
        for pname in cell.pins():
            pin = cell.pin(pname)
            arcs_snap = []
            for arc in pin.timing_arcs():
                tables_snap = [
                    (
                        tname,
                        arc.table(tname).axis_roles(),
                        arc.table(tname).index_1,
                        arc.table(tname).index_2,
                        arc.table(tname).values,
                    )
                    for tname in arc.tables()
                ]
                sigmas_snap = [
                    (
                        t.name,
                        t.sigma_type,
                        t.axis_roles(),
                        t.index_1,
                        t.index_2,
                        t.values,
                    )
                    for t in arc.sigma_tables()
                ]
                arcs_snap.append(
                    (arc.related_pin, arc.timing_sense, tables_snap, sigmas_snap)
                )
            ip_snap = [
                (
                    ip.related_pin,
                    [
                        (
                            tname,
                            ip.table(tname).axis_roles(),
                            ip.table(tname).index_1,
                            ip.table(tname).values,
                        )
                        for tname in ip.tables()
                    ],
                )
                for ip in pin.internal_power()
            ]
            pins_snap.append(
                (
                    pin.name,
                    pin.direction,
                    pin.function,
                    pin.capacitance,
                    pin.capacitance_farads,
                    arcs_snap,
                    ip_snap,
                )
            )
        cells_snap.append(
            (
                cell.name,
                cell.area,
                cell.attributes(),
                [(lp.value, lp.when) for lp in cell.leakage_powers()],
                pins_snap,
            )
        )
    return {
        "library_name": doc.library_name,
        "units": (
            doc.voltage_unit,
            doc.current_unit,
            doc.time_unit,
            doc.capacitive_load_unit,
            doc.capacitive_load_multiplier,
            doc.energy_unit_joules(),
        ),
        "templates": doc.templates(),
        "attributes": doc.attributes(),
        "operating_conditions": doc.operating_conditions(),
        "bus_types": doc.bus_types(),
        "cells": cells_snap,
    }


def test_liberty_tools_exports_thread_controls() -> None:
    default = lt.get_threads()
    assert default == _native.get_threads()
    lt.set_threads(2)
    assert lt.get_threads() == 2
    assert _native.get_threads() == 2
    lt.set_threads(None)
    assert lt.get_threads() == default


@pytest.mark.parametrize("compressed", [False, True])
@pytest.mark.parametrize("skip_tables", [False, True])
@pytest.mark.parametrize(
    "cells_filter",
    [None, ["EMPTY_CELL", "CELL_0003", "CELL_0111", "CELL_0199"]],
)
def test_parallel_and_single_threaded_parse_match(
    tmp_path: Path,
    compressed: bool,
    skip_tables: bool,
    cells_filter: list[str] | None,
) -> None:
    text = _generate_library(200)
    if compressed:
        path = tmp_path / "lib.lib.gz"
        with gzip.open(path, "wt", encoding="utf-8") as fh:
            fh.write(text)
    else:
        path = tmp_path / "lib.lib"
        path.write_text(text, encoding="utf-8")

    lt.set_threads(1)
    seq = lt.parse_file(path, cells=cells_filter, skip_tables=skip_tables)

    lt.set_threads(4)
    par = lt.parse_file(path, cells=cells_filter, skip_tables=skip_tables)

    assert _snapshot(seq) == _snapshot(par)
    assert seq.timing_tables() == par.timing_tables()
    assert seq.internal_power_tables() == par.internal_power_tables()

    # Surgical writer works identically on documents parsed in parallel.
    target = "CELL_0003"
    seq.cell(target).set_attribute("area", "99.5")
    par.cell(target).set_attribute("area", "99.5")
    seq.cell(target).pin("A").set_attribute("capacitance", "3.25")
    par.cell(target).pin("A").set_attribute("capacitance", "3.25")
    assert seq.to_string() == par.to_string()

    out_seq = tmp_path / "out_seq.lib"
    out_par = tmp_path / "out_par.lib"
    seq.write(out_seq)
    par.write(out_par)
    assert out_seq.read_text(encoding="utf-8") == out_par.read_text(encoding="utf-8")


@pytest.fixture(scope="module", params=[".lib", ".lib.gz"])
def regex_library(tmp_path_factory: pytest.TempPathFactory, request: pytest.FixtureRequest) -> Path:
    text = _generate_library(6000).removesuffix("}\n") + (
        '  scaled_cell ("CELL_0003", typ) { area : 2.5; }\n'
        '  scaled_cell ("CELL_0004", typ) { area : 3.5; }\n'
        "}\n"
    )
    # Unselected bodies should be skipped without parsing their contents.
    text = text.replace("area : 1.000;", "area 1.000;", 1)
    path = tmp_path_factory.mktemp("regex_library") / f"library{request.param}"
    data = text.encode()
    assert len(data) > 4 * 1024 * 1024
    if request.param == ".lib.gz":
        data = gzip.compress(data, compresslevel=1)
        assert len(data) >= 128 * 1024
    path.write_bytes(data)
    return path


@pytest.mark.parametrize("thread_limit", [1, 4])
@pytest.mark.parametrize("skip_tables", [False, True])
def test_cell_regex_matches_equivalent_whitelist(
    regex_library: Path, thread_limit: int, skip_tables: bool
) -> None:
    lt.set_threads(thread_limit)
    expected = lt.parse_file(
        regex_library, cells=["CELL_0003", "CELL_5111"], skip_tables=skip_tables
    )
    updates: list[tuple[int, int]] = []

    def progress(done: int, total: int) -> None:
        updates.append((done, total))

    actual = lt.parse_file(
        regex_library, cell_regex=r"(?:0{3}3|51{3})$", skip_tables=skip_tables, progress=progress
    )
    assert _snapshot(actual) == _snapshot(expected)
    assert actual.to_string() == expected.to_string()
    assert actual.scaled_cells() == [("typ", "CELL_0003")]
    assert actual.scaled_cell("CELL_0003", "typ").area == 2.5
    total = updates[0][1]
    assert total > 0
    assert updates[0] == (0, total)
    assert updates[-1] == (total, total)


def test_cell_regex_matching_nothing_keeps_library_metadata(regex_library: Path) -> None:
    lt.set_threads(4)
    expected = lt.parse_file(regex_library, cells=[])
    actual = lt.parse_file(regex_library, cell_regex=r"^NOT_A_CELL$")
    assert actual.cells() == []
    assert actual.scaled_cells() == []
    assert _snapshot(actual) == _snapshot(expected)
    assert actual.get("delay_model") == "table_lookup"
    assert actual.time_unit == "1ps"
    assert actual.templates()


def test_invalid_cell_regex_is_rejected_before_opening_file(tmp_path: Path) -> None:
    pattern = "BAD_GROUP("
    with pytest.raises(ValueError, match=r"BAD_GROUP\("):
        lt.parse_file(tmp_path / "missing.lib", cell_regex=pattern)


def test_cells_and_cell_regex_are_mutually_exclusive(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match=r"cells.*cell_regex"):
        lt.parse_file(tmp_path / "missing.lib", cells=[], cell_regex="BUF")


@pytest.mark.parametrize(
    ("pattern", "expected"),
    [
        (r"^BUFX(?!1)(\d+)$", ["BUFX1", "BUFX2"]),
        (r"^BUF(?=X)X(\d+)$", ["BUFX1", "BUFX2"]),
        (r"(?<=BUF)X(\d+)$", ["BUFX1", "BUFX2"]),
        (r"(?<!OTHER)^BUFX(\d+)$", ["BUFX1", "BUFX2"]),
    ],
)
def test_lookaround_cell_regex_widens_with_warning(
    tmp_path: Path, pattern: str, expected: list[str]
) -> None:
    path = tmp_path / "lookaround.lib"
    path.write_text(
        "library (lookaround) {\n"
        "  cell (BUFX1) {}\n"
        "  cell (BUFX2) {}\n"
        "  cell (OTHER) {}\n"
        "}\n",
        encoding="utf-8",
    )
    with pytest.warns(UserWarning, match=r"look-around.*widened"):
        doc = lt.parse_file(path, cell_regex=pattern)
    assert doc.cells() == expected


def test_lookaround_only_cell_regex_widens_to_match_all(tmp_path: Path) -> None:
    path = tmp_path / "lookaround_only.lib"
    path.write_text(
        "library (l) { cell (A) {} cell (B) {} }\n",
        encoding="utf-8",
    )
    with pytest.warns(UserWarning, match=r"look-around.*widened"):
        doc = lt.parse_file(path, cell_regex=r"(?=A)")
    assert doc.cells() == ["A", "B"]


def test_portable_cell_regex_does_not_warn(tmp_path: Path) -> None:
    path = tmp_path / "portable.lib"
    path.write_text(
        "library (portable) { cell (BUFX1) {} cell (OTHER) {} }\n",
        encoding="utf-8",
    )
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        doc = lt.parse_file(path, cell_regex=r"^BUFX(\d+)$")
    assert doc.cells() == ["BUFX1"]


def test_invalid_lookaround_cell_regex_is_rejected_before_opening_file(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match=r"invalid cell_regex"):
        lt.parse_file(tmp_path / "missing.lib", cell_regex=r"(?=x)(")


def test_cells_and_lookaround_regex_reject_without_warning(tmp_path: Path) -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        with pytest.raises(ValueError, match=r"cells.*cell_regex"):
            lt.parse_file(tmp_path / "missing.lib", cells=[], cell_regex=r"(?=x)")


@pytest.mark.parametrize("compressed", [False, True])
def test_max_memory_bytes_allows_parse_when_budget_is_sufficient(
    tmp_path: Path, compressed: bool
) -> None:
    path = tmp_path / ("limit.lib.gz" if compressed else "limit.lib")
    data = _generate_library(200).encode("utf-8")
    if compressed:
        data = gzip.compress(data, compresslevel=1)
    path.write_bytes(data)
    updates: list[tuple[int, int]] = []
    doc = lt.parse_file(
        path,
        max_memory_bytes=8 * 1024**3,
        progress=lambda done, total: updates.append((done, total)),
    )
    assert "CELL_0199" in doc.cells()
    assert doc.cell("CELL_0199").area is not None
    assert updates[0][0] == 0
    assert updates[-1][0] == updates[-1][1] > 0


@pytest.mark.parametrize("use_progress", [False, True])
def test_max_memory_bytes_raises_memory_error(
    regex_library: Path, use_progress: bool
) -> None:
    progress = (lambda _done, _total: None) if use_progress else None
    with pytest.raises(MemoryError, match=r"memory limit"):
        lt.parse_file(regex_library, max_memory_bytes=1, progress=progress)


def test_max_memory_bytes_rejects_large_input_before_allocating(tmp_path: Path) -> None:
    path = tmp_path / "huge.lib"
    with path.open("wb") as handle:
        handle.truncate(2 * 1024**3)
    with pytest.raises(MemoryError, match=r"memory limit"):
        lt.parse_file(path, max_memory_bytes=512 * 1024**2)


def test_release_memory_is_exported_and_reports_a_bool() -> None:
    assert lt.release_memory is _native.release_memory
    assert isinstance(lt.release_memory(), bool)


@pytest.mark.parametrize("compressed", [False, True])
def test_dropping_a_large_document_keeps_live_cell_handles_intact(
    tmp_path: Path, compressed: bool
) -> None:
    # 6000 cells is ~4.9 MB of text: over the 4 MiB trim threshold, so the
    # parse trims when it ends and the drop runs the release path.
    text = _generate_library(6000)
    path = tmp_path / ("big.lib.gz" if compressed else "big.lib")
    if compressed:
        path.write_bytes(gzip.compress(text.encode(), compresslevel=1))
    else:
        path.write_text(text, encoding="utf-8")
    doc = lt.parse_file(path)
    cell = doc.cell("CELL_0123")
    area = cell.area
    clone_names = doc.cells()
    del doc
    gc.collect()
    assert cell.area == area  # the handle outlives the document's own views
    assert "CELL_5999" in clone_names
    again = lt.parse_file(path)
    assert again.cells() == clone_names


@pytest.mark.parametrize("value", [0, -1])
def test_max_memory_bytes_must_be_positive(tmp_path: Path, value: int) -> None:
    with pytest.raises(ValueError, match=r"max_memory_bytes"):
        lt.parse_file(tmp_path / "missing.lib", max_memory_bytes=value)


@pytest.mark.parametrize("compressed", [False, True])
@pytest.mark.parametrize("thread_limit", [1, 4])
@pytest.mark.parametrize("filtered", [False, True])
@pytest.mark.parametrize("skip_tables", [False, True])
def test_parse_progress_matches_regular_parse(
    tmp_path: Path, compressed: bool, thread_limit: int, filtered: bool, skip_tables: bool
) -> None:
    text = _generate_library(6000 if compressed and thread_limit > 1 else 200)
    if compressed:
        path = tmp_path / "progress.lib.gz"
        path.write_bytes(gzip.compress(text.encode()))
    else:
        path = tmp_path / "progress.lib"
        path.write_text(text, encoding="utf-8")
    lt.set_threads(thread_limit)
    cells = ["EMPTY_CELL", "CELL_0003"] if filtered else None
    expected = lt.parse_file(path, cells=cells, skip_tables=skip_tables)
    updates: list[tuple[int, int]] = []

    def progress(done: int, total: int) -> None:
        updates.append((done, total))

    actual = lt.parse_file(path, cells=cells, skip_tables=skip_tables, progress=progress)
    total = updates[0][1]
    assert total > 0
    assert updates[0] == (0, total)
    assert updates[-1] == (total, total)
    assert all(type(done) is int and type(size) is int for done, size in updates)
    assert all(0 <= done <= total and size == total for done, size in updates)
    assert all(a[0] < b[0] for a, b in zip(updates, updates[1:]))
    assert _snapshot(actual) == _snapshot(expected)
    assert actual.to_string() == expected.to_string()


def test_progress_throttle_on_large_library(tmp_path: Path) -> None:
    path = tmp_path / "large.lib"
    path.write_text(_generate_library(30_000), encoding="utf-8")
    lt.set_threads(1)
    updates: list[tuple[int, int, float]] = []
    caller = get_ident()

    def progress(done: int, total: int) -> None:
        assert get_ident() == caller
        updates.append((done, total, monotonic()))

    lt.parse_file(path, progress=progress)
    assert 2 < len(updates) <= 101
    for (previous, _, prev_time), (done, total, now) in zip(updates, updates[1:-1]):
        assert (done - previous) * 100 >= total
        assert now - prev_time >= 0.045


@pytest.mark.parametrize("thread_limit", [1, 4])
def test_progress_exception_aborts_active_gzip_parse(tmp_path: Path, thread_limit: int) -> None:
    path = tmp_path / "cancel.lib.gz"
    path.write_bytes(gzip.compress(_generate_library(30_000).encode(), compresslevel=1))
    lt.set_threads(thread_limit)

    class Cancelled(Exception):
        pass

    error = Cancelled("cancelled by the caller")
    updates: list[tuple[int, int]] = []

    def cancel(done: int, total: int) -> None:
        updates.append((done, total))
        if done:
            raise error

    callback_ref = weakref.ref(cancel)
    with pytest.raises(Cancelled) as exc:
        lt.parse_file(path, progress=cancel)
    assert exc.value is error
    assert len(updates) == 2
    assert 0 < updates[-1][0] < updates[-1][1]

    # Drop traceback frames and ensure the native call retained no callback.
    error.__traceback__ = None
    del exc, cancel
    gc.collect()
    assert callback_ref() is None
    assert lt.parse_file(path, cells=["CELL_0003"]).cells() == ["CELL_0003"]


@pytest.mark.parametrize("thread_limit", [1, 4])
def test_progress_handles_concatenated_gzip_members(tmp_path: Path, thread_limit: int) -> None:
    text = _generate_library(300).encode()
    midpoint = len(text) // 2
    path = tmp_path / "multi.lib.gz"
    path.write_bytes(gzip.compress(text[:midpoint]) + gzip.compress(text[midpoint:]))
    lt.set_threads(thread_limit)
    doc = lt.parse_file(path, progress=lambda _done, _total: None)
    assert len(doc.cells()) == 301
    assert doc.to_string().encode() == text


def test_parallel_parse_error_parity(tmp_path: Path) -> None:
    base = _generate_library(160)
    cases = [
        base.replace("cell (CELL_0080)", "}\n  cell (CELL_0080)", 1),
        base.replace("area : 21.000;", "area 21.000;", 1),
        base.replace('related_pin : "A";', 'related_pin : "A;', 1),
    ]
    for idx, content in enumerate(cases):
        path = tmp_path / f"bad_{idx}.lib"
        path.write_text(content, encoding="utf-8")

        lt.set_threads(1)
        with pytest.raises(ValueError) as seq_exc:
            lt.parse_file(path)

        lt.set_threads(4)
        with pytest.raises(ValueError) as par_exc:
            lt.parse_file(path)

        assert str(seq_exc.value) == str(par_exc.value)


@pytest.mark.parametrize("thread_limit", [1, 4, None])
def test_concurrent_multi_file_parse_from_python_threads(
    tmp_path: Path,
    thread_limit: int | None,
) -> None:
    paths: list[Path] = []
    expected: dict[str, dict[str, Any]] = {}

    lt.set_threads(1)
    for i in range(6):
        name = f"multi_lib_{i}"
        text = _generate_library(140 + i * 5, lib_name=name)
        if i % 2 == 0:
            path = tmp_path / f"{name}.lib"
            path.write_text(text, encoding="utf-8")
        else:
            path = tmp_path / f"{name}.lib.gz"
            with gzip.open(path, "wt", encoding="utf-8") as fh:
                fh.write(text)
        paths.append(path)
        expected[name] = _snapshot(lt.parse_file(path))

    lt.set_threads(thread_limit)
    with ThreadPoolExecutor(max_workers=len(paths)) as executor:
        docs = list(executor.map(lt.parse_file, paths))

    assert len(docs) == len(paths)
    for doc in docs:
        assert _snapshot(doc) == expected[doc.library_name]
