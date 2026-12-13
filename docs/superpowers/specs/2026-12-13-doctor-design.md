# `longhaul doctor`: config and farm diagnosis

## Why

Getting a config right is tricky, LSF most of all. Today `longhaul check`
stops at the first config error, and nothing exercises `[execution.lsf]`
until a real Sweep or Optimize submits: a missing `bsub`, a wrong queue, a
`work_dir` the execution hosts cannot see, this Python missing on the
execution host or a different simulator there all surface as a failed probe
mid-study. The user wants a CLI that diagnoses a config, and in particular
launches a sample simulation job to LSF and shows that it ran (its measured
delay).

## Goals

- One command, `longhaul doctor --config C`, prints a checklist: every line
  `ok`, `warn` or `FAIL`, each FAIL with a one-line hint. Exit 0 with no
  FAIL (warnings allowed), 1 with any FAIL, 130 on Ctrl-C.
- Reports every missing file the config names in one pass, not only the first.
- Runs one sample probe locally and prints what it measured.
- When `[execution.lsf]` is enabled, runs the same sample probe as a real LSF
  job through the real farm path (staging, bsub, the farm worker on an
  execution host, response validation) and prints the job, its host, its
  queue wait and run time, and what it measured beside the local result.

## Non-goals

- No GUI. No JSON output. No auto-fix. `longhaul check` stays as it is (the
  catalog listing).
- Not a general config linter: the full load (`load_tech`) stays the
  authority on config errors; the doctor reports its first error verbatim.

## Approaches

1. **A new `doctor` command beside `check`** (chosen): `check` inventories,
   `doctor` diagnoses; neither changes the other's output.
2. Grow `check` into the doctor: one command, but its output and exit
   behavior change for existing users and scripts.
3. A farm-only `longhaul farm-test`: misses the local half (models and OSDI
   loading), which the farm test needs as its reference anyway.

The user picked a sample sim job on LSF with its measured delay shown.

## Design

Three sections, printed in order.

**config**
- Every path the config names (every `Path` value in `Config` and its nested
  settings, `[[spice.models]]` paths included), each missing one a FAIL
  line naming its dotted config key and the resolved path.
- The full load: `load_tech`. A `ConfigError` is one FAIL with its message;
  the local simulation and the sample job are then skipped (they need the
  technology), the farm's static checks still run.
- On success: `ok` lines for the PVT, the catalog (cell count, Vth flavors),
  the simulator and Magic identities, and a writable cache directory; each
  catalog warning is a `warn` line.

**local simulation**
- The sample route: the config's default route (`default_route`) at
  `min(default_length_um, 1000)` um, one stage, the default max transition.
- Runs once with the local executor and **never touches the probe cache**:
  no cache hit, nothing written under `probes/` or to `probes.jsonl`, so it
  always simulates and a second doctor run simulates again.
- Prints rise and fall delay, worst transition and wall time.

**farm** (a single line, "not configured", when `[execution.lsf]` is
absent or disabled; "skipped (--local)" with `--local`)
- `bsub`, `bjobs`, `bkill` on the PATH: each missing one is a FAIL.
- `work_dir` exists or can be created, and is writable: else FAIL. A `warn`
  when its filesystem type (Linux `/proc/mounts`, longest mount prefix) is
  not a network or cluster filesystem, naming the type: execution hosts
  usually cannot see a local disk (fine for a one-host emulator).
- Each name in `env` unset here: `warn` (the job will not get it).
- The sample job: the same sample probe through `LsfExecutor`, cache
  bypassed, with the configured `timeout_s`; progress lines while it
  waits; Ctrl-C cancels it and kills only its job. On success: job id,
  execution host, queue wait, run time, rise and fall delay and worst
  transition beside the local values, and `match` when every value is
  within 0.1% of local, else a `warn` with the differences (a large one
  means a different simulator or models on the execution host). On
  failure: FAIL with the executor's message, the kept job directory, the
  last 20 lines of the scheduler log when it exists, and a hint (no
  response: `work_dir` not shared, or this Python missing on the execution
  host; another simulator: a different simulator install there).

The farm worker adds its host name to the response, and `FarmStats` carries
it (`host`, default `""`), so the probe provenance in `probes.jsonl` records
the host too.

## Left to the builder

Line wording, column layout, the exact list of network filesystem types,
and how the cache bypass is factored out of `simulate` (without changing
what `simulate` does).
