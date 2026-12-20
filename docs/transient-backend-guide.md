# Coarse transient accuracy

Every default solve — Solve, Sweep, Optimize, the GUI and `longhaul demo` — asks
the transient backend for `AccuracyMode.VERY_LOW` first and runs a W-ary stage
search at that accuracy over `[1, max_stages]`: the first round probes W counts
spread geometrically across the range (including 1 and `max_stages` when
W >= 2), later rounds spread W counts evenly inside the open bracket, and the
search ends when the coarse bracket closes. The matching high end is the
configured solver's starting count, `start_n`; the configured solver then
performs its usual search and polarity checks with the configured cells,
accuracy, wire mesh, and decaps.

The coarse search supplies a circuit with the actual input phase, repeater
placement, and neighbor topology, a coarser wire mesh, ideal-wire cell
netlists, and decaps omitted. It requests just the crossings needed for stage
slew, delay, and settling. If ideal-wire reduction, a coarse probe, or the
backend's `very_low` support cannot supply a count, the configured accuracy
runs the same W-ary search from scratch; an unsupported backend logs one INFO
line naming why. When the coarse search finds no passing feasible count, the configured solver
verifies the coarse-best count and `max_stages` at configured accuracy; both
failing decides `cannot_meet`, and a passing verified count falls back to the
full configured search. If no coarse count settled at all, the coarse pass
first refines its largest holes until a feasible count appears or every hole
has at most 4 counts, then verifies `max_stages` and the best partially settled
count; any feasible verified count falls back to the full configured search.

## Accuracy target

Tune a backend's `very_low` preset so that **each end-to-end delay, under rising and falling input, is within 10% of a converged reference**. For this comparison, run exactly the same coarse circuit at exactly the same stage count, with the same stimulus, crossings, mesh and omitted decaps. Tighten the reference timestep and tolerances until further tightening changes delay and slew by less than 1%. Compare the relative delay error as `abs(coarse - reference) / abs(reference)`. The 10% limit qualifies the simulator settings on that circuit. The configured search uses the configured cell views and mesh and restores decaps.

On representative cases near the stage boundary, also aim for worst stage-end slew within 10% of the reference and check that both analyses agree on whether the route settles inside its measurement windows. Exercise the slow and fast ends of the site's operating range, short and long routes, input phase skew, physical stagger, and counts on both sides of the transition limit. Test at least one configured run with decaps restored. Measure total search and verification time separately from the fixed-count accuracy check.

## Measuring the stage-count estimate

Every solve that runs the coarse search records a `fast_seed` object in its
JSON result and in the run's `cache/solves.jsonl`. This includes Sweep points,
Optimize candidates, and GUI solves. The object records the coarse bracket's
high end (`seed_n`; null when the coarse pass decided a cannot-meet handover),
the coarse-run count (`coarse_probes`), any fallback reason, whether that N
passed the configured max-tran check (`configured_met`), and the configured
search's minimum passing N before any polarity fix (`configured_min_n`). It
also records `decision` (`coarse_start`, `coarse_cannot_meet`, or
`configured_search`) and `verified_counts`, the configured counts checked
after a coarse cannot-meet (max_stages plus the coarse-best count). A missing
result is JSON `null`, including when a speculative configured solve at N was
cancelled.

Pass one or more run logs to `jq` to summarize the solves.

```sh
jq -s '
  [.[].fast_seed | select(. != null)] as $all
  | [$all[] | select(.configured_met != null)] as $checked
  | [$all[] | select(.seed_n != null and .configured_min_n != null)] as $compared
  | {
      attempts: ($all | length),
      no_seed: ([$all[] | select(.seed_n == null)] | length),
      checked: ($checked | length),
      failed_checks: ([$checked[] | select(.configured_met == false)] | length),
      compared: ($compared | length),
      exact: ([$compared[] | select(.seed_n == .configured_min_n)] | length),
      too_low: ([$compared[] | select(.seed_n < .configured_min_n)] | length),
      too_high: ([$compared[] | select(.seed_n > .configured_min_n)] | length)
    }
' path/to/run/cache/solves.jsonl
```

A successful configured solve at the proposed N establishes that N meets
max-tran. The `too_high` count measures how often a single passing check
would have accepted extra stages. Use both rates when evaluating a
one-solve verification path.

## Implementing a backend preset

Declare `AccuracyMode.VERY_LOW` in `TransientSimBackend.search_accuracy_modes` and implement `build_search_deck(cfg, circuit, *, max_tran_ns, accuracy)`. Apply the requested mode's numerical settings when rendering the deck and include any required simulator arguments when running it. Return a deck tagged with the applied `AccuracyMode`. Longhaul rejects an undeclared mode or a returned deck that lacks the requested mode tag.

Apply the coarse settings after user deck options, or pass an explicit simulator preset that enforces the requested mode. Keep the normal `build_deck` and configured simulator arguments for verification. Save the signals needed by the crossing measurements. Coarse solves do not publish waveforms or populate the configured solve cache.

| Backend | Very-low-accuracy mapping |
|---|---|
| ngspice | `reltol=0.01`, `vntol=1e-5`, `abstol=1e-11`, `trtol=14`, and `tmax` capped at `min(40 ps, max_tran / 12)` |
| Spectre Classic or APS | `errpreset=liberal`, `reltol=0.01`, and `maxstep` capped at `min(50 ps, max_tran / 10)`. An explicit APS preset on the command line is set to `liberal` for the search. |
| Spectre X | `+preset=vx`, `+postlpreset=vx`, and `-preset_override=maxstep` for the same Spectre timestep cap |

See the simulator references for the option semantics. The Spectre mapping has renderer and command-line tests. A live site should qualify it against the target above before relying on its coarse-search results. [ngspice simulator options](https://nmg.gitlab.io/ngspice-manual/analysesandoutputcontrol_batchmode/simulatorvariables__options.html) · [Spectre accuracy presets](https://community.cadence.com/cadence_blogs_8/b/cic/posts/accuracy-101) · [Spectre X maxstep override](https://community.cadence.com/cadence_blogs_8/b/cic/posts/spectre-tech-tips-how-to-migrate-to-spectre-x)
