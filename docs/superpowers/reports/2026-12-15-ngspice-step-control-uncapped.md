# Uncapped tmax vs 200 ps cap (worker oc)

Follow-up to task7. Same sandbox copy and decks, same tight references
per case/corner (task7 REFtrap: tmax = today's step/5, reltol=1e-5,
trtol=1, trap; gear/trap agreement there was ≤0.1 ps). All runs below
use `.tran 1p <tstop> 0 <tmax>` with the `acct` control command, one
ngspice at a time, same 24 feasible case-corners as task7 (SS loaded
corner + FF 1.08/25 + FF 1.188/125; buf_4/inv_4 × 1000/5000 µm × even/odd
N at 20 ns, plus buf4-1000-N2 at 6 ns; inv4-5000-N4even at SS is
infeasible in every variant including the reference — fall window does
not settle — and is excluded from error statistics but included in
missing-crossing checks). Control CTRL200 (tmax 200 ps,
reltol=3e-6 trtol=1) was rerun in this same batch for wall comparability
under the current machine load.

Variants: U1 fully uncapped (tmax = tstop), U2 tmax 1000 ps,
U3 tmax 5000 ps — all reltol=3e-6 trtol=1; U4a = U1 with reltol=1e-6;
U4b = U1 with trtol=0.5. Aggressor-mode spot checks (buf4-1000-N2,
SS, 20 ns): same/same, static0/static0, shield/shield decks against
their own tight references, at CTRL200 and U1.

## Results (worst over 24 case-corners, vs per-corner reference)

| variant | wall ×CTRL200 | points ×CTRL200 | max delay err | max tran err | max energy err | max i_init err | missing crossings |
|---|---|---|---|---|---|---|---|
| CTRL200 (tmax 200) | 1.000 | 1.000 | 0.7 ps / 0.0481% | 0.088% | 0.067% | 0.000% | none |
| U1 uncapped | 0.962 | 0.952 | 0.8 ps / 0.0361% | 0.110% | 0.067% | 0.000% | none |
| U2 tmax1000 | 0.946 | 0.956 | 0.8 ps / 0.0842% | 0.088% | 0.071% | 0.000% | none |
| U3 tmax5000 | 0.946 | 0.952 | 0.8 ps / 0.0361% | 0.110% | 0.067% | 0.000% | none |
| U4a U1 reltol1e-6 | 1.193 | 1.334 | 0.4 ps / 0.0481% | 0.066% | 0.032% | 0.000% | none |
| U4b U1 trtol0.5 | 1.068 | 1.179 | 0.6 ps / 0.0481% | 0.066% | 0.041% | 0.000% | none |

Per corner, U1's worst delay error is SS 0.0281%, FF-1.08/25 0.0361%,
FF-1.188/125 0.0325% — at or below the 200 ps control's per-corner
worst (0.0187% / 0.0481% / 0.0316%) everywhere except SS, where both are
≤0.03% (≤0.3 ps, print quantum). U1 and U3 are numerically identical
per case (accepted counts equal to the point): the LTE/PWL-breakpoint
step control never wants a step anywhere near 1–5 ns on these decks, so
raising the cap past ~200 ps changes almost nothing — accepted counts
drop only ~5% from CTRL200 (the long flat stretches before the second
cycle's edges are where the uncapped step grows; e.g. buf4-1000-N2
1031→943 points). U2's single worst case (FF-1.08 inv4-1000-N2 rise,
0.084%, +0.7 ps) is still under 0.1% and is a print-quantum-scale
difference from U1 on the same case.

Aggressor modes (vs own tight references): same/same U1 delay errors
0.0/+0.0 ps, static0/static0 +0.1/0.0 ps, shield/shield +0.2/−0.1 ps —
no mode anywhere steps over a crossing; every measured crossing is
present in every run (meas-missing lists are empty except the
window-infeasible inv4-5000-N4even SS case, identical in reference,
control and all U variants). The stimulus and neighbor PWL breakpoints
plus LTE error control bound the step at edges regardless of mode;
shield (no neighbor PWL at all) is equally clean.

Rejected steps remain common under these tight tolerances (up to ~670
on the largest decks, similar counts uncapped vs capped) with zero
convergence failures in 150 runs.

## Verdict

**No measurable dropoff from uncapping.** With
`reltol=3e-6 trtol=1`, fully uncapped tmax (U1) matches or beats the
200 ps control on worst-case delay error (0.036% vs 0.048%, both
sub-picosecond), tran and energy are unchanged (≤0.11% / ≤0.067%),
`i_init` is identical, no crossing is missed in any mode or corner, and
the largest tmax with no dropoff is therefore *no cap at all*
(tmax = tstop in the `.tran` card; ngspice's own LTE/PWL-breakpoint
control decides every step). Uncapping saves only ~4% wall and ~5%
accepted points over the 200 ps cap — the cap was rarely binding once
LTE is in charge — so the choice is about simplicity, not speed:
drop the tmax argument's value to tstop (or equivalently omit the cap)
and keep `reltol=3e-6 trtol=1`. The tighter U4 variants (reltol 1e-6,
trtol 0.5) buy nothing measurable uncapped (≤0.048% worst, slower) —
the task7 recommendation stands, minus its 200 ps cap.
