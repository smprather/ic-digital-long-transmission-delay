# Accurate Solve: design

Date: 2026-12-19. Status: approved 2026-12-19.

## Intent

Fast settings make Solve interactive: cell netlists reduced by the RC reducer
(`ideal-cell` in every shipped config) and a few π segments per stage
(`pi_per_span = 8`). The user wants a one-click check of what those settings
cost: re-solve the same route with the full extraction and a fine wire mesh,
and see every metric side by side with the current answer. Whether the fast
settings move the answer (a different stage count N) is the main question;
how far they move the metrics is the second.

## Goals

- An **Accurate solve** button on the Solve tab, and `longhaul solve --accurate`
  on the CLI, both driven by one core function.
- The accurate configuration is the current one with exactly two changes:
  `[spice.lpe.reduce] algorithm = "none"` (the same extracted netlists, unreduced,
  no device merging) and `pi_per_span = max(current, 10)`. Everything else
  (route, period, transition limit, sides, corner, sigma, polarity policy) is
  unchanged.
- The accurate run re-solves: it searches N itself (decision: user, option 1).
- When the accurate N differs from the current N, the current N is also
  simulated with the accurate settings and shown as a third column, so the
  answer change and the model error are both visible.
- A window shows every result metric (the `outputs` registry, the same rows,
  groups, order and units as the Results panel) in those columns.

## Non-goals

- No config is written; nothing changes the main Results panel, the Sweep
  ledger, Solve best or the Optimize history.
- No Accurate mode for Sweep or Optimize (a study's worth of unreduced decks
  is out of scale); the core function leaves that possible later.
- No new accuracy knobs (π count, algorithm) in the GUI: the two changes are
  fixed. Calibrate π segments remains the tool for choosing `pi_per_span`.

## Anti-goals

- The accurate run must never be served reduced netlists or fast-mesh probes
  from a cache. A silent mix would make the check lie, which is worse than no
  check.
- An Auto update solve must not cancel a running accurate solve, and the
  accurate solve must not block the interactive Solve.

## Constraints found

- `Tech.cell_netlists` memoises built netlists in `_netlists`, keyed by
  `(cell name, ideal_cell override)`. A shallow-copied Tech (how
  `calibrate._with_pi` makes variants) shares that dict, so an accurate
  variant would get the reduced files. **The memo key must include the
  reduction settings** (algorithm, tau, max_fill, r_threshold,
  short_body_to_rail, merge options; i.e. what `cache.run_settings` records
  under `"reduce"`). The on-disk reduction cache and the probe keys already
  include the algorithm and `pi_per_span`, so they need no change.
- Unreduced decks are much heavier (memory per active deck rises sharply).
  The run goes through the normal executor and compute budget; no extra cap.
- Every cell's netlist is an LPE extraction (prebuilt, library or GDS), so
  `algorithm = "none"` always means the full extraction.

## Approaches

1. **Shared core + GUI + CLI** (picked by the user). `longhaul/accurate.py`
   holds the variant and the comparison; the GUI and CLI only present it.
   Testable without Qt; scripted runs get the same check.
2. GUI only: the button's worker builds the variant and calls `solve` itself.
   Less code, but the logic lives in the window class and the CLI has no path.
3. A config "accuracy profile": rejected, since runs never write config and
   it is not what was asked.

## Design

### Core: `src/longhaul/accurate.py`

- `ACCURATE_PI_PER_SPAN = 10`.
- `accurate_cfg(cfg) -> Config`: `replace(cfg, reduce_algorithm="none",
  pi_per_span=max(cfg.pi_per_span, ACCURATE_PI_PER_SPAN))`, leaving the merge
  options as they are (they mean nothing under `"none"`).
- `is_already_accurate(cfg) -> bool`: algorithm already `"none"` and
  `pi_per_span >= 10`.
- `accurate_tech(tech) -> Tech`: a shallow copy with `cfg` replaced, as
  calibrate does; safe once the memo key carries the reduction settings
  (below). It shares the run, cache dir, compute budget and source
  extraction memo with the original.
- `accurate_solve(tech, route, max_tran_ns, *, cancel, progress, executor,
  ledger, sigma, solve_fn=solve, simulate_fn=simulate) -> AccurateComparison`:
  1. `current = solve_fn(tech, ...)`: cached when the Solve tab just showed
     this route, so normally free.
  2. `accurate = solve_fn(accurate_tech(tech), ...)`.
  3. If both have an `n_stages` and they differ: simulate the accurate tech
     at `current.n_stages` with the current result's end arrangement (the
     restorer end when `current.polarity_fix == "restorer"`, else the plain
     end), and wrap it in a `SolveResult` (status `met` or `cannot_meet`
     against the limit, the current result's `polarity_fix`, facts and
     geometry from the accurate tech) so `outputs.values` reads it the same
     way.
  The accurate solve keeps the tech's seed (the Liberty estimate, or the fast
  stage seed when enabled): a seed only picks where the search starts, and
  every count it reports is verified with accurate decks.
  4. A cancel anywhere raises `Cancelled`. A failed or `cannot_meet` solve does
     not stop the others; its column shows its status and blank metrics.
- `AccurateComparison`: `current`, `accurate`, `accurate_at_current_n | None`,
  plus `settings()` = per column `{"algorithm", "pi_per_span"}`, `rows()` =
  `(group, label, unit, values...)` from the `outputs` registry, and
  `to_json()` = `{"current": ..., "accurate": ..., "accurate_at_current_n":
  ..., "settings": ...}` built from each `SolveResult.to_json()`.

### Tech memo key (`tech.py`)

`cell_netlists` keys `_netlists` by `(name, reduction_fingerprint(cfg))`, where
`cfg` is the effective config after the `ideal_cell` override and the
fingerprint is the `"reduce"` dict `cache.run_settings` builds, frozen (a
helper in `cache.py`, reused by both). Revision clears keep clearing the
whole dict. `TECH_REVISION_VERSION` does not change (the memo is in-process).

### GUI

- **Button:** "Accurate solve" in the Solve tab's action row, right of "Run
  solve" (the row the tab already has; per the button-layout rule no control
  goes inside the settings scroll). Tooltip: "Re-solve with unreduced cell
  netlists and at least 10 π segments per stage, and compare every metric
  with the current settings." Disabled while the inputs are invalid, while an
  accurate solve runs, and when `is_already_accurate` (tooltip then says the
  configuration already is).
- **Job:** a new job mode `ACCURATE` in `gui/jobs.py`, not interruptible, with a
  study compute client (like Calibrate), so Auto update solves run beside it.
  Progress reads in the shared activity line; the footer Cancel cancels it.
  The worker snapshots the inputs at click time.
- **Window:** `gui/accurate_window.py`, one modeless window reused for each
  run, titled "Accurate solve: <layer> <cell> <length> um". Above the table,
  the settings line: "Current: ideal-cell, 8 π/stage · Accurate: none, 10
  π/stage". A table with the panel's groups as section rows, then
  Metric | Current | Accurate | [Accurate @ N=<current N>] | Δ (abs, rel).
  Values use the Results panel's formatter and display units. Status and N
  rows first.
- **Δ, bifurcated (user):** a two-row header, "Δ" spanning "abs" and "rel".
  abs = accurate − current, signed, in the row's display unit (ps, um2, fF,
  ...) with the panel's formatter; rel = abs / |current| in %, signed, one
  decimal. When the third column exists it gets its own pair, "Δ @ N=<n>"
  (accurate at the current N vs current: the pure model error), so the
  header reads Current | Accurate | Accurate @ N | Δ abs rel | Δ @ N abs rel.
  Blank for text rows, for a missing side, and rel alone is "—" when current
  is 0. Rows whose |rel| exceeds 1% in either pair are bold. Copy text and
  Copy JSON carry both values (JSON: `delta_abs`, `delta_rel_pct` per row
  and pair, in SI units).
  Bottom: Copy text, Copy JSON, Close (the Solve tab's bottom-bar helper).
- If the user changes the inputs while it runs, the window still shows the
  inputs it ran (title states them).

### CLI

`longhaul solve --accurate` accepts every `solve` argument. Text output: the
settings line and the same table as the window, Δ pairs included
(fixed-width columns). With
`--json`: `AccurateComparison.to_json()`. Exit status: that of the accurate
solve, by the same rule plain `solve` uses for its one result.

### Docs

README: the Solve tab section gains the button; the CLI section gains
`--accurate`. `docs/config-guide.md`: one line under `[spice.lpe.reduce]` and
`pi_per_span` saying Accurate Solve overrides both for its check.

## Tests

- `accurate_cfg` / `is_already_accurate`: π floor, algorithm, untouched keys.
- Memo key: the same cell through the reduced tech and its accurate variant
  yields two different netlist files (stub reducer), and each tech keeps
  getting its own.
- `accurate_solve` with stub solve/simulate functions: same N (no third
  column, no extra simulate); different N (third column at the current N with
  the restorer end when the current fix used it); a failed accurate solve
  (still returns, status shown); cancel raises `Cancelled`.
- Deltas: abs/rel signs and units, rel "—" at a zero current, blanks for
  text rows and missing sides, the second pair only with a third column.
- CLI: `solve --accurate` text and `--json` shapes, on a stub.
- GUI (offscreen, stub solve function): the button starts an ACCURATE job, an
  Auto update solve during it does not cancel it, the window shows two or
  three value columns and the settings line, Copy JSON round-trips, and the
  button is disabled for an already-accurate config.
- One slow test: the packaged demo, a short route, a real accurate solve
  (ngspice), asserting the accurate probes are unreduced (deck includes the
  unreduced netlist) and use 10 π per stage. Keep it inside the suite's
  runtime budget (shortest route that still exercises a multi-stage solve).

## Left to the builder

Widget internals, exact column widths, how the worker reports progress text,
and where `reduction_fingerprint` lives (cache.py is the suggestion).

## My calls (for review)

- π floor 10, and `max(current, 10)`, per the request; algorithm `"none"`.
- Δ split into abs and rel (user); the second pair for the same-N column and
  the bold >1% rows are my calls.
- Button disabled (not hidden) when the config already is accurate.
- New ACCURATE job mode so it neither cancels nor is cancelled by Auto update.
- The current column is re-solved (normally a cache hit) rather than copied
  from the panel, so the two columns always describe the same inputs.
- No Sweep/Optimize counterpart.
- The window opens at the click and shows progress with its own Cancel (the
  footer Cancel follows the front tab's job), then fills in the table.
