"""memory="low": streamed parses match the in-memory parse exactly (#55)."""

from __future__ import annotations

import gzip
from pathlib import Path
from typing import Any

import pytest

import liberty_tools as lt
from tests.test_parallel_liberty import _generate_library, _snapshot

ASAP7 = Path("/tmp/open-eda-liberty-memory/asap7/asap7sc7p5t_AO_RVT_FF_ccs_211120.lib.gz")

# Library-level items the scanner must keep, and text that must not confuse
# it: braces in strings and comments, '#' inside a bare word, a scaled cell,
# and a template declared after the cells that use it.
TRICKY = """library (tricky) {
  time_unit : "1ns";
  /* a } brace { in a comment */
  // cell (NOT_A_CELL) {
  comment : "a } brace { in a string";
  cell (INV_X1) {
    area : 1.5; # trailing } comment
    pin (A) { direction : input; capacitance : 0.002; }
    pin (Y) {
      direction : output; function : "!A";
      timing () {
        related_pin : "A";
        cell_rise (late_t) { index_1 ("0.1, 0.2"); values ("1, 2"); }
      }
    }
  }
  cell ("BUF_X2") {
    area : 2.5; user_word : a#b;
    pin (A) { direction : input; }
  }
  cell (DROP_ME) { area : 9; pin (Z) { function : "}"; } }
  scaled_cell (INV_X1, slow_oc) { area : 1.7; }
  lu_table_template (late_t) { variable_1 : input_net_transition; index_1 ("0.1, 0.2"); }
}
"""


def _write(tmp_path: Path, name: str, text: str, compressed: bool) -> Path:
    path = tmp_path / (name + (".lib.gz" if compressed else ".lib"))
    data = text.encode()
    path.write_bytes(gzip.compress(data, compresslevel=1) if compressed else data)
    return path


def _same(path: Path, **kwargs: Any) -> tuple[lt.LibertyDocument, lt.LibertyDocument]:
    fast = lt.parse_file(path, **kwargs)
    low = lt.parse_file(path, memory="low", **kwargs)
    assert _snapshot(low) == _snapshot(fast)
    assert low.digest == fast.digest
    assert low.scaled_cells() == fast.scaled_cells()
    return fast, low


@pytest.mark.parametrize("compressed", [False, True])
@pytest.mark.parametrize(
    "select",
    [{}, {"cells": ["INV_X1", "BUF_X2"]}, {"cell_regex": r"^INV"}, {"cells": []}],
)
def test_low_memory_matches_fast_on_tricky_text(
    tmp_path: Path, compressed: bool, select: dict[str, Any]
) -> None:
    path = _write(tmp_path, "tricky", TRICKY, compressed)
    _same(path, **select)


@pytest.mark.parametrize("compressed", [False, True])
def test_low_memory_writes_the_same_edited_source(tmp_path: Path, compressed: bool) -> None:
    path = _write(tmp_path, "tricky", TRICKY, compressed)
    fast, low = _same(path, cells=["BUF_X2"])
    for doc in (fast, low):
        doc.cell("BUF_X2").set_attribute("area", 3.25)
    assert low.to_string() == fast.to_string()
    assert "area : 3.25;" in low.to_string()
    assert "cell (DROP_ME)" in low.to_string()  # the writer keeps every byte


@pytest.mark.parametrize("compressed", [False, True])
def test_low_memory_matches_fast_across_window_boundaries(
    tmp_path: Path, compressed: bool
) -> None:
    # ~80 MB of text: more than one 64 MiB window, so a cell straddles one.
    text = _generate_library(100_000)
    assert len(text) > 64 * 1024 * 1024
    path = _write(tmp_path, "big", text, compressed)
    _same(path, cell_regex=r"^CELL_(0001|5000|99999)$", skip_tables=True)


def test_low_memory_reports_errors_at_source_lines(tmp_path: Path) -> None:
    text = TRICKY.replace("pin (A) { direction : input; }", "pin (A) { direction input; }")
    path = _write(tmp_path, "bad", text, False)
    with pytest.raises(Exception) as fast_error:
        lt.parse_file(path, cells=["BUF_X2"])
    with pytest.raises(Exception) as low_error:
        lt.parse_file(path, cells=["BUF_X2"], memory="low")
    assert str(low_error.value) == str(fast_error.value)


def test_low_memory_reports_an_unterminated_dropped_cell(tmp_path: Path) -> None:
    path = _write(tmp_path, "cut", TRICKY[: TRICKY.index("cell (DROP_ME)") + 20], False)
    with pytest.raises(Exception, match="end of file"):
        lt.parse_file(path, cells=["INV_X1"], memory="low")


def test_auto_streams_when_the_floor_cannot_fit(tmp_path: Path) -> None:
    path = _write(tmp_path, "big", _generate_library(8000), False)  # ~6.5 MB
    floor = lt.input_info(path).floor_bytes
    assert floor is not None
    budget = floor * 2 // 3
    with pytest.raises(MemoryError):
        lt.parse_file(path, cells=["CELL_0001"], max_memory_growth_bytes=budget)
    doc = lt.parse_file(
        path, cells=["CELL_0001"], max_memory_growth_bytes=budget, memory="auto"
    )
    assert doc.cells() == ["CELL_0001"]
    roomy = lt.parse_file(path, cells=["CELL_0001"], memory="auto", max_memory_growth_bytes=1024**3)
    assert roomy.cells() == ["CELL_0001"]
    with pytest.raises(ValueError, match="memory must be"):
        unknown: Any = "tiny"
        lt.parse_file(path, memory=unknown)


@pytest.mark.skipif(not ASAP7.exists(), reason="ASAP7 CCS fixture not present")
def test_low_memory_matches_fast_on_asap7_ccs() -> None:
    _same(ASAP7, cell_regex=r"^AO2", skip_kinds=["ccsn", "output_current"])
