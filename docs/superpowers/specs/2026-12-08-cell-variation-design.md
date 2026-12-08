# Cell variation, RSS bounds and arrival-window optimization — design

## Intent

Longhaul reports one measured worst-case delay per route. Add Liberty Variation
Format (LVF) cell delay variation so each stage gets a 1σ early and late spread,
report whole-route RSS sigma and the early/late arrival window, and let the
optimizer trade worst-case delay against arrival-window uncertainty.

## Decisions

- **Source of truth.** `ocv_sigma_cell_rise` / `ocv_sigma_cell_fall` tables,
  read through `liberty_tools.TimingArc.sigma_tables()` (open-eda-file-tools
  #31). No local Liberty reader and no text scraping.
- **Early vs late.** Early and late are both reported measurements. Only late
  (worst-case) drives optimization. Early is kept because the synthetic lib
  should exercise both LVF forms and because the early bound defines the
  arrival window; it is never an optimization objective by itself.
- **Deck input slew.** The first stage input slew is the run's max transition
  limit (`max_tran_ns`), not the cell's minimum slew. A probe is therefore
  limit-specific: the probe key includes the limit, and a sweep preview only
  reuses a solve recorded at the same limit.
- **Stage operating point.** For stage k:
  - input slew = previous stage's measured transition; stage 1 = `max_tran_ns`;
  - load = wire segment total capacitance **without `cap_multiplier`** plus the
    next stage's input capacitance (end structure or restorer load at the end);
  - output edge = the actual edge at that stage (rise/fall, inverted per cell);
  - the restorer stage is included in the chain.
- **RSS.** Per edge, `σ_early = sqrt(Σ σ_early,k²)` and
  `σ_late = sqrt(Σ σ_late,k²)` over the route from A to B. Sigma is not a
  worst-of-rise/fall operation.
- **Critical edge and the five numbers.** The critical edge is the edge with
  the largest **late** delay. All five headline numbers describe that edge:
  - base delay = its nominal measured delay;
  - early delay = base − N·σ_early;
  - late delay = base + N·σ_late;
  - early sigma = its RSS σ_early;
  - late sigma = its RSS σ_late.
  Window = late − early = N·(σ_early + σ_late). With `N = 0` the bounds
  collapse onto the base and the window is 0; the reported 1σ spreads stay as
  measured, since N scales the bounds, not the measurement. A library without
  LVF data has zero spreads, so early = late = base and window = 0 at any N.
  `delay_worst_s` stays the maximum nominal delay and remains available even
  when the late-critical edge is the other one; the five numbers name their
  edge's base explicitly in JSON. Per-edge early/late/sigma and per-stage
  arrays are also exported.
- **N-sigma.** `[variation] sigma`, default 3.0, finite and ≥ 0; `0` disables
  variation. It is a GUI control and a run setting, never an optimizer search
  knob. Raw per-stage sigmas are cached in the probe, so changing N re-derives
  outputs without resimulating.
- **Outputs.** Add `delay_early_s`, `delay_late_s`, `sigma_early_s`,
  `sigma_late_s`, `window_s`; keep `delay_worst_s` as the base delay. All are
  available in the results panel, CLI/JSON, sweep CSV and plots, and the
  optimizer exports.
- **Optimizer.** `delay` means late delay. Add `window` as a weighted metric
  (`[objective] window`, default 0; GUI weight row). The Pareto front covers
  delay, window, energy and area. `window` has no cap and is not searchable.
- **GUI.** A global N-sigma control next to Max tran. The Solve panel shows
  base, early, late, early sigma, late sigma and window. The Optimize table
  shows late delay (the objective), base delay, window and both sigmas; the
  existing base delay stays available.
- **Synthetic development library.** Copy the vendored IHP slow lib into
  `src/longhaul/demo/ihp-sg13cmos5l/liberty-variation/`, adding
  `ocv_sigma_cell_rise`/`ocv_sigma_cell_fall` early (2 %) and late (3 %) tables
  at every NLDM point. Commit the generator script, the generated lib and
  `src/longhaul/demo/demo-variation.toml`; leave the existing demo lib and
  config untouched.
- **Out of scope.** Transition variation, moments-based LVF
  (skewness/kurtosis/mean-shift), and optimizing early arrival by itself.

## Data flow

```
[variation] sigma ──> SolveResult.variation_sigma
                          │
probe (limit-specific deck, input slew = max_tran)
  → per-stage d_k, tr_k
  → Cell.variation lookup at (slew, unscaled load, output edge)
  → per-stage 1σ early/late arrays (ProbeResult, cached)
  → outputs: per-edge base/σ → critical edge → base/early/late/σ/window
  → optimizer: delay = late, window = late − early
```

## Constraints

- No LVF data must behave exactly like `N = 0`: early = late = base, sigmas and
  window = 0.
- Changing N must not invalidate probe caches or rerun simulation.
- The unscaled capacitance is only for the LVF lookup; the simulated wire model
  keeps using `cap_multiplier` unchanged.
- The max-tran deck fix changes every probe's deck text and key; existing
  caches are expected to miss once.
- The synthetic lib must parse with `liberty_tools` and expose early and late
  sigma tables for every catalog cell.
