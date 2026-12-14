# IR Drop (Self-Drop) Measurement: Design

Status: approved approach 1 (2026-12-14), the method exactly as
pg-grid-netlist-gen does it. The user then went autonomous ("go autonomous so
you're done when i return"), so the remaining calls below are mine, marked.

## Intent

Report how far each route cell's own switching current pulls its supply down
through the effective grid resistance you expect in practice
(`supply.pin_ohms`, on both the power pin and the ground pin). This is the
cell's **self-drop**. It does not model a real grid, so there is no current
from neighbouring cells, no shared rail and no decap; you know that and want it
that way. The measurement technique is pg-grid-netlist-gen's.

## Goals

- For every route cell, the average supply collapse while it switches,
  measured for an output-rise window and an output-fall window. The route
  cells are the drive cell, every repeater, and the polarity restorer when
  the end has one.
- Reported everywhere the other probe results are:
  - the Solve results panel;
  - the CLI summary and `--json`;
  - the sweep metrics, so it can be plotted.
- Works on every transient backend. Any backend may compute it with its own
  `.meas` dialect, or have longhaul evaluate it in Python from saved
  waveforms (the user's requirement, 2026-12-14).

## Non-goals

- Not an optimizer goal or constraint. The optimizer is untouched.
- No grid model: no shared rail, no aggression from neighbours, no decap.
- No extrapolation. Self-drop is per stage, and a middle stage of a short
  simulated span already represents a long haul.

## Anti-goals

- Adding the measurement must never make a probe fail that would otherwise
  succeed. IR drop is reporting only.
- Delay, transitions and energy must not change. Only the measurement list
  grows.

## The measurement (decided with the user)

For a route cell with local power node `vp` and local ground node `vg` (both
behind their `pin_ohms` resistors):

```
drop = VDD − avg(V(vp) − V(vg))     over the window
drop_pct = 100 · drop / VDD
```

- **The window.** It opens when the cell's *input pin* crosses `start`% of
  VDD and closes when the cell's *output pin* crosses `end`% of VDD.
  - The output pin is the cell's own pin: `o{k}`, or `w{k}_0` when there is
    no up-via. It is not the far end of the wire.
  - On a falling edge, the levels are mirrored: (100 − start)% and
    (100 − end)%.
- **Which input edge opens which window.**
  - Non-inverting cell: input rise opens the output-rise window, and input
    fall opens the output-fall window.
  - Inverting cell: the reverse.
- **Defaults.** `start` = 10 and `end` = 75, from pg-grid-netlist-gen's demo.
  They are configured in `[measure.ir_drop]` as `window_start_pct` and
  `window_end_pct`, kept separate from the Liberty delay thresholds. The rule
  is `0 ≤ start < end ≤ 100`; otherwise it is a `ConfigError` at load.
  Leaving the table out means 10/75.
- **One number for both rails.** The drop includes both the VDD droop and the
  ground bounce. The two rails are not reported separately.
- **Zero resistance.** With `pin_ohms = 0`, the deck writes no IR
  measurements and the drop is stored as exactly 0, since there is no
  resistor and so no self-drop.
- **Units.** Percent of VDD, with mV beside it.

## Approaches

1. **In the deck, next to delay and energy.** Chosen by the user.
   - The window is two `when` crossings.
   - An average of the rail difference over that window, exactly as
     pg-grid-netlist-gen does it.
   - Each backend computes these with the measurements it already handles:
     natively in its own dialect, or by Python evaluation.
   - The results follow energy's existing path.
   - Cost: four measurements per route cell, with no measurable simulation
     cost. Every cached probe re-simulates once, because deck text and
     records change; that is accepted.
2. **A separate IR run on demand.** Dropped.
   - It doubles the simulations when it is on.
   - Its numbers could come from a different run than the delay shown.
3. **Saving the rail waveforms and computing in Python for every
   simulator.** Dropped.
   - It makes the waveform files larger.
   - ngspice would stop measuring natively, which every other deck number
     relies on.

## Design

### One average per rail, not one average of the difference

pg-grid-netlist-gen writes `.measure tran IR AVG '(v(vp) - v(vg))/VDD'
FROM='T_START' TO='T_END'`, which needs HSPICE's expressions.

- **ngspice can't average a difference.** Its `meas` refuses it (2026-12-14:
  `meas tran d avg v(a,b)` gives "no such vector as 'v(a,b)'").
- **The deck writes two averages instead.** Every window has two plain
  `avg` measurements, one of `V(vp)` and one of `V(vg)`, and the probe
  computes `drop = VDD − (avg_vp − avg_vg)`.
- **The result is the same.** The trapezoid average is linear in the
  samples, and both averages use the same window and time points, so this
  equals pg-grid's single average up to float rounding. The ngspice check:
  avg v(a) 0.834183 − avg v(b) 0.0829083 = 0.751275, the same as averaging
  the difference.
- **The circuit is untouched.** No helper element, such as a voltage-
  controlled source on a difference node, is added, so delay and energy
  cannot shift.
- **Every dialect handles it.** Each one only needs plain `avg` with a
  window given by measure names.

### Measurement specs carry windows by name (measure.py)

- **`Measure.start_at`.** `Measure` gains `start_at: str | None = None`, the
  partner of the existing `stop_at`. Either one names an earlier measure in
  the same deck whose value (a time) is that end of the window.
  - Today only `integ` uses `stop_at`. Both fields now apply to `avg` and
    `integ`.
  - A referenced name must come earlier in the list. The deck builder checks
    this and raises `ValueError` while building, never mid-run.
- **Python evaluation.** `evaluate` resolves both references.
  - A missing reference omits the dependent measure, as `stop_at` does today.
  - A window whose stop is not after its start is also omitted.
- **Names must be portable.** Measure names follow a rule every dialect can
  accept:
  - lowercase ASCII letters, digits and `_`;
  - starting with a letter;
  - at most 32 characters;
  - unique ignoring case.

  The deck builder asserts the rule, so a name that one simulator would
  reject never ships.

### Each backend has its own dialect (transient.py, deck.py, ngspice.py, spectre.py)

- **The choice.** A backend gets its measurement values in one of two ways:
  - **Native dialect:** it renders every `Measure` into its simulator's
    `.meas` syntax and reads the simulator's own results.
  - **Python evaluation:** it saves the signals the specs read and runs
    `measure.evaluate` on the waveforms.
- **ngspice.** It stays native. Its renderer moves behind a small
  `MeasDialect` interface: `name`, `render(measure) -> str`, and
  `supports(measure) -> bool`.
  - The ngspice dialect writes windows as `from=$&<start_at>` and
    `to=$&<stop_at>`, the mechanism `integ` already uses.
- **Spectre.** It stays on Python evaluation in this change, and
  `saved_signals` must include every rail node an `avg` reads.
  - Spectre reads SPICE netlists and most of HSPICE's `.measure` (user,
    2026-12-14), so it could measure natively with the HSPICE dialect below.
  - Switching every Spectre measurement to native, and parsing Spectre's
    measurement output, needs a real Spectre run to validate. There is no
    Spectre on this machine (`docs/spectre-bringup.md`), so it is a
    follow-up and not part of this change. *My call.*
- **The HSPICE dialect ships.** `HspiceDialect` renders pg-grid-netlist-gen's
  syntax:
  - `.measure tran NAME WHEN v(x)=LVL RISE=1`;
  - `TRIG … TARG …`;
  - `AVG v(x) FROM='a' TO='b'`;
  - `INTEG`.

  It is conformance-tested, ready for Spectre or HSPICE to opt into.
- **A future backend with its own dialect.** It implements `MeasDialect`, or
  reuses `HspiceDialect`.

  A dialect that does not support a measure kind the decks emit is refused
  when the technology loads, in `begin_run` or at load, naming the dialect
  and the kind. It is never refused mid-run, the same guarantee #19 gives
  for wire RC.

  The choice of dialect versus evaluation stays the backend's.
- **Conformance tests that any dialect must pass.**
  - **Renders everything:** it renders every `Measure` shape the lumped and
    active deck builders emit, IR windows included.
  - **ngspice parity:** on a real ngspice run of a demo deck, its native
    values match `evaluate` on the same waveforms, within the existing
    measurement tolerance.

  The HSPICE dialect proves that the interface is not shaped around
  ngspice: it renders the IR window by name with `FROM`/`TO`.

### The deck (deck.py, active_deck.py)

- **Which measurements.** For each route cell, in both the lumped decks and
  the active cycle deck, the deck adds:
  - one `when` that opens the window;
  - one `when` that closes it;
  - one `avg` over `V(vp)`;
  - one `avg` over `V(vg)`.
- **Lumped decks (one deck per input edge).** Each deck yields one window per
  cell, whose direction is set by inversion parity. Pairing the two decks
  gives every cell both windows.
- **Active cycle deck.** Both windows of a cell come from the one deck. The
  later edge's crossings use `after_s`, as the cycle deck's existing
  measurements do.
- **Excluded cells.** Neighbour-wire cells (`vddn`) and the load-rail cells
  (`L`, `F` on `vddl_r`) are not measured. They are not route cells.
- **Optional measurements.** All IR measurements are passed to
  `check_measurements` as `optional`. A missing window leaves that cell's
  value out and never fails the probe (anti-goal 1).

### Probe result and cache (probe.py)

- **New fields.** `ProbeResult` gains:
  - `stage_ir_out_rise_v: tuple[float | None, ...]`;
  - `stage_ir_out_fall_v: tuple[float | None, ...]`.

  Each holds one drop in volts per route cell, in route order, with the
  restorer last when present. The index is the stage, regardless of which
  input-edge deck measured it.
- **Validation.** Both are added to `to_json`, `from_json` and `_validate`:
  - finite, or None;
  - the length checked against `expected_stages`, as the per-stage tuples
    already are;
  - empty for an infeasible result.
- **Cache.** Older records lack the fields, so they are cache misses, as with
  every past schema change.

### Outputs (outputs.py)

- **The "supply" group** goes in the registry after "energy". It drives the
  Solve panel, the CLI summary, `--json` and the sweep metrics. The plan split
  the "3.42 % (41 mV)" row into two rows, because one output renders one value.

  | Output | Label | Unit and display | Plottable | Value |
  |---|---|---|---|---|
  | `ir_drop_pct` | IR drop (worst) | template `{value:.2f} % of VDD` | yes | worst over every cell and both windows |
  | `ir_drop_v` | IR drop (worst) | display `mV`, scale 1e3, unit `V` | no | the worst, in volts |
  | `ir_drop_rise_pct` | IR drop, output rise | template `{value:.2f} %` | yes | worst output-rise window |
  | `ir_drop_fall_pct` | IR drop, output fall | template `{value:.2f} %` | yes | worst output-fall window |
  | `ir_drop_stage` | IR drop worst stage | integer | no | where the worst is |
  | `ir_drop_edge` | IR drop worst edge | text, `rise` or `fall` | no | where the worst is |

  Percent uses the PVT's VDD (`facts.vdd`). The worst row's value cell carries
  one tooltip line per stage (`stage 3: rise 3.10 %, fall 3.42 %`, em dash for a
  missing value).
- **Per-stage values.**
  - `--json` and the solve file: per stage, in route order.
  - The GUI: the IR row's tooltip, one line per stage (`stage 3: rise 3.1 %,
    fall 3.4 %`).

  No new widget.
- **Values with no measurement.** With no probe, or a cell with a missing
  window, the cell drops out of the worst-case value. With no cells measured
  at all, the value shows "—", as missing outputs do today.

### Config (config.py, demo.toml, README)

- **Config table.** The demo config gains an `[measure.ir_drop]` table with
  `window_start_pct = 10.0` and `window_end_pct = 75.0`, plus a comment
  saying it follows pg-grid-netlist-gen. It is not in the GUI, like the rest
  of `[measure]`.
- **README.** It gains an "IR drop" subsection after "Energy" covering:
  - what is measured;
  - the window and its defaults;
  - that the number is the self-drop through `pin_ohms` and not a grid
    analysis;
  - that `pin_ohms = 0` gives 0;
  - that each backend can measure natively or be evaluated by longhaul.

## Calls the builder may make

- Exact measure names under the portability rule.
- Where `MeasDialect` lives (`measure.py` or a new `meas_dialect.py`), and how
  a backend declares native versus evaluated.
- Exact tooltip wording, and the formatting helper for "% (mV)".

## Calls I made (for the user to check)

1. Measuring the restorer, as a route cell on the route rail; the end load
   and fanout are excluded.
2. Measuring in both lumped and active modes, so the number never disappears
   when active mode is on.
3. Making IR measurements optional, so they never fail a probe.
4. Storing volts per stage in the probe and deriving percent from VDD in the
   outputs.
5. Making `[measure.ir_drop]` config-only, not in the GUI, like the rest of
   `[measure]`.
6. Shipping `HspiceDialect` as product code, conformance-tested, while
   Spectre stays on Python evaluation until a real Spectre validates native
   measurement.
7. Refusing an unsupported dialect when the technology loads, not mid-run.
8. Writing two averages per window (one per rail) rather than one average of
   the difference: ngspice can't do the latter, and the two are equal by
   linearity.
