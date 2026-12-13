# π segments per span, and their calibration

## Why

The wire between two repeaters (a span) is modelled as a ladder of equal π
segments. Today the count comes from a length, `path.max_pi_segment_um`
(`ceil(span / max_pi)`). The user wants a calibration that finds how coarse the
ladder may be for a given accuracy, from a golden reference, so the setting is
measured per technology rather than guessed.

A measurement (`~/.cache/longhaul/research/pi-calibration-2026-12-12/`, 58 route
points, one stage over the full length, golden at the smallest cell width) showed:

- Error falls about as m^-1.8 in the number of π segments per span, m.
- Once the wire dominates the span, the error depends on m, not on the segment
  length: at drive 16 one π gives 4.9% delay error on a 1 mm span and 4.3% on
  5 mm (active deck). A length calibrated on a long span under-segments shorter
  ones (625 µm for 1% on 5 mm leaves a 1 mm span 2 π and 1.5% error).
- Transition error exceeds delay error at low m (up to 17% lumped, 26% active at
  m = 1, drive 16, 5 mm). Active needs up to 2x the lumped error at m = 1-2, the
  same from m = 4. Keeping delay and transition under 1% in both decks takes
  m = 8.
- The worst case is the most wire-dominated span: long, resistive layer, strong
  drive (for transition). Drive and max-tran have no consistent direction for
  delay.

So the knob becomes a count, and the calibration finds the count.

## What (the user's decisions)

- Replace the µm methodology entirely with π per span (`path.pi_per_span`).
- Calibration: a percent accuracy target and a golden π length, prefilled with
  the width of the smallest catalog cell (so it scales with the node). One stage
  over the full route length. Start at one π and search to the target. The
  target applies to delay and transition (both edges).
- A CLI command and a GUI entry; a menu bar is welcome.
- No "within 10%" band: m is an integer and the error drops about 3.5x per
  doubling, so the search returns the fewest π meeting the target, exactly.

## Design

### `path.pi_per_span`

- An integer >= 1, required in `[path]`; `path.max_pi_segment_um` is refused
  with "path.max_pi_segment_um was replaced by path.pi_per_span (π segments per
  span)". Shipped configs use 8 (the measured 1% point).
- Lumped deck: every span is `pi_per_span` equal π segments.
- Active deck: `mesh_positions(..., max_piece_um=stage_um / pi_per_span)`, so
  every victim span has at least `pi_per_span` pieces; stagger marks and shield
  taps still add nodes.
- Run settings and probe keys carry `pi_per_span`; the run-settings golden and
  every deck golden are regenerated (intended).

### Calibration core (`src/longhaul/calibrate.py`)

- `calibrate_pi(tech, route, max_tran_ns, *, target_pct, golden_um, cancel=None,
  progress=None) -> PiCalibration`.
- The calibration route is the given route at one stage over its full length.
  It runs at the route's drive and at the strongest drive of its family; the
  answer is the larger m of the two.
- Golden: `pi_per_span = ceil(length / golden_um)`.
- Search: m = 1, 2, 4, ... until both errors are within the target, then bisect
  between the last failing and first passing m. An m at or above the golden
  count is the golden itself (error 0).
- Error at m: the worse of |delay/golden - 1| over rise and fall, and the worst
  transition's |tran/golden - 1|; both must be <= target.
- Active routes run the active deck. The cycle period is raised to
  `max(route period, 10 x the lumped golden's slower delay)` for the
  calibration runs only, so one long stage fits in its windows.
- Each simulation goes through the normal `simulate` (cache, executor, compute
  budget). Cancel stops between and inside runs.
- `PiCalibration` carries: target, golden µm and count, per drive the golden
  delays/transitions and every step (m, delays, transitions, errors, pass), the
  answer m, and `config_line()` -> `"pi_per_span = N"`.

### CLI

`longhaul calibrate --config C [--solve F] [--max-tran-ns X] [--target-pct 1.0]
[--golden-um W] [--json]`: route as `solve` builds it; prints a table of the
steps per drive and the answer line; `--json` prints the record. `--golden-um`
defaults to the smallest catalog cell width.

### GUI

- A menu bar: **File** (Load solve…, Save solve…, Quit), **Tools** (Calibrate π
  segments…), **Help** (About longhaul). The footer's buttons stay.
- Tools → Calibrate π segments… opens a non-modal dialog: the Solve tab's route
  summary (read-only), target % (default 1.0), golden π µm (prefilled, with the
  cell named in a hint), Start/Cancel, a live table of steps (drive, m, delay
  error, transition error, pass), the answer, and **Apply to this window**
  (sets `pi_per_span` for every tab's solves; the Solve tab re-solves) and
  **Copy config line**.
- The run is a new job mode `CALIBRATE` in the shared compute budget, a study
  client (Solve keeps priority).

## Builder's calls (mine)

Gallop-then-bisect search; the two-drive rule; the period rule for active
calibration; default target 1%; shipped default 8; menu contents.

## Not in scope

Calibrating the simulated haul distance (a later feature the user floated: the
span length at which ps/µm stops matching a long-haul golden; the search here
should be reusable for it).
