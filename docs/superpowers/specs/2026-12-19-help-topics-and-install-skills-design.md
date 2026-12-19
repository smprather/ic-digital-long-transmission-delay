# Help topics and install-skills design

Date: 2026-12-19. Status: approved in conversation (read-only study →
hybrid decision → distribution decision → plan-first approval).

## Problem

An agent using longhaul must learn, outside `--help`: where logs are and
how to read them without dumping megabytes of VERBOSE simulator chatter;
the stdout/stderr and exit-code contract per command; how run directories
and caches behave; how to author `config.toml` and solve/sweep/optimize
study files without a PDK-specific trap list. Today `--help` is flags-only
(`cli.py` `_parser`, no epilogs), `LONGHAUL_LOG` appears only in a
docstring (`logging_setup.py`), and the knowledge lives scattered across
the 2,522-line README and `docs/config-guide.md`, neither of which ships
in the wheel.

## Decision: help-first, one skill, own installer

1. **Per-command epilogs** in `--help`: stdout/stderr contract, exit
   codes, `log:` path, relevant env vars, output files. Short, factual,
   command-scoped.
2. **`longhaul help <topic>`** for cross-command reference, topics
   `logs`, `results`, `config`, `studies`, `agents`. Static text in a
   new `src/longhaul/help_text.py` so it ships in the wheel and is
   testable. `longhaul help` with no topic lists topics.
3. **One skill**, `longhaul-debugging`: the conditional diagnosis
   workflow (symptom → log species → WARNING/INFO grep → structured
   outputs → check/doctor/rerun decision). Reference facts stay in help
   topics; the skill points at them instead of duplicating.
4. **`longhaul install-skills`** distributes the skill: bundled as
   package data under `src/longhaul/skills/longhaul-debugging/SKILL.md`,
   copied to `<target>/.agents/skills/` and `<target>/.claude/skills/`
   (the dirs OpenCode/Codex/Claude Code discover). Advertised in the
   top-level `--help` subcommand list and in the `logs` topic, so an
   agent that reads help at task start can offer the install to its
   user when a diagnosis scenario comes up. `--list` shows bundled
   skills without writing; `--force` permits overwriting a differing
   user copy (default: refuse, mirroring `check --update`'s care);
   `--global` targets `~/` instead of a positional project path.

## Non-goals

- No plugin-marketplace packaging, lockfile, symlink sync, or update
  machinery (the `npx skills` model); longhaul installs offline from
  its own wheel because its users are often airgapped.
- No duplication of README/config-guide content (physics, full schema,
  GUI) into help or the skill.
- No new runtime dependency; frontmatter parsing is a few lines.

## Constraints

- `help` and `install-skills` must exit **without creating a run
  directory** (no `./longhaul` pollution, no `log:` line): handled after
  `parse_args`, before `create_run_paths` in `main()`, like `--help`.
- The CLI import path stays free of Qt/plotting imports
  (`tests/test_packaging.py` pins this).
- Existing `--help` strings asserted by tests (e.g. "sweeps directory")
  must not change.
- Python >= 3.14 repo conventions: 4-space indent, spaces never tabs.

## Success criteria

- `longhaul --help` lists `install-skills` and the `help` topics;
  `longhaul help logs` explains the three log species, levels, and the
  grep-first recipe; each subcommand `--help` states its exit codes.
- `longhaul install-skills <dir>` writes valid skills that OpenCode,
  Claude Code, and Codex discovery finds; re-running is idempotent;
  a modified user copy is refused without `--force`.
- A fresh agent with only the skill diagnoses a failed run from its log
  without reading a whole `cycle.log` or VERBOSE run log (baseline vs
  with-skill comparison, per writing-skills RED/GREEN).
