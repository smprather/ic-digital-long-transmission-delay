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
    for topic in ("logs", "results", "config", "studies", "agents",
                  "calibration"):
        assert topic in out


def test_install_skills_list_writes_nothing(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert main(["install-skills", "--list"]) == 0
    assert "longhaul-debugging" in capsys.readouterr().out
    assert not (tmp_path / "longhaul").exists()
    assert not (tmp_path / ".agents").exists()


def test_install_skills_cli_roundtrip(tmp_path, capsys):
    assert main(["install-skills", str(tmp_path)]) == 0
    skill = tmp_path / ".agents/skills/longhaul-debugging/SKILL.md"
    assert skill.is_file()
    capsys.readouterr()
    skill.write_text("user edits\n")
    assert main(["install-skills", str(tmp_path)]) == 1
    assert "--force" in capsys.readouterr().err
    assert main(["install-skills", str(tmp_path), "--force"]) == 0


def test_solve_help_epilog_states_contract(capsys):
    with pytest.raises(SystemExit) as exited:
        main(["solve", "--help"])
    assert exited.value.code == 0
    out = capsys.readouterr().out
    assert "exit" in out.lower() and "log:" in out


def test_every_cli_flag_is_documented_in_the_readme():
    """The README's CLI section is the user-facing reference: a flag argparse
    accepts but the README never names is undocumented. See AGENTS.md."""
    import argparse
    from pathlib import Path

    from longhaul.cli import _parser

    readme = (Path(__file__).parents[1] / "README.md").read_text()
    sub = next(a for a in _parser()._actions if isinstance(a, argparse._SubParsersAction))
    missing = [f"{name} {option}" for name, command in sub.choices.items()
               for action in command._actions for option in action.option_strings
               if option.startswith("--") and option != "--help" and option not in readme]
    assert not missing, f"README.md does not mention: {missing}"


def test_solve_accurate_is_in_its_epilog_and_results_topic(capsys):
    from longhaul.help_text import COMMAND_EPILOGS, TOPICS

    assert "--accurate" in COMMAND_EPILOGS["solve"]
    assert "solve --accurate --json" in TOPICS["results"]
