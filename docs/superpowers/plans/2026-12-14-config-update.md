# Config Auto-Update Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** When a config file lacks options that newer longhaul versions added, write them into the file at their default values. An option, `[config] prompt_before_overwrite` (default false), asks first. When the file is not writable, the GUI shows a modal, and the CLI a warning, saying the run uses the defaults.

**Architecture:**
- A new module, `src/longhaul/config_update.py`, holds an explicit registry of updatable options (dotted key, default, comment).
- It also finds the registry options a file lacks, and inserts them with `tomlkit`, which preserves the rest of the file.
- The CLI and the GUI call it before loading the technology. Because every inserted value is the parser's own default, the run behaves the same whether or not the file was updated.

**Tech Stack:** Python 3, tomllib (reading), tomlkit (format-preserving writing, a new runtime dependency: pure Python, fine for the RHEL 8 wheels), PyQt6, pytest.

**Spec:** the user's requests:
- "add a config option to prompt for overwriting a existing config files. make it false by default."
- "auto-update config files that are missing new options. if the config file is not writable, give user a modal window telling them the situation, including that you're going to use the default value for the run."

My design calls are listed at the end.

## Global Constraints

- Indent with spaces only, never tabs.
- Run Python with `uv run`.
- `uv run ty check` must show no new findings against HEAD.
- **Scope:** only the main config file (the `--config` file and the GUI's config). Sweep, optimize and solve spec files are not touched.
- **Values:** an inserted option always gets the parser's default. Loading the file after an update must give a `Config` equal to loading it before.
- **Keys the registry never adds:** keys inside optional feature tables (`[execution.lsf]`, `[spice.lpe*]`, `[side_routes]`, `[experimental]`, `[variation]`, and the like), and keys with no default (required keys). It never adds a whole optional feature table.
- **Output:** an updated file keeps every existing byte outside the inserted lines (comments, order, spacing).
  - A missing key goes at the end of its table, with its comment line(s) above it.
  - A missing table goes at the end of the file, with a blank line before its header.
- **The write is atomic:** a temporary file in the same directory, then `os.replace`. Before the first write of each update, the original is copied to `<name>.bak`, overwriting an older backup.
- **The test suite must never rewrite repo files.** An autouse conftest fixture turns the update off: it monkeypatches the entry-point hook to a no-op. The update's own tests use copies in `tmp_path`.
- Leave `optimize.toml` and `.commandcode/` alone. Do not commit.

## Review Focus

1. **A config whose directory is read-only but whose file is writable:** the atomic temp file cannot be created. Fall back to writing in place. If even that fails, take the not-writable path. Never crash.
2. **A config with a table defined twice in dotted and header form** (e.g. `measure.ir_drop.x = 1` inside `[measure]`): `tomlkit` must not produce a duplicate table. Test that the result still parses with tomllib and loads.
3. **The GUI reload** (`File > Reload config`) runs the same check, and the modal does not reappear on every reload once the file has been updated.
4. **`prompt_before_overwrite = true` with a non-TTY stdin on the CLI:** no prompt and no write. A one-line warning says the run uses defaults and how to update.
5. **A config that fails validation:** the update never runs on a file that does not load. The existing ConfigError is what the user sees.

---

### Task 1: The registry and the update core

**Files:**
- Create: `src/longhaul/config_update.py`
- Modify: `pyproject.toml` (add `tomlkit`) and `uv.lock` (`uv lock`)
- Test: `tests/test_config_update.py`

**Interfaces:**
- Produces:
```python
@dataclass(frozen=True)
class Option:
    key: str            # dotted, e.g. "execution.abort_on_failure"
    default: object     # a TOML-representable value equal to the parser's default
    comment: str        # one or more lines, without the leading "# "

OPTIONS: tuple[Option, ...]

@dataclass(frozen=True)
class Missing:
    path: Path
    options: tuple[Option, ...]     # the registry options the file lacks, in registry order
    writable: bool

def missing_options(path: Path) -> Missing: ...
def apply_update(path: Path, options: Sequence[Option]) -> None:   # raises OSError when it cannot write
def describe(missing: Missing, *, updated: bool) -> str: ...        # the user-facing text, shared by CLI and GUI
```

**The registry:**
- Build `OPTIONS` by reading `src/longhaul/config.py`: every key with a default that lives outside the excluded feature tables.
- It must include `config.prompt_before_overwrite` (False), `execution.abort_on_failure` (False), and `measure.ir_drop.window_start_pct` and `window_end_pct` (whatever names config.py uses, with their defaults 10 and 75).
- Include the `[solve]` keys `scan_start` and `probe_window`, and the other defaulted keys you find.
- Put the full list in the report, so I can review it.

**`describe`:**
- With `updated=False` on an unwritable file, the text names the file, says it is not writable and was not updated, and lists each missing key with its default as "this run uses `key = value`".
- With `updated=True`, it lists what was added and names the `.bak` backup.

**Tests:**
- `test_every_option_is_a_parser_default`: for each option, a copy of the demo config with that key removed, then updated, loads to a `Config` equal to the unmodified demo config, apart from the path.
- `test_the_demo_config_lacks_no_option`: `missing_options(demo) .options == ()`, so `longhaul demo` never writes into the package.
- `test_an_update_keeps_every_other_byte`: remove two options from a copy of the demo config (one in an existing table, one whose table is gone) and update. The original text is a subsequence of the new text line by line, the comment lines are present, and tomllib parses the result.
- `test_an_update_is_idempotent`: a second update finds nothing missing, and the file is unchanged.
- `test_a_backup_is_kept`: after an update, `<name>.bak` equals the old text.
- `test_a_read_only_file_reports_not_writable`: chmod 0444; `writable` is False, and `apply_update` raises OSError without changing the file.
- `test_a_read_only_directory_falls_back_to_writing_in_place`: Review Focus 1.
- `test_a_dotted_subtable_is_not_duplicated`: Review Focus 2.
- `test_feature_tables_are_never_added`: a config without `[execution.lsf]` gains no `lsf` table.

- [ ] Write the tests, see them fail, implement, see them pass.

### Task 2: Wiring it into the CLI

**Files:** `src/longhaul/cli.py` (in `_load`, before `load_tech`) and `src/longhaul/config.py` (parse `config.prompt_before_overwrite`, a bool defaulting to False, onto `Config`). Tests in `tests/test_cli.py` and `tests/test_config.py`.

**Interfaces:** `update_config_cli(path: Path) -> None`, in `config_update.py`. This is the hook the conftest fixture patches.

**Behaviour:**
- Nothing missing: nothing happens, not even a read beyond the parse.
- Missing and writable, prompt off: update, then print one line on stderr, `updated <path>: added N new option(s) at their defaults (backup <name>.bak)`.
- Prompt on, stdin a TTY: ask `Add N new option(s) to <path> at their defaults? [y/N]`, and update on yes. On no, print the "this run uses" text.
- Prompt on, no TTY: no prompt and no write. Print the "this run uses" text.
- Not writable: print the `describe(..., updated=False)` text on stderr, then carry on with the run.
- `longhaul check` reports the missing options and never writes.

**Tests:** one per bullet. Use `monkeypatch` for `sys.stdin.isatty` and `input`. Undo the autouse no-op in these tests only.

- [ ] Write the tests, see them fail, implement, see them pass.

### Task 3: Wiring it into the GUI

**Files:** `src/longhaul/gui/session.py` and/or `main_window.py`, wherever the config is opened and reloaded. Tests in `tests/test_gui*.py`.

**Behaviour:**
- The check runs on the GUI thread before the technology load starts: it is a TOML parse, and fast.
- **Not writable:** a modal `QMessageBox.warning` titled "Config not updated", with the `describe(..., updated=False)` text. The load then continues with the defaults.
- **Prompt on:** a modal `QMessageBox.question`, "Add N new options to <file>?", with the list, and the buttons Update and Not now. Not now continues with the defaults and asks again at the next open or reload.
- **Prompt off and writable:** update silently, and say it in the status bar: `updated <file>: N new options added (backup <name>.bak)`.

**Tests:** drive the session or window with the message box patched. That covers the three outcomes and Review Focus 3: a second reload after an update shows nothing.

- [ ] Write the tests, see them fail, implement, see them pass.

### Task 4: The README, the demo, and the full suite

- **README:**
  - Add a "Config updates" subsection next to "Abort on the first failure".
  - Say what is added (new options at their defaults, so nothing changes), the backup, `prompt_before_overwrite`, the read-only behaviour, and that `check` never writes.
  - Note there that a pinned default stays pinned, so a later longhaul with a new default leaves this file's value alone.
- **demo.toml:** a `[config]` table with `prompt_before_overwrite = false` and its comment, so the demo config lacks nothing. Do the same in demo-variation.toml, if its mirror test asks.
- **The full suite:** `uv run python -m pytest -q`. Then the ty comparison against HEAD.
- **Report:** `/tmp/claude-1000/s/493897740780/scratchpad/muse/config-update-report.md`. Include the registry list and the excluded tables.

## My design calls

1. **Inserted values are the defaults**, so an update never changes a result. They are written active, not commented out, so the file shows what each run uses. A later change of a default does not reach a file that already has the key: that is the cost of pinning, and the README says so.
2. **The registry is explicit**, so feature tables never appear uninvited.
3. **A `.bak` copy is kept before each update**, because the update is silent by default.
4. **The option is `[config] prompt_before_overwrite`**, defaulting to false. It is itself in the registry, so the first update writes it.
5. **Main config files only.** `longhaul check` reports and never writes.
6. **The CLI prints the not-writable notice on stderr; the GUI shows it as a modal.**
