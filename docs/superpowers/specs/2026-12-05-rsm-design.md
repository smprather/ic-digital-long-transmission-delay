# Response surface model (RSM): design

Builds on the [long-haul delay design](2026-12-04-long-haul-delay-design.md),
[addendum 1](2026-12-04-long-haul-delay-addendum-1.md) and the
[sweep and plot tool](2026-12-04-sweep-plot-design.md).

**Status.** Written on 2026-12-05 for the user's goal "plan and finish the RSM
feature; in parallel, start launching the SPICE sims that will feed it".
- Items marked *(user)* come from the user's earlier direction, recorded in
  `docs/superpowers/2026-12-04-handoff.md`.
- Items marked *(call)* are the builder's calls, stated so they can be
  corrected.
- The plan is [`../plans/2026-12-05-rsm.md`](../plans/2026-12-05-rsm.md).
- One question is still open from that handoff: what the future optimizer will
  optimize, and over which knobs. This design does not depend on the answer.

## 1. Intent

The RSM gives a fast, continuous prediction of a route's repeater count,
delay and worst transition, with its own uncertainty. It covers points between
the simulated grid points and beyond them. *(user)* The RSM serves two uses:

- **Bridging the quantized gaps for a future optimizer** *(user)*. The RSM
  answers in milliseconds where a solve takes seconds, and it accepts any
  value, not only slider-grid values.
- **Sweep overlays** (sweep spec §11). Predicted curves with an uncertainty
  band are drawn between the simulated points of a sweep.

## 2. Goals, non-goals, anti-goals

- **Goals:**
  - **A stage-level surrogate** *(user)*. One repeater stage is modelled, and
    a route is predicted by chaining stages, using the same rule `solve` uses.
  - **Electrical-space inputs** *(user)*. The wire geometry reduces to r/µm,
    c/µm and via resistance, so the model never sees width, spacing or
    layer names.
  - **A Gaussian process** *(user)*, so every prediction carries its own
    uncertainty.
  - **Training only from simulations whose `run_settings` match the current
    config.** That covers the PVT, the reduction, the tools, the files and
    the version. *(call)*
  - **Commands:** `longhaul rsm fit`, `predict` and `validate`, a Python API
    for the optimizer, and the sweep overlay in the CLI and the GUI.
- **Non-goals for this version:**
  - Energy and leakage. They are left for a later version.
  - Area. Area is already exact arithmetic: cells times cell area.
  - The optimizer itself.
  - A surrogate for c/µm against geometry. Magic's extraction is cached, so a
    new geometry costs one extraction.
  - More than one corner per model. A model belongs to one config, as a
    solve does.
- **Anti-goals:**
  - A model used with settings other than those of its training data.
  - Showing an extrapolated prediction as if it were interpolated.
  - Training on failed, cancelled or unreadable probes.
  - An RSM that hides its error. `validate` reports it against the
    simulated solves, and acceptance is measured, never assumed.

## 3. Approaches considered

| Option | Trade-off | Outcome |
|---|---|---|
| A. A route-level GP over the route inputs | N is a step function of the inputs. A GP smooths across the steps and mis-predicts delay next to them. Each solve gives one sample. | Rejected |
| B. A stage-level GP, chained into routes | A probe of N stages gives N samples per edge. The targets are smooth. Any length or limit works. Composition reproduces the solve rule exactly. | Chosen *(user)* |
| C. A polynomial (classic RSM) on the stage features | It gives no uncertainty, and a polynomial fits poorly when stage length spans three decades. | Rejected |

## 4. Training samples

- **Per-stage delays** *(call)*. Each deck adds the measurements `d_1 … d_N`:
  - `d_1` runs from `in` at the input threshold to the first stage end at the
    delay-target swing;
  - `d_k` runs from stage end k−1 to stage end k, both at the swing level;
  - a restorer adds `d_{N+1}`, measured at its output.
  - Because the crossings are shared, `Σ d_k = delay`, and a test checks it.
  - Probes carry `stage_delay_rise_s` and `stage_delay_fall_s`.
  - The deck text changes, so the version goes to **0.5.0** and older probes
    miss.
- **A sample** is stage k of one probe for one input edge. Its parts:
  - **The cell:** the route cell, or the restorer for stage N+1.
  - **The stage's input edge,** which flips at every inverting cell.
  - **The features** (below).
  - **The targets:** the stage delay `d_k` and the stage-end transition
    `tr_k`.
- **Features** *(call)*, all continuous:
  - `L_s`: the stage's wire length in µm;
  - `slew_in`: the deck's input ramp transition for stage 1, and `tr_{k−1}`
    after that;
  - `r` and `c`: the wire's r/µm and c/µm, with the cap multiplier;
  - `via`: the via resistance in the stage's path, up plus down, with the
    end down-via on the last stage;
  - `supply`: the supply pin resistance;
  - `load`: the capacitance at the stage end. That is the next route cell's
    input, the end-load input, the restorer input, the restorer's own fanout
    load, or 0 for an open end;
  - `first`: 1 for stage 1, whose input is the ideal ramp, otherwise 0.
- **The restorer stage** (N+1) has no wire, and its load is fixed by the
  config's `[polarity]` fanout. Its samples go to a separate restorer model,
  whose only inputs are `slew_in` and `supply`. *(call)*
- **Source.** The samples come from `probes.jsonl` records whose `settings`
  equal `run_settings(tech)`, the config path aside (a farm or a frozen
  checkout reads the same config from another path), with duplicate probe keys removed. The wire
  features are recomputed from each record's route through the wire model,
  which uses the cached Magic extraction. *(call)*

## 5. Model

- **One GP per cell, input edge and target** (delay and slew). With the
  shipped catalog that is 10 cells × 2 edges × 2 targets, plus the restorer's
  2 edges × 2 targets. *(call)*
- **A physics prior** *(call)*. Each target is modelled as `log(y / y0)`,
  where `y0` is an Elmore estimate of the stage:
  `y0_delay = 0.69·R_d·(cL + C_load) + 0.38·rL·cL + 0.69·rL·C_load`, with
  `R_d` the cell's `drive_ohms` plus `via` plus `supply`, and
  `y0_slew = 2.2 / 0.69 · y0_delay`. The GP then learns a smooth correction,
  which also extrapolates sanely.
- **GP inputs:** log `L_s`, log `slew_in`, log `r`, log `c`, `via`,
  `supply`, log(`load` + 1 fF) and `first`, each standardised.
- **Kernel:** constant × RBF with one length scale per input (ARD), plus white
  noise. The model is scikit-learn's `GaussianProcessRegressor`, with
  `normalize_y=True` and 2 optimizer restarts. *(call)* New dependency:
  scikit-learn.
- **Training size.** At most 1500 points per model, chosen as a seeded random
  subsample stratified on `L_s` deciles. Up to 20% of the remainder is kept
  aside as that model's held-out check. *(call)*
- **Domain.** Each model records the training minimum and maximum of every
  feature. A prediction that falls outside them by more than 5% of the range
  is flagged `extrapolated`.

## 6. Prediction: chaining stages into a route

- `predict_route(model, tech, route, max_tran_ns) -> RsmPrediction` builds the
  wire with `tech.wire`, gathers the cell facts, and calls
  `predict_electrical`.
- `predict_electrical(model, cell, end, r, c, via_up, via_down, via_down_end, supply, length_um, max_tran_ns, max_stages)`
  is the optimizer's entry point. It works without a `Tech`.
- **The chain.** For each candidate N, and for each input edge:
  - stage 1 takes the ramp as its input slew;
  - every later stage takes the slew the previous stage predicted;
  - the edge flips at each inverting cell;
  - the delays add up, and the worst transition is the largest predicted
    slew.
  - All N run together, vectorised over the stage index.
- **Choosing N.** N\* is the smallest N whose worst transition is at or under
  the limit, the same rule as `solve`.
- **Polarity.** An inverter whose N\* is odd takes one of two fixes:
  - **Even:** the smallest passing even N above N\*.
  - **Restorer:** the N\*-stage chain plus a restorer stage, predicted by
    the restorer model. A restorer whose predicted output
    slew exceeds the limit is not used.
  - The fix with the lower worst delay wins, as in `solve`.
- **Uncertainty** *(call)*.
  - Each stage has a σ in log space. A route delay's σ is
    `sqrt(Σ (d_k·σ_k)²)`, which ignores how slew errors propagate down the
    chain.
  - N\* comes with a band, `n_low..n_high`: the smallest N that passes with
    the worst transition at −2σ and at +2σ.
- **Result:** `RsmPrediction` holds:
  - `n_stages`, `n_low` and `n_high`;
  - `delay_rise_s` and `delay_fall_s`, each with its σ;
  - `worst_tran_s` and its σ;
  - `polarity_fix`;
  - `extrapolated`, plus the features that were outside the domain.
- **Speed target:** under 0.5 s per route on this workstation, against a
  solve's seconds to minutes. *(call)*

## 7. Storage

- A model lives at `<cache_dir>/rsm/<id>/`, where `<id>` is the first 16 hex
  digits of a digest of `run_settings(tech)` without its `config` key. The directory holds:
  - `model.pkl`: the fitted GPs and their domains;
  - `meta.json`: the settings digests, the scikit-learn and longhaul
    versions, the sample counts per model, the fit date, and the held-out
    errors.
- Loading refuses a model whose settings digest or scikit-learn version
  differs from the current ones, with the message
  `retrain with: longhaul rsm fit --config <path>`. *(call)*

## 8. Commands and integration

- `longhaul rsm fit --config X [--max-per-model 1500]`
  - Prints the samples found and used per model, and each model's held-out
    error.
  - Exit codes: 2 when there are no samples for the current settings, 0
    otherwise.
- `longhaul rsm predict --config X [--set k=v ...] [--max-tran-ns T] [--json]`
  prints N\* with its band, the delays ±σ, the worst transition, the polarity
  fix and any extrapolation flags.
- `longhaul rsm validate --config X`
  - It compares the RSM with every `met` solve in `solves.jsonl` at the
    current settings, and reports:
    - how often N\* matches exactly, and how often within ±1;
    - the worst-delay error as a median, a 95th percentile and a maximum;
    - the worst-transition error.
  - It writes `validation.csv` beside the model.
  - It is the honest measure: solves whose probes trained the model are
    marked "in-sample", and the summary splits by that marker.
- **The sweep overlay.** `longhaul sweep --rsm`, and an "RSM overlay" check box
  in the Sweep tab. It covers the timing outputs, `n_stages` and
  `worst_tran_s`.
  - A numeric x gets a dashed predicted line on 100 evenly spaced x values
    across the plan's range, with a ±2σ band.
  - A categorical x gets a hollow diamond at each x.
  - Extrapolated stretches are drawn dotted.

## 9. Characterization: the design and the launchers

- **The sample design** (`src/longhaul/rsm_design.py`) is a deterministic,
  space-filling list of routes. Route i is drawn from a RNG seeded with
  `(seed, i)`, so any prefix of the design is a random sample of the space,
  and any range of indices can run anywhere and land the same routes.
  *(call)*
  - Each draw picks the cell, a log-uniform length snapped to
    `length_step_um`, the layer, a valid plane and over, and the width,
    spacing, cap multiplier, supply R, via cuts (feasible ones only), end
    load and max-tran limit.
  - The value lists come from `[rsm.design]` in the config.
- **The local worker:** `longhaul rsm worker --config X --start S --count C`
  solves design routes S to S+C−1 in order. It writes its progress to
  `<cache>/rsm/progress/<S>-<C>.jsonl` and skips routes already listed there,
  so a restart resumes. Each solve already uses every core it is given.
- **The LSF launcher** *(user, 2026-12-05)* is built without a farm to test
  on. It submits one job array, `bsub -J "longhaul-rsm[1-K]%M" ...`, so a
  single launch covers the whole range.
  - **Each array element is one worker**, and solves `points_per_job` design
    routes. Each route is a whole solve, so it runs many SPICE decks.
  - The element finds its range from `$LSB_JOBINDEX`.
  - `longhaul rsm launch --config X --start S --count C [--dry-run]` prints or
    runs the `bsub` command.
  - **Configured in the TOML** *(user)*:

    ```toml
    [rsm.design]
    seed = 20261205
    length_um = [100.0, 20000.0]        # log-uniform, snapped to [path] length_step_um
    width_factors = [1.0, 1.0, 1.0, 1.5, 2.0, 3.0, 5.0, 10.0]   # repeats weight a value
    spacing_factors = [1.0, 1.0, 1.0, 1.5, 2.0, 3.0, 5.0, 10.0]
    max_tran_ns = [0.1, 0.15, 0.2, 0.3, 0.5, 0.75, 1.0, 1.5]
    end_load_probability = 0.75

    [rsm.lsf]
    command = ["longhaul"]       # argv prefix that starts longhaul on a farm node
    queue = "normal"
    points_per_job = 200         # design routes per array element
    max_running = 50             # the %M limit on running elements
    slots = 8                    # bsub -n: cores, and so ngspice processes, per element
    memory_mb = 8000             # -R "rusage[mem=...]"
    log_dir = "lsf-logs"         # under the cache dir: %J.%I.out and .err
    cache_dir = ""               # the shared cache the elements write; "" = the default
    bsub_options = []            # extra bsub arguments, passed verbatim
    ```

  - **The shared cache.** Every element writes probes and `solves.jsonl` to
    `cache_dir`, which must be on a filesystem all the farm nodes share.
    - Probes publish with an atomic rename.
    - The JSONL appends take an `flock`, which NFSv4 honours. On a
      filesystem that ignores locks, the appends can interleave. That is a
      known limit of this first version.

## 10. Training data: the simulations

These start once 0.5.0 lands, and run in the background all day while the RSM is
built *(user: "you should be running spice sims basically all day")*.
- They run the §9 design. Until `longhaul rsm worker` exists, a scratch
  driver with the same drawing rules runs it from a frozen checkout.
- They are topped up with ordinary `longhaul sweep` runs of committed sweep
  files under `rsm/sweeps/`, so the sweep plots have dense curves to
  overlay. *(call)*

- **Each sweep groups by `max_tran_ns = [0.1, 0.5, 2.0]`.** Only the tightest
  limit adds probes, and the tight one forces large N, which means short
  stages. The loose one costs nothing.
- **The sweep files:**
  - `length.toml`: x length from 200 to 20000 µm, by family × drive.
  - `wire.toml`: x width factor from 1 to 10, by layer × drive [1, 4, 16], at
    5 mm.
  - `cap.toml`: x spacing factor from 1 to 10, by cap multiplier
    [1.0, 1.5, 2.0] × drive [1, 4, 16], at 5 mm.
  - `supply.toml`: x supply R from 0 to 200 Ω, by family × drive, at 5 mm.
  - `ends.toml`: x length, by end load × via cuts × family, at drive 4.
- Each file stays within its `max_points` budget, and the runs go one after
  another, because each solve already uses every core.

## 11. Testing

- **Unit tests,** with no tools:
  - samples built from synthetic `probes.jsonl` records, checking the
    features, the edges and the restorer stage;
  - a GP fitted to an analytic stage function, which recovers it within 2% in
    the interior and flags points outside its domain;
  - chaining with the GP replaced by the true function, which reproduces a
    hand-computed chain exactly, including N\* and both polarity fixes;
  - storage, which refuses a model whose settings differ;
  - the CLI, driven with fakes.
- **Slow tests:**
  - `Σ d_k == delay` on real decks, for a buffer, an inverter and a restorer
    end;
  - fit and validate end to end on a small real sweep.
- **Acceptance** *(call)*. These are measured on held-out `met` solves by
  `validate`:
  - N\* exact for at least 85%, and within ±1 for at least 95%;
  - worst-delay error with a median of at most 2% and a 95th percentile of
    at most 5%.
  - A miss is reported with its numbers and its cause, never tuned away.

## 12. Sequencing

1. Per-stage delays and version 0.5.0. They were delivered as sweep-plan
   Task 1b, commits 62e4c5b and 2d02ab5, together with `.nodeset` on every
   cell output.
2. Launch the training sweeps.
3. The sample loader, the model and storage, the chaining, the commands, and
   the overlay.
4. Fit and validate on the simulated data, and report against §11.

## 13. Left to the builder

- The internal data structures, beyond the interfaces named here.
- The exact subsampling seed and strata.
- The overlay's styling, within the sweep plot palette.
