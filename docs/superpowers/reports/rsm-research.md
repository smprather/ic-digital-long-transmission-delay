# RSM research: response surface model (abandoned 2026-12-09)

**Decision.** The RSM was not working well enough, and the optimizer without
a meta-model is good enough. The feature branch was deleted and the RSM
spec and plan were removed from `main`. This file is the surviving record
of what was tried, so the exploration does not have to be repeated to be
rejected again. The full implementation remains recoverable from git
history at commit `a873fcd` ("Add rsm fit, predict and validate").

## Intent

The RSM was to give a fast, continuous prediction of a route's repeater
count, delay and worst transition, with its own uncertainty. Two uses were
planned:

- **Bridging the quantized gaps for the optimizer.** The RSM would answer
  in milliseconds where a solve takes seconds, and accept any value, not
  only slider-grid values.
- **Sweep overlays.** Predicted curves with an uncertainty band drawn over
  a sweep's simulated curves at the same points.

## Design

- **Stage-level surrogate.** One repeater stage is modelled; a route is
  predicted by chaining stages, using the same rule `solve` uses to certify
  the smallest passing stage count.
- **Electrical-space inputs.** Wire geometry reduces to resistance and
  capacitance per micron plus via resistance, so the model never sees
  width, spacing or layer names.
- **Gaussian process per model key**, one (delay, slew) pair each, with
  Elmore delay and slew as priors. Sigma is calibrated on a route-based
  split, weighted by route, with sparse keys pooled and coverage reported.
  Fits are capped at 500 points per model.
- **Training only from stored simulations** whose `run_settings` match the
  current study settings, so the model never trains across a settings
  change.

## What was built (branch `feature/rsm`, tip `a873fcd`)

- `rsm_data.py` — turn stored probes into stage samples; settings identity.
- `rsm_design.py` — the sample design; which routes to simulate.
- `rsm_worker.py` — the local characterization worker that runs them.
- `rsm_lsf.py` — farm execution for characterization probes.
- `rsm_model.py` — GP fitting and storage (scikit-learn), Elmore priors,
  route-weighted sigma calibration.
- `rsm_predict.py` — route prediction by chaining stage models, with
  in-sample and extrapolation flags.
- `rsm_validate.py` — validation against stored solves: predicted versus
  simulated stage count, delay and worst-transition relative errors,
  holdout scoring (median and p95 error, interval coverage per output).

Eight test files covered the modules. The branch also carried the probe
change to measure every stage's delay in each probe, which the per-stage
samples depend on.

## Validation approach

Validation scored predictions against stored solves one row per solve:
relative error on worst delay and worst transition, agreement on the
certified stage count (with a low/high bracket when they differ), and
honest holdout accounting — a held-out route whose probe was trained on
still counts as in sample, so the measure never flatters itself.

## Why it was abandoned

The model did not work well enough to trust over the optimizer's direct
search. The shipped optimizer brute-forces with real SPICE solves and
every reported number is a simulation, which proved good enough without a
meta-model. No accuracy figure is recorded here because none was accepted
as a basis for shipping.

## Recovery

The branch tip is `a873fcd` in this repository's object history (the
branch ref and its remote copy were deleted 2026-12-09). The design and
plan deleted from `main` the same day are in the parent of the deletion
commit, `e2b429f`. Recover with, for example:

```sh
git show a873fcd:src/longhaul/rsm_model.py
git checkout a873fcd -- docs/superpowers/specs/2026-12-05-rsm-design.md
```
