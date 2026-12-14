# View Netlist Implementation Plan (#22)

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A **View netlist** button on the Solve tab. It opens a non-modal window with the top-level SPICE deck(s) the solved design's chosen probe simulates, and a **Save As...** button.

**Architecture:**
- **Rebuilding the decks:** `probe.probe_decks(...)` rebuilds them with the same `_probe_setup` and backend `build_deck` a real probe uses, at the first attempt's stop time (`tstop_s=None`, which is what `ngspice.py`'s `make_deck(None)` sends first).
- **Checking the rebuild:** it returns the rebuilt probe key too, so the window can say when the technology has moved since the solve.
- **The window:** `gui/netlist_window.py` holds the window. `MainWindow` owns the button and keeps the open windows alive.

**Tech Stack:** PyQt6, pytest-qt (offscreen), ty.

**Spec:** GitHub issue #22 (`gh issue view 22`), which is the spec.

## Global Constraints

- Indent with spaces only; run Python with `uv run`; `uv run ty check` must show no new findings against HEAD.
- **Copy:**
  - the button is `View netlist`;
  - the window title is `Netlist: {layer} {family}_{drive}, {length:g} um, N={n}`;
  - the buttons are `Save As...` and `Close`;
  - the default file name is `{layer}_{family}{drive}_L{length:g}_N{n}_{edge}.sp`, e.g. `Metal4_buf4_L2000_N5_rise.sp`.
- **The text shown and saved is exactly the deck**, with nothing added. Saving writes the bytes as they are (`newline=""`).
- **Inputs:** the route and limit are the *accepted request's* (`self._accepted_request.route`, `.max_tran_ns`). Never use the controls, and never use `result.max_tran_s * 1e9`: that float round trip can change the key.
- **No cache reads.** Never read `<probe>/<edge>.sp`, because farm probes carry dead staging paths.
- Leave `optimize.toml` and `.commandcode/` alone. Do not commit.

## Review Focus

1. **A restorer-fix solve** (`result.polarity_fix == "restorer"`, `probe.end_kind == "restorer"`): the deck has the restorer end, rebuilt from `probe.end_kind`, not from the route's end-load flag.
2. **An active side route:** one `cycle` tab, and the key is the probe's.
3. **The technology changed since the solve** (reloaded config, or a result opened with Load...): the rebuilt key differs from `result.probe.key`. The window still shows the deck, with a warning line saying it is what the *current* technology would simulate. A rebuild that raises (stale inputs, missing cell) shows its message in the status bar, opens no window, and does not crash.
4. **The button's state across every render:** enabled only for a displayed `met` result with a probe and no Solve job running. It goes disabled when a new solve starts, after `cannot_meet`, `failed`, `cancelled` and `budget` results, and after Load... of a non-met result.
5. **Lifetime:** two windows open at once; closing one leaves the other; the main window stays usable (not modal); closing the main window closes them.

---

### Task 1: `probe_decks`

**Files:** `src/longhaul/probe.py`, and `tests/test_probe.py`.

**Interfaces:**
- Produces:
```python
@dataclass(frozen=True)
class ProbeDecks:
    key: str                    # the probe key these decks hash to
    simulator: str              # tech.transient_backend.identity
    decks: dict[str, Deck]      # "rise"/"fall", or "cycle" for an active route, in that order

def probe_decks(tech: Tech, route: RouteInputs, n_stages: int, *,
                end_kind: str, max_tran_ns: float | None) -> ProbeDecks
```
- **The end:** `end_spec(tech.cfg, tech.catalog, route, end_kind)`.
- **The rest:** `_probe_setup(..., end=<that>, netlists=None, cancel=None)` supplies the wire, the netlists and the key.
- **Each deck:** built with `tech.transient_backend.build_deck(..., tstop_s=None, ...)`, exactly as the probes' `make_deck` closures build it.

**Tests:**
- `test_probe_decks_match_what_a_probe_runs`, on a lumped route with the tool-free tech the cache tests use:
  - `probe_decks(...).key == probe_key(...)` for the same inputs;
  - each deck's text equals `probe_job(...).make_deck(edge, None).text`.
- `test_probe_decks_build_the_restorer_end`: `end_kind="restorer"`. The key differs from the end-load key, and the text contains the restorer cell's instance.
- `test_probe_decks_build_one_cycle_deck_for_an_active_route`.

- [ ] Write the tests, see them fail, implement, see them pass.

### Task 2: The window and the button

**Files:**
- Create: `src/longhaul/gui/netlist_window.py`.
- Modify: `src/longhaul/gui/main_window.py`.
- Test: `tests/test_gui_netlist.py`.

**Interfaces:**
- Consumes: `probe_decks`, `ProbeDecks` (Task 1).
- Produces:
```python
class NetlistWindow(QWidget):   # Qt.WindowType.Window, WA_DeleteOnClose
    def __init__(self, result: SolveResult, route: RouteInputs, built: ProbeDecks,
                 parent: QWidget | None = None) -> None
    tabs: QTabWidget             # one read-only QPlainTextEdit per edge, tab text = edge
    info_label: QLabel           # "{simulator} · {edge} · probe {key[:12]}" for the visible tab
    note_label: QLabel           # the stop-time note, plus the key warning when the key differs
    save_button: QPushButton     # "Save As..."
    close_button: QPushButton    # "Close"
    def text(self, edge: str) -> str
    def save_to(self, path: Path) -> None   # writes the visible tab's text, byte for byte
```
- **The text editors:** use the fixed font (`QFontDatabase.systemFont(SystemFont.FixedFont)`) and `LineWrapMode.NoWrap`.
- **Save As...:**
  - The path comes from `QFileDialog.getSaveFileName`, reached through a module-level `_ask_path(parent, default: str) -> str` so tests can patch it.
  - A write error shows in `note_label`, not in a modal.
- **The stop-time note:** "The stop time is the first-attempt estimate; if this probe needed a longer stop time on a retry, a hand run of this deck can miss a measurement."
- **The key warning**, shown when `built.key != result.probe.key`: "The technology has changed since this solve: this is the deck it would simulate now (probe {built.key[:12]}, solved {result.probe.key[:12]})."
- **MainWindow:**
  - `self.netlist_button = QPushButton("View netlist")`, added to `bottom` right after `load_button`.
  - Its enabled state is set in `_render`, next to `copy_json_button`, per Review Focus 4. A running Solve job is `self.jobs.job(SOLVE) is not None`.
  - **On click:**
    1. Rebuild under `QApplication.setOverrideCursor(WaitCursor)`, with `self._accepted_tech or self.tech`, `self._accepted_request.route`, `result.probe.n_stages`, `result.probe.end_kind` and `self._accepted_request.max_tran_ns`.
    2. On an exception, put `cannot rebuild the netlist: {exc}` in `status_label`.
    3. Otherwise open a `NetlistWindow` and keep it in `self.netlist_windows`; remove it on `destroyed`. `closeEvent` closes them all.

**Tests**, all offscreen with the existing fake tech / `make_fake` solve helpers:
- `test_view_netlist_is_enabled_only_for_a_met_solve`: Review Focus 4. Cover before any solve, during a run, met, cannot_meet, failed, cancelled, and Load... of a met and of a failed result.
- `test_the_window_shows_the_rebuilt_decks`: a rise and a fall tab whose text equals `probe_decks(...)` for the solved route and N.
- `test_a_restorer_solve_shows_the_restorer_deck`: Review Focus 1.
- `test_an_active_route_shows_one_cycle_tab`: Review Focus 2.
- `test_save_as_writes_the_visible_deck_exactly`: patch `_ask_path`; switch to the fall tab; compare the file's bytes with the fall text; also check the default name passed to `_ask_path`.
- `test_the_window_shows_the_solved_design_after_the_controls_change`: change the length after the solve, open the window, and check the title and text still show the solved length.
- `test_a_changed_technology_shows_the_key_warning`: Review Focus 3. Also a rebuild that raises gives the status message and no window.
- `test_two_windows_stay_open_and_the_main_window_stays_usable`: Review Focus 5.

- [ ] Write the tests, see them fail, implement, see them pass.

### Task 3: README and the full suite

- **README:** in the Solve tab section, add a short paragraph on View netlist. Cover:
  - what it shows: the rebuilt top-level deck, with includes pointing where a real run points;
  - rise/fall or cycle tabs;
  - Save As;
  - the stop-time caveat;
  - the changed-technology warning.
- **Checks:** run the full suite (`uv run python -m pytest -q`), then the ty comparison against HEAD.
- **Report:** write it to `/tmp/claude-1000/s/493897740780/scratchpad/muse/netlist-report.md`. Include an offscreen screenshot of the window on the demo technology after a real demo solve, at `/tmp/claude-1000/s/493897740780/scratchpad/muse/netlist.png`, using the approach of `~/.cache/longhaul/research/readme-shots/readme_shots.py`: `install_theme`, and flush DeferredDelete.
