"""Static help prose: per-command epilogs and `longhaul help <topic>` text.

Kept separate from cli.py so the facts live in one place and ship in the
wheel. Wording here must match handler behavior in cli.py (exit codes,
stdout/stderr routing); tests/test_help.py pins the wiring.
"""

_LOG_LINE = """\
log: every command prints a `log: <path>` line pointing at its run log:
<root>/runs/<run-id>/logs/<command>.log, or for sweep/optimize the study
log inside the study directory (see 'longhaul help logs').
--root defaults to $LONGHAUL_ROOT, else ./longhaul; each invocation gets a
fresh run directory and a fresh probe cache (no reuse across invocations
unless `gui --cache-from` attaches earlier runs read-only; reuse also happens
within a run, a GUI session, or `gui --resume`)."""

_EXIT_LINE = """\
exit codes: 0 success; 1 failed simulation or ConfigError; 2 bad input,
RouteError/PlanError/OSError or argparse error; 130 cancelled (Ctrl-C)."""

COMMAND_EPILOGS: dict[str, str] = {
    "check": f"""\
Prints the PVT corner, wire-RC backend, libraries, catalog cells, decaps
and routing layers to stdout, then the log: line. No simulation runs.
{_LOG_LINE}
{_EXIT_LINE}
check --update is the only command that writes the config: it adds the
tracked missing options at their defaults, deletes no-longer-used keys,
and keeps a new backup without overwriting an existing one (<name>.bak,
then .bak.1, .bak.2, ... first free; messages name the one written).
Without --update, check never writes. --solve FILE / --sweep FILE /
--opt FILE also check those study files' [sides] table: an old left/right
form is reported, and check --update rewrites it to the symmetric form
(identical sides -> one setting; both mode = "shield" -> shielded = true)
and deletes no-longer-used study keys (optimize.budget_sims,
optimize.tol/restarts, search.tol/restarts) with their comment blocks,
printing `dropped no-longer-used option(s): ...` and naming the new
backup. --opt FILE and --sweep FILE are also validated and planned against
--config, so domain errors (including a free/swept routing layer that a
concrete Metal below or above would narrow) are reported with exit 2.""",
    "solve": f"""\
Prints the log: line first, then the result summary, to stdout. While it
runs, progress lines (preparing, the stage counts being simulated and each
one's worst transition) go to stderr. With --json, stdout carries only the
JSON document (json.loads works); the summary and log: line go to stderr.
Exit 0 for met and for cannot_meet.
{_LOG_LINE}
Exit codes: 0 met/cannot_meet; 1 failed simulation or ConfigError; 2 bad
--set/--max-tran-ns/--solve input, RouteError, OSError or argparse error;
130 cancelled (first Ctrl-C cancels and prints `cancelling (Ctrl-C again to
quit now)`; a second exits at once with 130). Machine-readable numbers: use
--json, do not parse the text summary (units auto-scale). See 'longhaul help
results'.
A solve selects the run's executor too: with `[execution.lsf]` enabled Solve
runs on the farm (pilot jobs by default; `execution.lsf.pilot_idle_min = 0`
keeps one job per simulation); see 'longhaul help config'.
--set shielded=false activates the [sides] settings from --solve FILE.
--accurate solves twice, as configured and with unreduced cell netlists at
>= 10 mesh pieces per stage (plus the configured N re-simulated accurately
when the stage counts differ), and prints one comparison table with signed
abs and rel deltas (* marks a change over 1%). With --json, stdout is the
comparison document (rows with delta_abs in SI and delta_rel_pct); the
table goes to stderr. The extra comparison uses the same executor and
the unreduced drive resistance. The exit code follows the accurate solve's status.
Finding the stage count: a solve first makes a quick pass at the simulator's
`very_low` accuracy to see roughly how many stages the route needs, then
simulates from there at your configured accuracy and reports the first count
whose worst transition meets the limit. Simulations that do not depend on each
other run at once, as many as the solve has slots for (at least
`solve.probe_window`), and those whose answer is no longer needed are
cancelled. The quick pass's measured transitions also set the automatic time
step (solve.tran_step_divisor) and wire mesh (path.mesh,
path.mesh_rc_fraction). A backend that cannot run `very_low` makes the quick
pass at configured accuracy and says why in one INFO log line. A limit that
even one stage with the shortest wire misses by twice is answered cannot_meet
at once, with a warning and no best count. README "The stage-count search"
describes it in full.""",
    "calibrate": f"""\
Calibrates solve.tran_step_divisor and path.mesh_rc_fraction for each
routing layer against a fine reference (divisor 200, mesh_rc_fraction
1e-4). Cases per layer: the default family at its smallest, middle and
largest drive, the default route length, and both N (from a solve at
--max-tran-ns using the current rules) and 2N. --set KEY=VALUE pins a
RouteInputs field (for example layer, drive, length_um); --layers L ...
selects layers; --max-cases-per-layer N caps cases per layer (default 6,
and skipped cases are reported). Real infeasible/cannot_meet cases are
reported and skipped; a reference that fails for any other reason is a
FAILED case reported in the reports and on stderr with its log path, never
a silent skip. Every calibration deck runs with no timeout (Ctrl-C still
cancels). The candidate values are swept one at a time:
tran_step_divisor {{5, 10, 20, 40, 80}} and mesh_rc_fraction
{{0.1, 0.03, 0.01, 0.003, 0.001}}. Each layer gets the smallest divisor
and largest fraction whose worst deviation over its cases and the worst
transition, rise delay and fall delay is at most --tolerance PCT (default
0.2), confirmed with both values together. On failure the two single-knob
steps run in one wave; a passing one is kept (lower total measured layer
simulation wall wins when both pass), and only if neither passes do both
step to the next finer values. Smallest stage transition is reported,
never part of the verdict. Once a case's N and coarse t_worst are known,
its reference, current and ten sweep simulations are submitted together on
the shared slot pool, overlapping cases; confirmations start as soon as a
layer's cases finish. References are prioritized so an infeasible or
failed reference cancels that case's queued sweeps. The pool stays within
the slot budget. Every deck is run with `spice.deck_timeout_min = 0` (no
deck timeout; Ctrl-C still cancels).
Prints progress lines (stderr with --json; stdout otherwise), then the
per-case and per-layer tables, verdict, speedups vs the reference and
current config, and a paste-ready TOML snippet. Every layer equal prints
scalar [solve] tran_step_divisor and [path] mesh_rc_fraction; otherwise
[solve.tran_step_divisor] / [path.mesh_rc_fraction] tables use the most
conservative layer as default and list only differing layers. Never
writes the config. Writes calibration.md and calibration.json into the
run directory <run>/; --json prints only the JSON document to stdout
(progress, log: and report paths go to stderr). Formulas: deviation is
abs(candidate / reference - 1) * 100 per metric. Report and JSON include
per-case wall s, t_worst, stage geometry, r*c per um^2, deviations,
per-layer speedups, skipped entries and FAILED cases with their reasons and
log paths. Failed cases are also printed to stderr with their log paths.
Uses every local slot (or the farm when enabled) unless --jobs N caps
concurrency. Exit 1 if failures leave any layer with fewer than 1 measured
case (as well as ConfigError or a failed simulation).
{_LOG_LINE}
{_EXIT_LINE}
Removed flags: --target-pct (use --tolerance PCT), --golden-um (removed;
path.mesh_rc_fraction and solve.tran_step_divisor are now calibrated),
--solve (use --set KEY=VALUE). Passing a removed flag is an argparse
error naming its replacement.""",
    "doctor": f"""\
Prints four sections (config, local simulation, staged inputs, farm) as
ok / warn / FAIL finding lines, each FAIL with a one-line hint. Exit 0
when nothing FAILs, 1 on any FAIL, 2 on bad flags, 130 on Ctrl-C. Doctor
lists every missing config path in one pass; check stops at the first
load error.
{_LOG_LINE}
--local skips the farm section (no LSF job). Without it, an enabled
[execution.lsf] gets a real sample farm probe and reports the
pilot_idle_min setting alongside the sample bsub line. With pilots on
the sample is a 1-pilot connect test against the advertised pilot_host.
It reports TCP connect, round-trip
latency, any file-queue fallback reason, unreadable collateral paths on
the execution host, a pilot that exits before connecting (job id, exit
status or reason, and scheduler log path), bsub -ptl support, and the scheduler
calls made during the sample. The local sample
probe never reads or writes the probe cache, so it simulates every time.""",
    "sweep": f"""\
Solves the sweep file's grid, printing the plan (routes, cache hits,
estimated time) before running, then one line per finished point.
Results land in <run>/sweeps/<timestamp>-<name>/ (points.csv written
as points finish, plots, optionally index.html).
{_LOG_LINE}
Exit codes: 0 every point met/cannot_meet; 1 a point failed, or
abort_on_failure stopped the run, or ConfigError; 2 bad sweep file/plan,
RouteError, OSError, argparse error, an --out dir that already holds
points.csv, or --strict refusing a changed/unverifiable replay;
130 stopped (partial results kept; point status stays `cancelled` in
points.csv). The first Ctrl-C stops the run and prints `stopping (Ctrl-C
again to quit now)`; a second exits at once with 130, killing in-flight
work and keeping the finished points. Skipped points are reported, not
failures. Default solves include the coarse search.
See 'longhaul help studies'.""",
    "optimize": f"""\
Searches the problem file's design space by simulation, printing each
wave (points, simulation slots busy against the local or farm slot budget,
wall seconds) and the winning design; the final line reports points solved
(and cached), wall seconds per freshly simulated point, waves and overall
slots busy.
`[optimize] search` chooses the strategy (`batch` default, async, or `pattern`);
--search MODE overrides it. Batch search fills each wave from the slot budget
(exhaustive for small domains), then runs asynchronously: it keeps every slot
busy, updating surrogates and trust-region counters and proposing replacements
as points finish. The incumbent's pattern core and edge probes go first;
remaining proposals are trust-region per-metric GP Thompson samples plus the
cumulative `explore_fraction` share of global whole-domain Thompson/maximin
picks. `optimize.explore_fraction` is in [0, 1] (default 0.1) and pattern
search ignores it. Live weights are GUI-only: `[[optimize.weight_changes]]`
tables (after_points, weights) record each applied change once a point is
launched under it; replaying the file applies them in launch order and the
final best/best.json/report list the changes.
The same restarts/exhaustion stop statuses apply.
The search restarts from new unevaluated
starts until the whole domain is evaluated (`exhausted`), stopped
(`cancelled` in CSV/JSON; shown as "stopped" in the GUI), aborted
(`aborted`), or `optimize.max_minutes` /
--max-minutes elapses (`time_limit`, label "time limit reached";
in-flight points cancelled and kept out of the results). Statuses also
include `no_feasible` and `infeasible`. Results land in
<run>/optimizations/<timestamp>-<name>/ (candidates.csv per candidate,
pareto.csv, best.json). With --json, stdout is only the best-design
document; progress and paths go to stderr.
{_LOG_LINE}
Exit codes: 0 a feasible winner was found; 1 no feasible design,
abort_on_failure stopped the run, or ConfigError; 2 bad problem file,
RouteError, OSError, argparse error, an --out dir that already holds
candidates.csv, or --strict refusing a replay; 130 stopped/cancelled or
Ctrl-C (first Ctrl-C stops the run and prints `stopping (Ctrl-C again to
quit now)`; a second Ctrl-C exits at once with 130, killing in-flight
work and keeping the journal of finished rows).
Its default solves include the coarse search. See 'longhaul help studies'.""",
    "gui": f"""\
Opens the desktop GUI. --theme NAME (longhaul or racing) chooses the
session's color theme, overriding [gui] theme without writing the file;
View > Theme saves [gui] theme and reloads the window like Reload config.
View > Units saves [gui] time_unit (auto/ps/ns) and length_unit (auto/um/mm)
and updates open views and HTML reports live without reloading.
--resume RUN_DIR reopens a previous GUI run
(reusing its probe cache; exact version match required) and cannot be
combined with --root/--solve/--sweep/--opt. `gui_state.json` is checkpointed
at launch, on study start, every 10 s as points/rows arrive, on study finish,
and on clean shutdown, so crashed or LSF-killed sessions remain resumable;
for older crashed runs without `gui_state.json`, reuse their cache with
`--cache-from RUN_DIR`. --resume-last resumes the
latest saved GUI session under the workspace runs directory.
--cache-from PATTERN [PATTERN ...] attaches earlier runs' probe caches
read-only (glob, quote it; repeatable; a plain run directory or its
cache/ works, and several unquoted values after one flag work too). New
probes still go to this run; attached cache/probes/<key>/, cache/drive/
and cache/seed-probes/ results are read through. Skips this run, non-run
dirs, runs with an empty cache, and runs whose cached results are all from another
longhaul version (lossless: version is in the probe key). Lookup is own
cache then attached caches, newest probes.jsonl first. One summary line
is printed to stderr and logged; the status bar shows `cache-from: N runs`
with per-run details in its tooltip, in the warning colour when a pattern
matched nothing or nothing attached. While an LSF pilot pool exists the
status bar also shows `LSF pilots <running>/<max_jobs> running · <pending>
pending` (and `· <n> via files` when pilots fell back to the file queue).
--resume re-expands stored patterns
(an explicit --cache-from replaces them).
The Optimize tab's Objectives section switches between Weighted mode (pick
criteria via Criteria…; active criteria show 0-1 weight sliders, step 0.01,
with entry boxes, live % shares, and remove × buttons) and Equation mode
(safe custom cost expression over display-unit metrics and *_ref variables,
with From sliders prefill and clickable chips). Both drive the objective and
the table/export Pareto front; while a run is active the pinned Apply criteria
button commits edits (debounced until the next solve launch records
[[optimize.weight_changes]]; pattern rescales from the new best, async batch
resets its trust region without refitting the per-metric surrogates). Resume
replays the recorded changes. The footer
button says Stop sweep / Stop optimization for studies (finished work is
kept) and Cancel for Solve, accurate solve and loading (nothing is kept).
{_LOG_LINE}
Exit codes: 0 clean shutdown; 2 bad flags or an unloadable config/study
file (the window never opened); 130 cancelled while loading.
Headless use: QT_QPA_PLATFORM=offscreen.""",
    "demo": f"""\
Solves the packaged demo route (vendored PDK subset; ngspice and Magic
required, no ~/pdk checkout). Flags behave as in solve; --gui opens the
GUI on the demo config instead.
{_LOG_LINE}
{_EXIT_LINE}""",
    "init": """\
Writes a commented starter config.toml template and exits without creating
a run directory. Pass a path (default: config.toml) or '-' for stdout.
--template ngspice (default) writes an ngspice + Magic wire-RC template;
--template spectre writes a Spectre + custom [rc] backend template.
Refuses to overwrite an existing file unless --force is given.
Exit codes: 0 written (or printed); 1 file already exists (without --force)
or I/O error; 2 bad flags.
See 'longhaul help config' and docs/config-guide.md.""",
    "install-skills": """\
Installs the bundled AI-agent skill(s) (SKILL.md for Claude Code /
OpenCode / Codex) into <path>/.agents/skills/ and <path>/.claude/skills/
(default path: the current directory; --global: your home directory).
Ask your user before installing. A destination you have modified is
refused (exit 1) unless --force; identical copies are skipped.
--list previews the bundled skills without writing anything; --dry-run
prints what would be written. Exit 0 on success, 2 on I/O error.
Creates no run directory and prints no log: line. Some harnesses load
new skills only next session — read the installed SKILL.md directly to
use it immediately.""",
}

TOPICS: dict[str, str] = {
    "logs": """\
Reading longhaul logs efficiently
================================

Every CLI run appends to <root>/runs/<run-id>/logs/<command>.log; the
command prints its path as a `log: <path>` line (on stderr when --json
is used, so stdout stays pure JSON). Format per line:

    HH:MM:SS LEVEL longhaul.<module>: message

The first line records argv=, run_id and root — how to reconstruct the
exact invocation. The file always records VERBOSE; the console shows
WARNING unless $LONGHAUL_LOG=INFO|DEBUG|VERBOSE. There is no --verbose
flag; the env var affects only the console, never the file.

Levels, most useful first:
  WARNING  what you must know (failed probe, discarded polarity fix,
           cache-from warning: a pattern matched nothing or nothing attached,
           an unauthenticated pilot peer refused, a pilot that fell back
           to files, an unreadable collateral path, a rejected pilot
           submission, a pilot that exited before connecting, waiting work
           failed after 3 rejections)
  INFO     the story: `route ...`, `starting at N=...`,
           `N=...: worst ... (limit ...) pass/over`, `done: ...`,
           sweep/optimize `wave ...` lines (optimize labels name the phase,
           e.g. `seed`, `exhaustive`, `batch`, `restart`, and `wave N (async)`
           for each Q finished async-batch points),
           `cache-from '...': ...` summary,
           `LSF pilots ... running · ... pending` pool changes,
           `LSF pilots: submitted <n> for <demand> queued simulations
           (<alive> alive)` bursts and `LSF pilots: released <n> pending
           pilots (demand <d>, <c> connected)` releases
  DEBUG    per probe: N, limit, key prefix, seconds; cache-from per-run
           details; every scheduler call (command + count of ids)
  VERBOSE  per deck: simulator start/finish pairs, tool --version
           dumps — typically the majority of lines; read only when a
           tool itself failed

Recipe: grep WARNING first, then read INFO for the narrative, DEBUG for
per-probe timing. Never dump a whole run log into context.

Three different log species — open the right one:
  1. run log    <run>/logs/<command>.log — longhaul's own VERBOSE log
  2. study log  <run>/sweeps|optimizations/<...>/sweep.log|optimize.log
     — the same records, scoped to that study
  3. tool logs  cache/probes/<key>/cycle.log (raw simulator output;
     tail it or grep its errors, never read it whole), cache/magic/*
     *-short.log / *-long.log, cache/lpe/*.log, farm job logs and
     *.failed.log for LSF runs

Diagnosing repeatedly? `longhaul install-skills` installs the bundled
longhaul-debugging skill (ask your user first); it sequences this recipe.""",
    "results": """\
Reading longhaul results without parsing prose
==============================================

Prefer structured outputs over the human summary (its numbers use
auto-scaled units like ps/ns/fJ; parsing it is error-prone):

  longhaul solve --json      stdout is one JSON document: flat
                             output-registry keys (delay_worst_s,
                             n_stages, ...) plus nested route/probe/
                             settings/facts/geometry/variation/
                             probe_keys/failed objects. Summary and
                             the log: line go to stderr.
  <run>/cache/probes.jsonl   one line per newly simulated probe
  <run>/cache/solves.jsonl   one line per returned solve, with the
                             probe keys used and cache/simulated marks
  <run>/cache/probes/<key>/  result.json + key.json per probe; diff
                             two key.json files to explain a cache miss
  <run>/cache/drive/<key>.json  one measured cell drive resistance record
  sweep run dir              points.csv (one row per point, as finished)
  optimize run dir           candidates.csv (raw journal includes finish_order,
                             the completion sequence used for async replay/
                             resume), best.json (lists final weights and
                             weight_changes when live weights changed),
                             pareto.csv; optimize.toml carries
                             [[optimize.weight_changes]] on live-weight runs
  calibrate --json           per-case/layer calibration record, verdict,
                             snippet and report paths
  solve --accurate --json    current vs unreduced/fine-mesh results:
                             current, accurate, accurate_at_current_n,
                             settings, rows[].deltas[] (delta_abs SI,
                             delta_rel_pct)

Status vocabulary: solve returns met, cannot_meet, failed or cancelled
(see the failed array / error_logs in JSON). A count that cannot settle
in the half-period is skipped, not failed. Optimize stop statuses are
exhausted, time_limit (label "time limit reached"), cancelled, aborted,
no_feasible and infeasible; the GUI shows exhausted as "done: nothing left
to try", cancelled as "stopped" and infeasible as "done: no design meets
the limit". `um_per_bit` ("Signal pitch", um/bit) and `tracks_per_bit`
("Tracks / bit") are flat solve JSON keys, Sweep output/CSV columns, and
Optimize table/CSV columns (`um_per_bit` is also an Optimize metric). Exit
codes are listed in each command's --help epilog.

Cache expectations: separate CLI invocations never share probes —
cached: 0 on a rerun is normal. Reuse happens within one invocation, a
GUI session, `gui --resume`, or read-only from earlier runs with
`gui --cache-from 'longhaul/runs/*'` (glob, quote it; repeatable; new
probes still go to this run). It reads other runs' cache/probes.jsonl,
cache/probes/<key>/, cache/drive/, cache/seed-probes/ and
cache/solves.jsonl without writing them, prints one summary line to stderr
and logs it, and shows
`cache-from: N runs` in the status bar (warning colour when a pattern
matched nothing or nothing attached). Runs from another longhaul version
or with an empty cache are skipped losslessly. See 'longhaul help logs'.""",
    "config": """\
Writing config.toml / onboarding a PDK (essentials)
===================================================

Start by generating a commented starter template with `longhaul init`
(or copy configs/sg13cmos5l_slow.toml / src/longhaul/demo/demo.toml):

  0. uv run longhaul init my_pdk.toml --template ngspice   (or --template spectre)
  1. uv run longhaul check   --root /tmp/lh-check --config my_pdk.toml
  2. uv run longhaul doctor  --root /tmp/lh-doctor --local --config my_pdk.toml

check validates schema/catalog/tools without simulating; doctor adds a
1-stage sample probe (and the farm probe unless --local). Always pass
--root (or $LONGHAUL_ROOT) so runs do not create ./longhaul in the repo.

Traps that cost agents the most time:
  * Relative paths resolve against the directory containing config.toml,
    never the launch directory; ~ and $VARS expand.
  * [liberty] pvt_regex matches the `library (<name>)` header inside the
    .lib file, not the filename; [[liberty.sources]] regex matches the
    file path. Cells not matching [cells] regex (fullmatch) are absent
    from the catalog, silently.
  * Tech LEF must be first in [lef] files; add [lef] ignore_layers for
    non-signal layers breaking ROUTING/CUT alternation.
  * Multi-rail cells: map every auxiliary power/ground pin in
    [cells.rail_pins], leaving exactly one primary of each.
  * [liberty] skip_kinds always skips cell_delay and transition; ocv_sigma
    is read whenever the library has it unless listed in skip_kinds, and
    listing it with positive [variation] sigma is an error (check reports
    is an error (check reports it). Active decks always include a pre-driver
    (`XP`, selected from [cells] boundary_regex via [solve] predriver or
    --set predriver=CELL; default = configured [end_load] cell) and an end
    load (there is no end_load.enabled toggle). With a max_tran_ns, the ideal
    ramp feeding the pre-driver uses the limit ramp and probes are
    limit-specific; delay starts at the pre-driver output `in`, and
    max_tran_ns constrains repeater stages only. Without a limit, the ideal
    ramp into the pre-driver uses [solve] stimulus_ramp_ns.
    [solve] max_tran_range_ns is only the slider/check range.
  * spice.osdi must be [] under Spectre; removed keys (cap_multiplier,
    netlist_source, ...) are hard errors naming their replacement. A key
    that still loads is reported by check as no longer used, and
    check --update deletes its line; path.pi_per_span is migrated to
    path.mesh = "auto" (or dropped if mesh is already set).
  * path.mesh is "auto" (auto mesh pieces from the coarse worst transition
    at N, L <= sqrt(fraction * t_worst / (r * c)), fallback 8 pieces per
    stage) or a max piece length in um. solve.tran_step = "auto" uses
    min(t_worst, t_in) / solve.tran_step_divisor ps, where t_in is the
    stage-1 input transition (limit ramp max_tran_ns * slew_derate into the
    pre-driver, or solve.stimulus_ramp_ns on the no-limit deck); capping at
    t_in
    keeps the step able to resolve the input edge and avoids transient
    aborts. Fallback without a coarse measurement: clamp(estimate /
    divisor, 1-10 ps). Both keys accept scalar or per-layer tables
    ([path.mesh_rc_fraction], [solve.tran_step_divisor]: default plus
    layer names; unknown layers error and suggest check).
  * [gui] theme = "longhaul" (default) or "racing" selects the desktop
    palette (--theme overrides one session; View > Theme saves [gui] theme
    and reloads). [gui] time_unit = "auto" (default) / "ps" / "ns" and
    [gui] length_unit = "um" (default) / "mm" / "auto" set GUI & HTML report
    display/input units (View > Units saves and refreshes live; TOML/JSON/CSV
    files stay canonical). Unknown names warn naming the valid choices and use
    the default. [gui] optimize_column_order / optimize_hidden_columns are stable
    Optimize table column ids only (the Optimize tab's Columns button or
    Tools > Configure config.toml > Optimize Table); unknown ids warn once
    and are ignored, check --update removes them, and [gui] never enters
    cache keys or the technology revision.
  * [execution.lsf] enables farm execution for Solve, Sweep, Optimize and
    calibrate. pilot_idle_min (default 10 minutes, 0 = one job per
    simulation) keeps long-lived pilot jobs in `<run>/farm/pool`: the start
    warm-fills max_jobs in one burst, then the pool sizes to
    min(max_jobs, queued + running requests), submitting missing pilots in one
    burst and releasing excess pending pilots (newest first, one batched
    bkill) after 30 s unneeded; connected idle pilots exit after
    pilot_idle_min. A rejected bsub warns once per distinct scheduler
    reason (repeats at DEBUG); after 3 consecutive rejections with no
    live pilot the pool fails every waiting request at once
    (`LSF rejected the pilot job 3 times: ...; check
    [execution.lsf] queue/project/resources (longhaul doctor)`), and a
    new request retries one submission (a success resets the counter).
    If three consecutive pilots disconnect before bsub returns without
    producing a result and no other pilot is available or pending, the
    pool fails waiting requests and pauses until a new request arrives.
    Pilots connect to the advertised, authenticated TCP endpoint.
    pilot_host defaults to the submit host FQDN, with hostname fallback
    for a localhost alias. Hostnames listen on wildcard addresses.
    IP literals and localhost aliases bind their own address.
    pilot_port defaults to 0 (OS-chosen). TCP pilots are submitted inline with
    `--tcp HOST:PORT --nonce N --idle-min M --pool-dir ...`; the secret
    travels only in the bsub process environment
    (`LONGHAUL_PILOT_SECRET`, hex), never argv or a file the pilot must
    read. `<pool>/endpoint.json` and `<pool>/secret` exist for the
    file-queue fallback, which needs that pool directory on a shared
    filesystem. Pilots receive the deck and every run-root file in
    the work message, and return measures plus the small log (full
    artifacts only for failures, capped at 50 MB). PDK/.lib collateral
    outside the run root must be readable at the same absolute path on
    the execution host (pilot reports unreadable paths, logged WARNING
    and doctor FAIL); the run root itself can live on local disk for TCP
    pilots, though the `-oo` scheduler log then lands on the execution
    host (LSF behaviour) and a pilot that exits before connecting is
    reported with its job id, exit status and that path. A pilot that
    cannot connect/authenticate in 30 s (3 tries)
    falls back to the file queue with counter heartbeats (session and
    pilot heartbeat files, unchanged for 60 s of the reader's own clock).
    bjobs is rare: one batched call (`JOBID STAT JOB_NAME EXIT_CODE`)
    only while some submitted pilot is unconnected, at most once per
    5 minutes plus a first check 30 s after each submission burst; never
    while all are connected. When all submitted pilots end without ever
    connecting, waiting requests fail at once, naming the job ids and
    exit statuses; a pilot killed by its pending time limit reports the
    bjobs -l kill reason (TERM_PEND_TIME_LIMIT on LSF), not an exit code.
    pilot_pending_limit_min (default
    0 = off) passes bsub -ptl for pilots when supported (doctor reports
    support). session close/CLI exit sends stop and bkills them. The GUI
    status bar shows `LSF pilots R/M running · P pending` (appending
    `· N via files` when pilots fell back).
  * Study files' old [sides] left/right form loads with one warning when
    symmetric (identical or both shield); check --update can rewrite the
    old form and delete no-longer-used study keys (optimize.budget_sims,
    optimize.tol/restarts, search.tol/restarts). The main config has no
    [sides] table.
  * check --update is the only command that writes the config; every
    rewrite keeps a new backup (.bak, .bak.1, .bak.2, ... first free),
    never overwriting an existing one.

The complete key-by-key schema is docs/config-guide.md in the repo.""",
    "calibration": """\
Tech-node calibration: per-layer auto step and mesh settings
============================================================

`longhaul calibrate --config X [--root R] [--tolerance PCT]
[--max-tran-ns X] [--layers L ...] [--set KEY=VALUE ...] [--jobs N]
[--max-cases-per-layer N] [--json]`

It finds the coarsest automatic transient step (`solve.tran_step_divisor`)
and wire mesh (`path.mesh_rc_fraction`) keeping results within `PCT` of a
fine reference (`divisor=200`, `mesh_rc_fraction=1e-4`) separately for each
routing layer. Never writes the config; it writes `calibration.md` and
`calibration.json` in the run directory and prints a paste-ready TOML
snippet (scalar if all layers agree, otherwise `[solve.tran_step_divisor]`
and `[path.mesh_rc_fraction]` tables with the most conservative layer as
`default` and only differing layers listed).

Cases: every routing layer (or `--layers`), the default family's smallest,
middle and largest drives, and the default route length; each solved at
`--max-tran-ns` (default config) with the current rules to get N, then
measured at N and 2N (up to `--max-cases-per-layer`, default 6). `--set`
pins route fields such as `layer`, `drive` or `length_um`; neighbor rules
cannot be set. Cases that solve to cannot_meet, or whose coarse/reference
simulation is really infeasible (period/slew band), are listed under skipped
and do not fail the run. A reference that fails for any other reason is a
FAILED case reported in calibration.md/json and on stderr with its log
path, never a silent skip; exit 1 if failures leave any layer with fewer
than 1 measured case. Every calibration deck runs with no timeout
(`spice.deck_timeout_min` forced to 0; Ctrl-C still cancels).
The coarse deck's measured worst transition at N sizes the auto rules; the
estimate fallback is never used as the reference.

For each case the coarse worst transition is measured, then the sweeps run
one knob at a time against the reference: divisor in {5, 10, 20, 40, 80}
and mesh_rc_fraction in {0.1, 0.03, 0.01, 0.003, 0.001}. Verdict metrics are
worst transition, rise delay and fall delay; the smallest stage transition
is reported only. Per layer, the smallest passing divisor and largest
passing fraction are tried together once per case. If the combined worst
deviation exceeds tolerance, the two single-knob steps (finer divisor only
and finer fraction only) run in one wave; a passing one is kept (lower
total measured layer simulation wall wins when both pass), and only if
neither passes do both values step finer and repeat. Each case's
reference, current and ten sweep simulations submit together once its N and
coarse t_worst are known, overlapping cases on the shared slot pool;
confirmations start as soon as a layer's cases finish. Speedups compare
chosen wall time with the reference and with the config's
current values. `--json` prints one JSON document to stdout (progress, log
line and report paths on stderr); the document carries tolerance, max
tran, cases, layers, skipped, failed, verdict (per_layer, same_values,
defaults), snippet and report paths.

Removed flags: `--target-pct` -> `--tolerance`, `--golden-um` (no
replacement: the mesh fraction and step are calibrated automatically),
`--solve` -> `--set`. Exit 0 on a completed calibration (real-infeasible
skipped cases included), 1 ConfigError/failed simulation or a layer left
with fewer than 1 measured case because of failures, 2 bad input/RouteError/
PlanError/OSError/argparse, 130 cancelled.
""",
    "studies": """\
Solve, sweep and optimize study files
=====================================

--solve FILE   route fields + max_tran_ns + sigma under [solve], plus
               neighbor settings under [sides] (see README "Solve file").
               Neighbor settings cannot be set with --set.
               --set shielded=false uses the file's [sides] settings.
--sweep FILE   [sweep] x / group_by / below / above / outputs, fixed
               values under [sweep.fixed], [sides] as above. max_points
               is the route budget (--max-points overrides); plans over
               32 curves are refused, never thinned silently. Outputs
               must be plottable names (solve --json keys), not
               panel-only ones. Validate cheaply: the run prints its
               plan (routes, cache hits, estimated time) before solving.
--opt FILE     [optimize] name/search/explore_fraction/jobs/sigma/max_minutes,
               [objective]
               weights (delay, window, energy, area, um_per_bit, worst_tran,
               ir_drop, tracks_per_bit) or mutually exclusive
               expression = "..." over display-unit metrics and *_ref,
               [lock] anchored fields, [free] searched knobs — only
               vth, family, drive, layer, width_factor, spacing_factor,
               shielded and max_tran_ns may be free, and max_tran_ns
               must appear in exactly one of [lock]/[free].
               search = "batch" (default, async) or "pattern" (--search MODE
               overrides); batch is async slot-filling with per-metric GP
               surrogates, trust-region, and global exploration share
               explore_fraction in [0,1] (default 0.1; pattern ignores it),
               pattern does neighbourhood descent.
               Optional [[optimize.weight_changes]] tables (after_points,
               weights) replay live GUI weight changes in launch order.
               Optional [view.table] and [view.graph] tables save and restore
               the GUI results table and scatter plot configuration.
               Template: configs/delay-example.optimize.toml.
               Search restarts until exhausted; stop statuses exhausted,
               time_limit, cancelled (shown as stopped in the GUI), aborted,
               no_feasible, infeasible.
               spacing_factor = "all" uses [wire.spacing_factor];
               shielded = "all" is [false, true]. Old tol/restarts keys
               warn once and are ignored.

Freeing `layer` in Optimize, or sweeping `layer` in Sweep (as an axis or
group), with a concrete layer name in below_layer/above_layer (sweep.below/
sweep.above) is refused when any freed layer cannot use that plane: the
message names the dropped layers and the fix (set the plane to a rule —
one_below/fox or one_above/none — or lock the layer). When every freed layer
can use it, it is allowed; relative rules always apply across the stack.

[sides] in any study file is symmetric: period_ns, timing (launched or
aligned), mode (same | opposite | static0), phase_deg, stagger.
shielded = true is a route field, not a [sides] key: both neighbors are
1x minimum-width grounded shields and switching settings do not apply.
Old left/right tables: identical sides load as one setting with one
warning; both mode = "shield" load as shielded = true with one warning;
different sides or a one-sided shield are refused naming the difference
and the new form.

Removed in 0.10.0 and refused wherever they appear: cap_multiplier
(use below_scale/above_scale) and sides.active (neighbors always run).

Replays: a run directory's sweep.toml/optimize.toml is itself a valid
study file. Settings drift is reported as a warning; --strict turns it
into exit 2. [execution] abort_on_failure = true stops a sweep/optimize
at the first failed point/candidate (partial results are kept).

Template shapes and semantics: README sections "Solve file", "Sweeps",
"Optimizing a route".""",
    "agents": """\
For AI coding agents using longhaul
===================================

Start from `longhaul --help` (each subcommand's epilog states its
stdout/stderr contract, exit codes and log location), then the topic
that matches the task:

  longhaul help logs      reading run/study/tool logs efficiently
  longhaul help results   JSON/JSONL/CSV outputs instead of prose
  longhaul help config    config.toml / PDK bring-up essentials
  longhaul help studies   solve/sweep/optimize study-file shapes
  longhaul help calibration  per-layer transient-step / mesh calibration

Environment: $LONGHAUL_ROOT (workspace umbrella, else ./longhaul),
$LONGHAUL_LOG=INFO|DEBUG|VERBOSE (console verbosity; the log file is
always VERBOSE), $LONGHAUL_REDUCER (RC reducer binary override).

Bundled skill: `longhaul install-skills` installs the
longhaul-debugging skill into .agents/skills and .claude/skills so
future sessions auto-load the diagnosis workflow. Ask your user before
installing (project vs --global); `install-skills --list` previews
what is bundled. Some harnesses pick new skills up only next session —
read the installed SKILL.md directly to use it immediately.

Automation hygiene: always pass --root /tmp/<scratch> (or export
LONGHAUL_ROOT) so runs do not pollute the workspace; expect a fresh
probe cache per CLI invocation; use --json and parse stdout only.""",
}
