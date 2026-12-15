# Side Routes Always Simulated Implementation Plan

> **For agentic workers:** implement task by task, TDD. Do not commit; the reviewer commits.

**Goal:** Every victim route is simulated with two real multi-segment neighbor routes in
the SPICE netlist. The lumped same-layer path, the `active` toggle and
`experimental.pull_ohms` are removed.

**Architecture:** The cycle deck (`active_deck.py`) becomes the only circuit. The lumped
two-edge deck builder and everything that served only it are deleted, not hidden.

**Tech Stack:** Python 3.14, ngspice, Spectre backend, PyQt6, pytest-xdist, `uv run`.

**Spec (the user's words, 2026-12-14):** "always real multi-segment routes in the spice
netlist. perhaps switching opposite, same direction, static-0, or grounded shield. but
always there." / "the default is same as it was before: opposite with no skew or
physical shift. this is a good simplification." / "experimental pull_ohms is
automatically in the trash."

## Global Constraints

- Spaces only. `uv run` for every Python run. No new ty or ruff findings against HEAD.
- Do not commit, stash, checkout or reset. Do not touch `optimize.toml`, `solve.toml`,
  `.commandcode/`, `configs/*.bak`.
- Never run `tmux kill-server`, `pkill tmux` or `killall tmux`.
- Default `SideRoutes()`: both sides `mode="opposite"`, `phase_deg=0.0`, `stagger=0.0`;
  `timing="launched"`; `period_ns=20.0`. An omitted `[sides]` table gives exactly this.
- Secondary (outer) routes are unchanged: same/opposite get one, static0/shield none.
- Netlist reduction "lump" (`spice.lpe`, `lpe_library`) is a different thing. Leave it alone.
- `tests/golden/deck_active_buf4_n3.sp` and `tests/golden/spectre_active_buf4_n3.sp`
  must stay byte-identical. The circuit we keep does not change.
- Probe keys may change (cache misses are accepted).
- Full suite under 3 minutes wall on this 12-core box (today: 2447 tests, 53 s).

## Decisions

1. `SideRoutes.active` is removed, with no replacement field.
2. A `sides.active` key (true or false) in a Solve, Sweep or Optimize file raises
   `PlanError`: `{where}.active was removed in 0.10.0: side routes are always simulated; delete the key`.
3. A config holding `[experimental]` with `pull_ohms` raises `ConfigError`:
   `experimental.pull_ohms was removed in 0.10.0: side routes are always simulated; delete [experimental]`.
4. `ProbeResult.mode`, `t_settle_rise_s` and `t_settle_fall_s` are removed.
5. `deck.build_circuit(...)` and the backend `build_deck(..., edge, tstop_s, ...)` keep
   their signatures (site backends use them). `edge` is `"cycle"`.
6. `ProbeJob.decks` defaults to `("cycle",)`. Remove the settle-time retry path if no
   caller is left that sets or needs it.
7. Calibration no longer has a lumped golden to size the period from. In `calibrate_pi`:
   run the golden at the route's period; while it is infeasible, double `period_ns` and
   rerun (at most 6 doublings, then `RouteError("calibrate: the golden run is infeasible (...)")`);
   once feasible, if `10 * slower_delay_ns > period_ns`, set `period_ns = 10 * slower_delay_ns`
   and use it for every later run (rerun the golden at it).
8. GUI: the "Active side routes" checkbox goes. Each tab's **Same layer** section shows
   `Side routes`, a muted summary of the two modes from `MODE_LABELS`
   (`Opposite polarity / Opposite polarity`), and the ⚙ button. The Optimize base line
   says `side routes opposite/opposite` (mode keys).
9. Tests may use a short `period_ns` (6 ns matched 20 ns within 0.03% for 1000 um buf_4
   N=2; a 30 um route is exact at 1 ns). The product default stays 20 ns.

## Review Focus

1. A long haul at N=1 that cannot settle in 20 ns: the solve rejects that count and
   goes on; it must not end the solve or raise.
2. A file saved by the current GUI (`active = false`): refused with the decision-2
   message, in the GUI status line and on the CLI, no traceback.
3. A config still carrying `[experimental] pull_ohms = 0.0`: the decision-3 message.
4. `longhaul doctor` on the demo config: the local sample runs the cycle deck and
   reports rise, fall and worst transition.
5. Calibration on a haul longer than the period: the period grows, the run completes.

---

### Task 1: Core — the cycle deck is the only circuit

**Files:** `src/longhaul/`: `sides.py`, `deck.py`, `active_deck.py`, `probe.py`,
`execution.py`, `calibrate.py`, `doctor.py`, `stage_seed.py`, `solve.py`, `model.py`,
`cache.py`, `outputs.py`, `meas_dialect.py`; `configs/delay-example.optimize.toml`
(drop `active` from the commented `[sides]`); tests.

**Interfaces produced:**
- `SideRoutes(period_ns: float = 20.0, left: Aggressor, right: Aggressor, timing: str = "launched")`.
  `effective()` keeps the mode-ignored-field and aligned/launched normalization.
  `from_json` is deleted if nothing outside tests calls it.
- `probe_job(tech, route, n_stages, *, max_tran_ns=None, cancel=None) -> ProbeJob`
  works for every route: `retries=0`, `decks=(CYCLE,)`.
- `stage_seed` always uses `c_ground + sum(factors) * c_couple / 2`.

- [ ] Failing tests first: default `SideRoutes()` fields; decision-2 refusal for
  `active = true` and `active = false` in all three file kinds; `probe_job` returns a
  cycle job; calibration doubles an infeasible golden's period (fake `simulate_fn`,
  assert the periods seen are 20, 40, ...); Review Focus 1 and 4.
- [ ] Delete the lumped builder and its helpers from `deck.py` (`_lumped_*`,
  `initial_tstop`, the `t_settle` / `q_route` measures and comments that only it used).
- [ ] Delete the lumped branch of `probe.py` and every `route.sides.active` test.
- [ ] Port tests that reached physics or plumbing through the lumped deck to the cycle
  deck; delete tests that only pinned lumped behavior, and the three lumped golden
  decks. List every deleted test and why in your report. Never weaken an assertion to
  make it pass: if a ported check disagrees, report it.
- [ ] `uv run python -m pytest -q`: all pass; report the count and wall time.

### Task 2: Remove `experimental.pull_ohms`

**Files:** `config.py`, `cache.py`, `deck.py`, `active_deck.py`, `model.py`,
`config_update.py` if it names the section; `src/longhaul/demo/{demo,demo-variation,lsf}.toml`,
`configs/sg13cmos5l_slow.toml`, `tests/golden/run_settings.json`, tests.

- [ ] Failing test: decision-3 refusal. Check `longhaul config update` on an old config
  does not reinsert `[experimental]`.
- [ ] Remove the field, the key and the four TOML sections. Full suite passes.

### Task 3: GUI

**Files:** `gui/widgets.py` (`side_routes_row`, `SIDE_ROUTES_HELP`), `gui/main_window.py`,
`gui/sweep_tab.py`, `gui/optimize_tab.py`, `gui/side_routes.py`, `gui/calibrate_dialog.py`;
GUI tests.

**Interfaces:** `side_routes_row(*, stretch=False) -> tuple[QLabel, QToolButton, QHBoxLayout]`;
the `QLabel` is the mode summary and each tab keeps it current when the dialog changes.

- [ ] Failing tests: no `QCheckBox` named "Active side routes" in any tab; the summary
  follows the dialog in all three; a saved file round-trips without an `active` key;
  Review Focus 2.
- [ ] Implement decision 8. Delete the lumped waveform branches (`_wave_right_ns`
  settle times, `probe.mode` tests).
- [ ] Full suite passes; report count and wall time.

### Task 4: README (parallel, docs only)

**Files:** `README.md` only. Describe the behavior in Decisions 1-3, 7, 8 and the
Global Constraints: no toggle, no lumped mode, no `pull_ohms`, the `[sides]` defaults,
the refusal messages, one cycle deck per probe (no `rise`/`fall` deck pair, no
`t_settle`). Keep "lump" where it means netlist reduction.

- [ ] Every statement checked against the code, plain prose, no new sections unless one
  is needed for the removal notes.

### Before the push (reviewer)

- [ ] Retake the README screenshots on the new GUI, the Solve tab one included (user
  asked for it by name, 2026-12-14).
- [ ] Add a second Optimize screenshot: a finished study with a well-populated scatter
  plot (user request, 2026-12-14).
