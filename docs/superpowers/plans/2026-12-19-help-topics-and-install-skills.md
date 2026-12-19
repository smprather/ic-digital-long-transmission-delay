# Help Topics and Install-Skills Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Agents (and humans) can learn longhaul's operational facts from `--help` alone, and can install a bundled `longhaul-debugging` skill that teaches the run-diagnosis workflow.

**Architecture:** Static help text lives in a new `src/longhaul/help_text.py` (command epilogs + cross-command topics), wired into the existing argparse parser in `cli.py`; `help` and `install-skills` return early in `main()` before run-directory creation. The skill ships as package data under `src/longhaul/skills/` and is copied by a small `skill_install.py` module with no new dependencies. No behavior of existing commands changes.

**Tech Stack:** Python 3.14+, argparse (stdlib), pytest. No new packages.

**Spec:** `docs/superpowers/specs/2026-12-19-help-topics-and-install-skills-design.md`

## Global Constraints

- Python >= 3.14; 4-space indent, spaces never tabs; no new dependency.
- `help` / `install-skills` create **no run directory** and print no `log:` line (early return in `main()` after `parse_args`, before `create_run_paths`).
- CLI import path stays Qt/plotting-free (`tests/test_packaging.py::test_cli_and_solve_stay_free_of_qt_and_plotting_imports` must still pass).
- Existing help strings asserted in tests ("sweeps directory", "optimizations directory") unchanged.
- Commit only the files listed per task; never commit user scratch (`solve.toml`, `sweep.toml`, `optimize.toml`, root `*.html`/`*.svg`, `.commandcode/`).
- Exit codes: `help` success 0 (argparse rejects a bad topic with 2); `install-skills` success 0, refused overwrite 1, I/O error 2.

## Review Focus

- An agent runs `longhaul help logs` from a read-only or clean directory: expects text and **no** `./longhaul` created (most likely silent breakage — returning through the normal handler path creates a run dir).
- `longhaul solve --help` output grows epilog text: existing tests/users grep substrings, so additions only, no rewording of current flag help.
- `install-skills` into an existing project whose `.agents/skills/longhaul-debugging/SKILL.md` the user edited: expects refusal naming the path and `--force`, never a silent overwrite or traceback.
- Re-running `install-skills` unchanged: expects idempotent success, no duplicate or rewritten files.
- A wheel built from a clean checkout: expects `longhaul/skills/longhaul-debugging/SKILL.md` inside it (hatch `packages = ["src/longhaul"]` should include it; Task 4 verifies rather than assumes).

## File Structure

- Create `src/longhaul/help_text.py` — `TOPICS: dict[str, str]`, `COMMAND_EPILOGS: dict[str, str]`; the only home of new help prose.
- Modify `src/longhaul/cli.py` — `_parser()` gets epilogs + `help` subparser (Task 1) and `install-skills` subparser (Task 3); `main()` early-returns for both before run creation.
- Create `src/longhaul/skills/longhaul-debugging/SKILL.md` — the one skill (Task 2).
- Create `src/longhaul/skill_install.py` — bundled-skill discovery + install logic, CLI-free (Task 2).
- Create `tests/test_help.py`, `tests/test_skill_install.py` — new focused tests.
- Modify `tests/test_packaging.py` — bundled skill ships (Task 4).
- Modify `README.md`, `AGENTS.md` — two-line pointers only (Task 4).

---

### Task 1: Help text module, command epilogs, `help` topics

**Files:**
- Create: `src/longhaul/help_text.py`
- Modify: `src/longhaul/cli.py` (`_parser()` at line 816; `main()` at line 915)
- Test: `tests/test_help.py`

**Interfaces:**
- Consumes: nothing.
- Produces: `TOPICS` with keys `logs`, `results`, `config`, `studies`, `agents`; `COMMAND_EPILOGS` with keys `check`, `solve`, `calibrate`, `doctor`, `sweep`, `optimize`, `gui`, `demo` (Task 3 adds `install-skills`). `main(["help", topic]) -> int` and `main(["help"]) -> int` print to stdout, return 0, create no run directory.

- [ ] **Step 1: Write the failing test**

```python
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
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv/bin/pytest -q tests/test_help.py`
Expected: FAIL — `main(["help", ...])` is an argparse error (exit 2 / no such subcommand), epilog substrings absent.

- [ ] **Step 3: Implement `help_text.py` and wire `cli.py`**

`help_text.py` holds the prose (this is the exact copy the spec pins; keep each epilog ≤ ~12 lines, each topic ≤ ~40 lines):

- `COMMAND_EPILOGS`: per command — stdout vs stderr (noting `--json` ⇒ stdout is pure JSON, summary + `log:` on stderr), exit codes (0 success/`met|cannot_meet`, 1 failed simulation or ConfigError, 2 bad input/RouteError/PlanError/OSError/argparse, 130 cancelled), the `log:` line pointing at `<run>/logs/<command>.log`, and `--root` default `$LONGHAUL_ROOT or ./longhaul` with fresh-cache-per-invocation. `doctor` epilog: `ok`/`warn`/`FAIL` lines, `--local` skips the farm probe. `check` epilog: the only command that writes the config (`--update`, `.bak` backup).
- `TOPICS["logs"]`: format `HH:MM:SS LEVEL longhaul.<module>: msg`; file always VERBOSE, console WARNING unless `$LONGHAUL_LOG=INFO|DEBUG|VERBOSE`; three log species (run log, study `sweep.log`/`optimize.log`, simulator `cycle.log`/Magic/LPE logs — never read a whole `cycle.log`); grep-first recipe (`WARNING`, then INFO narrative like `N=… worst … pass/over`, `done:`, `wave …`); first line of a run log carries `argv=`/run_id/root.
- `TOPICS["results"]`: prefer `--json` SI keys, `cache/probes.jsonl`, `cache/solves.jsonl`, per-probe `result.json`/`key.json`, `points.csv`, `candidates.csv`, `best.json` over parsing text summaries (auto-scaled units).
- `TOPICS["config"]`: paths resolve against the config file's directory; start from `configs/sg13cmos5l_slow.toml`; `check` (fast, no sim) then `doctor --local`; pointer to `docs/config-guide.md` in the repo. One-line traps only (full table stays in the guide).
- `TOPICS["studies"]`: `--solve/--sweep/--opt` file shapes live in README headings "Solve file", "Sweeps", "Optimizing a route"; templates `configs/delay-example.optimize.toml`; removed keys `cap_multiplier`/`active` are refused; `--strict` replay.
- `TOPICS["agents"]`: "AI coding agents: `longhaul install-skills` installs the bundled `longhaul-debugging` skill (Task 3); `longhaul help logs` is the diagnosis recipe."

In `cli.py`: construct the parser and every subparser with `formatter_class=argparse.RawDescriptionHelpFormatter` (top-level and via `add_subparsers(parser_class=...)` or per-`add_parser`), pass `description=`/`epilog=COMMAND_EPILOGS[name]` in the existing `sub.add_parser(name, help=help_text)` loop and for `demo`. Add a separate `help` subparser **outside** that loop (no `--config`/`--root`): `topic` positional, `nargs="?"`, `choices=[*TOPICS]`, help `"show topic help (see 'longhaul help <topic>')"`; set no handler. In `main()`, immediately after the `gui` argument checks and before `create_run_paths`: `if args.command == "help": print(TOPICS[args.topic] if args.topic else <topic list>); return 0`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `.venv/bin/pytest -q tests/test_help.py tests/test_cli.py -k "help or cli" -m "not slow"`
Expected: PASS, including existing `test_sweep_and_optimize_help_describe_the_run_defaults`.

- [ ] **Step 5: Commit**

```bash
git add src/longhaul/help_text.py src/longhaul/cli.py tests/test_help.py
git commit -m "cli: command epilogs and 'longhaul help <topic>'"
```

---

### Task 2: The `longhaul-debugging` skill + install logic

**Files:**
- Create: `src/longhaul/skills/longhaul-debugging/SKILL.md`
- Create: `src/longhaul/skill_install.py`
- Create: `tests/fixtures/diagnosis-run/logs/solve.log` (synthetic, ~120 lines: VERBOSE tool noise, one WARNING naming a failed probe, INFO `N=… worst … over` then `done: budget`, final `finish command=solve exit=1` VERBOSE line)
- Test: `tests/test_skill_install.py`

**Interfaces:**
- Consumes: `TOPICS` from Task 1 (the skill references `longhaul help logs`/`results`; it does not duplicate them).
- Produces: `skill_install.bundled_skills() -> list[Path]` (sorted dirs under `Path(__file__).parent / "skills"` containing `SKILL.md`); `skill_install.skill_description(path: Path) -> str` (frontmatter `description:` line, `""` if absent); `skill_install.install_skills(target: Path, *, force: bool = False, dry_run: bool = False) -> list[Path]` — copies each bundled skill to `target/.agents/skills/<name>/SKILL.md` and `target/.claude/skills/<name>/SKILL.md`, returns written (or, dry-run, would-write) paths, raises `FileExistsError` naming the first differing destination when not `force`, identical destinations are skipped (returns only newly written).

- [ ] **Step 1: RED baseline (writing-skills discipline)**

Commit the fixture first (it is test data, no assertions yet). Spawn a fresh `general` subagent with only this prompt: "Using the longhaul run in `tests/fixtures/diagnosis-run/`, explain why the run stopped, what the worst transition was, and what you would do next. Work read-only." Record verbatim: lines/files read, whether it dumped the whole log, whether it found the WARNING. **Expected baseline failure:** reads the log linearly/whole, or misses the WARNING/INFO narrative. Do not write the skill until this is recorded.

- [ ] **Step 2: Write the failing tests**

```python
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
    assert install_skills(tmp_path, force=True)    # overwrites

def test_dry_run_writes_nothing(tmp_path):
    planned = install_skills(tmp_path, dry_run=True)
    assert planned and not (tmp_path / ".agents").exists()
```

- [ ] **Step 3: Run tests to verify they fail**

Run: `.venv/bin/pytest -q tests/test_skill_install.py`
Expected: FAIL — `longhaul.skill_install` does not exist.

- [ ] **Step 4: Write `SKILL.md`, then `skill_install.py`**

`SKILL.md` frontmatter: `name: longhaul-debugging`; `description: Use when a longhaul run fails, hangs, exits non-zero, is cancelled, or its results look wrong — diagnosing a run, reading its logs, choosing check vs doctor, interpreting exit codes, or deciding what to rerun.` Body = ordered recipe, no duplicated reference prose: (1) locate the `log:` line / error's `(log: …)` suffix; (2) `grep -E " WARNING | ERROR "` the run log first, then INFO narrative (`route …`, `starting at N=`, `N=… worst`, `done:`, `wave …`), DEBUG only for per-probe timing, VERBOSE only for a tool failure — and then the simulator log it names, tailed, never whole; (3) prefer structured outputs (`--json`, `probes.jsonl`, `solves.jsonl`, `result.json`/`key.json`, `points.csv`/`candidates.csv`/`best.json`) over parsing text; (4) map exit codes (pointer to `longhaul <cmd> --help` epilogs); (5) config problems → `check` then `doctor --local`; (6) fresh-cache-per-invocation and `--root` expectations; (7) pointer: `longhaul help logs` / `help results` hold the reference this skill sequences. Keep ≤ ~200 lines.

`skill_install.py`: stdlib only (`pathlib`, `shutil`); frontmatter description = first `description:` line inside the leading `---` block. Copy bytes verbatim (no symlink: portable to read-only site-packages and Windows).

- [ ] **Step 5: GREEN re-test**

Run the Step 1 subagent prompt again, now with the skill available to load. Success: agent greps WARNING/INFO first, names the failure and next action from the fixture, does not dump the whole log. Record both runs in the commit message body. Then: `.venv/bin/pytest -q tests/test_skill_install.py` — PASS.

- [ ] **Step 6: Commit**

```bash
git add src/longhaul/skills src/longhaul/skill_install.py tests/test_skill_install.py tests/fixtures/diagnosis-run
git commit -m "skills: bundled longhaul-debugging skill and install logic"
```

---

### Task 3: `install-skills` CLI wiring

**Files:**
- Modify: `src/longhaul/cli.py` (`_parser()` — new subparser after `demo`; `main()` early return beside `help`)
- Modify: `src/longhaul/help_text.py` (add `COMMAND_EPILOGS["install-skills"]`)
- Test: `tests/test_help.py` (append cases)

**Interfaces:**
- Consumes: `skill_install.bundled_skills`, `skill_description`, `install_skills` from Task 2; `COMMAND_EPILOGS` from Task 1.
- Produces: `main(["install-skills", "--list"]) -> int` (prints `name — description` lines, writes nothing, creates no run dir); `main(["install-skills", PATH]) -> int` (default PATH `.`), `--global`, `--force`, `--dry-run`; exit 0 installed/already-current, 1 on refused overwrite (stderr names path + `--force`), 2 on `OSError` (stderr `error: …`, no traceback). Prints each written path, plus the line: `Agents: ask your user before installing; the skill loads in a new session in some harnesses, or read the file directly now.`

- [ ] **Step 1: Write the failing tests**

```python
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
    skill.write_text("user edits\n")
    assert main(["install-skills", str(tmp_path)]) == 1
    assert "--force" in capsys.readouterr().err
    assert main(["install-skills", str(tmp_path), "--force"]) == 0
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `.venv/bin/pytest -q tests/test_help.py -k install_skills`
Expected: FAIL — no `install-skills` subcommand.

- [ ] **Step 3: Implement**

In `_parser()`, after the `demo` parser: `install-skills` subparser (no `--config`/`--root`) with optional positional `path` (`nargs="?"`, default `"."`), `--list`, `--global`, `--force`, `--dry-run`; one-liner help: `"install the bundled AI-agent skill(s) for Claude Code/OpenCode/Codex"`; epilog from `COMMAND_EPILOGS["install-skills"]` (written paths, consent norm, `--force` semantics). In `main()` next to the `help` early return: resolve target (`Path.home()` if `--global` else `Path(args.path)`), handle `--list` (print, return 0), call `install_skills(...)`, print written paths; `FileExistsError` → stderr + return 1; `OSError` → stderr `error: …` + return 2. Also confirm the top-level `--help` subcommand list now shows `install-skills` and `help` (argparse lists subparsers from `help=` strings — no extra work).

- [ ] **Step 4: Run tests**

Run: `.venv/bin/pytest -q tests/test_help.py tests/test_skill_install.py tests/test_cli.py -m "not slow"`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/longhaul/cli.py src/longhaul/help_text.py tests/test_help.py
git commit -m "cli: 'longhaul install-skills' for the bundled agent skill"
```

---

### Task 4: Packaging verification and docs pointers

**Files:**
- Modify: `tests/test_packaging.py` (append test)
- Modify: `README.md` (Commands table row + one paragraph after it)
- Modify: `AGENTS.md` (one bullet under a new short heading, or append to Run Directories)
- Modify (only if verification fails): `pyproject.toml` hatch wheel config

**Interfaces:**
- Consumes: everything above.
- Produces: wheel/sdist carry the skill; README/AGENTS point agents at `longhaul help`, `help logs`, `install-skills`.

- [ ] **Step 1: Write the failing packaging test**

```python
def test_bundled_debugging_skill_ships_in_the_package():
    skill = ROOT / "src/longhaul/skills/longhaul-debugging/SKILL.md"
    assert skill.is_file()
    head = skill.read_text()[:600]
    assert "name: longhaul-debugging" in head and "description:" in head
```

- [ ] **Step 2: Run test; verify wheel contents by building**

Run: `.venv/bin/pytest -q tests/test_packaging.py -k debugging_skill`
Then: `uv build --wheel --out-dir /tmp/opencode/lh-wheel && python3 -c "import zipfile,glob; print([n for n in zipfile.ZipFile(glob.glob('/tmp/opencode/lh-wheel/*.whl')[0]).namelist() if 'SKILL' in n])"`
Expected: test passes; wheel listing contains `longhaul/skills/longhaul-debugging/SKILL.md`. If absent, add a hatch force-include for `src/longhaul/skills` in `pyproject.toml` `[tool.hatch.build.targets.wheel]` and re-run — do not assume.

- [ ] **Step 3: Docs pointers**

README Commands table: add rows for `help` and `install-skills`; two sentences noting agents should start from `longhaul help logs`. `AGENTS.md`: under Run Directories add: diagnosis reference is `longhaul help logs` (not the whole VERBOSE log); the debugging skill installs via `longhaul install-skills` — ask the user first. No other README prose changes.

- [ ] **Step 4: Full fast-tier verification**

Run: `.venv/bin/pytest -q -m "not slow"`
Expected: PASS (fast tier only; no ngspice/Magic slow tests are touched by this change). Also eyeball: `uv run longhaul --help`, `uv run longhaul help logs | head`, `uv run longhaul install-skills --list`.

- [ ] **Step 5: Commit**

```bash
git add tests/test_packaging.py pyproject.toml README.md AGENTS.md
git commit -m "docs(packaging): ship+point at help topics and install-skills"
```

---

## Self-review notes

- Spec coverage: epilogs (T1), topics incl. `agents` (T1, install-skills epilog T3), skill + no-run-dir + offline bundle (T2/T4), consent/`--list`/`--force`/`--global` (T3), packaging (T4). Non-goals respected: no marketplace/lockfile/symlink sync anywhere.
- Type consistency: `install_skills(target, *, force, dry_run) -> list[Path]` and `FileExistsError` refusal are identical in T2 tests, T2 implementation, and T3 CLI mapping.
- Review Focus items map to tests: no-run-dir (T1/T3 chdir assertions), help-string stability (existing test_cli run in T1/T3), overwrite refusal + idempotence (T2), wheel contents (T4 Step 2 build check).
