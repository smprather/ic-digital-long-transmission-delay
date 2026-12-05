"""One smoke test for the netlist sensitivity study script.

The full matrix is slow and lives outside the suite; this only proves the script
runs end to end and writes both artifacts.
"""

import csv
import sys
from pathlib import Path

import pytest

from conftest import CONFIG

pytestmark = pytest.mark.slow

ROOT = Path(__file__).parents[1]


def test_two_point_matrix_writes_a_csv_and_a_report(tmp_path):
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        import netlist_study
    finally:
        sys.path.pop(0)

    assert netlist_study.main([
        "--config", str(CONFIG), "--out", str(tmp_path), "--points", "2"]) == 0
    rows = list(csv.DictReader((tmp_path / "study.csv").open()))
    assert len(rows) == 2
    assert rows[0]["variant"] == "schematic" and rows[0]["status"] == "met"
    assert rows[0]["ngspice_runs"]
    report = (tmp_path / "study.md").read_text()
    assert "# Netlist sensitivity study" in report
    assert "Does reduction move long-route results?" in report
