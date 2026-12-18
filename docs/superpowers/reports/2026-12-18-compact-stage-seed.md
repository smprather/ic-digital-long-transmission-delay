# SPICE stage-count seed benchmarks

The [prototype](../../../scripts/compact_stage_seed.py) searches a victim-only route with one π section per stage. It uses the extracted wire resistance and ground capacitance, ideal supply and vias, and a lumped receiver input load. Cell views come from the schematic SPICE library. The existing reducer merges compatible parallel MOSFETs by accumulating `m`. The deck measures rise and fall slew at all stage ends over one cycle, with a maximum timestep of 25 ps or `max_tran / 16`, whichever is smaller.

The compact search supplies the initial stage count to the existing aimed search. The configured deck decides the result, including polarity handling. A missing schematic view, simulation error, or compact search without a passing count falls back to the Liberty estimate.

The benchmark buffer's schematic already has four device instances with distinct connections or models. A separate check through the same reducer combined equivalent NMOS instances with `m=1` and `m=2` into one with `m=3`.

## Method

The [benchmark harness](../../../scripts/benchmark_stage_seed.py) runs a pair on each of 45 slow-corner IHP `buf_4` routes on Metal4, using ngspice 47 and `configs/sg13cmos5l_slow.toml` from the working tree based on `be60bbb`.

- Lengths of 0.5, 1, 2, 5, and 10 mm, with slew limits of 0.3, 0.5, and 0.8 ns.
- Both grounded shields, both switching opposite to the victim, or both switching with it. Switching neighbors launch together with zero phase and stagger. The shield pair is the quiet reference in the current solver.
- A 40 ns period and the same full-accuracy settings in both arms, including eight π sections per span, the configured extracted cell views, and two counts per search round.
- Each arm starts with a cold probe cache. Wire extraction and full-accuracy cell preparation are warmed before timing. Timings include the compact view preparation and seed probes where applicable, the full search, and cancelled speculative work. CPU time includes the Python worker and its children. Wall time sums individual solves with up to four benchmark workers on a Ryzen 9 5900X. The arm order alternates across routes.

Run from the repository root with an empty output directory.

```sh
.venv/bin/python scripts/benchmark_stage_seed.py --out /tmp/longhaul-stage-seed --jobs 4
```

The victim-only prototype runs through the benchmark harness.

| First 45 routes, prior solver | Liberty seed | Victim-only seed |
|---|---:|---:|
| Sum of wall time | 3,008.13 s | 2,413.53 s |
| Sum of CPU time | 5,532.77 s | 4,466.86 s |
| Configured probes dispatched | 152 | 174 |
| Compact probes dispatched | 0 | 60 |

This version saved 20% in aggregate wall time and 19% in aggregate CPU, with both totals strongly influenced by long opposite-switching cases. The median route took 6% longer. The two strategies agreed on 44 of 45 final status/count pairs, including 43 passing routes and one `cannot_meet`. On the remaining 10 mm opposite-switching route with a 0.5 ns limit, the old Liberty-seeded search jumped from `N=33` to `N=63–64` and reported `cannot_meet`. The compact-seeded run found a configured passing simulation at `N=34` with 0.4858 ns worst slew. [Per-route victim-only data](2026-12-18-compact-stage-seed.csv)

The solver now checks the adjacent count when a barely failing slew rounds the next estimate back to the same count. It also searches the unresolved gap between a measured feasible count and a higher count that cannot settle in the period. That second check prevents an infeasible high count from ending the search across an untested gap.

A fresh configured run at the failing 10 mm point confirmed `N=34` after probing 27, 28, 32, 33, and 34. It skipped the expensive probes at 63 and 64. [Corrected 10 mm run](2026-12-18-stage-seed-10mm-regression.csv)

## Full topology with transistor-only cells

The [second prototype](../../../scripts/merged_cell_stage_seed.py) uses the ordinary ngspice probe with the configured victim and neighbors, wire mesh, timestep, supplies, and receiver. It removes the explicit capacitors from the already lumped cell views. Every transistor card is copied unchanged. The existing aimed search first finds a passing stage count with those views, then the outer solve uses that count to start the existing search with the configured views.

The slow-corner configuration already uses `lump` with parallel-device merging. Its reduced `inv_4` has two transistor instances, six explicit capacitors, and zero resistors. Its reduced `buf_4` has four transistor instances, ten explicit capacitors, and zero resistors. The transistor-only copies have the same two and four device cards respectively. For a matched `N=1` probe, the top-level simulation cards matched after excluding the cell include path. The lumped-capacitor option is already the configured baseline for this test.

This experiment covers nine routes with the same three neighbor configurations, at lengths of 0.5, 2, and 5 mm and a 0.5 ns limit. It uses the same timing method with two benchmark workers. The initial and final searches use two counts per round and contribute to the measured total.

```sh
.venv/bin/python scripts/benchmark_stage_seed.py --experiment merged-cells \
  --out /tmp/longhaul-merged-seed --jobs 2 --lengths 500 2000 5000 --limits 0.5
```

| Nine routes | Liberty seed | Full topology, transistor-only seed |
|---|---:|---:|
| Sum of wall time | 89.46 s | 140.67 s |
| Sum of CPU time | 147.84 s | 236.07 s |
| Configured probes dispatched | 23 | 15 |
| Transistor-only probes dispatched | 0 | 23 |

Both strategies met the limit at the same stage count on all nine routes. The transistor-only seed took 86.77 s of wall time and 143.36 s of CPU before configured verification. It visited the same set of stage counts as the baseline search in each route. Total wall time rose 57% and CPU time rose 60%. All nine routes took longer. Six pairs of same-count probes with active, opposite-switching neighbors also had identical non-include simulation cards. [Per-route full-topology data](2026-12-18-merged-cell-stage-seed.csv)

## Coarse transient search with configured verification

[`longhaul solve --fast-seed`](../../../src/longhaul/fast_stage_seed.py) uses the configured victim, neighbor drivers, cell views, wire resistance and capacitance, and two-cycle stimulus. The seed search targets two π sections per span subject to the physical landmarks, caps the timestep at the smaller of 40 ps and `max_tran / 12`, omits decaps, and measures the crossings used for slew and settling. The ordinary solver checks the seed at configured accuracy with decaps restored and makes the final decision.

The paired matrix uses 2 and 5 mm routes, a 0.5 ns limit, and opposite-switching neighbors. Each length is tested with no offsets, 18°/54° input phase skews, stage-length staggers of 0.125/0.375, and both together. Each case is run with zero decaps and with three decaps per driver on the victim and neighbors, at 50 Ω per decap pin. The 40 ns period makes the phase skews 2 ns and 6 ns. The benchmark includes the coarse seed probes and the configured verification.

```sh
.venv/bin/python scripts/benchmark_stage_seed.py --experiment fast-search \
  --out /tmp/longhaul-fast-seed --jobs 4 --lengths 2000 5000 --limits 0.5 \
  --modes opposite --geometry unshifted skew stagger both --decaps 0 3
```

The mesh always includes repeater and shield-tap coordinates before subdividing gaps. In the 2 mm, four-stage case with both offsets and decaps, each stage is 500 µm. The coarse and configured meshes both land at the neighbor offsets of 62.5 and 187.5 µm. The coarse deck has 16 victim wire pieces instead of 32, and each neighbor couples about 403.600 fF to the victim in both decks. A coarse mesh preserves the landmarks and the total coupling. It changes the lumped placement of capacitance between landmarks.

Exhaustive configured scans from `N=1` independently confirmed the six shifted 2 mm cases with and without decaps. Skew alone and skew with physical stagger both require four stages. Physical stagger alone requires five stages. An end-to-end CLI run checked that the coarse decks omit decaps and use a 40 ps step, while the final decks contain the requested decaps and use the configured 10 ps step.

| Sixteen routes with the ngspice `very_low` preset | Liberty seed | Coarse seed |
|---|---:|---:|
| Sum of wall time | 508.58 s | 338.09 s |
| Sum of CPU time | 910.53 s | 617.65 s |
| Configured probes dispatched | 60 | 32 |
| Coarse probes dispatched | 0 | 60 |

All 16 routes finished sooner and returned the same configured stage count and measured slew. Summed wall time fell 34% and CPU time fell 32%. For routes with both phase skew and physical stagger, summed wall time fell 40%. With three decaps per driver it fell 35%. [Per-route very-low-accuracy data](2026-12-18-very-low-stage-seed.csv)

The ngspice preset was also compared at fixed stage counts on eight identical coarse circuits against a 2.5 ps reference with `reltol=1e-4`. Across the two lengths and four geometry cases, the largest delay difference was 0.26% and the largest worst-slew difference was 0.40%. The backend qualification target is 10% for each end-to-end delay against a converged same-circuit reference. [Fixed-count accuracy data](2026-12-18-ngspice-coarse-accuracy.csv) · [Backend calibration guide](../../transient-backend-guide.md)

A local `gui --fast-seed` Optimize run finished at its 12-probe budget, including coarse probes, with two verified candidates. The coarse decks used the ngspice preset. The configured decks restored decaps and backed the scores.
