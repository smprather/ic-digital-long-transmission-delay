"""Bundled agent skill: discovery and install into agent skill directories."""

import pytest

from longhaul.skill_install import bundled_skills, install_skills, skill_description


def test_bundled_skills_include_longhaul_debugging():
    skills = bundled_skills()
    names = [p.parent.name for p in skills]
    assert "longhaul-debugging" in names
    debugging = skills[names.index("longhaul-debugging")]
    assert "diagnos" in skill_description(debugging).lower()


def test_install_writes_both_agent_dirs(tmp_path):
    written = install_skills(tmp_path)
    for dest in (tmp_path / ".agents/skills/longhaul-debugging/SKILL.md",
                 tmp_path / ".claude/skills/longhaul-debugging/SKILL.md"):
        assert dest in written and "longhaul-debugging" in dest.read_text()
    assert install_skills(tmp_path) == []          # idempotent


def test_modified_destination_refused_without_force(tmp_path):
    install_skills(tmp_path)
    dest = tmp_path / ".agents/skills/longhaul-debugging/SKILL.md"
    dest.write_text("user edits\n")
    with pytest.raises(FileExistsError):
        install_skills(tmp_path)
    assert dest.read_text() == "user edits\n"      # untouched on refusal
    assert install_skills(tmp_path, force=True)    # overwrites
    assert "longhaul-debugging" in dest.read_text()


def test_dry_run_writes_nothing(tmp_path):
    planned = install_skills(tmp_path, dry_run=True)
    assert planned and not (tmp_path / ".agents").exists()


def test_refusal_leaves_the_other_agent_dir_untouched(tmp_path):
    other = tmp_path / ".claude/skills/longhaul-debugging/SKILL.md"
    other.parent.mkdir(parents=True)
    other.write_text("user edits\n")
    with pytest.raises(FileExistsError):
        install_skills(tmp_path)
    assert not (tmp_path / ".agents").exists()   # nothing written before refusal
    assert other.read_text() == "user edits\n"


def test_skill_dir_as_a_file_is_an_io_error_not_a_refusal(tmp_path):
    blocker = tmp_path / ".agents/skills/longhaul-debugging"
    blocker.parent.mkdir(parents=True)
    blocker.write_text("not a directory\n")
    with pytest.raises(OSError) as excinfo:
        install_skills(tmp_path)
    assert not isinstance(excinfo.value, FileExistsError)  # exit 2, not 1
