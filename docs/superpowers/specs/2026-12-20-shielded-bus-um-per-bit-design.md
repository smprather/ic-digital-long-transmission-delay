# Shielded bus, symmetric neighbors and µm/bit — design (2026-12-20)

## Intent
Signal density is a primary figure of merit: how many µm of routing width one bit of the bus
consumes. Optimize must be able to trade it against delay/window/energy/area, which makes spacing
and shielding design choices to search, not fixed geometry.

Spacing, width and upper layers are not free: each costs routing width, and µm/bit is how Optimize
charges for them. Wider spacing or width raises the track count k; an upper layer's larger LEF track
pitch P raises k*P; shielding doubles it. Tests must show each of the three raising um_per_bit.

## Decisions (user)
- Neighbor configuration is symmetric from now on: one neighbor setting applies to both sides. No
  one-sided shield, no left/right difference.
- A grounded shield is always 1x (the layer's minimum) width.
- Shielding is a checkbox, "Shielded". Shielded: none of the neighbor-switching settings apply.
  Unshielded: the user configures the neighbors' switching (polarity mode, phase, physical shift /
  stagger, timing).
- One spacing knob (`spacing_factor`) for both: signal-to-signal and signal-to-shield.
- µm/bit is a minimizable Optimize objective; `spacing_factor` and `shielded` become searchable.
- Neighbor configuration enablement, in every tab: `shielded` locked/fixed at true -> the neighbor
  switching settings are greyed out (visible, disabled); locked/fixed at false -> enabled;
  `shielded` free in Optimize or an axis of a Sweep -> enabled, because the points with
  shielded = false are solved with it. In the Solve tab the checkbox itself decides.
- Optimize has no convergence criteria; an optional maximum wall-clock runtime instead.

## Decisions (reviewer)
- `shielded: bool` is a RouteInputs field (default false), like width_factor: Solve, Sweep (an axis)
  and Optimize (a two-value knob) all see it. Shield width = layer min width; signal neighbors keep
  the victim's width.
- `[sides]` keeps `period_ns` and `timing` and gets one aggressor: `mode` (same | opposite |
  static0), `phase_deg`, `stagger`. Old `left`/`right` tables: identical -> loaded as the one
  setting (check reports the old form, check --update rewrites it); different, or a one-sided
  shield -> PlanError/ConfigError naming the difference and the new form; both `mode = "shield"`
  -> shielded = true (check --update rewrites; a problem/solve/sweep file the user owns loads with
  one warning). GUI resume states with old sides restore by the same rules.
- Neighbor switching is an operating condition, not a design choice: it is NOT an Optimize knob
  (searching it would just pick the most benign aggressor). "Freed up" = editable in the GUI.
- Track rule with unequal widths: neighbor at the smallest k >= 1 tracks with
  k*P - (W_victim + W_neighbor)/2 >= S, S = spacing_factor * min_spacing(W_victim) (the wider wire's
  width-dependent rule, long parallel run). Equal widths reduce to today's k*P - W >= S.
- µm/bit: unshielded = k * P (every bit is a copy of the victim); shielded = 2 * k_shield * P (sig |
  shield | sig | shield, each shield shared by two bits). New output `um_per_bit` ("Signal pitch",
  µm/bit) in Solve outputs, Sweep metrics, Optimize metrics/objective weights and table columns.
- Extraction: CapGeometry gets the neighbor width; Magic cap layout draws the neighbors at their own
  width; the wire RC backend seam carries it (custom backends see the field; say what a backend
  that ignores it gets). Shield taps unchanged.
- Optimize: `optimize.tol` and `optimize.restarts` are removed (old keys load with one warning, like
  budget_sims); the search restarts from a new unevaluated start whenever its local search stops
  improving, until the domain is exhausted, cancelled, or `optimize.max_minutes` (optional float >
  0; GUI field in Optimization Settings; CLI `optimize --max-minutes`) elapses -> stop status
  "time_limit" (label "time limit reached"); points in flight at the limit are cancelled and kept
  out of the results. Statuses: exhausted (whole domain evaluated; replaces "converged"),
  time_limit, cancelled, aborted, no_feasible, infeasible.

## Non-goal (for now)
Via cuts do not change um_per_bit in this feature: multi-cut vias are assumed to line up along the
routing direction, so they do not widen the bit. The user will revisit via-cut geometry and its
area cost after this batch of features lands.
