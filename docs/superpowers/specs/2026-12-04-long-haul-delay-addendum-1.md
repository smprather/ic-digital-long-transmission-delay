# Addendum 1: polarity, energy, end-of-line waveform, results panel

Extends the [design](2026-12-04-long-haul-delay-design.md). The user decided the
items marked *(user)*. The items marked *(call)* are the builder's calls,
stated here so they can be corrected.

## A. Polarity, inverter family only

- Solve the smallest passing N as now. An even N preserves polarity and is
  the answer. *(user)*
- When N is odd, evaluate two fixes and keep the one with the lower delay,
  taking the worse of the rise and fall delays. *(user)*
  - **Restorer, N stages.** A restorer cell replaces the end load at point B.
    Its load is the same cell at fanout 3, written as one instance with `m=3`;
    ngspice-46 with PSP103 OSDI gives results identical to three separate
    instances. Delay is measured to the restorer output at the swing %. This
    fix needs one extra probe at N with this end load, and that probe
    re-checks every transition. *(user)*
  - **Even, the smallest passing even N greater than N.** This is usually
    N + 1, already simulated in the same batch. The scan continues if N + 1
    fails. *(user)*
- The restorer's output transition is checked against max-tran. If it fails,
  the config is broken: the restorer fix is not used and the result carries a
  visible warning naming `[polarity]`. *(user: "never the limiting factor")*
- Config: `[polarity] policy = "auto" | "even" | "restorer"`,
  `restore_family = "inv"`, `restore_drive = 2` and `restore_fanout = 3`.
  *(call)*
- The result reports the fix chosen and both candidates' delays. Buffer
  routes are unchanged. *(call)*

## B. Energy per transition

- **Which supply counts.** Every route cell draws from one ideal VDD source
  through its own pin resistors. This is electrically identical to separate
  ideal sources. Route cells are the drive cell, the repeaters and the
  restorer. The end-load cells (the X4 buffer, or the restorer's fanout load)
  have a separate source and are excluded, because they belong to the
  receiver. The input stimulus is excluded. *(call)*
- **Integration window.** For each edge deck, integrate the route source
  current from the input edge to `t_settle`, the time the end-of-line node
  reaches 99% of its swing. If `t_settle` is missing, the existing tstop
  retry applies. *(call)*
- **Leakage subtraction**, the way cell characterization does it:
  - `I_init` is the mean source current over the quiet interval before the
    edge (the deck already has 100 ps).
  - `I_final` is the other edge deck's `I_init`, since that deck starts in
    this deck's final state.
  - `E = VDD·Q − VDD·(I_init + I_final)/2·(t_settle − t_edge)`. *(call)*
- **Reported values:**
  - E(0→1) and E(1→0)
  - `E_cycle = E(0→1) + E(1→0)`
  - power per toggle rate, `E_cycle × 1e9` in W/GHz (one rise and one fall per
    cycle)
  - energy per mm per cycle
  - leakage power, as the mean of the two states
- **Ideal-switching energy and its ratio.**
  - `E_ideal = C_sw·VDD²` per cycle. *(user: "if the drivers were ideal")*
  - `C_sw` is the modeled wire capacitance, including the cap multiplier,
    plus the Liberty input-pin capacitance of every input a route cell
    drives. *(call)*
  - Report `E_cycle / E_ideal`, for example "1.34× ideal".
- All energy values go into `ProbeResult`, `result.json`, `probes.jsonl` and
  the `SolveResult` JSON, for the RSM.

## C. End-of-line waveform

- Each deck writes the input node and the end-of-line node with `wrdata` into
  the probe's run directory, decimated to at most 2000 points. The
  end-of-line node is the delay target: the end-load input, the open end, or
  the restorer output. *(call)*
- The GUI plots both edges against time in ns. It marks the VDD/2 and swing %
  levels and annotates each delay. *(user)*

## D. Results panel

- The single result line becomes grouped label and value pairs, with SI
  prefixes chosen automatically at 3–4 significant digits. *(user: "more
  palatable")* The groups:
  - **Timing:** rise, fall and worst delay; delay per length in ps/µm (equal
    to ns/mm); signal velocity in mm/ns; the worst transition with its stage
    and edge; and an unrepeated-wire Elmore estimate for comparison, labelled
    as an estimate.
  - **Repeaters:** stages, repeaters (N − 1), stage length, cells, area, and
    area per mm.
  - **Energy:** E(0→1), E(1→0), per cycle, W/GHz, energy per mm, ×ideal, and
    leakage.
  - **Wire:** R and C per µm (C split into ground and coupling), and total R
    and C.
  - **Polarity** (inverters only): the fix chosen and the alternative's delay.
- The panel, the CLI summary and the JSON read every value through the
  output registry `src/longhaul/outputs.py`, which defines each name,
  label, unit and derivation (sweep design section 6). *(call)*
- The charts go in tabs: "Stage transitions" and "End-of-line waveform".
- A "Copy results" button puts the result as text and JSON on the clipboard.
  *(call)*
- The CLI text summary gains the same headline metrics. `--json` carries
  everything.

## E. Cell netlist source: schematic or LPE with RC reduction (TOML only)

The user asked to use LPE netlists, reduced with their own reducer. Maximum
reduction stands in for a CDL netlist, so there is no CDL option. *(user)*

- `[spice] netlist_source = "schematic" | "lpe"` selects the cell netlists.
  The default is `"schematic"`. *(call)*
- **LPE extraction.** The PDK ships no LPE netlists, so longhaul makes them
  at runtime. *(call)*
  - It extracts each selected cell from `[spice.lpe] gds` using the flow in
    `~/SG13CMOS5L-custom-cells/scripts/magic_lpe.tcl`: Magic full R-C,
    `extract do resistance`, `ext2spice extresist on`, rthresh and cthresh 0,
    using `[rc] magicrc`.
  - It reorders the `.subckt` ports to the schematic subckt's order, as
    `fix_lpe.py` does.
  - Results are cached per cell. The cache key covers the GDS hash, the
    magicrc closure, the Magic identity and the script version.
  - Verified with `sg13cmos5l_buf_4`: 44 R, 23 C, and devices `sg13_lv_nmos`
    and `sg13_lv_pmos`, which ngspice can simulate with the configured models.
- **Reduction.** The reducer is vendored from
  `github.com/smprather/spice-subckt-rc-reduce` as a git subtree at
  `vendor/spice-subckt-rc-reduce`, pinned at 8b80671 and built with cargo. The
  `[spice.lpe.reduce]` table controls it:
  - `algorithm = "none" | "ticer" | "merge" | "lump"`
  - `tau`, `max_fill`, `r_threshold`, `short_body_to_rail`, and `binary`
    (the path to the built tool)
  - The output is cached per cell. The key covers the LPE netlist hash, the
    reducer settings and the reducer's version.
- **`lump`** is maximum reduction: every resistor shorted, and one lumped C
  per net pair, with coupling kept as coupling. It landed upstream for
  smprather/spice-subckt-rc-reduce#1 in commit 8b80671, which is the
  pinned vendor commit. Verified on buf_4: 27 to 5 nodes, 0 R, 10 C.
- **Cache key.** The deck text hash from fix C1 does not cover an included
  file's contents. So the content hash of every generated or reduced cell
  netlist a deck includes goes into the probe key.

## F. Transient step policy

The user delegated this choice ("set the step as you best see fit"), so
every item here is the builder's call. *(call)*

- `[solve] tran_step = "auto"` or a number in ps. The number keeps today's
  fixed behaviour.
- `"auto"`: `tmax = clamp(min(ramp, est_stage_transition) / 20, 1 ps, 10 ps)`,
  written as both tstep and tmax.
  - `est_stage_transition` comes from the same driver and wire RC terms that
    size the first tstop, using the fastest stage.
  - It depends only on the route and N, never on max-tran, so a probe stays
    valid for every limit.
  - Long routes stay at the 10 ps cap. Short or fast routes get 1–3 ps.
- The chosen step is visible in the deck text, so the probe key (fix C1)
  follows it automatically.
- Convergence tests cover a short, fast point as well as the long one: inv_4
  over 50 um, where the final review measured 0.6–0.7% error at a 10 ps step
  against 1 ps. In both cases, halving the auto step must move the worst
  transition and both delays by under 0.5%, and must leave N* unchanged.
- The shipped config uses `"auto"`.

## G. Carry-over from the first build's reviews

Fix these in the addendum tasks that touch the same code:

- `CancelToken.cancel()` calls `killpg` even on processes that were already
  reaped, so a reused PID could take an unrelated process group with it.
  Skip any process whose `returncode` is set before calling `killpg`.
- The README says every solve request is recorded. A solve that raises, for
  example on a Magic timeout during the warm-up, is not recorded. Fix the
  wording.
- `[solve] default_max_tran_ns` is not range-checked. It must be finite and
  > 0, and the ConfigError must name the key.
- Initial tstop: the driver and wire terms are summed (ruling R16), which made
  solves 10–40% slower. Revisit this together with the energy settle time
  (B) and the auto step (F).
- The chart legend covers the last bar, and the y label is clipped at
  600 px. Fix both in the results-panel rework (D).
- Slider widgets:
  - a range that snaps to a single value is silently ignored;
  - PageUp and PageDown don't land on labelled values;
  - every paint does O(steps) work on 10000-step ranges;
  - the integer-tick and label-multiple tests are weak.
- Deferred until a second PDK:
  - check bulk ports in `build_catalog`;
  - fail cleanly when a routing layer has no WIDTH.
