"""Bundled agent skills: discovery and installation into agent directories.

Skills live under ``longhaul/skills/<name>/SKILL.md`` as package data, so
they ship in the wheel and install offline. Installation copies (never
symlinks) into ``<target>/.agents/skills/`` (OpenCode/Codex discovery) and
``<target>/.claude/skills/`` (Claude Code discovery). A destination the
user has modified is refused unless ``force`` — the same care as
``check --update``.
"""

import shutil
from pathlib import Path

SKILL_ROOT = Path(__file__).parent / "skills"
AGENT_DIRS = (".agents/skills", ".claude/skills")


def bundled_skills() -> list[Path]:
    """Every bundled skill's SKILL.md path, sorted by skill name."""
    if not SKILL_ROOT.is_dir():
        return []
    return sorted(
        (d / "SKILL.md" for d in SKILL_ROOT.iterdir()
         if d.is_dir() and (d / "SKILL.md").is_file()),
        key=lambda p: p.parent.name)


def skill_description(skill_md: Path) -> str:
    """The frontmatter `description:` line of a SKILL.md, or "" if absent."""
    lines = skill_md.read_text(encoding="utf-8").splitlines()
    if not lines or lines[0].strip() != "---":
        return ""
    for line in lines[1:]:
        if line.strip() == "---":
            break
        if line.startswith("description:"):
            return line.split(":", 1)[1].strip().strip("'\"")
    return ""


def install_skills(target: Path, *, force: bool = False,
                   dry_run: bool = False) -> list[Path]:
    """Copy every bundled skill into `<target>/.agents/skills/` and
    `<target>/.claude/skills/`.

    Returns the paths written (or, with `dry_run`, that would be written).
    Destinations already holding identical content are skipped. A differing
    destination raises FileExistsError naming it, unless `force`.
    """
    target = Path(target)
    written: list[Path] = []
    for skill_md in bundled_skills():
        content = skill_md.read_bytes()
        for agent_dir in AGENT_DIRS:
            dest = target / agent_dir / skill_md.parent.name / "SKILL.md"
            if dest.is_file() and dest.read_bytes() == content:
                continue
            if dest.is_file() and not force:
                raise FileExistsError(
                    f"{dest} exists with different content "
                    f"(re-run with --force to overwrite)")
            written.append(dest)
            if not dry_run:
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(skill_md, dest)
    return written
