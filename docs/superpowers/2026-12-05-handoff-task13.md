> **SUPERSEDED.** Task 13 is committed. Read
> `docs/superpowers/2026-12-05-handoff-task18.md` first; this note is kept only
> for its record of the Task 13 work.

# Handoff: long-haul delay tool, 2026-12-05 (addendum 1, Task 13 in progress)

Read this first after a context flush. `docs/superpowers/2026-12-05-handoff.md` is
the previous note and still has the environment facts; this one supersedes its
"Next steps" and state.

## State: 12 of 18 tasks committed, Task 13 uncommitted

Branch `design/long-haul-delay`, not pushed. **Nothing is broken that a fresh
context cannot pick up in one step.** The working tree holds Task 13 in progress.

### Committed (`git log --oneline -12`)

| Commit | Task |
|---|---|
| `a2a28bc` | the addendum 1 plan |
| `1d3e1c3` | 1 — config surface, version 0.3.0, `[solve] tran_step` |
| `937adfa` | 2 — result schema and `outputs.py` registry |
| `7e75390` | 3 — three end structures, two rails, auto step |
| `7e9ebdc` | 4 — `t_settle`/`q_route`/`i_init` and the full waveform |
| `8bb1c19` | 5 — settle term in `initial_tstop` |
| `72fecf9` | 6 — `lpe.py`, Magic LPE extraction |
| `edbc193`+`ea92579` | 7 — vendored reducer at `8b80671`, `reduce.py` |
| `e4b705a` | 8 — slider fixes |
| `fa03d5a` | 9 — cancel skips reaped processes; flaky `/proc` helper |
| `15ee3eb` | 10 — probe energy, decimation, end-structure |
| `65190bd` | 11 — polarity fixes, facts, flat outputs |
| `c1d707a` | 12 — LPE and restorer in `Tech` |

### Uncommitted: Task 13 (results panel, tabs, Copy results)

Files: `src/longhaul/gui/main_window.py`, `tests/test_gui.py`.

Done in `main_window.py`: a `QTabWidget` with "Results" / "Stage transitions" /
"End-of-line waveform"; the Results tab is a registry-driven grouped grid with
`panel_values()`; `result_text()` now renders from the same pairs; `_draw_waveform`
plots both edges in ns with VDD/2 and the swing level; `copy_button` puts text
then indented JSON on the clipboard; chart headroom plus `constrained` layout for
the legend/label carry-over; the stale marker re-renders through
`_refresh_result_text()`.

**One test fails, and it is a test bug, not a code bug:**

```
tests/test_gui.py::test_the_legend_is_clear_of_the_bars_and_the_label_inside
TypeError: '>' not supported between instances of 'Bbox' and 'Bbox'
```

`max(p.get_window_extent() for p in ax.patches)` cannot compare `Bbox` objects.
Fix it with an explicit key, e.g.

```python
bars = [p.get_window_extent() for p in ax.patches]
last_bar = max(bars, key=lambda b: b.y1)
legend = w.figure.axes[0].get_legend().get_window_extent()
assert not legend.intersects(last_bar)
```

Then run the whole suite and commit Task 13. The other 60 GUI tests pass.

## Verified evidence from this session

- Fast suite before Task 13: **416 passed** (`uv run pytest -q`, slow included).
- Real ngspice results (not just fakes), all with the shipped config and a
  temporary cache:
  - energy on 1 mm / N=2: 720 fJ against `C·V²` 693 fJ, **1.04× ideal**;
  - polarity on a 1500 um inverter route at a 0.30 ns limit: smallest passing N
    odd, **"even" chosen (2.133 ns) over restorer (2.229 ns)**, 8 cells;
  - `netlist_source = "lpe"` on a 1 mm route: extracts `buf_4` (44 R, 23 C),
    reduces it with lump (0 R, 10 C), solves **met at N=3**;
  - Task 5 tstop cost: **+4.1% to +6.7%** wall time, 1 ngspice run per route.

## Decisions recorded (read the ledger before changing them)

`.superpowers/sdd/2026-12-05-long-haul-delay-addendum-1/progress.md` holds
D1–D6 and rulings R0–R4, each with the constant or assertion it lives in and
what it costs to reverse. The ones that changed shipped behaviour:

- **D3 / R3:** the auto step is `clamp(est/20, 1 ps, 10 ps) * tran_step_scale`,
  **not** the addendum's `min(ramp, est)/20`, because the ramp is a constant
  31 ps and that form pins every route to 1.55 ps. Measured: 1.9 ps at 50 um,
  9.4 ps at 5 mm, 10 ps at 10 mm.
- **D3:** the deck writes the full waveform and `probe` decimates it to 2000
  points, deleting the full file. Deviation from the addendum's literal wording.
- **Task 11:** `q_route` validation rejects only an implausibly negative value
  (`< -1e-13`). An inverter at N=1 has a body-diode current that cancels the
  supply charge, so `q_route` is about zero and slightly negative; rejecting
  non-positive charge failed the whole route.
- **R2:** `pytest.approx` defaults to `abs=1e-12`, which makes assertions on fJ,
  fF and ps values vacuous. New assertions use `rel=1e-9, abs=0.0`.

## Next steps, in order

1. Fix the one `Bbox` comparison in `tests/test_gui.py` (above), run
   `uv run pytest -q`, commit Task 13 with the trailer
   `Co-authored-by: CommandCodeBot <noreply@commandcode.ai>`.
2. **Task 14** — `cli._print_summary` prints the timing, repeaters and energy
   groups through `outputs.format_output`, plus warnings; `--json` already
   carries every registry name.
3. **Task 15** — `tests/test_convergence.py` short point (`inv_4`, 50 um,
   `tran_step_scale=0.5`) and new `tests/test_energy.py`. Watch the ideal-ratio
   bounds: a *long* route measured 1.03–1.08× ideal on real ngspice, so the
   plan's 0.8–6.0 bound holds but the real value sits near the low end.
4. **Task 16** — README and config comments. Note the shipped config now uses
   `tran_step = "auto"` and `binary = "../vendor/..."` (relative to `configs/`).
5. **Task 17** — the sensitivity study. The study matrix will be slow: five
   sources × three lengths × two families × three drives = 120 solves.
6. **Task 18** — full suite, the plan's hand-checked invariants, ledger close-out.

## Environment facts

Unchanged from `docs/superpowers/2026-12-05-handoff.md`: ngspice on PATH via the
loadout wrapper, `magic` at `/usr/bin/magic`, `cargo` at `~/.cargo/bin/cargo`,
the PDK GDS and OSDI files present, `~/open-eda-file-tools` present, reducer
clone at `~/spice-subckt-rc-reduce` with `8b80671` reachable (so the pin held).

Two things worth knowing:

- The vendored reducer is **built** in the working tree
  (`vendor/spice-subckt-rc-reduce/target/release/`), which is git-ignored.
  A fresh clone needs `cargo build --release --manifest-path
  vendor/spice-subckt-rc-reduce/Cargo.toml` before `netlist_source = "lpe"`
  works. The schematic default needs nothing.
- `/tmp` scratchpad copies from an earlier mutation test may be gone; nothing
  depends on them any more.
