# Start the stage scan from a Liberty estimate

## Intent

The solver scans stage counts from N=1 upward until the worst transition meets
max-tran. Long routes spend most of their probes on counts that cannot pass
(the default 5 mm route probes N=1..10 to find 10), and active side-geometry
probes are much dearer than lumped ones. Start the scan near the answer
instead, from the repeater's Liberty transition tables.

## Requested method (the user's)

1. From the repeater cell's Liberty data, find the load whose output
   transition equals max-tran.
2. Count the stages needed to keep each stage's load below that load.
3. With active side geometries, double every lateral coupling cap for Miller,
   whatever each neighbor's mode (same, opposite, static, shield).
4. Start the scan there instead of at N=1.

## The estimate

- **Load limit `C_lim`.** For each `rise_transition` and `fall_transition`
  table of the repeater's input-to-output timing arcs, take the transition at
  an input transition of max-tran, at every load index (the table's own
  interpolation, linear extrapolation). Then find the load at which it equals
  max-tran, piecewise-linear along the load axis, extrapolating linearly past
  either end. `C_lim` is the smallest over all tables. max-tran is already in
  Liberty table units (solve compares it with the measured transition divided
  by `slew_derate`), so no threshold conversion.
- **Stage load.** `c_eff * L / N + C_in`, with `C_in` the repeater's input pin
  cap. `c_eff` is the wire's total cap per um (ground and coupling, cap
  multiplier applied) for an ordinary run. With active sides it is the
  ground cap (multiplier applied) plus twice the total lateral coupling,
  taken unscaled as the active circuit takes it.
- **Start.** `N0 = ceil(c_eff * L / (C_lim - C_in))`, clamped to
  `[1, max_stages]`. If `C_lim <= C_in`, `N0 = max_stages`.
- **Fallback.** No transition table, or no wire model (a cancelled
  preparation, a test stand-in): `N0 = 1`, which is today's scan.

Checked on `configs/sg13cmos5l_slow.toml` (buf_4, Metal4, 0.5 ns):
`C_lim` = 308 fF (the rise table; fall gives 386 fF).

| Route | Estimate | Real answer |
|---|---|---|
| 5 mm, plain | 9 | 10 |
| 2 mm, active, both opposite | 6 | 6 |
| 2 mm, active, both same | 6 | 2 |

Wire resistance makes the plain estimate a little low, which the upward scan
absorbs. Same-direction neighbors cancel most of the coupling, so the flat
2x overshoots there.

## The scan

- **Upward from the estimate.** The scan's floor is `N0`. When probes run
  in parallel (batch > 1), the first batch also takes `N0 - 1`, so a pass
  at `N0` is certified in that batch. A count is certified as before, but
  every count from the floor up must have an outcome, not every count from 1.
- **Downward when it overshoots.** If the floor itself passes, the answer is
  below it. Search between the largest known fail (0 at first) and the
  smallest known pass, a round at a time, until the two are adjacent. When
  the gap holds at most `batch` counts, a round probes them all. Otherwise
  the first round probes the `batch` counts just below the pass (a small
  overshoot is the common case), and later rounds probe `batch` counts
  spread evenly across the gap. With batch 1 (the optimizer) that is one
  step down, then bisection.
- **Same answer as today.** This relies on the worst transition never rising
  as N rises, which holds physically: more stages means less load per stage
  and faster inputs. The N=1 scan never needed that assumption. An
  infeasible count counts as a fail. A simulation failure anywhere in the
  search blocks the answer, as a failure below the answer does today.
- **Unchanged:** the polarity fix (restorer or next even N), the reuse of
  speculative even probes, the cannot-meet fallback (the best probed count),
  cancel and budget handling.
- **Recorded:** `SolveResult.start_n` (and `start_n` in the solve record),
  so a sweep can show how close the estimate was.
- **Reported:** one progress and log line before the first probe, e.g.
  `starting at N=9: buf_4 reaches 0.5 ns at 308 fF; wire 515 aF/um`, plus
  `(coupling doubled for active neighbors)` when that applies, or the
  fallback's reason.

## Calls (mine)

- "2x for all caps" read as: double the lateral coupling caps; ground cap
  is not Miller-affected.
- The downward search exists so the answer stays the smallest passing N.
  In same-direction active mode it costs a few extra probes compared with
  N=1 (at 2 mm: about 4 to 6 against 2).
- The estimate ignores wire R, via R and the end load: the scan corrects them.
- Not in run settings or probe keys: the answer does not change, so no cache
  misses.
- No GUI control. One config key, `[solve] scan_start = "liberty"` (the
  default) or `"one"` (today's scan from N=1): an escape hatch should a
  route ever break the monotonic assumption, and the handle the existing
  scan tests use. It is not in the probe key or the run fingerprint, since
  the answer does not change.

## Non-goals

- Using the estimate to skip simulation, or as a result.
- LVF sigma in the estimate.
- Mode-aware Miller factors.
