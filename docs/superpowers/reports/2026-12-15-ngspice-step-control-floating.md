# Freeing the ngspice step: LTE control vs tmax-bound (worker oc)

Follow-up to the timestep study (task6 report). Same sandbox copy
(`nodeset-exp/src`, HEAD `02ce3ef` archive), same saved A decks
(`nodeset-exp/decks/<case>/A/deck.sp`, SS corner) and corner decks
(`nodeset-exp/work/corner-decks/<corner>/<case>/A/deck.sp`), edited only
in `.tran`/`.options` lines for this study. One ngspice at a time,
sequentially; wall ratios are against same-corner today-settings runs
from the task6 study (load rose during these runs, loadavg ending ~5, so
treat wall ratios as ±10%; accepted-point ratios are exact).

## 1. Today's settings (verbatim, from the copy)

- Step policy (`deck.py:490-493,514-541`):
  `MIN_STEP_PS = 1.0`, `MAX_STEP_PS = 10.0`, `STEPS_PER_TRANSITION = 20.0`;
  auto step = `clamp(fastest_transition_estimate_ps / 20, 1 ps, 10 ps)`,
  × `solve.tran_step_scale` after the clamp; a numeric
  `[solve] tran_step` overrides verbatim. Demo config: `tran_step = "auto"`,
  `tran_step_scale = 1.0` (`demo.toml:245,249`).
- Deck card (`deck.py`, `render_shared`):
  `.tran {step_ps:g}p {tstop_s:.6g} 0 {step_ps:g}p` — tstep **and** tmax
  are the same step. No tolerance `.options` are emitted anywhere.
- ngspice 47 defaults in this build (from its `option` listing):
  `reltol = 0.001`, `abstol = 1e-12`, `vntol = 1e-6`, `chgtol = 1e-14`,
  `trtol = 7`, `itl4 = 10`, `itl1 = 100`, `gmin = 1e-12`,
  `gminsteps = 0`, method trapezoidal, MaxOrder 2. (`gminc`/`capgmin`
  are silently ignored — even `gminc=banana` passes; `rshunt` works
  functionally though unlisted; `cshunt` is recognized and prints
  "N capacitors added" — tiny-deck tests, previous study.)
- Result: with tstep = tmax, accepted points = tstop/tmax almost exactly
  (4042 per 40 ns at 10 ps, 0 rejected), so LTE tolerances never bind.

Reference (reused from task6, not rerun): per case/corner,
`.tran <step> <tstop> 0 <step/5>p` + `.options method=trap reltol=1e-5
trtol=1`; gear twin agreed within ≤0.1 ps (print quantum) on the subset
checked, and 1 ps vs 2 ps tmax agreed identically on the pilot case.
Reference spread ≤0.1 ps.

Floating-step syntax used here: `.tran 1p <tstop> 0 <tmax>p` (tstep 1 ps,
tmax 50–2000 ps) plus an `.options …` line, and an `acct` control
command appended after `run` (`.options acct` alone prints nothing in
batch mode; the `acct` command prints Accepted/Rejected timepoints and
iteration totals — that is also how "the step really floats" was
verified: accepted counts drop from 4042 to ~240–3000 depending on
tolerances, with rejected steps appearing once LTE binds).

## 2. One-factor-at-a-time (tmax 200 ps, pilot cases)

At tmax 200 ps with defaults (reltol 1e-3, trtol 7, trap): 242 accepted
points but buf4-1000 delay is +32.6 ps (+1.7%) — LTE at default
tolerances does not resolve the edge. Tightening reltol recovers it:
3e-4 → +24 ps, 1e-4 → −5 ps (overshoot, trap ringing at large steps),
3e-5 → −0.1 ps, 1e-5 → −0.1 ps (buf4-1000 SS); on FF-1.188 buf4-1000-N3
the same ladder ends at +0.5 ps (1e-5) vs +36 ps (default).
`trtol=1` alone (reltol default) recovers most of it (−1.8 ps SS buf,
−2.5 ps FF) and is the single most effective knob after reltol.
`abstol` (1e-9/1e-15) and `vntol` (1e-4/1e-8): no effect at all
(identical points and measurements). `chgtol=1e-12` (looser than the
1e-14 default): no effect at SS, worse at FF (+20 ps vs default float).
`method=gear` at defaults: worse than trap (+24.7 ps buf SS);
gear+reltol1e-4: −4.9 ps buf but +21 ps inv4-5000. `maxord` 3/6: no
change vs gear default. `itl4=50`, `gminsteps=10`: no effect.
tmax alone: 50 ps default-tol is already +2.5 ps (SS buf) / +3.3 ps
(FF buf) — fails 0.1% at FF; 500 ps default-tol is +85 ps SS buf;
2000 ps (≈tstop/20) loses crossings entirely on inv4-5000.

## 3. Combos over all cases/corners (24 feasible case-corners)

Aggregate worst-case delay error vs the per-corner tight reference,
median wall and accepted-point ratios vs today (tmax≈10 ps, same
corner), worst tran/energy/i_init errors, max rejected steps.
Sorted by wall:

| variant (.tran 1p … tmax + .options) | wall×today | points×today | max delay err | max tran err | max energy err | max i_init err | max rejected |
|---|---|---|---|---|---|---|---|
| tmax160 trap (task6) | 0.136 | 0.071 | 24.6 ps / 1.24% | 22.9% | 6.90% | 0.00% | 0 |
| tmax80 trap (task6) | 0.197 | 0.133 | 10.7 ps / 0.67% | 0.79% | 1.76% | 0.00% | 0 |
| F200 reltol3e-5 | 0.212 | 0.093 | 14.5 ps / 1.74% | 0.97% | 1.34% | 0.00% | 215 |
| F500 reltol1e-5 | 0.253 | 0.108 | 8.2 ps / 0.99% | 0.71% | 0.83% | 0.00% | 313 |
| F200 reltol1e-5 | 0.272 | 0.121 | 7.8 ps / 0.94% | 0.43% | 0.90% | 0.00% | 327 |
| tmax40 trap (task6) | 0.308 | 0.257 | 2.6 ps / 0.17% | 0.33% | 0.31% | 0.00% | 0 |
| **F200 reltol3e-6 trtol1** | **0.513** | **0.290** | **0.7 ps / 0.048%** | **0.088%** | **0.067%** | **0.00%** | 607 |
| F200 reltol1e-5 trtol0.1 | 0.636 | 0.403 | 0.3 ps / 0.036% | 0.066% | 0.033% | 0.00% | 622 |
| F200 reltol1e-6 trtol1 | 0.660 | 0.403 | 0.4 ps / 0.024% | 0.066% | 0.033% | 0.00% | 669 |
| tmax15 trap (task6) | 0.707 | 0.670 | 1.6 ps / 0.095% | 0.091% | 0.183% | 0.00% | 0 |
| today tmax≈10 | 1.000 | 1.000 | 0.4 ps / 0.063%* | 0.066% | 0.072% | 0.00% | 0 |

*Today row spans SS+FF corners from the task6 corner runs (tmax10 at
FF-1.188 is the 0.063% worst).

Per-corner worst delay % for the floating candidates:

| variant | SS | FF 1.08/25 | FF 1.188/125 |
|---|---|---|---|
| F200 reltol1e-5 | 0.094% | 0.939% | 0.166% |
| F200 reltol3e-5 | 0.337% | 1.745% | 0.237% |
| F200 reltol1e-5 trtol1 | 0.075% | 0.205% | 0.045% |
| **F200 reltol3e-6 trtol1** | **0.019%** | **0.048%** | **0.032%** |
| F200 reltol1e-6 trtol1 | 0.011% | 0.024% | 0.019% |
| F200 reltol1e-5 trtol0.1 | 0.009% | 0.036% | 0.017% |

(Gear and tmax-only variants are dominated: gear80/tmax80-class errors
at tmax40-class walls; see task6 report for those rows at SS.)

Pareto front (wall vs worst delay %): tmax160 → tmax80 →
F200-reltol1e-5 (0.272×, 0.94%) → tmax40 (0.308×, 0.17%) →
F200-reltol3e-6-trtol1 (0.513×, 0.048%) → F200-reltol1e-6-trtol1
(0.660×, 0.024%) → today (1.0×, ≤0.063%). The flagged
F200-reltol3e-6-trtol1 is the cheapest measured set under 0.1% at
every corner — and under 0.05% everywhere too (worst 0.0481%:
FF-1.08 inv4-1000-N2 rise, +0.4 ps). The reltol1e-6/trtol1 twin buys
2× error margin for ~30% more wall; trtol0.1 at reltol1e-5 lands in
between (0.036%, 0.636×).

Rejected steps: floating variants deliberately tighten reltol/trtol
until LTE cuts appear — up to ~670 rejected on the largest decks
(~25% of accepted), zero convergence failures in 212 floating runs.
`i_init` is identical to reference (print precision) in every run —
it is a quiet-window DC leakage mean, untouched by tran stepping.
Energies track delay accuracy (≤0.07% for the recommended set);
there is no leakage subtraction in the cycle path to destabilize
(E = VDD·q over each half-cycle window).

## 4. Recommendation

**Adopt: `.tran 1p <tstop> 0 200p` with `.options reltol=3e-6 trtol=1`
(trapezoidal, the ngspice default method), all other defaults.**
In product terms that means decoupling tstep from tmax in
`render_shared` (tstep stays the auto step's small value — here tested
at 1 ps; tmax becomes 200 ps regardless of route) and adding those two
tolerances to the deck's `.options`.

- Worst delay error over SS + both FF corners (24 case-corners):
  **0.048% (0.7 ps)**; tran ≤0.088%, energy ≤0.067%, `i_init` 0.00%.
- Speed-up vs today (tmax≈10 ps bound): wall median ×0.51 (~2×),
  accepted points ×0.29 (~3.4× fewer). Vs the task6 tmax15
  recommendation: wall ×0.73 of it (~1.4× faster overall), points
  ×0.43 of it. The win is concentrated at 1000 µm (~2× wall vs
  tmax15); at 5000 µm it is a wash on wall (rejected steps and extra
  iterations eat the point savings: e.g. SS buf4-5000-N4 4.8 s floating
  vs 5.0 s at tmax15, 6.6 s today) while still being the most accurate
  cheap option there.
- Tier equivalents: <0.5% could use plain tmax40 (no tolerances,
  0.172% worst at SS but 0.46% at FF-1.188 — actually fails 0.5%
  nowhere; measured worst 0.459% at FF-1.188) at ×0.31 wall;
  <0.05% everywhere is exactly the recommended set (0.048% worst);
  the reltol1e-6 twin (0.024% worst, ×0.66 wall) is the margin-buying
  variant if 0.05% at the FF corner must be comfortable.
- Case dependence: worst % errors are always the shortest-delay cases
  (inv4/buf4-1000, FF corners) — a ps-scale LTE/interpolation error
  divided by ~1 ns delays. Inverters are not worse than buffers in ps
  terms; at FF-1.08 the binding case is inv4-1000-N2 (+0.4 ps under
  the recommended set). No case needed tighter settings than the
  recommendation; FF corners needed trtol=1 (reltol alone at 1e-5 left
  +7.8 ps there).

## 5. Stability of the recommended set

- **Determinism:** rerunning the identical deck reproduces every
  measurement byte-for-byte (printed meas identical).
- **Period 10 ns** (SS buf4-1000-N2): recommended set delay_rise
  1874.3 ps = its own tight reference at that period (1874.3 ps) and =
  the 20 ns reference (1874.3 ps); fall within 0.1 ps (print quantum).
  FF-1.188 inv4-5000-N5 at 10 ns is infeasible in both reference and
  recommended runs (fall window cannot settle in 5 ns) — agreement by
  infeasibility, as designed.
- **Half quiet window** (50 ps, SS buf4-1000-N2 @20 ns): recommended
  1874.4 ps vs its reference 1874.3 ps and vs the 100 ps-quiet
  reference 1874.3 ps — no shift beyond print quantum; `i_init`
  unchanged. The set does not depend on lucky step alignment or on
  the quiet-window length.

## 6. Plain verdict on floating the step

Floating **is** better, materially: it is the only measured way to be
both ~2× faster than today and <0.05% accurate at every corner —
tmax-bound runs cannot get there (tmax15 is 0.095% worst-corner at
×0.71 wall; getting tmax-bound under 0.05% at FF-1.188 would need
tmax ≲7 ps, slower than today). The caveat is at 5000 µm, where LTE
rejected steps (~25% of accepted) and extra iterations per point eat
the point-count savings and wall roughly matches tmax15. Nothing
failed to converge in any floating run.
