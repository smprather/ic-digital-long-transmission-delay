# Handoff: long-haul delay tool, 2026-12-05 (addendum 1 done and reviewed)

Read this first after a context flush. It supersedes
`2026-12-05-handoff-task18.md` and `2026-12-05-handoff-task13.md`. The
environment facts in `2026-12-05-handoff.md` are still correct.

## State

- Branch `design/long-haul-delay`. **Not pushed; not merged.** Addendum 1
  Tasks 1-18 are done, plus the fixes from a full review of Tasks 1-17.
- `uv run pytest -q` (slow included): **453 passed**. The fast suite passes with
  ngspice, Magic and cargo hidden from PATH (407 passed, about 16 s).
- Version **0.3.1**. 0.3.1 exists because restorer probes now carry the
  restorer's own output transition, and the version is part of every probe
  key, so 0.3.0 restorer probes become cache misses.
- The decision ledger,
  `.superpowers/sdd/2026-12-05-long-haul-delay-addendum-1/progress.md`, is
  git-ignored and on disk. It records the review, rulings R8-R12, and a
  correction: the study used Magic's real wire cap, not a fake one.

## Decisions that are the user's

1. **The shipped `[spice] netlist_source` default.** It is still `"schematic"`.
   The study (`docs/superpowers/reports/2026-12-05-netlist-sensitivity.md`)
   finds the LPE extraction 11.2% slower at 10 mm, and one stage more for the
   inverter (28 against 26). Among LPE reductions, `lump` stays the default.
2. **The branch's fate:** merge, PR, or keep.

## Todo, in priority order

1. **Modularize the technology lookup and the simulator interface** (user
   request, 2026-12-05). The user will take longhaul to work and run it with
   **Spectre instead of ngspice**, plus a **different backend for the routing
   info** (per-route wire R and load C, which today come from the tech LEF and
   Magic). Put each behind an interface with today's code as one implementation:
   - **Simulator backend:** deck text and netlist syntax, measurement statements,
     run and stop-time retry, output parsing, process-group cancel, and waveform
     output. ngspice-only idioms live here and nowhere else: `.control`, `meas`
     with `$&vector`, `wrdata`, `pre_osdi`, and `set num_threads`.
   - **Tech backend:** the layer stack, R and C per um (ground and coupling),
     via resistance, and pin layers. Today that is `techlef.py`,
     `magic_cap.py` and parts of `model.py`. LPE extraction (`lpe.py`) is
     Magic-specific too.
   - Keep the probe key honest across backends: the simulator's identity and
     the tech backend's identity both belong in it.
2. The deferred follow-ups in the ledger ("Deferred follow-ups"), none of them
   blocking. They include cache over-keying, an LPE warm-up, and the version
   in `pyproject.toml` (0.1.0).

## How the work is run (unchanged)

- Subagent-driven development: one commit per task, committed on the branch
  only. Never push without asking.
- Never use Fable. Indent with spaces, never tabs. Never run `tmux kill-server`,
  `killall tmux` or `pkill tmux`.
- `uv run pytest -m "not slow"` must pass with ngspice, Magic and cargo absent.
  Check that claim by hiding the tools from PATH; the review found it had been
  false.
- Build the vendored reducer once in a fresh clone:
  `cargo build --release --manifest-path vendor/spice-subckt-rc-reduce/Cargo.toml`.
