"""One smoke test for the netlist sensitivity study script.

The full matrix is slow and lives outside the suite; this only proves the script
runs end to end and writes both artifacts.
"""

import csv
from pathlib import Path

import pytest

from conftest import CONFIG

pytestmark = pytest.mark.slow

ROOT = Path(__file__).parents[1]


def test_two_point_matrix_writes_a_csv_and_a_report(tmp_path, monkeypatch):
    # Keep `scripts` importable in the pool children, which re-import this module.
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    import netlist_study

    assert netlist_study.main([
        "--config", str(CONFIG), "--out", str(tmp_path), "--points", "2",
        "--jobs", "1"]) == 0
    rows = list(csv.DictReader((tmp_path / "study.csv").open()))
    assert len(rows) == 2
    assert rows[0]["variant"] == "schematic" and rows[0]["status"] == "met"
    assert rows[0]["ngspice_runs"]
    report = (tmp_path / "study.md").read_text()
    assert "# Netlist sensitivity study" in report
    assert "Does reduction move long-route results?" in report
