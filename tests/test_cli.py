import json

import pytest

from conftest import CONFIG
from longhaul import outputs
from longhaul.cli import main


@pytest.mark.slow
def test_check_lists_catalog(capsys):
    assert main(["check", "--config", str(CONFIG)]) == 0
    out = capsys.readouterr().out
    assert "PVT: SS 1.08 V 125.0 C" in out and "std buf 4 sg13cmos5l_buf_4" in out and "TopMetal1" in out


def test_unknown_set_key(capsys):
    assert main(["solve", "--config", str(CONFIG), "--set", "bogus=1"]) == 2
    assert "length_um" in capsys.readouterr().err


def test_bad_set_value_exits_2(capsys):
    assert main(["solve", "--config", str(CONFIG), "--set", "length_um=abc"]) == 2
    assert "length_um" in capsys.readouterr().err
    assert main(["solve", "--config", str(CONFIG), "--set", "end_load=maybe"]) == 2


@pytest.mark.parametrize("value", ["0", "-0.5", "nan", "inf"])
def test_bad_max_tran_exits_2_before_loading_tools(capsys, monkeypatch, value):
    monkeypatch.setenv("PATH", "/nonexistent")
    assert main(["solve", "--config", str(CONFIG), "--max-tran-ns", value]) == 2
    assert "--max-tran-ns" in capsys.readouterr().err


@pytest.mark.slow
def test_bad_route_value_exits_2(capsys):
    assert main(["solve", "--config", str(CONFIG), "--set", "length_um=-5"]) == 2
    assert capsys.readouterr().err.startswith("error:")


@pytest.mark.slow
def test_solve_json(capsys):
    assert main(["solve", "--config", str(CONFIG), "--set", "length_um=2000", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "met"


@pytest.mark.slow
def test_summary_has_the_headline_metrics(capsys):
    assert main(["solve", "--config", str(CONFIG), "--set", "length_um=2000"]) == 0
    out = capsys.readouterr().out
    for label in ("Rise delay", "Worst delay", "Worst transition", "Stages",
                  "Energy per cycle", "Energy vs ideal"):
        assert label in out


@pytest.mark.slow
def test_json_carries_every_registry_name(capsys):
    assert main(["solve", "--config", str(CONFIG), "--set", "length_um=2000", "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert set(outputs.names()) <= set(doc)
