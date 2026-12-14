# Reload Config Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** File > Reload config in the GUI. It does what a restart does, re-reading the config TOML and the files given at launch, but it reuses the parsed Liberty documents of every library file that has not changed.

**Architecture:**
- A `LibertyCache` in `liberty.py` memoizes `liberty_tools.parse_file` results by file identity.
- `load_libraries`, `_metadata` and `load_tech` take it optionally, and `Tech` carries it, so `begin_run`'s re-read uses it too.
- A small GUI session object, created by `cli._gui`, owns the cache, the launch paths and the current window, and swaps windows on reload.

**Tech Stack:** Python 3.14+, PySide6, open-eda-file-tools (`liberty_tools`), pytest (at most `-n 8`), ty, ruff.

**Spec:** The user's request (2026-12-13): "can i get a re-read config file feature? it's basically a restart w/o having to re-read the lib files."

## Global Constraints

- CLI runs never hold a cache (`liberty_cache=None` everywhere outside the GUI): a one-shot run frees the docs as today.
- Spaces only, never tabs. Use `uv run`. No new ty findings. ruff clean on touched lines.

## Decisions (mine, final)

1. **Restart semantics.** The new window is built exactly as at startup, by `MainWindow(tech)` and then `preload(...)`, from:
   - the re-read config;
   - the `--solve`/`--sweep`/`--opt` files, re-read from disk if they were given.

   Inputs typed into the old window are not carried over: the point of re-reading is to see the new config's values. Window geometry, maximized state and the current tab are kept.
2. **Cache key** per Liberty path: `(resolved path, st_dev, st_ino, st_size, st_mtime_ns)`. This is the make/ninja standard, so content is never hashed for this. A changed or new file is parsed. An entry not requested by the current load is dropped, so the cache holds only the current library set. The cache is thread-safe (one lock), and it parses misses through today's `_parse_files` so they still run in parallel.
3. **Memory.** The GUI holds the parsed docs for the session. Today they are freed after the catalog is built. The startup peak is unchanged; the steady state stays at that peak. Measure it in Task 1 (below) and put the number in the report.
4. **Running work.** Reload while anything runs (`self.jobs.busy`, live workers, sweep previews) asks: "Reloading stops the running jobs. Reload anyway?" (Yes / Cancel). Yes cancels through the same path `closeEvent` uses.
5. **Failure keeps the session.** Loading runs on a worker thread, with "Reloading config…" in the status bar and the action disabled. A `ConfigError`/`PlanError`/`RouteError` (or any exception) shows a message box with the error. The old window stays exactly as it was, still usable.
6. **Swap order.** Show the new window first, then close the old one, so the app never has zero windows. The session holds the reference to the current window.
7. **Menu.** File > "Reload config", shortcut Ctrl+R, placed above "Quit". The action is disabled when the window was built without a session (tests, embedding).

## Review Focus

- A config edit that breaks the TOML: an error box, and the old window still solves.
- Reload while a sweep is running, answered Cancel: nothing stops.
- Touching one of several Liberty files: only that one is re-parsed.
- A `--solve` file deleted since launch: the reload fails cleanly (decision 5); the old window stays.
- Reload twice in quick succession: the action is disabled during a load, so there is no double swap.

---

### Task 1: LibertyCache through load_tech and Tech

**Files:**
- Modify: `src/longhaul/liberty.py`: `class LibertyCache` with `parse(paths: list[Path], workers: int | None) -> list[LibertyDocument]`, and `load_libraries(cfg, workers=None, cache: LibertyCache | None = None)`.
- Modify: `src/longhaul/tech.py`: `_metadata(..., liberty_cache=None)`; `load_tech(..., liberty_cache: LibertyCache | None = None)`; a `Tech` field `liberty_cache: LibertyCache | None = None`, which `for_run` keeps and `_begin_run` passes to `_metadata`.
- Test: `tests/test_liberty.py` (or wherever `load_libraries` is tested) and `tests/test_tech.py`.

**Interfaces:**
- Produces: `LibertyCache()` with no arguments, and `load_tech(config_path, ..., liberty_cache=cache)`. Task 2 calls these.

- [ ] **Step 1: Write the failing tests.** Monkeypatch `liberty_tools.parse_file` with a counting wrapper and assert:
  - a second `load_libraries` with the same cache parses nothing;
  - `os.utime` on one file re-parses only that one;
  - a file no longer matched is dropped from the cache;
  - with no cache, every call parses;
  - `load_tech` twice with one cache parses the libraries once and builds an equal catalog;
  - `Tech.for_run(...)` keeps the cache.
- [ ] **Step 2:** Run and see them fail.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** The tests pass. Measure the RSS a held doc set costs on the demo libraries (parse with and without keeping the docs) and record it for the report.

### Task 2: GUI session and File > Reload config

**Files:**
- Create: `src/longhaul/gui/session.py`: `class GuiSession`, built from `config_path`, `solve_path`, `sweep_path`, `opt_path` and a `LibertyCache`. Methods:
  - `load() -> tuple[Tech, SolveFile | None, SweepSpec | None, Problem | None]`, the startup path factored out of `cli._gui`;
  - `open_window() -> MainWindow`;
  - `reload(window)`, which carries out decisions 1 and 4–6.
- Modify: `src/longhaul/cli.py`: `_gui` builds a `GuiSession` and opens its window. A startup error behaves exactly as today.
- Modify: `src/longhaul/gui/main_window.py`:
  - `MainWindow(tech, session=None)`;
  - the File menu action (decision 7);
  - the confirm prompt (decision 4);
  - the worker-thread load with status text (decision 5).
- Test: a new `tests/test_gui_reload.py` (offscreen, like the other GUI tests).

**Interfaces:**
- Consumes: `LibertyCache`, and `load_tech(..., liberty_cache=)` from Task 1.

- [ ] **Step 1: Write the failing tests:**
  - Edit a temp copy of the demo config (change a default the Solve tab shows, e.g. `default_length_um`) and trigger reload. The new window shows the new value, the old window is closed, and the counting `parse_file` was not called again.
  - Break the TOML, then reload: an error is shown (patch the message box), and the old window is still the current one and still open.
  - A job is busy and the prompt is answered Cancel: no reload, and the job is still running.
  - Geometry and current tab survive.
  - Without a session the action is disabled.
- [ ] **Step 2:** Run and see them fail.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** The full suite passes on the staged tree (`-n 8`). Also run a real offscreen check with `longhaul demo --gui` that drives a reload, and note the reload time against the startup time.

### Task 3: Docs

- [ ] README, in the GUI section: one paragraph on File > Reload config (Ctrl+R), covering:
  - what it re-reads;
  - that unchanged Liberty files are not re-parsed;
  - that typed inputs reset to the config's values;
  - that an error leaves the session as it was.
- [ ] Report to `<scratchpad>/muse/reload-config-report.md`, with the Task 1 memory number and the Task 2 timing. Do not commit.
