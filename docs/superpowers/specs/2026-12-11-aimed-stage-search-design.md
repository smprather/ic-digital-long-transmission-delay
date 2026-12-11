# Aimed stage-count search

## Intent

Active side-route probes are slow, and their cost climbs steeply with N:
an opposite-neighbor probe takes 2 s at N=1, 34 s at N=12 and 121 s at
N=29 on the slow corner. The stage-count search exists to find the smallest
N that meets max-tran, and the goal here is the least total CPU to certify
it. A minimum number of probes is not the goal. longhaul lands on a TSMC
3 nm FinFET process, so nothing here may be tuned to the IHP 130 nm
development PDK: every rule uses only the probes' own measurements.

## What the measurement showed

45 routes (0.5, 1, 2, 5, 10 mm × max-tran 0.3, 0.5, 0.8 ns × no neighbors,
both opposite, both same; buf_4, slow corner, 40 ns period). The scan from
N=1 recorded every count's transition up to the answer. A replay charged each
strategy every probe's measured seconds. A parallel round's cancelled probes
were charged up to the moment the verdict was decided.

| Strategy | CPU vs today | Wait vs today |
|---|---|---|
| Scan from N=1, 12 wide (before 82bd03c) | 0.76 | 0.77 |
| Today: Liberty start, 12-wide first batch, step down, bisect | 1.00 (18,228 s) | 1.00 (1,887 s) |
| Today, one at a time (the optimizer) | 0.27 | 2.6 |
| Re-aimed, one count per round | 0.15 | 1.5 |
| Re-aimed, two counts per round | 0.21 | 1.2 |
| Re-aimed, four counts per round | 0.33 | 0.92 |

- **The 12-wide first batch is where the CPU goes.** It launches the
  costliest counts, the ones above the estimate, and they run until the
  verdict cancels them. With same-direction neighbors, doubling the
  coupling overshoots, by 25 or more at 10 mm (estimate 50, answer 12). The
  batch then spends a dozen probes near N=50 and steps down through more.
- **Re-aiming from the measured transitions beats every estimate
  refinement.** An RC stage model built from the Liberty drive resistance,
  supply and via resistance gave a better first guess. It saved nothing once
  re-aiming was in, so it is left out.
- **One measured count is enough to aim the next probe.** Scaling as
  N' = ⌈N · transition(N) / max-tran⌉ did as well as rescaling the Liberty
  curve through the measurement, and needs no Liberty data.

## Approaches

1. **Re-aimed rounds of a small fixed width (chosen).** Each round probes
   the candidate answer and the count below it. The next candidate comes
   from the measurements. Most of the 12-wide batch's speed for about a
   fifth of its CPU.
2. **One count at a time everywhere.** The least CPU, but it waits longest
   for a single solve.
3. **Refine the estimate (RC stage model, Liberty drive resistance).** Gave a
   better first probe, but no CPU saving once re-aiming exists. It is more
   physics to keep correct on N3.

## Design

`scan_start = "liberty"` (the default) runs the aimed search below.
`scan_start = "one"` keeps the ascending scan from N=1 exactly as it was
before 82bd03c: a batch-wide dispatch from 1 with the early stop. That
remains the reference and the escape hatch.

**Width.** `w = min(batch, solve.probe_window)`. `probe_window` is a new
`[solve]` integer, default 2, at least 1. The optimizer passes batch 1, so it
probes one count at a time. A round for candidate g probes, among counts in
1..max_stages not yet resolved:

- w = 1: g
- w = 2: g-1, g
- w ≥ 3: g-w+2 .. g+1 (one count of hedge above the candidate)

**Rounds.** The first candidate is the Liberty estimate (`stage_seed`,
unchanged). Each round is one `_dispatch` of its counts with the early stop
"certified". After each round:

- **Cancelled** → status "cancelled". **Budget exhausted** → "budget".
- **Bounds.** `hi` is the smallest passing count (worst ≤ limit; an
  infeasible probe never passes). `lo` is the largest non-passing count
  below `hi`, or below everything when nothing passes; 0 if none.
- **Met** when `hi` exists and (`hi == 1` or `hi - 1 == lo`). Met wins
  over any simulation failure in the round: under monotonicity, a count
  above `hi` or below `lo` cannot change the answer.
- **A probe failed** (SimulationFailed) above `lo` and below `hi` (above
  `lo` while nothing passes) → "failed", reporting the smallest such count's
  error and logs. Failures outside that range are recorded and ignored.
- **Cannot meet** when nothing passes and `max_stages` has been probed.
- Otherwise aim again.

**Aim.** Use the feasible probes with finite transitions:

- **Two or more:** take the two whose transition is nearest the limit (ties
  to the smaller N). Draw the line through them in (1/N, transition), and
  the candidate is ⌈1/x⌉ where the line reaches the limit. Unusable when
  the two transitions are equal or x ≤ 0.
- **One** (m, s): ⌈m · s / limit⌉, at least 1.
- **None usable:** gallop to min(2 · largest resolved count, max_stages)
  while nothing passes; otherwise bisect, (lo + hi + 1) // 2.

Clamp the candidate to [lo+1, hi] (or [lo+1, max_stages] while nothing
passes). If the round would probe nothing new, probe hi-1, or lo+1 while
nothing passes. Every round resolves at least one count in (lo, hi], so the
search ends.

**Unchanged:** the estimate and its progress line; `start_n`; the polarity
fix, which now gets no kept speculative probes (inflight is empty);
infeasible handling; the probe key and fingerprint (neither `scan_start` nor
`probe_window` is in them); the ledger.

## Calls I made

- **Window 2 by default.** About a fifth of today's CPU, and roughly 1.2×
  today's wait on a single solve, where today's speculative probes sit on
  otherwise idle local cores. On a farm or in a sweep, CPU is the
  throughput. `probe_window = 4` gives today's wait at about a third of
  today's CPU.
- **The RC stage model is not shipped.** It is not needed for CPU, and on N3
  it would need its own validation.
- **The 2× coupling estimate stays.** The user asked for it, and re-aiming
  corrects its overshoot after one round. Counting coupling once did a
  little worse overall.
- **"one" stays the old exhaustive scan** rather than the aimed search
  started at 1, so the escape hatch makes no monotonicity assumption.
- **The aimed search assumes monotonicity**, as the down phase it replaces
  did.

## Left to the builder

The exact structure inside `solve.py`, such as a helper for the aimed search
and removing the down phase and `_decide`'s `floor`, and the progress
wording beyond `_dispatch`'s own lines.
