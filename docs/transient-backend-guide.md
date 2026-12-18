# Coarse transient accuracy

`--fast-seed` asks the transient backend for `AccuracyMode.VERY_LOW`. The stage search supplies a circuit with the actual input phase, repeater placement, and neighbor topology, a coarser wire mesh, and decaps omitted. It requests just the crossings needed for stage slew, delay, and settling. A configured probe validates the selected stage count and supplies the result and optimization metrics.

## Accuracy target

Tune a backend's `very_low` preset so that **each end-to-end delay, under rising and falling input, is within 10% of a converged reference**. For this comparison, run exactly the same coarse circuit at exactly the same stage count, with the same stimulus, crossings, mesh and omitted decaps. Tighten the reference timestep and tolerances until further tightening changes delay and slew by less than 1%. Compare the relative delay error as `abs(coarse - reference) / abs(reference)`. The 10% limit qualifies the simulator settings on that circuit. The separately configured final simulation also restores the full mesh and the decaps.

On representative cases near the stage boundary, also aim for worst stage-end slew within 10% of the reference and check that both analyses agree on whether the route settles inside its measurement windows. Exercise the slow and fast ends of the site's operating range, short and long routes, input phase skew, physical stagger, and counts on both sides of the transition limit. Test at least one configured run with decaps restored. Measure total search and verification time separately from the fixed-count accuracy check.

## Implementing a backend preset

Declare `AccuracyMode.VERY_LOW` in `TransientSimBackend.search_accuracy_modes` and implement `build_search_deck(cfg, circuit, *, max_tran_ns, accuracy)`. Apply the requested mode's numerical settings when rendering the deck and include any required simulator arguments when running it. Return a deck tagged with the applied `AccuracyMode`. Longhaul rejects an undeclared mode or a returned deck that lacks the requested mode tag.

Apply the coarse settings after user deck options, or pass an explicit simulator preset that enforces the requested mode. Keep the normal `build_deck` and configured simulator arguments for verification. Save the signals needed by the crossing measurements. Coarse probes do not publish waveforms or populate the configured probe cache.

| Backend | Very-low-accuracy mapping |
|---|---|
| ngspice | `reltol=0.01`, `vntol=1e-5`, `abstol=1e-11`, `trtol=14`, and `tmax` capped at `min(40 ps, max_tran / 12)` |
| Spectre Classic or APS | `errpreset=liberal`, `reltol=0.01`, and `maxstep` capped at `min(50 ps, max_tran / 10)`. An explicit APS preset on the command line is set to `liberal` for the search. |
| Spectre X | `+preset=vx`, `+postlpreset=vx`, and `-preset_override=maxstep` for the same Spectre timestep cap |

See the simulator references for the option semantics. The Spectre mapping has renderer and command-line tests. A live site should qualify it against the target above before relying on its coarse-search results. [ngspice simulator options](https://nmg.gitlab.io/ngspice-manual/analysesandoutputcontrol_batchmode/simulatorvariables__options.html) · [Spectre accuracy presets](https://community.cadence.com/cadence_blogs_8/b/cic/posts/accuracy-101) · [Spectre X maxstep override](https://community.cadence.com/cadence_blogs_8/b/cic/posts/spectre-tech-tips-how-to-migrate-to-spectre-x)
