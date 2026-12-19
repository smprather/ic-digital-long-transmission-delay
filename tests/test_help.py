"""Topic help and command epilogs: facts an agent needs before running."""

import pytest

from longhaul.cli import main


def test_help_logs_topic_and_no_run_dir(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert main(["help", "logs"]) == 0
    out = capsys.readouterr().out
    assert "VERBOSE" in out and "cycle.log" in out and "WARNING" in out
    assert not (tmp_path / "longhaul").exists()


def test_help_without_topic_lists_topics(capsys):
    assert main(["help"]) == 0
    out = capsys.readouterr().out
    for topic in ("logs", "results", "config", "studies", "agents"):
        assert topic in out


def test_solve_help_epilog_states_contract(capsys):
    with pytest.raises(SystemExit) as exited:
        main(["solve", "--help"])
    assert exited.value.code == 0
    out = capsys.readouterr().out
    assert "exit" in out.lower() and "log:" in out
