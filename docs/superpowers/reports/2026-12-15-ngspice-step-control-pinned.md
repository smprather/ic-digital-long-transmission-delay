# ngspice time-step control: accuracy vs cost (worker oc)

Measurement only, in the sandbox copy (`nodeset-exp/src`, HEAD `02ce3ef`
archive; main checkout untouched). Decks are the previous study's saved
cycle decks (`nodeset-exp/decks/<case>/A/deck.sp`), edited only in their
`.tran` tmax argument and an inserted `.options` line (plus the `acct`
control command that the previous study's decks already carried in spirit
— all step-study decks get `acct` uniformly; it only prints statistics).
All runs sequential, one ngspice at a time. Saved step-study decks/logs
are under `nodeset-exp/work/step-runs/<case>/<variant>/`; raw results in
`nodeset-exp/work/{ref,ofat,combo,corner}-results.json`.

Cases (9): buf_4 and inv_4 at 1000 µm (N=2 even, N=3 odd) and 5000 µm
(N=4 even, N=5 odd), period 20 ns, plus buf_4 1000 µm N=2 at 6 ns.
`inv4-5000um-N4even` at 20 ns is infeasible in every variant (fall window
does not settle; `lo4_fall`/`at4_fall` out of interval) — included in
wall records, excluded from error statistics (7 feasible cases at SS;
the 6 ns case is feasible in all variants).

## 1. How the step is set today (verbatim)

- `deck.py:490-493`: `MIN_STEP_PS = 1.0`, `MAX_STEP_PS = 10.0`,
  `STEPS_PER_TRANSITION = 20.0`.
- `deck.py:514-530` (`auto_tran_step_ps`): step =
  `clamp(fastest_stage_transition_estimate_ps / 20, 1 ps, 10 ps)`.
- `deck.py:533-541` (`tran_step_ps`): a fixed `cfg.tran_step_ps` when
  `tran_step` is a number, else the auto value × `tran_step_scale`
  (scale applied after the clamp).
- `.tran` line (`deck.py:975`, `render_shared`):
  `.tran {step_ps:g}p {tstop_s:.6g} 0 {step_ps:g}p` — tstep **and** tmax
  are both the step. No `.options` tolerance lines are emitted by any
  deck builder (the only `.options` in decks are Spectre's, in
  `spectre.py`), so ngspice defaults apply: from this build's `option`
  listing, `reltol = 0.001`, `abstol = 1e-12`, `vntol = 1e-6`,
  `chgtol = 1e-14`, `trtol = 7`, `itl4 = 10`, `itl1 = 100`,
  `gmin = 1e-12`, `gminsteps = 0`, integration method trapezoidal,
  MaxOrder 2.
- Config (`demo.toml`): `[solve] tran_step = "auto"` (line 245),
  `tran_step_scale = 1.0` (249), `max_tran_step_ns = 0.05` (222; this is
  the max-transition slider grid, not the step);
  `[measure] delay_target_swing_pct = 50.0` (256). Active deck step:
  `tran_step_ps(cfg, wire, route, n_stages, cell, last_cap)`
  (`active_deck.py:740`).
- In these decks the auto value is at/near the 10 ps cap (10p everywhere
  except inv4-5000 at 9.17–9.22p), so "today" below means tmax = 10 ps
  (9.2 ps for inv4-5000, scaled proportionally in the reference).

## 2. Reference and its spread

Reference deck edits: tmax = today's step / 5 (2 ps for the 10 ps decks),
`.options method=trap reltol=1e-5 trtol=1`. Gear twin
(`method=gear`, same tolerances) run on three cases
(buf4-5000-N4even, inv4-1000-N2even, buf4-1000-p6-N2even): gear-vs-trap
differences are 0.0–0.1 ps on every delay and worst-transition (the
meas print resolution is 0.1 ps at these magnitudes), ≤9e-6 relative on
energies, 0 on `i_init`. A 1 ps pilot (buf4-5000-N4even, trap and gear)
agrees with the 2 ps reference to the same print precision (rise
7172.1 ps, fall 3588.1 ps in all three). **Reference spread: ≤0.1 ps** —
differences below that are not claimed as errors anywhere below.
Reference = REFtrap (tmax/5, reltol 1e-5, trtol 1, trap) per case.

## 3. One-factor-at-a-time (2 pilot cases, tmax = today's step)

Accepted points are **tmax-bound**: 4042 accepted / 0 rejected at
tmax 10 ps on both pilot cases, and every tolerance/method variant below
keeps exactly 4042 accepted points. Verdict per knob (delay change vs
base at print precision):

- `tmax` 20/40/80 ps: points 2038/1037/537, walls ~0.54×/0.30×/0.20×.
  buf4-1000 delay error grows +0.4/+1.3/+5.7 ps (rise) — the only knob
  that bites. inv4-5000 stays at print precision even at 80 ps.
- `reltol` 1e-2 and 1e-4, `abstol` 1e-9 and 1e-15, `vntol` 1e-4 and
  1e-8, `trtol` 0.1 and 7, `chgtol` 1e-12 and 1e-16: **all inert** —
  identical accepted points, identical delays (≤0.1 ps), walls within
  noise. At a tmax-bound step the LTE never reaches even the loosest of
  these tolerances on these decks, and tightening cannot add points
  because tmax already caps every step.
- `method=gear` (+ `maxord=3`, `maxord=6`): real (accepted points same,
  buf4 delay shifts +0.2 ps vs trap at tmax 10) but no cost/accuracy win
  here; at large tmax gear is *worse* (see combos).
- `itl4=50`, `gminsteps=10`: no effect (0 rejected steps everywhere to
  begin with; DC is trivial, see previous report).

Option reality check on this build (ngspice 47): `reltol`, `abstol`,
`vntol`, `trtol`, `chgtol`, `itl4`, `gminsteps`, `gmin`, `cshunt` are
listed by the `option` command; `method`/`maxord` take effect via
`.options` (gear changes delays at large tmax, below); `rshunt` works
functionally (previous study's tiny-deck test) though unlisted;
`gminc`/`capgmin` are silently ignored (even `gminc=banana` passes).
`acct` as a `.options` line prints nothing in batch mode; the `acct`
control command after `run` prints accepted/rejected counts and
iteration totals — that is what the tables below use. `.options rusage`
prints nothing in this build either.

## 4. Combos vs reference (SS corner, 7 feasible cases; wall = median ratio vs today, points = accepted-point ratio)

Sorted by wall ratio. Errors are worst over the feasible cases
(delay = max over rise/fall, % and ps; tran/energy = max over edges).

| variant | wall×today | points×today | max delay err | max tran err | max energy err | verdict |
|---|---|---|---|---|---|---|
| tmax160 trap | 0.136 | 0.071 | 24.6 ps / 1.24% | 22.9% | 6.90% | too coarse |
| gear80 | 0.196 | 0.133 | 21.6 ps / 1.77% | 22.4% | 3.04% | dominated by trap80 |
| tmax80 trap | 0.197 | 0.133 | 10.7 ps / 0.67% | 0.79% | 1.76% | fails 0.5% delay |
| gear40 | 0.308 | 0.257 | 7.1 ps / 0.58% | 0.91% | 0.86% | dominated by trap40 |
| tmax40 trap | 0.308 | 0.257 | 2.6 ps / 0.17% | 0.33% | 0.31% | fails 0.1%, passes 0.5% |
| trap-r2-t40 | 0.343 | 0.257 | 2.7 ps / 0.19% | 0.33% | 0.32% | reltol inert even at 40 ps |
| tmax30 trap | 0.384 | 0.340 | 1.5 ps / 0.098% | 0.20% | 0.32% | passes 0.1% at SS, margin 2% |
| tmax25 trap | 0.447 | 0.405 | 1.1 ps / 0.074% | 0.13% | 0.074% | — |
| tmax20 trap | 0.546 | 0.504 | 0.7 ps / 0.041% | 0.091% | 0.061% | — |
| tmax15 trap | 0.752 | 0.670 | 0.7 ps / 0.025% | 0.055% | 0.033% | — |
| today (tmax≈10) | 1.000 | 1.000 | 0.4 ps / 0.009% | 0.024% | 0.012% | reference-adjacent |

Pareto front: the whole trap tmax ladder (160 → 80 → 40 → 30 → 25 → 20
→ 15 → today); every gear variant is dominated by trap at the same
tmax, and `reltol=1e-2` changes nothing at tmax≥40 either (identical
accepted points, errors within print noise of the plain-tmax run).
Errors grow with tmax roughly quadratically in ps (buf4-1000 rise:
+0.4 ps @20, +1.3 @40, +5.7 @80, +23 @160) and are always positive
(coarser step ⇒ larger measured delay on buf4; inv4-5000 stays at print
precision up to 80 ps because its transitions are slow). `i_init` error
is 0.00% (print precision) for every variant — the quiet-window mean
current is a DC leakage quantity, insensitive to tran step.
Wall ratios are against the previous study's A walls (different machine
load; load average rose to ~4–8 during the reference runs), so treat
them as ±10%; point ratios are exact (accepted = tstop/tmax-bound).

## 5. Corners (addendum)

The demo config loads exactly **one** corner: SS, 1.08 V, 125 °C (the
only vendored Liberty file is `sg13cmos5l_stdcell_slow_1p08V_125C.lib`;
`[liberty.corner_names]` names TT/FF/SS). The PDK model library does
carry `mos_tt` and `mos_ff` sections, so other corners were emulated by
swapping `tech.pvt` (corner/voltage/temperature) when generating decks —
`.lib` section, `.option TEMP`, rail voltages and wire-R tempco all
switch; cell Liberty tables remain the SS ones (ramp/step estimates and
nodeset arrivals), which is the stated limit of the emulation.

Emulated corners run (buf_4/inv_4 × 1000/5000 µm × even/odd N, 20 ns;
8 cases × {tight reference, candidate} per corner): TT 1.08 V/25 °C,
FF 1.08 V/25 °C, SS 0.972 V/125 °C, FF 1.188 V/125 °C. Worst delay error
vs that corner's own tight reference, by tmax (trap, defaults otherwise):

| corner | tmax10 (today) | tmax15 | tmax20 | tmax25 | tmax30 |
|---|---|---|---|---|---|
| SS 1.08/125 (loaded) | 0.009% | 0.025% | 0.041% | 0.074% | 0.098% |
| TT 1.08/25 | — | — | — | 0.111% | 0.141% |
| FF 1.08/25 | 0.025% | 0.076% | 0.108% | 0.216% | 0.289% |
| SS 0.972/125 | — | — | — | 0.038% | 0.058% |
| FF 1.188/125 | 0.063% | 0.095% | 0.206% | 0.301% | 0.459% |

(Max is always buf4-1000um-N3odd fall delay except tmax30@FF-1.08 rise
on inv4-1000-N2. Tran/energy maxima at the worst corner:
tmax15 → 0.091% / 0.183%; tmax30 → 0.25% / 0.64%. `i_init` error 0.00%
at every corner and tmax.)

Reading: **fast corners are the binding constraint**, exactly as
expected — same absolute ps error on shorter delays. **tmax25 and
tmax30 fail the 0.1% delay budget at TT and both FF corners; tmax20
fails it at both FF corners (0.108% / 0.206%). tmax15 holds everywhere
(worst 0.095% at FF-1.188, margin thin), and today's tmax≈10 holds
everywhere with real margin (worst 0.063%).** The slow low-voltage
corner is the easiest in % terms (0.038% at tmax25) — but it makes
inv4-5000 infeasible at 20 ns at both parities (window, not timestep).
No corner needs *tighter-than-today* settings for 0.1%: today passes
everywhere.

## 6. Recommendation

**One option set: `.tran` tmax = 15 ps, trapezoidal (the default
method), no tolerance changes** — in product terms, raise the step cap
from 10 ps to 15 ps (the auto formula's `MAX_STEP_PS`; note the deck
writes the step as both tstep and tmax, while every run here changed
only tmax with tstep left at today's value — the first-step difference
is immaterial: accepted counts and measurements matched the
tmax-only edits at every step size tested).

- **< 0.1% delay everywhere (all corners above): tmax 15 ps** — worst
  case 0.095% (FF 1.188 V/125 °C, buf4-1000-N3 fall, +1.0 ps), next
  FF-1.08 at 0.076%. Speed-up vs today: accepted points ×0.67
  (4042→2707 per 40 ns), wall ≈ ×0.7 (≈1.4× faster; measured wall
  ratios carry the concurrent-load caveat above). Margin at the worst
  corner is thin (5%); if a safety factor is wanted, tmax 12 ps is the
  obvious interpolation (unmeasured; expected worst ≈0.08%).
- **0.5% tier: tmax 30 ps** passes delay at every corner (worst
  0.459% at FF-1.188) — points ×0.34, wall ≈ ×0.38 (~2.6×). Tran
  error there reaches 0.25%, energy 0.64%.
- **0.05% tier: no measured set passes at FF-1.188** — even today
  (tmax≈10) is 0.063% there; tmax15 is 0.095%. At the SS corner alone,
  tmax20 passes 0.05% (0.041%). A true 0.05%-everywhere set would need
  tmax ≲ 7 ps (extrapolated, unmeasured).
- Energies stay stable wherever delay does (≤0.2% at tmax15 across
  corners; cycle energies are `VDD·q` over the half-cycle windows, no
  leakage subtraction in the cycle path, and `i_init` is
  step-independent to print precision in every run).
- Case dependence: worst % errors are consistently buf4-1000-N3odd
  fall, then inv4-1000 cases; inv4-5000 ps errors are similar but %
  smaller (long delays). Buffers at short length with odd N are the
  binding cases at every corner; nothing about inverters per se makes
  them worse.
- Everything else tested is inert on these decks and not recommended:
  reltol/abstol/vntol/trtol/chgtol (any tested value), gear at any
  maxord, itl4, gminsteps. The step is tmax-bound end to end — the
  cheapest accurate control is the cap itself.
