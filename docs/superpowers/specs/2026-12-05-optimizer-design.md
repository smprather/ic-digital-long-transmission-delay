# Route optimizer, and frequency-aware energy: design

Builds on the [long-haul delay design](2026-12-04-long-haul-delay-design.md),
the [sweep and plot tool](2026-12-04-sweep-plot-design.md) and the
[response surface model](2026-12-05-rsm-design.md).

**Status.** Written on 2026-12-05 from the user's request (quoted in §1).
Items marked *(call)* are the builder's calls, stated so they can be
corrected. §9 lists the open questions. Implementation comes after the RSM
plan.

## 1. Intent

The user's words:

> plan out an optimizer that will find the optimum configuration to achieve
> minimum delay, power (energy), cell area targets (or a weighted blend of
> targets). the interface should have the ability to lock down parameters as
> well. i changed my mind about subtracting leakage from the energy
> measurement, so allow a configuration of target frequency so that leakage
> has meaning. also, don't allow max-tran settings that would violate the
> frequency target. frequency should be a toml setting that can't be changed
> in the GUI, but should be shown somewhere. [...] measurements broken down
> into measuring the power of the events, and then after each rise/fall
> settles, measure the leakage for that state. then, as long as a rise and
> fall can be fit into a given period, the results can be used for that
> frequency.

There are two deliverables:
- **A. Frequency-aware energy** (§2–§4). It is useful on its own, and the
  optimizer's energy objective needs it.
- **B. The optimizer** (§5–§8).

## 2. Every probe already holds the needed measurements

No new simulation and no deck change is needed. That matters, because the
cache holds a day of RSM characterization at the frozen 0.5.0 deck. Each probe
already measures the user's decomposition, split across its two decks:

| Quantity | Where it is measured |
|---|---|
| Rise event charge `Q_r` | rise deck: `q_route`, the route-rail charge from the input edge to `t_settle` |
| Fall event charge `Q_f` | fall deck: `q_route` |
| Rise event length `w_r` | rise deck: `t_settle − QUIET_S` (the end node at 99% of its swing) |
| Fall event length `w_f` | fall deck: `t_settle − QUIET_S` |
| Leakage of the state after a rise settles, `I_hi` (input high) | fall deck: `i_init`. That deck starts in exactly this DC state. |
| Leakage of the state after a fall settles, `I_lo` (input low) | rise deck: `i_init` |

- **The stored fields keep their meaning.** `ProbeResult` stores
  `energy_*_j`, `i_init_*_a` and `t_settle_*_s`. The stored `energy_e_j` is
  `V·Q_e − V·(I_lo + I_hi)/2·w_e`, so the charge comes back exactly:
  `Q_e = energy_e_j/V + (I_lo + I_hi)/2·w_e`.
- **Neither `ProbeResult` nor its JSON changes,** so every cached probe stays
  valid. The new quantities are computed in the outputs layer, which gains
  `event_charge_c(probe, edge, vdd)`. *(call)*

## 3. The frequency setting and the energy model

- **The setting** is `[operating] frequency_ghz` in the TOML: the toggle
  rate, one full rise-and-fall cycle per period `T = 1/f`, at a 50% duty
  cycle. *(call: 50% duty; see §9)*
  - The key is required, and each shipped config sets `frequency_ghz = 0.5`.
    *(call: the value)*
  - The key is not in the probe key or `run_settings`, because it changes no
    simulation. It is recorded in each solve record.
- **The GUI shows it read-only:** `f = 500 MHz (config)`, in the status bar
  beside the config path. It also appears in the copied results text. No
  widget edits it.
- **The energy outputs**, with `V` = VDD:
  - `energy_rise_j = V·Q_r` and `energy_fall_j = V·Q_f`: the event
    energies, with no leakage subtracted.
  - `fits_period`: true when `w_r ≤ T/2` and `w_f ≤ T/2`. Shown as text, for
    example `no: rise settles in 1.31 ns > T/2 = 1.00 ns`.
  - `energy_cycle_j = V·Q_r + V·Q_f + V·I_hi·(T/2 − w_r) + V·I_lo·(T/2 − w_f)`.
    It is defined only when `fits_period`, and is otherwise None.
  - `power_w = energy_cycle_j · f`, replacing `power_per_ghz_w`.
  - `leakage_w = V·(I_lo + I_hi)/2`, as now.
  - `energy_per_mm_j` uses `energy_cycle_j`.
  - `ideal_ratio = (V·Q_r + V·Q_f)/(C_sw·V²)`, from the event energies only.
- **The deck-format version.** `run_settings` and the probe key now carry
  `DECK_FORMAT = "0.5.0"` (`deck.py`) under the key name `version`, in place
  of `__version__`.
  - The payload stays byte-identical, so no probe misses.
  - Later package versions no longer invalidate the cache.
  - `DECK_FORMAT` changes only when the deck text or a measurement's meaning
    changes.
  - The package moves to 0.6.0 with deliverable A.

## 4. A max-tran limit must fit the period

- **The bound.** One transition can fill at most half a period. The deck's
  ramp arithmetic (`ramp_seconds`) gives the bound:
  `tran_max(f) = (T/2) · ((upper − lower)/100) / slew_derate`, taking the
  stricter of the rise and fall thresholds.
- **Where it applies:**
  - **GUI.** The max-tran slider's upper end is
    `min(tran_bounds_ns(...).high, tran_max(f))`, snapped down to the grid.
    The slider's tooltip names the cause when the frequency is the limit.
  - **Config.** A `default_max_tran_ns` above `tran_max(f)` is a
    `ConfigError` at load.
  - **CLI.** `solve --max-tran-ns` above the bound is a `RouteError` naming
    both numbers.
  - **Sweep.** Max-tran values above the bound are skipped, with the reason
    `exceeds the frequency bound <x> ns`, under the sweep's skipped-point
    rules.
- **The bound is necessary but not sufficient.** A long route can meet its
  max-tran limit and still settle later than T/2. Such a solve is still
  reported, with `fits_period` showing "no", and the optimizer treats it as
  infeasible.

## 5. Optimizer: what is optimized

- **The knobs** are every `RouteInputs` field plus the repeater count N.
  Each knob is either free or locked to a value.
  - **Locked by default** *(call)*, because they describe the problem rather
    than the design: `length_um`, `end_load`, `supply_pin_ohms` and
    `cap_multiplier`, at the Solve tab's current values.
  - **Free by default:**
    - the cell (`vth`, `family`, `drive`);
    - the metal (`layer`, `ground_plane`, `over_layer`);
    - `width_factor`, `spacing_factor` and `via_cuts`;
    - N.
  - Values come only from the slider grids (`grid.py`), so every candidate
    can be solved and shown as-is.
- **N is a knob.** `solve` picks the smallest N that meets max-tran. That is
  the area-optimal N, but delay can keep falling with more stages. The
  optimizer searches N ≥ N_min(max-tran), with max-tran as a constraint.
  Polarity is fixed the way `solve` fixes it.
- **The constraints:**
  - the max-tran limit (§4 bound included);
  - `fits_period`;
  - optional caps: worst delay ≤ D, cycle energy ≤ E, cell area ≤ A.
- **The objective** is a weighted blend, minimizing
  `Σ wᵢ · mᵢ / refᵢ` over the metrics
  `m = (delay_worst_s, energy_cycle_j, area_um2)`.
  - `refᵢ` is that metric for the Solve tab's current route, solved
    exactly. A weight is therefore dimensionless, and "1.0" means "as good
    as now". *(call)*
  - A single target is one weight of 1 and the others 0.
- **The result** has three parts:
  - the best verified design;
  - every verified candidate;
  - their Pareto front over the three metrics.

## 6. Optimizer: how it searches

- **The RSM is extended** (deliverable B1) to predict the optimizer's
  metrics. The RSM v1 non-goals of energy and leakage move in here. Each
  model fits the existing probes, with no new simulation:
  - **Event charge per edge:** `Q = V·(C_wire + Σ C_in) + N·q_cell(cell, edge, slew)`.
    It is linear in the physics; `q_cell` is a per-cell, per-edge linear
    function of log input slew. Fitted by least squares, with the residual
    spread as σ. *(call)*
  - **Leakage per state:** `I = Σₖ i_cell(cell, input level at stage k) + i_end`,
    exactly linear. Fitted by least squares.
  - **Event length** `w`: the chained delay plus `κ·`(the last stage's
    slew), with κ fitted per cell and edge.
  - **Area:** exact, as now.
- **Search** *(call)*:
  1. **Screen.** Enumerate the free knobs' grid product. Width and spacing
     are thinned to at most 12 values each, by `grid.spaced`. For each
     configuration, scan N from N_min to `max_stages` through the RSM chain,
     with all N vectorised. Score each candidate's objective at its lower
     confidence bound (−2σ) and keep the best K = 20 that satisfy the
     constraints at their mean.
  2. **Verify.** Simulate each of the top K exactly: a probe at that N, and
     the polarity fix when one is needed. The cache answers repeats.
     Compute the exact metrics and the objective.
  3. **Refine.** While an unverified candidate's optimistic objective beats
     the best verified one and the simulation budget remains, verify that
     candidate next.
  4. **Report** the best verified design and the Pareto set. A candidate
     the RSM flags as extrapolated is verified before it can win.
- **Without a model**, a "direct" mode does coordinate descent on the free
  knobs with exact solves within the budget. It is meant for small free
  sets. *(call)*
- **Speed target** *(call)*: the screen finishes in under 60 s for the
  default free set, and each verification costs one solve.

## 7. Interfaces

- **CLI:** `longhaul optimize --config X --opt opt.toml [--budget-sims N] [--direct] [--out DIR] [--html]`.
  - The optimization file holds:
    - `[objective]` weights `delay`, `energy` and `area`;
    - `[constraints]` with `max_tran_ns`, `delay_ns`, `energy_pj` and
      `area_um2`;
    - `[lock]` with a value per locked key (the defaults of §5 are implied);
    - `[free]`, a list that unlocks keys;
    - `[search]` with `top_k` and `budget_sims`.
  - The output, written like a sweep's:
    - `optimize.toml`, with provenance;
    - `candidates.csv`, with one row per verified candidate: every knob,
      the exact metrics, the objective, `pareto` and the RSM prediction
      beside the exact value;
    - `pareto.png`, with the three pairwise metric scatters and the front
      highlighted;
    - `pareto.html`.
  - The exit codes are those of the sweep: 0, 1, 2 and 130.
- **GUI:** an "Optimize" tab beside "Solve" and "Sweep".
  - A knob table: a lock box per knob, with the locked value taken from the
    Solve tab.
  - Weight sliders, from 0 to 1 by 0.05.
  - Constraint fields, and a budget field.
  - Run and Cancel.
  - A progress line: screen, then verify k/K.
  - A results table, sortable, with the Pareto rows marked.
  - The Pareto scatters.
  - "Apply to Solve tab".
  - The frequency shows read-only here too.
- **Python:** `optimize(tech, model, problem, cancel, progress) -> OptimizeResult`,
  for scripted use.

## 8. Testing and acceptance

- **Frequency and energy:**
  - The charge recovery is exact on stored probes (`rel=1e-12`).
  - `energy_cycle_j` at a hand-computed f.
  - `fits_period` on both sides of T/2.
  - `tran_max(f)` against the ramp arithmetic.
  - The GUI slider's capped upper end, and a refused config default.
  - The `DECK_FORMAT` swap leaves the probe keys of a fixed route unchanged:
    a golden key in the test.
- **The optimizer:**
  - On a fake model with a known optimum, the screen finds it.
  - Locked knobs never move.
  - Constraints are honored.
  - The refine loop stops at the budget and when no optimistic candidate
    remains.
  - The Pareto set is correct on a hand-built table.
- **Acceptance** *(call)*, on the real model and cache, for three objectives
  (delay only, energy only, an equal blend) at three lengths (1, 5 and
  15 mm):
  - The optimizer's best verified design is no worse than the best design
    in a sweep of the same free knobs at that length.
  - Each run uses at most 40 solves.

## 9. Open questions for the user

1. **The duty cycle.** Is 50% right, or should the duty cycle be a setting?
2. **Latency against the period.** "A rise and fall fit into a period"
   bounds the whole route's settle time by T/2.
   - A repeated wire can carry several edges in flight. Its throughput is
     bounded by each stage's transitions, not by the end-to-end latency.
   - Should a long route at a high f be infeasible, as specified here, or
     only its stages bound?
3. **Activity.** Is the toggle rate 1 per cycle, the worst case, intended?
   Or should an activity factor scale the event energies?
4. **The default frequency** of 0.5 GHz.

## 10. Sequencing

- **A. Frequency and energy:** `[operating] frequency_ghz`, the outputs, the
  §4 bound everywhere, `DECK_FORMAT`, and version 0.6.0.
- **B1. RSM energy, leakage and event-length models,** after RSM v1.
- **B2. The optimizer engine.**
- **B3. The CLI.**
- **B4. The GUI tab.**
- **B5.** Acceptance runs, and a report.
