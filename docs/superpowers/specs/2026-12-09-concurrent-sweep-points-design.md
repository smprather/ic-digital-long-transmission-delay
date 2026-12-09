# Concurrent sweep points on LSF (issue #7, 2026-12-09)

## Intent

`run_sweep()` solves points one at a time. With LSF enabled, probes overlap
within a point but points cannot overlap, so the farm idles while a point is
queued or running and the next point has not submitted anything yet.

Requested behavior (issue #7): make all planned points eligible at the start
of an LSF sweep, run point solves concurrently through one study-scoped
executor, keep `execution.lsf.max_jobs` as the shared cap on pending plus
running probe jobs across the whole sweep, refill freed slots without
waiting for the earlier point, and leave standalone Solve and non-LSF sweeps
unchanged.

## Approach

Thread-per-point over the existing executor seam. No new dependency.

- `LsfExecutor` already caps in-flight jobs: `run_probe` acquires a
  `BoundedSemaphore(max_jobs)` before submitting and polls until the job
  finishes. That cap is executor-wide, so it holds across points the moment
  several point solves share one executor from several threads.
- `run_sweep` gains a concurrent path, taken only when the effective
  executor declares `allows_concurrent_points`. `LsfExecutor` sets it;
  `LocalExecutor` and every test fake without the attribute stay sequential.
  Standalone Solve never calls `run_sweep`, so it is unchanged by construction.
- In concurrent mode every planned point is submitted to a thread pool at
  once, in plan order. Pool width is `min(point_count, executor.max_jobs)`
  when the executor exposes `max_jobs`, else `min(point_count, 8)`. Results
  are yielded with `as_completed`, so completed points reach CLI/GUI progress
  as they finish. Each `PointResult` carries its route and point, so identity
  is stable regardless of arrival order. Final plots and summaries already
  group and sort by curve and x, so exports stay deterministic. `points.csv`
  remains an arrival-ordered streamed file whose rows are self-identifying.
- Cancellation: the shared token already reaches every probe. The semaphore
  acquire loop, the LSF poll loop and the solve dispatch all honor it.
  On cancel, queued point futures are cancelled without starting, running
  solves unwind through their probes (which kill owned LSF jobs), points that
  already completed keep their results, and the generator returns after the
  pool drains. A cancelled-status result ends the run the same way the
  sequential path ends it.
- Cache hits never reach the executor: `probe.simulate` answers from cache
  before calling `run_probe`. That stays true with no change needed here.
- Per-point certification is untouched. Each point still runs the full
  `solve()` upward scan and certifies the smallest passing N on its own.

Rejected: a study-wide probe scheduler replacing `solve()` batching (large
refactor of the exact code that certifies N, and it would change standalone
Solve behavior the issue says to leave alone); a process pool (probe work is
submit-and-poll, threads are sufficient); joblib/Parsl/Ray (see the note in
the commit discussion: the work runs as ngspice decks under `farm_worker` on
LSF, `LsfExecutor` already implements submit/poll/cancel/validate for that
contract, and `concurrent.futures` is already the codebase idiom in the
solver dispatch, the local executor and the optimizer waves).

## Acceptance mapping

- Second point submits before the first finishes, in-flight never exceeds
  `max_jobs`: a fake-scheduler test drives `run_sweep` with a real
  `LsfExecutor` (max_jobs=2), holds completions, and observes submits from
  the second point while the first point is still in flight, with the
  scheduler high-water mark at or below 2. A fake-executor test in
  `test_sweep_run.py` covers point-level overlap deterministically.
- Cache hits submit nothing; cancellation stops new submissions, cancels
  owned jobs, preserves completed points: repeat-run test with a counting
  executor (second run submits zero), plus a cancel test asserting no new
  submits after the token fires and the completed point is still yielded.
- Progress as points finish; stable identities; deterministic exports:
  results are yielded on completion and matched by (route, point) identity
  in tests; existing sequential tests must pass unchanged, which locks the
  non-LSF path.

## Non-goals

- Optimizer candidate waves already run concurrently; unchanged.
- No change to `solve()`, the probe coordinator, or the LSF wire protocol.
- No multi-process execution and no new third-party dependency.
