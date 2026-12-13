# Shared compute budget: Solve, Sweep and Optimize at once (2026-12-12)

## Intent

The GUI runs one job at a time. `JobCoordinator` (gui/jobs.py) is a single
slot: starting a Sweep or Optimize cancels a running Solve, and while a study
runs, the Solve tab pauses until it ends.

The user runs long Optimize studies and wants to keep working meanwhile: run
individual solves, or launch a sweep, from the same window. Their policy,
in their words: "Solve tab gets priority. Sweep and optimize should
equal-share the rest."

Lifting the single slot is not enough on its own, because every run assumes
it has the machine to itself:

- A local solve probes `workers // 2` N values at once, two edge decks each:
  about `workers` simulator processes. A local optimize runs `jobs`
  candidates (default `workers // 2`) with `batch=1`, again about `workers`
  processes. A local sweep solves its points one after another at the same
  width. Three of them together would run about 3x `workers` simulators.
- On the farm, `execution.lsf.max_jobs` caps pending plus running jobs per
  study: each `LsfExecutor` owns a `BoundedSemaphore(max_jobs)` and its own
  preparation semaphore (`cpu_count - 1`). Two farm studies would double the
  user's queue footprint.
- `Tech.preparation` (extraction and reduction before a solve's first probe)
  is already one `PreparationSlots` per window, shared through `for_run`,
  but it is first come, first served.

So this adds a compute budget for the whole window that every run draws
from, and lets the three tabs run at once on top of it.

## Goals

- In the GUI, Solve, Sweep and Optimize each have their own job slot. Any
  combination of the three runs at once: at most one job per mode.
- One budget per window, with three pools:
  - **local**: simulator processes on this machine, capacity `tech.workers`.
  - **farm**: pending plus running LSF jobs, capacity `execution.lsf.max_jobs`
    (only when LSF is enabled). `max_jobs` becomes the window's total.
  - **preparation**: local extraction and reduction, capacity
    `max(1, workers // 2)` (today's `PreparationSlots` width). The farm
    executor's staging semaphore (`_prep_slots`, `cpu_count - 1`) stays per
    executor: its work is light Python in one process, bounded by the GIL,
    and sharing it would narrow the CLI's staging width.
- Priority, the same rule in every pool:
  - **Solve skips the queue.** A solve's request is granted at once, even when
    that takes the pool over capacity.
  - **Studies wait for room.** A study is granted a slot only while the pool's
    total in use is below capacity, so studies get no new slots while a solve
    has filled the pool.
  - **Studies share equally.** When a slot frees and several studies are
    waiting, the one holding the fewest slots in that pool gets it (ties: the
    longest-waiting request). That converges to an equal split, and the
    budget is work-conserving: a study that needs fewer than its half leaves
    the rest to the other.
- During the overlap, the kernel favours the solve: in the GUI, study
  simulators run at nice 19 and Solve's at nice 10 (today's level for every
  child). The overshoot is bounded by one solve's width and lasts about one
  simulation, until the studies' in-flight decks finish.
- Cancelling a run, or a solve superseded by the next one, releases its slots
  as its decks stop, and a cancelled wait for a slot returns at once.

## Non-goals

- Coordination across processes: a CLI run beside the GUI, or two GUI
  windows, each have their own budget.
- Two jobs of the same mode at once (two sweeps).
- Pausing or killing a study's running simulators to make room for a solve.
- Resizing the studies' thread pools as their share changes: threads beyond
  the share block in `acquire`.
- Sharing one in-flight probe between two runs. Two runs that need the same
  key both simulate it. `_publish` already makes that safe (directory flock,
  the first published result wins), but the compute is duplicated. A follow-up
  could make the probe ledger's flight table window-wide.
- Farm use by Solve (it stays local, as `study_executor` says), or weighting
  a multi-threaded simulator as more than one slot.

## Anti-goals

- A solve with nothing else running must be no slower than today.
- The CLI must behave as it does today: same widths, same nice level, same
  farm cap.
- Scheduling must never change a probe's numbers, key or cache record.
  Golden decks unchanged, no cache misses.

## Approaches

Considered, with the user (2026-12-12):

- **A. OS priority only.** Lift the slot, keep each run's width, nice the
  studies. Tiny, and Solve gets the CPU at once, but there is no cap: up to
  about 3x `workers` simulators, memory pressure, slower simulations for
  everyone. The split is per process, not per study, and the farm is not
  covered.
- **B. Strict shared slots.** One pool, Solve first in the queue, studies
  equal-share. Hard cap and an exact split, but no preemption: a Solve started
  mid-optimize waits for enough in-flight study decks to finish.
- **C. Shared slots, Solve skips the queue (picked).** As B, but a solve is
  never queued. It starts at once at the higher priority, and the studies get
  no new slots until the pool is back under capacity. It is the only one that
  makes Solve immediate while keeping the machine at its core count.

## Design

### The budget (core, no Qt)

A new module, `longhaul/compute.py`:

- `ComputeBudget(local, farm, preparation, study_nice=None)`: capacities;
  `None` means unlimited. It holds one pool per resource, behind one lock and
  condition variable (or one per pool; builder's call).
- `budget.client(name, interactive: bool) -> ComputeClient`, one per run.
  A client records how many slots it holds in each pool, and its nice level:
  10 when interactive or when `study_nice` is None, else `study_nice`.
- `client.slot(pool, cancel)`: a context manager. It waits per the priority
  rule, raises `Cancelled` when `cancel` fires while waiting, and releases on
  exit. Interactive clients never wait.
- `client.close()` at the end of a run. Closing a client that still holds
  slots is a leak: log a warning and release them. Tests assert that no run
  leaks.

The budget lives on `Tech` beside today's `preparation`, and `for_run`
shares it the way it shares `preparation`, so one window has one budget.
`PreparationSlots` becomes the budget's preparation pool, and `hold(cancel)`
takes a client.

The run's client travels with its technology revision: `for_run(cancel,
client=...)` sets `revision.compute_client`. Anything that launches work
reads it from the `Tech` it already has. A `Tech` with no client (tests
and fakes that build one directly) gets a default unlimited client, so it
behaves exactly as today. Every GUI run path must pass its job's client; the
Sweep tab's preview worker only reads the solve history and needs none.

### Where slots are taken

- **Local simulators:** `LocalExecutor.run_probe` takes one local slot per
  edge deck, around `backend.run_with_retry`, so the retries of a deck stay
  inside its slot. Active side-route probes take one per deck the same way.
  `probe.simulate` builds the `LocalExecutor` when no executor is given; it
  passes the run's client.
- **Nice level:** the backend's renice of the child process group
  (`ngspice.py`, today a fixed 10) takes the client's level. Spectre and
  magic go through the same helper.
- **Farm:** `LsfExecutor.run_probe` takes a farm slot instead of its own
  `_slots` semaphore. Its `_prep_slots` staging semaphore is unchanged.
  `max_jobs` (and `allows_concurrent_points`) keep their meaning for sizing
  a sweep's point pool.
- **Preparation:** `Tech.preparation.hold` as today, through the client.

Thread pools keep today's widths (solve `batch`, optimize `jobs`, the farm
sweep's point pool). Threads beyond the run's share wait for a slot.

### CLI

`load_tech` gives the CLI an unlimited local budget: one run, nothing to
share, and an explicit optimize `jobs` above `workers // 2` oversubscribes
exactly as it does today. Its farm pool is `max_jobs`, the same cap as today's
per-executor semaphore, and `study_nice` is None, so every child stays at
nice 10. The CLI's runs are study clients: with an unlimited local pool they
never wait locally, and on the farm they wait for `max_jobs` exactly as the
old semaphore made them. An interactive client would skip the farm cap.

### GUI

- **Budget:** the window builds its `Tech` with local capacity `workers`,
  farm `max_jobs`, preparation `workers // 2` and `study_nice=19`.
- **Jobs:** `JobCoordinator` holds one `Job` per mode. `acquire(mode)` is
  refused only while that mode has a job that is not interruptible. A new
  solve still supersedes the running one, as today. A study never cancels a
  solve. The Solve tab's pause-while-a-study-runs logic goes: `_paused`, and
  the pending-resume branch in `_on_jobs_changed`.
- **Revisions:** `Job.technology` passes the job's client into `for_run`:
  interactive for SOLVE, a study for SWEEP and OPTIMIZE. `for_run` and
  `begin_run` must be safe when two tabs open runs at the same moment. Today
  they mutate the shared backends' tool identities
  (`transient_backend.refresh_identity`, `wire_rc_backend.magic_id`,
  `reset_magic_identity`), so serialize that part with a lock on the shared
  state.
- **Footer:** the activity line lists every running job, solve first, with
  its progress and the local or farm slots it holds, for example
  `solve running · N=14 (8 sims) | optimize running · wave 3 (8 sims) |
  sweep running · 4/20 points (8 sims)`. The footer Cancel acts on the job of
  the tab in front, says which (`Cancel optimize`), and hides when that tab
  has no job. Each tab's own Cancel is unchanged.
- **Refusal text:** "busy: sweep is running" now appears only for a second
  job of the same mode.
- **Close:** cancels every job, then waits for every worker, as today.

## Testing

- Budget unit tests, threads and events, no sleeps:
  - an interactive grant over capacity;
  - studies blocked while the pool is full;
  - convergence to an equal split from an uneven start;
  - work conservation when one study needs few slots;
  - a cancelled wait raising at once without taking a slot;
  - release on exception;
  - the leak check;
  - unlimited capacity.
- Executor tests: one local slot per edge deck, retries inside it; the LSF
  executor drawing farm and preparation slots from the shared budget; the
  nice level reaching the renice call.
- GUI tests on the offscreen platform with a fake slow backend:
  - an optimize running while a solve starts and finishes;
  - a sweep starting beside the optimize, both making progress;
  - the footer listing all of them;
  - the footer Cancel stopping only the front tab's job;
  - closing the window cancelling all of them.
- The full suite within the runtime budget; golden decks unchanged.

## Left to the builder

- Lock and condition structure, and the names inside `compute.py`.
- The activity line's exact wording and separators, inside the shape above.
- Whether the slot counts on the footer show local, farm or both when a
  study is on the farm.
- The order of the work. Suggested: budget, then executors and
  preparation, then the `Tech` and CLI wiring, then the GUI job model and
  footer.

## My calls (not discussed with the user)

- Nice 19 for GUI study simulators. Solve stays at today's 10, and the CLI
  keeps 10 everywhere.
- The CLI's local pool is unlimited, so explicit `jobs` settings behave
  exactly as before.
- `max_jobs` is the window's total in the GUI, split by the same rule.
- Preparation follows the same priority rule as simulators.
- The footer Cancel targets the front tab's job.
- No sharing of in-flight probes between runs in this change.
