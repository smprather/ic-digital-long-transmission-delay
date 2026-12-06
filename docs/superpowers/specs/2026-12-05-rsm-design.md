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
  band are drawn over a sweep's simulated curves, predicted at the same
  points (§8).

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
  - Training on failed, cancelled or unreadable probes, or on a probe of a
    held-out route (§5).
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
    input, the end-load input, one restorer input, or 0 for an open end;
  - `first`: 1 for stage 1, whose input is the ideal ramp, otherwise 0.
- **The restorer stage** (N+1) has no wire. Its load is fixed by the
  config's `[polarity]` fanout: `fanout · C_in`, the `fanout` copies of its
  own input that the deck hangs on it (deck.py:279). Its samples go to a
  separate restorer model, whose only inputs are `slew_in` and `supply`; the
  load enters only through the prior (§5). *(call)*
- **Source.** The samples come from `probes.jsonl` records whose `settings`
  equal `run_settings(tech)`, the config path aside (a farm or a frozen
  checkout reads the same config from another path). The wire features are
  recomputed from each record's route through the wire model, which uses the
  cached Magic extraction. *(call)*
  - The loader never raises on a record. It skips each unusable record under
    the first reason it meets, in this fixed order, and counts it: unreadable
    line; no stage delays (before 0.5.0), which also takes records with no
    `settings`; other settings; bad record (the route, cell, end or wire
    cannot be rebuilt, or the stage arrays have the wrong length); stale
    probe; non-positive stage delay; duplicate probe (the first is kept).
  - A probe is stale when its stored key differs from the key recomputed
    from today's inputs, exactly as `probe` computes it: the wire ends on the
    end cell's pin, the restorer's for a restorer end. Its features would not
    match what was simulated.

## 5. Model

- **One GP per cell, input edge and target** (delay and slew). With the
  shipped catalog that is 10 cells × 2 edges × 2 targets, plus the restorer's
  2 edges × 2 targets. *(call)*
- **A physics prior** *(call)*. Each target is modelled as `log(y / y0)`,
  where `y0` is an Elmore estimate of the stage. For a route stage, with
  `R_d` the cell's `drive_ohms` plus `via` plus `supply`,
  `tau = R_d·(cL + C_load) + rL·cL/2 + rL·C_load`. For the restorer stage,
  `tau = (drive_ohms + supply)·fanout·C_in`: it drives `fanout` copies of its
  own input. Then `y0_delay = 0.69·tau + 0.5·slew_in` (a wire term of
  `0.345·rL·cL`) and `y0_slew = 2.2·tau + 0.5·slew_in`. The GP then learns a
  smooth correction, which also extrapolates sanely.
- **GP inputs:** log `L_s`, log `slew_in`, log `r`, log `c`, `via`,
  `supply`, log(`load` + 1 fF) and `first`, each standardised.
- **Kernel:** constant × RBF with one length scale per input (ARD), plus white
  noise. The model is scikit-learn's `GaussianProcessRegressor`, with
  `normalize_y=True` and 2 optimizer restarts. *(call)* New dependency:
  scikit-learn.
- **Holdout, then training size** *(call)*. The holdout is by route, not by
  sample. A route is held out when
  `int(sha256(canonical JSON of its route dict)[:8], 16) % 5 == 0`, which is
  about 20% of routes. The route dict holds no limit, so a route's probes and
  its solves at every limit are held out together. No probe of a held-out
  route trains a model; each model scores its held-out samples. The holdout
  comes first. The rest is then subsampled to at most 1500 points per model,
  seeded and stratified on `L_s` deciles (on `slew_in` for the restorer,
  which has no wire).
- **Domain.** Each model records the training minimum and maximum of every
  feature. A prediction that falls outside them by more than 5% of the range
  is flagged `extrapolated`.

## 6. Prediction: chaining stages into a route

- `predict_route(model, tech, route, max_tran_ns) -> RsmPrediction` builds the
  route's facts with `stage_facts(tech, route, end)`, which reads the wire from
  `tech.wire`, and calls `predict_electrical`.
- `predict_electrical(model, facts: StageFacts, max_tran_ns) -> RsmPrediction`
  is the optimizer's entry point. It works without a `Tech`:

  ```python
  StageFacts(cell, end_kind, end_cell, restorer, restorer_load_f,
             r_ohm_per_um, c_f_per_um, via_up_ohm, via_down_ohm,
             via_down_end_ohm, via_down_restorer_ohm, supply_ohm, length_um,
             slew_in_first_s, max_stages, policy)
  ```

  - `cell`, `end_cell` and `restorer` are catalog cells; `end_cell` and
    `restorer` are None when the route has none. `restorer_load_f` is the
    restorer's load, `fanout · C_in` (§4).
  - `via_down_end_ohm` is the down-via to the end cell's pin.
    `via_down_restorer_ohm` is the down-via to the restorer's pin, used when
    the restorer fix ends the chain there.
  - `slew_in_first_s` is stage 1's input slew for each deck edge, in seconds.
  - `max_stages` and `policy` (`[polarity]`) come from the config.
- **The chain.** For each candidate N, and for each input edge:
  - stage 1 takes the ramp as its input slew;
  - every later stage takes the slew the previous stage predicted;
  - the edge flips at each inverting cell;
  - the delays add up, and the worst transition is the largest predicted
    slew over both edges.
  - All N run together, vectorised over N: at stage index k, the rows of
    every N ≥ k go to each GP in one call.
  - The per-stage features come from one helper, shared with the sample
    loader, so training and prediction build them the same way.
- **Choosing N.** N\* is the smallest N whose worst transition is at or under
  the limit, the same rule as `solve`. When no N up to `max_stages` passes,
  the status is `cannot_meet`, at the N with the smallest worst transition,
  as `solve` reports.
- **Polarity.** An inverter whose N\* is odd takes one of two fixes, as the
  `[polarity]` policy allows (`auto` tries both):
  - **Even:** the smallest passing even N above N\*.
  - **Restorer:** the N\*-stage chain plus a restorer stage, predicted by
    the restorer model. The last route stage then ends on the restorer's
    input. A restorer whose predicted output slew exceeds the limit is not
    used.
  - As in `solve`, the restorer wins when its worst delay is at or under the
    even fix's. With neither fix available, the fix is `"none"`.
  - The N and polarity rule mirrors `solve`'s, whose copy is entwined with
    simulation calls. A test pins the two together (§11).
- **Uncertainty** *(call)*.
  - Each stage has a σ in log space. A route delay's σ is
    `sqrt(Σ (d_k·σ_k)²)`, which ignores how slew errors propagate down the
    chain.
  - N\* comes with a band, `n_low..n_high`: the smallest N that passes with
    the worst transition at −2σ and at +2σ.
- **Result:** `RsmPrediction` holds:
  - `status`, `met` or `cannot_meet`;
  - `n_stages`, `n_low` and `n_high`;
  - `delay_rise_s` and `delay_fall_s`, each with its σ;
  - `worst_tran_s` and its σ;
  - `polarity_fix`;
  - `extrapolated`, plus the features that were outside the domain.
- **Speed target:** under 0.5 s per route on this workstation, against a
  solve's seconds to minutes. *(call)* It is measured and reported, not
  asserted in a test. The tests count GP calls instead: one per edge, target
  and stage index on a buffer route.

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

- `longhaul rsm` is one command whose subcommands are `fit`, `predict`,
  `validate`, `worker` and `launch` (§9), each taking `--config`. An
  `RsmError`, a missing cell model included, exits 2 with its message.
- `longhaul rsm fit --config X [--max-per-model 1500]`
  - Prints the records read, used and skipped, with each skip reason that
    occurred (§4). Then it prints one line for every catalog key (cell and
    input edge, and each restorer), 0 samples included, with its samples
    found and used and its held-out errors. A key with fewer than 10
    training samples is skipped and says so.
  - Fitting reads the Magic cache (§4), so it runs where that cache lives.
    Farm elements only solve.
  - Exit codes: 2 when there are no samples for the current settings, 0
    otherwise.
- `longhaul rsm predict --config X [--set k=v ...] [--max-tran-ns T] [--json]`
  prints N\* with its band, the delays ±σ, the worst transition, the polarity
  fix and any extrapolation flags.
- `longhaul rsm validate --config X`
  - It writes one row for every solve in scope: each distinct route and
    limit in `solves.jsonl`, the latest solve winning. It never drops a
    solve silently:
    - a solve at other settings gets no row, and is counted;
    - a solve that is not `met` gets a row carrying its status (`cannot_meet`,
      `failed` or `cancelled`);
    - a solve whose probe is a bad record or stale (§4) gets `rsm_status`
      `bad_record` or `stale_probe`;
    - a prediction that raises `NoModel` gets `rsm_status` `no_model`;
    - every other solve gets `ok`, with the RSM's values and errors.
  - Over the `ok` rows it reports:
    - how often N\* matches exactly, and how often within ±1;
    - the worst-delay error as a median, a 95th percentile and a maximum;
    - the worst-transition error.
  - It also reports the count of each `rsm_status`.
  - It writes `validation.csv` beside the model, the route's inputs first,
    one column each.
  - It is the honest measure: solves of held-out routes (§5) are "out of
    sample", the rest are marked "in-sample", and the summary splits by that
    marker.
- **The sweep overlay.** `longhaul sweep --rsm`, and an "RSM overlay" check box
  in the Sweep tab. It covers `n_stages`, `worst_tran_s`, `delay_rise_s`,
  `delay_fall_s` and `delay_worst_s`.
  - It predicts at the sweep plan's own points: each planned route at each
    of its points' `max_tran_ns`. That is at most the plan's point count, so
    the predicted curve is as coarse as the measured one, and there is no
    dense grid.
  - The predictions go through the same x positions and y scale as the
    measured data. The scale comes from the measured values when there are
    any, and otherwise from the overlay's.
  - A numeric x gets a dashed predicted line through those points, with a
    ±2σ band (`n_low..n_high` for `n_stages`).
  - A categorical x gets a hollow diamond at each x.
  - Extrapolated stretches are drawn dotted. A point with no model is left
    out.
  - Both the PNG and the HTML plots carry the overlay.
  - `sweep --rsm` loads the model before any simulation, so a missing or
    mismatched model exits 2 at once. In the GUI, the check box is disabled
    when there is no model, and its tooltip says why.

## 9. Characterization: the design and the launchers

- **The sample design** (`src/longhaul/rsm_design.py`) is a deterministic,
  space-filling list of routes. Route i is drawn from a RNG seeded with
  `(seed, i)`, so any prefix of the design is a random sample of the space,
  and any range of indices can run anywhere and land the same routes.
  *(call)*
  - Each draw picks the cell (from `cells`, or the whole catalog when it is
    empty; an unknown name is a config error), a log-uniform length, the
    layer, a valid plane and over, and the width, spacing, cap multiplier,
    supply R, via cuts (feasible ones only), end load and max-tran limit.
  - The length snaps to the nearest `length_step_um` grid value inside
    `length_um`, so it never exceeds `length_um[1]`.
  - The value lists come from `[rsm.design]` in the config. Both `[rsm.design]`
    and `[rsm.lsf]` are optional, and every key defaults to the value shown
    below. An unknown key under `[rsm]`, `[rsm.design]` or `[rsm.lsf]` is a
    config error naming it. These keys never enter `run_settings`.
- **The local worker:** `longhaul rsm worker --config X --start S --count C`
  solves design routes S to S+C−1 in order. It writes its progress to
  `<cache>/rsm/progress/<S>-<C>.jsonl` and skips routes already listed there,
  so a restart resumes. Each solve already uses every core it is given.
  SIGINT or SIGTERM (which LSF sends) cancels the solve in progress, which
  is not recorded, and the worker exits 130.
- **The LSF launcher** *(user, 2026-12-05)* is built without a farm to test
  on. It submits one job array, `bsub -J "longhaul-rsm[1-K]%M" ...`, so a
  single launch covers the whole range.
  - **Each array element is one worker**, and solves `points_per_job` design
    routes. Each route is a whole solve, so it runs many SPICE decks.
  - The element finds its range from `$LSB_JOBINDEX`.
  - `longhaul rsm launch --config X --start S --count C [--dry-run]` prints or
    runs the `bsub` command. A `bsub` failure exits 2 with bsub's message.
  - **Configured in the TOML** *(user)*:

    ```toml
    [rsm.design]
    seed = 20261205
    length_um = [100.0, 20000.0]        # log-uniform, snapped to [path] length_step_um inside these bounds
    width_factors = [1.0, 1.0, 1.0, 1.5, 2.0, 3.0, 5.0, 10.0]   # repeats weight a value
    spacing_factors = [1.0, 1.0, 1.0, 1.5, 2.0, 3.0, 5.0, 10.0]
    max_tran_ns = [0.1, 0.15, 0.2, 0.3, 0.5, 0.75, 1.0, 1.5]
    end_load_probability = 0.75
    cells = []                   # catalog cell names to draw from, e.g. ["sg13cmos5l_buf_4"]; [] = every cell

    [rsm.lsf]
    command = ["longhaul"]       # argv prefix that starts longhaul on a farm node
    queue = "normal"
    job_name = "longhaul-rsm"    # bsub -J: the job array's name
    points_per_job = 200         # design routes per array element
    max_running = 50             # the %M limit on running elements
    slots = 8                    # bsub -n: cores, and so ngspice processes, per element
    memory_mb = 8000             # -R "span[hosts=1] rusage[mem=...]"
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

- **Each sweep groups by `max_tran_ns = [0.1, 0.5, 2.0]`,** except
  `wire.toml` and `ends.toml`. Only the tightest limit adds probes, and the
  tight one forces large N, which means short stages. The loose one costs
  nothing.
- **The sweep files:**
  - `length.toml`: x length from 200 to 20000 µm, by family × drive × limit.
  - `wire.toml`: x width factor from 1 to 10, by layer × drive [1, 4, 16], at
    5 mm and a fixed `max_tran_ns = 0.1`.
  - `cap.toml`: x spacing factor from 1 to 10, by cap multiplier
    [1.0, 1.5, 2.0] × drive [1, 4, 16] × limit, at 5 mm.
  - `supply.toml`: x supply R from 0 to 200 Ω, by family × drive × limit, at
    5 mm.
  - `ends.toml`: x length, by end load × via cuts × family, at drive 4 and a
    fixed `max_tran_ns = 0.1`.
  - `wire.toml` and `ends.toml` fix the limit at 0.1 ns, the one that adds
    probes, because grouping by it too would give `wire.toml` 5 layers × 3
    drives × 3 limits = 45 curves, over the sweep tool's `MAX_CURVES = 32`,
    and give `ends.toml` 4 grouping parameters, over `MAX_GROUP_BY = 3`.
- Each file stays within its `max_points` budget, and the runs go one after
  another, because each solve already uses every core.

## 11. Testing

- **Unit tests,** with no tools:
  - samples built from synthetic `probes.jsonl` records, checking the
    features, the edges and the restorer stage;
  - the loader's skip reasons, each reached, in their fixed order (§4);
  - the recomputed probe key, equal to the key `probe` writes, for a
    restorer route and an end-load route;
  - the route holdout, which holds out about a fifth of the design's routes
    and never trains on them;
  - a GP fitted to an analytic stage function, which recovers it within 2% in
    the interior and flags points outside its domain;
  - chaining with the GP replaced by the true function, which reproduces a
    hand-computed chain exactly, including N\* and both polarity fixes;
  - the N and polarity choice, equal to `solve`'s on the same per-N
    transitions and delays, the restorer-against-even tie included;
  - storage, which refuses a model whose settings differ;
  - the CLI, driven with fakes.
- **Slow tests:**
  - `Σ d_k == delay` on real decks, for a buffer, an inverter and a restorer
    end;
  - worker, fit, validate and predict end to end on a design fixed to one
    cell, so that its models get enough samples. It checks structure: the
    CSV header, one row per solve, and finite values on `ok` rows. It makes
    no accuracy claim.
- **Acceptance** *(call)*. These are measured by `validate` out of sample:
  on the `met` solves of held-out routes (§5), none of whose probes trained a
  model. They are taken over the `ok` rows, with the `no_model` count
  reported beside them:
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
   the overlay. The overlay waits for the sweep plan's Task 10, the Sweep
   tab's live plots.
4. Fit and validate on the simulated data, and report against §11.

## 13. Left to the builder

- The internal data structures, beyond the interfaces named here.
- The exact subsampling seed and strata.
- The overlay's styling, within the sweep plot palette.
