# Deck Comments Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Every generated SPICE deck explains itself to an engineer who opens it by hand (View netlist, a kept failed deck, a farm job). That means the route and corner, node names, what each block of elements is, how the stimulus, step and stop time were chosen, and what every measurement means. The probe cache key ignores comments, so this change, and any later rewording, never causes a cache miss by itself.

**Architecture:**
- **What the cache key hashes:** `cache.deck_digest(text)` hashes a deck with its comment and blank lines removed, and `probe_key_parts` uses it. `PROBE_KEY_VERSION` becomes 2.
- **Where the comments come from:** the builders (`deck.build_circuit`, `active_deck.build_active_circuit`) write them, because they know the meaning of each element. They put them in new `Circuit` fields and as `* ` lines inside `elements`.
- **Who places them:** the renderers (`render_shared`, `render_ngspice`, `render_spectre`) put them in place. Spectre decks have no `meas` lines (longhaul measures Spectre's waveforms in Python), so Spectre lists every measurement as a comment instead.

**Tech Stack:** Python, ngspice (local), pytest, ty.

**Spec:** the user's two requests: "add as many useful comments to the spice deck as you can think of", and "the cache-check should prefilter comments before computing checksums".

## Global Constraints

- **Comment syntax:**
  - Every comment is a whole line: `*`, or `* ` followed by text. No inline comments (`$` and `;`): `$&name` in ngspice `meas` lines is a vector substitution, not a comment.
  - In `render_spectre`, nothing goes inside the `simulator lang=spectre` region.
- **ASCII only**, so Spectre and ngspice parsers in any locale accept it: write `ohm`, `um`, `pi`, `x`. Lines are at most 100 characters.
- **Deterministic text:** no timestamps, hostnames, user names, or paths that are not already on a deck line. Numbers use `:.4g` (or `:g`) with SI-prefixed units, e.g. `86.49 ohm`, `29.34 fF`, `833.3 ps`, `9.32 ns`.
- **The title stays line 1.** SPICE reads line 1 as the title.
- **Everything else stays byte for byte the same**, except for the inserted comment lines. The same deck with every comment line removed must equal today's deck without its title line. Prove it with a test against the current renderers (see Task 1).
- **Leave these alone:**
  - `lsf.py` / `farm_worker.py` deck `sha256`. It is a transport integrity check of the full text, not a cache key.
  - `optimize.toml` and `.commandcode/`.
- Do not commit.

## Review Focus

1. **Real ngspice runs every commented deck.** That covers lumped rise and fall, a restorer end, an open end, `pull_ohms > 0`, and active decks with same/opposite/static0/shield sides, aligned and launched timing, and stagger. The slow tests run real ngspice; also run one demo solve and one active demo probe by hand.
2. **The comments must be true for the deck they sit in.** A comment that names a node, a value or a rule must match the element lines next to it in every variant: no up-via (`via_up_ohm == 0` means no `o<k>`), an open end (no last down-via), a fixed vs auto step, a limit vs no limit for the ramp, and an inverting vs buffering cell.
3. **The key:** comment-only edits keep it; any non-comment change changes it; `$&` lines are kept.
4. **Size:** comments go per block, never per π-section line. A 64-stage deck must not gain thousands of lines.
5. **Spectre:** a Spectre deck parses as SPICE-language Spectre input. Every comment sits before `simulator lang=spectre`, and every measurement appears once as a comment.

---

### Task 1: The comment-blind deck digest

**Files:** `src/longhaul/cache.py`, `tests/test_cache.py`, `README.md` ("Cache identity details").

**Interfaces:**
- Produces: `deck_digest(text: str) -> str`. It is the sha256 hex of `"\n".join(lines)`, where `lines` are the deck lines that are neither blank nor start with `*` after leading whitespace.
- `probe_key_parts` uses it for `decks[edge]["sha256"]`. `PROBE_KEY_VERSION = 2`.

**Tests:**
- `test_a_comment_edit_keeps_the_key`: add, remove and reword `*` lines and blank lines, including the title. The key is unchanged.
- `test_a_non_comment_edit_changes_the_key`: change one element value. The key changes.
- `test_deck_digest_keeps_dollar_substitutions`: two texts that differ only after a `$&` on a `meas` line digest differently.
- `test_uncommented_decks_are_unchanged`: for a lumped rise deck, an active deck and a Spectre deck from the tool-free tech, the text with comment lines removed equals the text the HEAD renderers produce, minus its title. Do this by capturing the expected lines in the test from the element/measure lines; a stored copy of today's output in the test file also works.

- [ ] Write the tests, see them fail, implement, see them pass.

### Task 2: Comments in the lumped deck

**Files:** `src/longhaul/deck.py`, `tests/test_deck.py` (or the existing deck test module).

**Circuit fields** (all default to empty, so existing constructors keep working):
- `header: tuple[str, ...]`: comment lines rendered right after the title.
- `include_notes: tuple[str, ...]`: one comment line per entry of `includes`, rendered right before its `.include`.
- `model_note: str`: rendered before `.option TEMP`.
- `nodeset_note: tuple[str, ...]` and `tran_note: tuple[str, ...]`: rendered before the `.nodeset` lines and the `.tran` line.
- `measure_notes: tuple[tuple[str, tuple[str, ...]], ...]`: (measure name, comment lines), rendered right before that measure.
- Section comments inside `elements` are plain `* ...` strings.

**Header**, after the title. Build each line from the values; the example is the 2000 um, N=2, restorer, limit 0.5 ns demo deck:
```
*
* Generated by longhaul 0.9.0: one probe of a repeated route, rise input edge.
* Comment lines are documentation only; the probe cache key ignores them.
*
* Route    sg13cmos5l_buf_4 (buf, drive 4, vth std), non-inverting
*          2 stages x 1000 um = 2000 um on Metal4, 8 pi sections per stage
*          width 0.2 um (x1 min), spacing 0.28 um (x1 min)
*          neighbors: Metal3 below at 30% density, TopMetal1 above at 30%
* Wire     per um: R 0.6919 ohm, C 0.594 fF = 0.044 fF ground
*          + 0.55 fF coupling (0.5 fF extracted x 1.1 cap multiplier)
* Vias     1 cut: pin up to Metal4 60 ohm, Metal4 down to pin 60 ohm (last stage 60 ohm)
* Supply   50 ohm in series with every cell's power pin and ground pin
* End      restorer sg13cmos5l_inv_2, driving a fanout load of 3 copies
* Corner   SS, 1.08 V, 125 C
* Input    rise ramp over 833.3 ps full swing: 20-80% takes 0.5 ns,
*          the max-transition limit (derate 1)
* Measure  delay from in at 50% to the target at 50%; transitions 20-80%
*
* Nodes    in           drive cell input (the stimulus)
*          o<k>         stage k cell output, before its up-via
*          w<k>_<i>     stage k wire, i = 0..8 from the up-via to the down-via
*          p<k>         stage k far end after its down-via: the next cell's input
*          vp<k> vg<k>  stage k cell power and ground pins, behind the supply resistors
*          ro eo        restorer output, fanout load output
*          vdd_r vddl_r route and load rails, behind their 0 V sense sources
*
```
- **Each variant has its own line wording:**
  - End: `end load <cell> at the far end`, `restorer ...`, or `open: nothing at the far end`.
  - Input with no limit: `rise ramp over X full swing: the cell's minimum characterized input slew <s> (20-80%)`.
  - An inverting cell reads `inverting: stage outputs alternate`.
  - The Vias line is omitted when there is no via.
  - The Supply line becomes `cell supply pins tied straight to the rails` at 0 ohm.
- **Node rows** are listed only for nodes the deck has. `o<k>` appears only with an up-via, `p<k>` only where a down-via exists, `vp/vg` only with supply ohms, and `ro`/`eo`/`g<k>` only when present.
- **`model_note`:** `* Temperature and transistor models: the ss corner section of the PDK library`. Use the corner from `pvt.corner` and each model's section.
- **`include_notes`:** `* Cell netlist for sg13cmos5l_buf_4 (extracted, RC-reduced)`. Name every cell sharing that file. Say only `* Cell netlist for <cells>` when the source is a prebuilt LPE library. Tell the cases apart the way `tech.cell_netlists` does. If that is not clean, use plain `Cell netlist for <cells>` for every case.
- **Element section comments:**
  - Before the supplies:
    ```
    * Supplies. VDD feeds the route cells (drive cell, repeaters, restorer) through
    * VSENSE, a 0 V source whose current is the route's supply current (energy, i_init).
    * VDDL feeds the receiver's cells (end load, restorer fanout) through VSENSEL,
    * so their charge stays out of the route's energy.
    ```
  - Before VIN: `* Stimulus: in holds 0 V for the 100 ps quiet window (i_init), then ramps to 1.08 V.`
  - Before each stage:
    ```
    * Stage k of N: X<k> (sg13cmos5l_buf_4) drives <seg> um of Metal4 from <input node>.
    *   up-via Rup<k> 60 ohm; 8 pi sections of 125 um, each R 86.49 ohm with 29.34 fF at both ends
    *   span total R 691.9 ohm, C 469.4 fF; down-via Rdn<k> 60 ohm to p<k>
    ```
    The last stage ends at the open wire end when there is no down-via. Add `Rpull<k> ...` wording when `pull_ohms > 0`.
  - Before the end cells:
    - `* End load: X L (<cell>) at the far end on the load rail; its output eo is unloaded.`
    - or the restorer pair: `* Restorer XR (<cell>) on the route rail restores the polarity; delay and the last transition are read at its output ro. Its fanout load XF (m=3) sits on the load rail.`
    - or `* Open end: the last span ends in nothing.`
- **`nodeset_note`:**
  ```
  * Operating-point hints: each cell output at its settled level before the edge.
  * .nodeset only guides the DC solve (.ic would hold the nodes and bias i_init).
  ```
- **`tran_note`:**
  - Auto step: `* Transient: 10 ps step (auto: the fastest stage's estimated transition / 20, clamped to 1-10 ps, x <scale>)`. Omit `x <scale>` at 1.
  - Fixed step: `fixed by solve.tran_step`.
  - Second line: `* stop 9.32 ns: estimated from the route; longhaul doubles it and reruns if a measurement is missing.`
- **`measure_notes`**, before the first measure of each group:
  - `tr_1`: `* tr_k: transition at each stage end (ro for the restorer), 20-80% of 1.08 V, seconds`
  - `delay`: `* delay: in at 50% to the target ro at 50%; d_k: each stage's share, they sum to delay`
  - `t_settle`: `* t_settle: when the target reaches 99% of its final level`
  - `i_init`: `* i_init: mean route supply current over the quiet window (leakage), amps`
  - `q_route`: `* q_route: route supply charge from the edge to t_settle, coulombs; energy = VDD x q_route less leakage`
  - first `irs_`: `* IR self-drop of cell k: irp_k/irg_k are the mean power/ground pin voltages from its input at 10% (irs_k) to its output at 75% (ire_k) of the swing`. Use cfg's window percentages.

**ngspice control blocks** (`render_ngspice`):
- Before `set num_threads=1`: `* One thread per ngspice: longhaul runs several ngspice processes at once.`
- Before the `pre_osdi` lines: `* Load the compiled (OSDI) transistor models.`
- After `run`: `* Measurements: values in SI units, printed to the log as name = value.`
- Before `set wr_singlescale`: `* The waveforms longhaul keeps: in and the delay target, undecimated.`

**Tests** (tool-free tech):
- `test_a_lumped_deck_explains_itself`: the header contains the route, corner, ramp and node lines with the deck's own numbers.
- `test_comment_lines_are_ascii_and_short`, parametrized over lumped/restorer/open/no-limit/fixed-step/inverting decks: every comment line is ASCII, at most 100 chars, and starts with `*`.
- `test_node_rows_list_only_nodes_in_the_deck`: every node named in a `Nodes` row (with `<k>` expanded to 1) appears on an element line.
- `test_stage_comments_scale_with_stages_not_sections`: comment-line count grows by a constant per stage and does not change with `pi_per_span`.

- [ ] Write the tests, see them fail, implement, see them pass.

### Task 3: Comments in the active (cycle) deck and in Spectre decks

**Files:** `src/longhaul/active_deck.py`, `src/longhaul/spectre.py`, and the matching test modules.

**Active deck:**
- **Header:** the same blocks as Task 2, with `cycle input` in place of the edge, and these extra lines:
  ```
  * Cycle    50% duty square wave, period 20 ns: two cycles, measured in the second
  *          (rise window <a>-<b> ns, fall window <c>-<d> ns)
  * Sides    left: opposite, phase 0 deg, stagger 0; right: shield, tapped to ground every <tap> um
  *          timing launched (neighbors driven by their own sources) | aligned (each neighbor
  *          repeater copies the victim stage input through an E source)
  * Mesh     victim and neighbor wires share <count> mesh points (pieces of at most <max> um);
  *          coupling <c_couple_unscaled> fF/um split between the two neighbors as lateral caps
  ```
- **Node rows** add:
  - `vw<j>`: victim mesh node;
  - `lw<j>` / `rw<j>`: left/right neighbor mesh nodes;
  - `lxw<j>` / `rxw<j>`: outer route mesh nodes;
  - `l<k>o` / `r<k>o`: neighbor repeater outputs;
  - `la<k>` / `ra<k>`: aligned copy inputs;
  - `vddn`: the neighbors' own rail.

  As in Task 2, list only the nodes that exist.
- **Section comments:**
  - The supplies, adding VDDN: `the neighbors' rail, kept out of the route's energy`.
  - The stimulus: the square wave.
  - Each side's source, in the side's own words:
    - `static0: held at 0 V`;
    - `shield: grounded at the taps; zero-volt nodes stand in for its waveform signals`;
    - `same`/`opposite` with phase and stagger.
  - Victim stages: one comment per stage, as in Task 2, but naming its mesh span.
  - The end.
  - The mesh: one comment block before it, giving per-piece R and C formulas and the lateral cap per piece. Never one comment per piece.
  - Driven neighbor repeaters: one per side.
  - Outer routes: one per side.
- **`measure_notes`:**
  - `a_rise`: `* a_<edge>: in at 50% in the measured window; lo/hi/at<k>_<edge>: stage end k at 20%, 80% and the delay level. Every crossing is optional: a missing one means the stage did not switch in the window.`
  - `q_rise`: `* q_rise/q_fall: route supply charge over each half-cycle window`.
  - `i_init`.
  - The IR group, with the `_rise`/`_fall` suffix.

**Spectre** (`render_spectre`):
- The header, model, include, element, nodeset and tran comments come through `render_shared` unchanged.
- Before `.option probe`: `* Saved signals: every node and current a measurement or the waveform reads.`
- Then, still before `simulator lang=spectre`:
  ```
  * Measurements: longhaul evaluates these from the saved waveforms (PSF), not in
  * Spectre. They are written here in ngspice meas syntax for reference:
  ```
  followed by each group's `measure_notes`, and each measure as `*   ` + `NGSPICE.render(measure)`.
- Before `simulator lang=spectre`: `* Print 12 significant digits, so the Python measurements match ngspice's.`

**Tests:**
- `test_an_active_deck_explains_its_sides_and_cycle`: launched and aligned; shield, static0, same and opposite.
- `test_active_comment_lines_are_ascii_and_short`.
- `test_a_spectre_deck_lists_every_measurement_as_a_comment`: one `*   meas tran <name>` per measure.
- `test_spectre_comments_stay_in_spice_language`: no comment after `simulator lang=spectre`.
- `test_active_node_rows_list_only_nodes_in_the_deck`.

- [ ] Write the tests, see them fail, implement, see them pass.

### Task 4: Real runs, README, report

- **Checks:** run the full suite and the slow tests (`-m slow`, real ngspice); then the ty comparison against HEAD.
- **Hand runs:**
  - run `longhaul solve` on the demo config;
  - run one active demo probe (a sweep or a solve with `[side_routes]` active from the demo variation config, whichever is quicker);
  - confirm every deck runs and every value matches the same run at HEAD with a cleared cache. The comments must not move a number.
- **README:**
  - In "Cache identity details", say the deck hash ignores comment and blank lines.
  - Add one sentence in the View netlist paragraph saying the deck explains itself.
- **Report:** write it to `/tmp/claude-1000/s/493897740780/scratchpad/muse/comments-report.md`. Attach these full decks as files beside it:
  - `deck-lumped-restorer-rise.sp`
  - `deck-lumped-open-fall.sp`
  - `deck-active.sp`
  - `deck-spectre-rise.sp`

  I review the text itself.
