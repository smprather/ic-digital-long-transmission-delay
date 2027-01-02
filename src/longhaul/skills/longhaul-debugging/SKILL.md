---
name: longhaul-debugging
description: Use when a longhaul run fails, hangs, exits non-zero, is cancelled, or its results look wrong — diagnosing a run, reading its logs efficiently, choosing check vs doctor, interpreting exit codes, or deciding what to rerun.
---

# Diagnosing longhaul runs

Reference facts live in `longhaul help logs` and `longhaul help results`;
this skill is the order to apply them in. Do not dump a whole run log or
a simulator `cycle.log` into context — real ones run to thousands of
lines (VERBOSE deck chatter) and hundreds of KB.

## 1. Find the log

The command prints `log: <path>` (on stderr under `--json`). On failure
the error also carries `(log: <path>)`. That run log is
`<root>/runs/<run-id>/logs/<command>.log`. Its first line records
`argv=`, run_id and root — reconstruct the exact invocation from it.

## 2. Grep first, read second

```sh
grep -E " WARNING | ERROR " <run-log>     # what must be known
grep " INFO " <run-log>                   # the narrative
```

- WARNING first: failed probes, discarded polarity fixes, refused
  unauthenticated pilot peers, pilots that fell back to files, unreadable
  collateral paths, rejected pilot submissions, pilots that exited before
  connecting, and waiting work failed after 3 bsub rejections.
- INFO second: `route ...`, `starting at N=...`,
  `N=...: worst ... (limit ...) pass/over`, `done: <status> ...`,
  `coarse search unavailable; searching at configured accuracy: ...` (the
  backend cannot run the default coarse search and runs the configured W-ary
  search once per solve), sweep/optimize `wave ...` lines (points, slots
  busy against the simulation slot budget, wall seconds; optimize labels show
  the search phase such as `seed`, `exhaustive`, `batch`, `restart`, or
  `(async)` for each reporting wave of Q finished async-batch points), and `LSF pilots
  ... running · ... pending` pool changes. This usually answers why it
  stopped.
- DEBUG only for per-probe timing (N, key prefix, seconds) and every
  scheduler call (command + count of ids).
- VERBOSE (the majority of lines: simulator start/finish pairs, tool
  `--version` dumps) only when a tool itself failed — then open the
  simulator log the VERBOSE/error line names, tailed or grepped for
  errors, never read whole. `cache/probes/<key>/cycle.log` is raw
  ngspice output (can be ~1 MB); the run log's bounded excerpt plus
  its `Error` lines are almost always enough. A deck timeout names
  `spice.deck_timeout_min` (`0` disables the limit; `longhaul calibrate`
  always runs its decks with no timeout).

Levels: the file always records VERBOSE; set
`LONGHAUL_LOG=INFO|DEBUG|VERBOSE` to raise console (stderr) verbosity.
A piped run shows no progress bar (TTY-only) — that is not a hang;
watch the INFO lines or the log file instead.

## 3. Prefer structured outputs over prose

- `longhaul solve --json` / `calibrate --json` / `optimize --json`:
  stdout is one JSON document; parse it, never the text summary
  (auto-scaled ps/ns/fJ units). Key meanings: `longhaul help results`.
  `calibrate --json` also reports per-layer verdicts, `failed` cases with
  their reasons and log paths, and its `calibration.md`/`calibration.json`
  paths; progress goes to stderr.
- `<run>/cache/probes.jsonl` (per newly simulated probe) and
  `cache/solves.jsonl` (per returned solve, with probe keys and
  simulated/cached marks).
- `<run>/cache/probes/<key>/result.json` + `key.json` per probe: diff
  two `key.json` files to explain a cache miss.
- `<run>/cache/drive/<key>.json` per measured cell drive resistance
  (failed drive decks and logs are under `cache/drive/failed/`; the
  ConfigError names both).
- Sweep/optimize run dirs: `points.csv`, `candidates.csv`, `best.json`,
  `pareto.csv` — written incrementally, safe to read after a cancel.
  `optimize.toml` records `search = "pattern"|"batch"` (batch is the default,
  async) and
  `explore_fraction` (async batch global share in [0, 1], default 0.1;
  pattern ignores it), along with the weights, locks, free grids and
  `[sides]` that produced the run. Live GUI weight changes appear as
  `[[optimize.weight_changes]]` (`after_points`, `weights`), one INFO log line
  `weights changed at point N`, and final weights in `best.json`; the status
  line shows `weights changed at point N` for 10 s. The raw optimize journal's
  `finish_order` column records async completion order; replay/resume uses
  that order (GUI resume sorts restored rows by `finish_order`; all random
  draws come from a hash of the problem, so the same completion order and
  cache reproduce the same run).

## 4. Read the exit code before rerunning

Per-command tables are in each `longhaul <cmd> --help` epilog. Short
version: 0 success (solve also 0 for `cannot_meet`); 1 failed simulation
or ConfigError; 2 bad input / RouteError / PlanError / OSError /
argparse; 130 cancelled (says nothing about the route). `calibrate` exits
1 when failures leave any layer with fewer than 1 measured case. A
cancelled or timed-out harness kill is not a route verdict. On solve the
first Ctrl-C cancels and prints `cancelling (Ctrl-C again to quit now)`;
on sweep and optimize it stops the run and prints `stopping (Ctrl-C again
to quit now)`. A second Ctrl-C exits at once with 130 (journal of finished
rows kept). Optimize stop statuses: `exhausted`
(whole domain evaluated), `time_limit` (label "time limit reached";
`max_minutes` elapsed, in-flight points cancelled and excluded),
`cancelled` (shown as "stopped" in the GUI/human output), `aborted`,
`no_feasible`, `infeasible`; `time_limit` is a normal stop (exit 0 with a
winner, 1 without), only `cancelled`/Ctrl-C is 130.

## 5. Config problems: check, then doctor

`longhaul check` (fast, no sim; lists catalog/tools/PVT) before
`doctor --local` (adds a 1-stage sample probe) before a full `doctor`
(adds the farm probe when `[execution.lsf]` is enabled and reports
`pilot_idle_min`, bsub -ptl support, and for pilots the 1-pilot connect
test, round-trip latency, fallback reason, unreadable collateral paths,
a pilot that exits before connecting (job id, exit status or reason,
scheduler log),
and the scheduler calls made during the sample). The error
hint printed under a bad config names the exact `check` command.
`longhaul help config` lists the traps; `docs/config-guide.md` in the
repo is the full schema. Always validate with `--root /tmp/<scratch>`.
With `[execution.lsf]` enabled, Solve/Sweep/Optimize share a pilot pool under
`<run>/farm/pool` (`execution.lsf.pilot_idle_min` minutes idle exit; `0`
uses one LSF job per simulation). The pool warm-fills `max_jobs` pilots in one
burst, then sizes to `min(max_jobs, queued + running requests)`, submitting
missing pilots in bursts and releasing excess pending pilots (newest first,
one batched `bkill`) after 30 s unneeded; connected idle pilots exit after
`pilot_idle_min`. Logs show `LSF pilots: submitted N for D queued simulations
(A alive)` and `LSF pilots: released N pending pilots (demand D, C connected)`.
A rejected `bsub` warns once per distinct reason (name removed; repeats at
DEBUG); 3 consecutive rejections with no live pilot fail every waiting
request with `LSF rejected the pilot job 3 times: ...; check
[execution.lsf] queue/project/resources (longhaul doctor)`, and a new
request retries one submission (a success resets the counter).
If three consecutive pilots connect and exit before `bsub` returns, produce
no results and leave no pilot available or pending, the pool pauses and
fails waiting requests. Check the last job ID in the warning and inspect
its scheduler log. A new request restarts submission.
Pilots use an authenticated TCP endpoint (`pilot_host`, `pilot_port`). Check
that execution hosts resolve the advertised `pilot_host`. A hostname uses
wildcard listening even if the submit host resolves its own name to loopback.
An IP literal or localhost alias binds to that address. TCP jobs are
submitted inline with
`--tcp HOST:PORT --nonce N --idle-min M --pool-dir ...` and the secret only in
the bsub process environment (`LONGHAUL_PILOT_SECRET`, hex), while
`<pool>/endpoint.json` and `<pool>/secret` are for the file-queue fallback.
The deck and run-root files travel in the work message (PDK collateral
outside the run root must be readable at the same path on the execution host;
the run root itself may be local disk, but the `-oo` scheduler log then lands
on the execution host and a pilot that exits before connecting is reported
with its job id, exit status and that path). A
pilot that cannot connect/authenticate within 30 s falls back to the
file queue with counter heartbeats (`<pool>/session.heartbeat`,
`<pool>/claimed/<pilot>/heartbeat`; unchanged for 60 s = dead); that fallback
needs the pool directory on a shared filesystem. The GUI
status bar shows `LSF pilots <running>/<max_jobs> running · <pending>
pending` (plus `· <n> via files` when pilots fell back); CLI exit and
session close send `stop` and bkill pending/running pilots. `bjobs` is
batched and rare (only unconnected submitted pilots, at most once per
5 minutes plus a first check 30 s after each burst); when all submitted pilots
end without ever connecting, waiting requests fail at once with their job ids
and exit statuses (a pending-limit kill quotes the `bjobs -l` reason,
`TERM_PEND_TIME_LIMIT: ...` on LSF, instead of an exit code).

## 6. Rerun expectations

- Optimize GUI live criteria: use **Criteria…** / remove (**×**) in Weighted
  mode (0-1 weight sliders, step 0.01; % labels show effective shares) or
  switch to **Equation** mode and press **Apply criteria** while running. Edits alone
  do nothing; Apply reflows the table/best immediately. A change is recorded
  only once the next solve point launches: the status line shows `weights
  changed at point N` for 10 s, the log gets one INFO `weights changed at
  point N` line, and `optimize.toml`/run state record
  `[[optimize.weight_changes]]` (`after_points`, `weights`). The final best
  and `best.json` score with the weights in force at the end and list the
  changes; resume replays them. Pattern restarts descent from the new best
  (rechecking solved neighbours for free); async batch resets the trust
  region around the new best without refitting its per-metric surrogates.
  Points already in flight finish. Locks, free knobs, grids and domain cannot
  change during a run.
- The desktop GUI has two palettes: `longhaul` (default) and the dark navy
  `racing` theme. `gui --theme NAME` overrides `[gui] theme` for one session;
  **View > Theme** saves `[gui] theme` (numbered `.bak`) and applies it via
  the same reload path as File > Reload config. **View > Units** saves
  `[gui] time_unit` (`auto`/`ps`/`ns`) and `[gui] length_unit`
  (`auto`/`um`/`mm`) and refreshes open views and HTML reports live without
  reloading (never affecting probe caches or canonical TOML/JSON/CSV files).
- Separate CLI invocations never share probe caches: `cached: 0` on a
  rerun is normal, not a bug. Reuse happens within one run, a GUI
  session, or `gui --resume <run-dir>`. Optimize resume restores rows in
  the journal's `finish_order` completion order used by async batch
  decisions.
- To reuse earlier runs' probes in a GUI, launch `gui --cache-from
  'longhaul/runs/*'` (glob, quote it; repeatable; a plain run dir works
  and several unquoted values after one flag work too). It is read-only
  — new probes still go to this run's cache; attached
  `cache/seed-probes/` and `cache/drive/` results also feed coarse
  searches and cell drive measurements. Runs from another
  longhaul version, runs with an empty cache, and non-run dirs are skipped
  losslessly (one summary line at launch, plus a `cache-from: N runs` status-bar
  label). `--resume` re-expands stored patterns; an explicit flag
  replaces them.
- When checking a shield override, inspect `route.sides` in the Solve JSON.
  `--set shielded=false` activates the file's switching pattern. A shielded
  route keeps the period and ignores the other switching settings.
- Numbers that look off but no error? `longhaul solve --accurate` (the
  Solve tab's Accurate solve button) re-solves with unreduced cell
  netlists and >= 10 mesh pieces per stage and tables every metric with
  abs/rel deltas: a large delta means the fast settings (reduction or
  mesh spacing) affect the result. If N changes, compare the extra column
  at the original N to isolate the settings change. It uses the unreduced
  drive resistance and the same local or LSF executor as the two solves.
- Auto transient step (`solve.tran_step = "auto"`, divided by
  `solve.tran_step_divisor`) and auto mesh (`path.mesh = "auto"`, RC <=
  `path.mesh_rc_fraction` of the worst transition) use the coarse pass's
  measured worst transition per N (or nearest coarse N), capped by the
  stage-1 input transition (the limit ramp, or `solve.stimulus_ramp_ns` on
  the no-limit pre-driver deck) so a slow deck never steps coarser than the
  forced input edge and aborts the transient. `longhaul
  calibrate` measures the coarse deck explicitly at each case's N and uses
  the measured rule, never the estimate fallback; the doctor sample and
  accurate's same-N rerun still use the estimate-step/8-piece fallbacks.
  Check reports `path.pi_per_span` and `end_load.enabled` as obsolete and
  `check --update` migrates `pi_per_span` to `mesh = "auto"` and drops
  `end_load.enabled`. Old study-file `[sides] left/right` tables load
  with one warning when symmetric (identical sides, or both `shield` ->
  `shielded = true`); different or one-sided shields are refused with the
  new symmetric form named. `check --solve/--sweep/--opt FILE` reports the
  old form and `check --update` rewrites it and drops no-longer-used study
  keys (`optimize.budget_sims`, `optimize.tol`/`restarts`,
  `search.tol`/`restarts`, `lock.end_load`, `solve.end_load`,
  `sweep.fixed.end_load`) with their comments; every rewrite keeps a new
  backup (`.bak`, then `.bak.1`, `.bak.2`, ... first free), never
  overwriting an existing one. `check --opt/--sweep` also validates and
  plans the study, so freeing/sweeping a routing layer with a concrete
  Metal below/above that would drop layers exits 2 naming the dropped
  layers and the fix.
- `cannot_meet` with no best count and a `no stage count can meet ...`
  warning: the limit is under half of what one stage with the shortest wire
  takes, so nothing was searched (`fast_seed.decision = below_one_stage`).
  Loosen the limit, or try a stronger drive.
- `cannot_meet` and half-period `infeasible` counts are results, not
  crashes — tighten `max_tran_ns`/`max_stages` or lengthen the `[sides]`
  period. Active decks always place a pre-driver (`XP`, selected from
  `cells.boundary_regex` via `solve.predriver` / `--set predriver=CELL`)
  before stage 1 input `in` and an end load on the victim and active/static0
  neighbor far ends. The limit is part of the probe key (it sizes the ideal
  ramp into the pre-driver, so each limit has its own probes; delay triggers
  from `in` and `max_tran_ns` checks repeater stages only); on the no-limit
  deck path `solve.stimulus_ramp_ns` drives the pre-driver and changes the
  decks/keys.
- Default solves run a coarse `very_low` W-ary search first and reuse
  cached results (`cache/seed-probes/`), including those attached with
  `--cache-from`. Search width follows the solve's slots; configured rounds
  probe a small window around the coarse high end and cancel still-running
  probes once the bracket closes (or `max_stages` fails). A backend without
  `very_low` logs one INFO fallback line naming why and runs the same W-ary
  search at configured accuracy.
- A simulator failure (exit ≠ 0) is a failed probe: fix the tool/model
  cause from its log excerpt, then rerun; the same probe key means the
  fixed deck re-simulates rather than serving the failure.
