# Load Progress Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Show how the technology load is progressing, Liberty reading above all:
- CLI commands get a terminal progress bar.
- The GUI opens its window at once with a progress bar front and center, then turns into the main window when the load is done.

**Architecture:**
- `load_tech` takes an optional `LoadProgress` observer. `load_libraries` reports Liberty files as they finish, and the other load phases report by name.
- CLI: a rich-based observer (`RichLoadProgress`).
- GUI: a Qt observer (`QtLoadProgress`), which emits signals from the load thread to a `LoadingWindow` at launch, or to an overlay panel on reload.

**Tech Stack:** Python 3.14+, PyQt6, rich (new dependency), pytest (at most `-n 8`), ty, ruff.

**Spec:** The user's requests (2026-12-13):
- "provide stdout to show the status of the lib reading. a think a nice tui progress bar would be nice. rich is probably a good one"
- "use a tui bar when not in gui mode. for gui mode, launch the gui window immdediately, with a gui progress bar front center."

## Global Constraints

- The TUI bar goes to **stderr**, never stdout, because `solve --json` and `calibrate --json` print JSON on stdout. On a terminal it looks the same.
- When stderr is not a terminal (pipes, LSF logs, tests), nothing is written, and command output stays byte-identical to today.
- The GUI shows no TUI bar.
- `rich` is added to `[project] dependencies` and `uv.lock` is updated. It is pure Python, so the RHEL 8 wheel is unaffected.
- Spaces only, never tabs. Use `uv run`. No new ty findings. ruff clean on touched lines.

## Decisions (mine, final)

1. **Granularity.** `liberty_tools.parse_file` has no progress callback, so Liberty progress is per file, weighted by on-disk size (compressed size for `.gz`). The bar's fraction is bytes done over total bytes. Files the `LibertyCache` reuses count as done at once and are labeled "reused".
2. **Observer interface** in a new `src/longhaul/load_progress.py`:

   ```python
   @dataclass(frozen=True)
   class LibertyFile:
       path: Path
       size: int        # bytes on disk
       reused: bool     # served by the LibertyCache, not parsed

   class LoadProgress:  # no-op base; subclasses override what they show
       def phase(self, name: str) -> None: ...
       def liberty_started(self, files: list[LibertyFile]) -> None: ...
       def liberty_file_started(self, path: Path) -> None: ...
       def liberty_file_done(self, path: Path) -> None: ...
       def finished(self) -> None: ...
   ```

   - `liberty_file_*` are called from the parse threads, so implementations must be thread-safe.
   - `finished` is called once, on success only. A failing load raises as today; the observer is told nothing more.
3. **Phases, in the order `load_tech` runs them:**
   - "Reading Liberty"
   - "Building the cell catalog" (LEF and netlist scan)
   - "Reading the tech LEF"
   - "Identifying tools"
   - "Hashing input files"

   Only Liberty has a determinate bar; the rest are named, with a spinner or busy bar. `_parse_files` switches from `pool.map` to `submit` plus completion callbacks, keeping the result order. `Tech.begin_run`'s rebuild passes no observer.
4. **TUI** (`src/longhaul/tui_progress.py`, `RichLoadProgress(console)`), used by every CLI command that calls `load_tech`, only when `sys.stderr.isatty()`:
   - While Liberty runs, one transient bar line: `Reading Liberty ━━━━━━ 3/8 files · 1.2/4.5 GB · 0:00:42 · <names of files in flight, shortened>`. Later phases show as a spinner with the phase name.
   - On finish the live display is replaced by one kept line on stderr, for example `loaded in 45.2 s: Liberty 8 files, 4.5 GB in 42.1 s (2 reused)`.
5. **GUI launch.** `cli._gui` creates the `QApplication`, then:
   - It shows a `LoadingWindow` at once. The window has the main window's title and default size. Its centered panel holds a "Loading <config file name>" heading, a `QProgressBar` (bytes, 0–100; busy outside Liberty), the phase name, and a detail line with files, GB, elapsed time and the files in flight.
   - It starts the `GuiSession` load on the existing `LoadWorker` with a `QtLoadProgress`, whose signals are queued to the GUI thread.
   - On success it builds the `MainWindow` at the loading window's geometry and maximized state, shows it, then closes the loading window.
   - On failure it shows the existing `show_startup_error` box, and `app.exec()` returns 1. The process exit code stays what `_fail` gives today.
   - The study files (`--solve`/`--sweep`/`--opt`) still load first inside the worker.
6. **GUI reload.** The same panel appears as an overlay centered over the old window's central area while the reload loads. It is removed on swap or failure. Everything else about reload is unchanged.
7. **Panel layout.**
   - Plain widgets in the app's theme (`install_theme`), no new styling system.
   - The progress bar is about 420 px wide.
   - The detail line is elided in the middle (`QFontMetrics.elidedText`), so long PDK paths don't stretch the window.

## Review Focus

- `longhaul solve --json ... | jq` on a terminal: the JSON is clean and the bar still shows on stderr.
- `longhaul check > out.txt 2> err.txt`: `err.txt` gets nothing new (non-TTY).
- A GUI launch with a broken config: the loading window appears first, then the error box, and the exit code is non-zero.
- A reload where every file is reused: the overlay flashes or doesn't appear, and doesn't hang. The bar jumps to 100%.
- A single huge Liberty file: the bar sits at 0% until it finishes, but the elapsed time and the in-flight name show it is working.

---

### Task 1: Observer interface through the load

**Files:**
- Create: `src/longhaul/load_progress.py`
- Modify: `src/longhaul/liberty.py` (`_parse_files`, `LibertyCache.parse` and `load_libraries` take `progress: LoadProgress | None = None`)
- Modify: `src/longhaul/tech.py` (`_metadata` and `load_tech` take `progress`; the phases per decision 3)
- Test: `tests/test_load_progress.py`

**Interfaces:**
- Produces: `LoadProgress`, `LibertyFile`, and `load_tech(..., progress: LoadProgress | None = None)`. Tasks 2 and 3 subclass and pass these.

- [ ] **Step 1: Write the failing tests** with a recording `LoadProgress` subclass:
  - one `load_tech(CONFIG, progress=rec)` gives the phases in decision 3's order, then `liberty_started` with every matched file and its size, then a started and a done event per file, then `finished` once;
  - a second load with the same `LibertyCache` reports every file `reused=True` with no started or done events;
  - a load that raises `ConfigError` never calls `finished`;
  - `load_tech` with no observer behaves exactly as today (the existing suite covers this).
- [ ] **Step 2:** Run and see them fail.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** The tests pass. Record each phase's wall time on the demo config for the report.

### Task 2: TUI bar for the CLI

**Files:**
- Create: `src/longhaul/tui_progress.py` (`RichLoadProgress(console: rich.console.Console)`)
- Modify: `src/longhaul/cli.py`: one helper, e.g. `_load(config) -> Tech`, used everywhere the CLI calls `load_tech`. It passes `RichLoadProgress(Console(stderr=True))` when `sys.stderr.isatty()`, else nothing.
- Modify: `pyproject.toml` (`rich`) and `uv.lock`.
- Test: `tests/test_tui_progress.py`

- [ ] **Step 1: Write the failing tests:**
  - With a `Console(file=StringIO(), force_terminal=True, width=120)`, driving the observer through a two-file load leaves the summary line in the output, with file count, size and "reused" when relevant.
  - With `isatty()` false, the CLI helper passes no observer and stderr is unchanged. Pin this with an existing CLI test's exact stderr.
- [ ] **Step 2:** Run and see them fail.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Check it for real on a terminal: `script -qc "uv run longhaul check src/longhaul/demo/demo.toml" /dev/null`. The bar renders, the summary line stays, and stdout is unchanged. Put the captured final line in the report.

### Task 3: GUI loading window and reload overlay

**Files:**
- Create: `src/longhaul/gui/loading.py`:
  - `LoadProgressPanel(QWidget)`, which has slots for the `QtLoadProgress` signals;
  - `LoadingWindow(QMainWindow)`, with the panel centered;
  - `QtLoadProgress(QObject, LoadProgress)`, with one signal per event.
- Modify: `src/longhaul/gui/session.py`: `load(progress=None)`, `LoadWorker(session, progress=None)`, and a `start()` that does decision 5's launch flow and returns nothing. The app's exit code carries failure.
- Modify: `src/longhaul/cli.py` `_gui` (decision 5).
- Modify: `src/longhaul/gui/main_window.py` `_on_reload` (decision 6 overlay).
- Test: `tests/test_gui_loading.py`

- [ ] **Step 1: Write the failing tests** (offscreen). Gate the load with a `threading.Event`, by patching `GuiSession.load` to wait on it:
  - the `LoadingWindow` is visible before the load completes;
  - progress signals move the bar and the labels;
  - releasing the gate swaps to a `MainWindow` at the same geometry and closes the loading window;
  - a failing load calls `show_startup_error` (patched) and the app exits non-zero;
  - during a gated reload the overlay is visible over the old window and gone after the swap, and also gone after a failure.
- [ ] **Step 2:** Run and see them fail.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Full suite on the staged tree (`-n 8`). Then a real offscreen `longhaul demo --gui` run: grab the loading window (`QWidget.grab()` to a PNG in the muse scratch dir) and the swapped main window, and note both paths in the report.

### Task 4: Docs

- [ ] README: one short paragraph where the CLI and GUI are introduced. It covers:
  - the stderr bar on a terminal;
  - the loading window at GUI launch;
  - the reload overlay;
  - that Liberty progress is per file.
- [ ] Report to `<scratchpad>/muse/load-progress-report.md`, with the phase timings, the TUI final line, and the PNG paths. Do not commit.

---

### Task 5 (addendum): progress within each file, and cancelling a launch load

The parser now supports this: open-eda-file-tools#34 was fixed by PR #35, at commit `66be939f8858be902938d6760e67a015b37da451`. `parse_file(path, ..., progress=callback)` calls `callback(done, total)`:
- `total` is fixed and `done` never decreases;
- updates are throttled, and the last call is `done == total`;
- it runs on the thread that called `parse_file`;
- an exception from the callback cancels the native parse and propagates.

**Decisions (mine, final):**

- **New pin.** `pyproject.toml` and the README's pin text move from `49ddd02…` to `66be939f8858be902938d6760e67a015b37da451`. Then run `uv lock` and `uv sync`; it rebuilds with cargo.
- **New event.** `LoadProgress.liberty_file_progress(path: Path, done: int, total: int)`.
  - The Liberty bar becomes Σ over files of `size × done/total`, with finished and reused files counting their full size.
  - Decision 1's per-file fallback stays for a file that never reports.
  - Every other event is unchanged.
- **Cancelling a launch load.**
  - `load_tech(..., cancel: CancelToken | None = None)` passes the token to the parse.
  - The per-file callback raises `Cancelled` when the token is set, so a parse stops mid-file. The other phases check the token between phases.
  - The `LoadingWindow` gets a "Cancel" button under the bar, and closing the window does the same. Either one sets the token; when the worker ends with `Cancelled`, the app exits quietly with code 130 (no error box).
- **Reload overlay:** no Cancel button. It reuses unchanged files, so it is short.
- **CLI:** no change for Ctrl-C (the pool threads aren't interruptible from the main thread). Leave it as today.

**Tests:**
- A fake `parse_file` that reports `(0, 10)`, `(5, 10)`, `(10, 10)` moves the TUI fraction and the GUI bar through the half-way point.
- `cancel` set before a parse makes `load_tech` raise `Cancelled` and never call `finished`. Do the same with the real parser on the demo library: set the token from inside the first progress call.
- A gated GUI launch, then Cancel: the app exits 130 with no startup error box.
- The full suite on the new pin.

Add to the report: the README's "per file" sentence becomes "within each file", and record how often the real parser calls back on the demo library.
