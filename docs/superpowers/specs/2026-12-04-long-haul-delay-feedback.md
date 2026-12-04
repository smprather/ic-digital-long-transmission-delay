# Long-haul route delay design feedback

Keep the shared GUI and batch simulation engine. Before using its results to train the response surface model (RSM), revise the stage-count search, test the stability of the selected stage count, and make completed runs reproducible. [Design draft](2026-12-04-long-haul-delay-design.md)

## Stage-count search

Doubling and bisection rely on worst-case slew decreasing or staying flat as the stage count increases. In a local ngspice 46 check with the installed SS `inv_4` models and estimated wire RC, a 10 µm route with the end load disabled had worst slews of 18.52, 30.85, and 34.01 ps at one, two, and three stages. A search that samples only some stage counts can skip a passing count when slew reversals straddle the limit.

If the solver promises the smallest passing count, verify every smaller count before returning it. Return `cannot meet` only after ruling out every count through `max_stages`. [Stage-count solve](2026-12-04-long-haul-delay-design.md#77-stage-count-solve)

## Numerical convergence

The proposed convergence tests compare delay after halving the timestep and π-segment length. A small slew change near the limit can change the selected stage count even when the delay at a fixed count barely moves. Test the worst slew and selected count near the pass boundary using production wire RC. Set `.tran`’s `tmax` explicitly to keep the timestep cap fixed when retrying with a longer stop time. [Integration tests](2026-12-04-long-haul-delay-design.md#712-testing) · [ngspice transient analysis](https://nmg.gitlab.io/ngspice-manual/analysesandoutputcontrol_batchmode/analyses/tran_transientanalysis.html)

## Measurement failures

In a local check, ngspice 46 logged a missing threshold crossing and exited with status `0`. Require both delays and all `2N` stage-end transition times to be present and finite before accepting a probe or caching it as usable. [Stimulus and measurements](2026-12-04-long-haul-delay-design.md#76-stimulus-and-measurements)

## Cache identity and concurrent writes

The configured `mos_ss` section includes `sg13g2_moslv_mod.lib`, which includes `sg13g2_moslv_parm.lib`. Include the resolved dependencies and the ngspice build in the cache identity. Publish completed probe artifacts atomically because the JSONL append lock covers the results log and the GUI and CLI can target the same probe directory. Cache raw measurements independently of the transition limit so changing the limit can reuse existing simulations. [Runs, caching and the results store](2026-12-04-long-haul-delay-design.md#79-runs-caching-and-the-results-store)

## RSM handoff

Persist one `SolveResult` per requested route and link it to the probe records. The training pipeline needs the selected stage count, delay and solve status even when every probe was served from cache. [Engine interface](2026-12-04-long-haul-delay-design.md#78-engine-interface)
