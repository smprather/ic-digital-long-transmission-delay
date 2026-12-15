# ngspice step control: float the step

Starts after the side-routes commit. One worker. TDD, `uv run`, spaces only, do not commit.
Evidence: `docs/superpowers/reports/2026-12-15-ngspice-step-control-pinned.md` and
`...-floating.md` (the two worker studies). Measured on SS, FF 1.08 V/25 C and FF 1.188 V/125 C (the last two emulated
by swapping the deck's voltage and temperature; the demo config loads only SS).

## Finding

Today every ngspice deck writes `.tran <step> <tstop> 0 <step>`: step and max step are
the same, so the step is pinned and `reltol`, `trtol` and the other tolerances never act
(4042 accepted points per 40 ns, 0 rejected). Freeing the step with a loose max step and
tight tolerances:

| set | wall vs today | accepted points | worst delay error, 3 corners |
|---|---|---|---|
| today (step = max step = 10 ps) | 1.0 | 1.0 | 0.063% |
| max step 15 ps, defaults | 0.71 | 0.67 | 0.095% |
| `.tran 1p <tstop> 0 <tstop>`, `reltol=3e-6 trtol=1` (200 ps cap: the same within 5%) | 0.51 | 0.29 | 0.036% |

Transition error 0.088%, energy 0.067%, `i_init` unchanged. Gear is no better. At 5000 um
the saving shrinks (rejected steps), but the accuracy gain stays. No convergence failures
in 212 floating runs. Settings of this kind are inert for `abstol`, `vntol`, `itl4`,
`gminsteps`; `gminc` and `capgmin` do not exist in this ngspice (silently ignored).

## Task 1: deck and config

**Decided (user, 2026-12-15): do not cap the max step.** Measured
(`...-uncapped.md`): tmax = tstop has no delay, transition or energy dropoff against a
200 ps cap (worst delay 0.036% vs 0.048%), no missed crossing in any corner or neighbor
mode, and the cap rarely binds. So there is no `tran_max_step_ps` option.

- `deck.py` `render_shared` (ngspice dialect only; leave Spectre alone): the `.tran` line is
  `.tran <first step> <tstop> 0 <tstop>` (max step = the run length: do NOT omit it, SPICE
  then defaults it to the first step and pins the step); add `.options reltol=<r> trtol=<t>`.
  The study ran with a 1 ps first step. Check that the existing auto first step (1-10 ps)
  gives the same delays within 0.02%; if not, use 1 ps.
- New `[solve]` config options, defaults: `tran_reltol = 3e-6`, `tran_trtol = 1.0`. The existing `tran_step` / `tran_step_scale` keep their meaning for
  the first step (auto value, clamp 1-10 ps), no longer for the max step. Validate: finite,
  positive. Add each to `config_update.py`'s
  option list (comments say what they do) and to the probe key / run settings.
- No way back to the pinned step is kept (it is the slow, less accurate mode).
- Regenerate goldens (`UPDATE_GOLDEN=1`) and show the diff: only the `.tran` line and the
  new `.options` line may change. Spectre goldens unchanged.
- Tests: deck text; config validation and refusal messages; a short real-ngspice case
  (1000 um buf_4, N=2, SS) matching the tight reference within 0.1% on delay.

## Task 2: README

`[solve]` option table, "The deck" paragraph, Known limitations (step control).
Say what the two options do, that the step floats (the solver's own error control picks
it, with the stimulus edges as forced time points), and the measured accuracy.

## Review focus

1. A route much longer than the 200 ps cap's usual case (5000 um, N=1..2): no lost crossings.
2. Fast corner, short route (the binding case): delay error under 0.1%.
3. `i_init` and the quiet-window mean unchanged.
4. A config without the new keys loads (defaults) and `check` lists them as missing.
