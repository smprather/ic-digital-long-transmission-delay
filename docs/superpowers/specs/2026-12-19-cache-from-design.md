# Reuse other runs' probe caches: `--cache-from` (design)

## Intent

The user keeps boilerplate GUI launch args. They want those args to name every
earlier run, e.g. `longhaul gui --config c.toml --cache-from 'longhaul/runs/*'`,
so that probes a batch run (or an earlier GUI session) already simulated are
reused, not re-simulated. Low signal-to-noise output is as unwelcome as
silence.

## Decisions (user)

- The GUI only **reads** attached caches. Every new probe goes into its own
  run directory's cache.
- The flag takes a **glob pattern**, can be repeated, and a plain run directory works too.
- Incompatible run directories are **skipped**, reported as one summary line,
  not one line per directory.
- CLI flag only for now; no GUI menu to attach caches mid-session.

## Decisions (mine)

- **Probe key fix first.** Today two runs with identical inputs compute
  different keys, because the reduced cell netlists live under each run's
  `cache/lpe_reduced/`, and that absolute path enters both the deck text
  digest and the `files` map of `probe_key_parts`. The key canonicalises the
  run's own cache dir to a fixed token, the way asset aliases are already
  dealiased. The files are content-named and their digests stay in the key,
  so nothing real leaves it. Every existing probe misses once (accepted:
  cache misses are fine).
- **What is read through:** probes (`cache/probes/<key>/`) and the solve
  journal (`cache/solves.jsonl`, used by the Sweep/Optimize cache estimates).
  Wire-cap, LPE and reduced-netlist caches stay per run: seconds to rebuild.
- **Skip rules**, lossless only: this GUI's own run; not a run directory (no
  `cache/`); no probes recorded (`cache/probes.jsonl` missing or empty); every
  recorded probe from another longhaul version. The version is part of the
  probe key, so an other-version run can never hit and skipping it loses
  nothing. Same-version runs are attached even when their config differs (a
  miss costs a stat per run); the summary counts their probes recorded under
  this config's settings so the user sees what is useful.
- **Lookup order:** own cache, then attached caches with the most recently
  written `probes.jsonl` first. No copying into the own cache.
- **Output:** one line at launch, printed by the CLI to stderr and logged,
  plus a permanent status-bar label in the GUI with the per-run details in its
  tooltip. A warning (log level WARNING, label in the warning colour) only when
  a pattern matched nothing or nothing was attached.
- **Resume:** the GUI state stores the patterns, not the expanded list.
  `gui --resume` re-expands them, so it picks up runs finished since. An
  explicit `--cache-from` on resume replaces the stored patterns.
- **Unquoted globs** work: the flag takes one or more values (`nargs="+"`,
  `action="extend"`).

## Non-goals

`--cache-from` on `solve`/`sweep`/`optimize` (cheap later); attaching mid-session;
copying or merging caches; pruning old runs.
