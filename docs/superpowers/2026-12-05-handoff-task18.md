# Handoff: long-haul delay tool, 2026-12-05 (addendum 1, after Task 17)

> **Superseded** by `2026-12-05-handoff-after-review.md`: Task 18 is done, and a
> review of Tasks 1-17 found and fixed several bugs. Kept for history.

Read this first after a context flush. It supersedes
`docs/superpowers/2026-12-05-handoff-task13.md` (that file is stale — Task 13 is
committed) and the "Next steps" of `docs/superpowers/2026-12-05-handoff.md`.
The environment facts there are still correct.

## State: Tasks 1-17 committed, nothing in the working tree

Branch `design/long-haul-delay`, **not pushed**. The tree is clean except two
untracked entries:

- `.commandcode/` — tool state, ignore it.
- `docs/superpowers/2026-12-05-handoff-task13.md` — the superseded note. Safe to
  delete; it is not tracked.

**Nothing is broken.** `uv run pytest -q` (slow included) gives **435 passed**.
The full 90-point study and its report are committed.

### Committed since the Task 1-12 handoff (`git log --oneline -6`)

| Commit | Task |
|---|---|
| `5925c93` | 13 — results panel, tabs, Copy results (the `Bbox` test bugs fixed) |
| `8f6458e` | 14 — registry-driven CLI summary, plus warnings on stdout |
| `4cb9019` | 15 — short convergence point, `tests/test_energy.py` |
| `0951945` | 16 — README and config comments |
| `36f092d` | 17 — waveform delay annotations, study script, smoke test, 0.2.0-cache test |
| `d123fe5` | 17 — the netlist sensitivity study and its report |

## The only plan task left: Task 18 (verification only, no code)

Its Step 1 already passes (**435 passed**). Every invariant in the plan's
"Invariants to re-check by hand" is covered by a named test — the list is in the
ledger under "Deferred minors". So Task 18 is:

1. Re-run `uv run pytest -v` once (evidence for the final ledger line).
2. Close the ledger: the measured numbers are already recorded (Tasks 5 and 17).
3. **Ask the user** the two decisions below. Do not decide them yourself.

## Decisions that are the user's, not the builder's

1. **The shipped `[spice] netlist_source` default.** It is still `"schematic"`.
   Task 17 measured the LPE extraction ~11% slower at 10 mm and a whole stage
   worse for the inverter (N=28 vs 26). That is large enough that the default
   should not switch until one netlist is validated against silicon. The
   reduction question is settled: among the LPE options `lump` is the default.
2. **The branch's fate.** It is not merged and not pushed. Prior handoffs say
   the user has not chosen merge / PR / keep. Ask.

## Where the durable detail lives (read in this order)

1. **Decision ledger** `.superpowers/sdd/2026-12-05-long-haul-delay-addendum-1/progress.md`
   (git-ignored scratch, on disk). Decisions D1-D6, rulings R0-R7, the Task 5
   and Task 17 measurements, and a "State at this stopping point" section. Read
   it before changing any named constant.
2. **The plan** `docs/superpowers/plans/2026-12-05-long-haul-delay-addendum-1.md`.
   Task 18 is at the end.
3. **The study report** `docs/superpowers/reports/2026-12-05-netlist-sensitivity.md`
   and its `.csv`.

## Things a fresh context will otherwise re-derive

- **The plan's "120 solves" for Task 17 is arithmetic:** 5 x 3 x 2 x 3 = 90.
  The script's matrix (and the committed report) is the true 90 points.
- **The short-route ideal ratio is 3-4x, not the plan's 0.7-1.3** (ledger R7).
  It is the driver cell's own switching charge dominating at 10 um, not a
  load-rail double count. The test asserts 3.0-4.5.
- **The short convergence point needs a 0.06 ns limit, not 0.5 ns.** At 0.5 ns
  the smallest passing count is N=1, so the "N stays N*" precondition cannot
  hold. 0.06 ns gives N*=2 with N*=1 failing (ledger R7 explains; the test says
  so in a comment).
- **`scripts/netlist_study.py` is parallel and resumable.** Points run in a
  process pool; each writes `points/<stem>.json`, and a re-run skips every
  non-error point. Two bugs were fixed there and must not regress: a relative
  `binary` path in the temp config resolved outside the repo (pin it absolute),
  and a smoke-test child could not import the module if `scripts` left
  `sys.path`.
- **The study used the fake Magic cap (500 aF/um)**, not the PDK extraction.
  Absolute values are indicative; the ratios are the result.

## How the work is run (unchanged)

- Subagent-driven development; one commit per task; commit only on the branch,
  never push without asking. Commit messages end with
  `Co-authored-by: CommandCodeBot <noreply@commandcode.ai>` in this session.
- **Never Fable.** Spaces, never tabs. Never `tmux kill-server`,
  `killall tmux` or `pkill tmux`.
- `uv run pytest -m "not slow"` must pass with ngspice, Magic and cargo absent.
- The vendored reducer is **built** in the working tree (git-ignored). A fresh
  clone needs `cargo build --release --manifest-path
  vendor/spice-subckt-rc-reduce/Cargo.toml` before any `netlist_source = "lpe"`
  solve with reduction; extraction alone (`algorithm = "none"`) needs no binary.
