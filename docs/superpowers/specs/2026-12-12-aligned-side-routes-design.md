# Aligned side routes: an STA-style comparison mode

## Why

With outer routes (158923d) the active deck balances each neighbor's loading, but
buffer chains still drift: an opposite neighbor carries the other edge through
every stage, and buf_4's rise/fall stage-delay mismatch (about 74 ps per stage
lumped, about 100 ps in the active deck on the demo's 5 mm route) moves it more
than a transition away from the victim within a few stages. That is the real
behaviour of a bus whose bits launch together, and it stays the default.

STA with signal integrity assumes the aggressors' edges overlap the victim's at
every stage when their timing windows overlap, so it reports more crosstalk delay
than this simulation. The user wants an option that reproduces that assumption,
so people can see where the difference comes from. It is not physical, and the
GUI says so.

## What (the user's decisions)

- Default unchanged: neighbors and outer routes are launched together at A and the
  simulation decides where the edges meet ("launched").
- New option "aligned": every neighbor and outer-route repeater keeps its own
  cell, so it makes its own rising or falling edge, but its input is driven by a
  copy of the victim's signal at the input of the victim's repeater of the same
  stage, inverted for an opposite neighbor. The launch timing is pinned stage by
  stage; the rise/fall mismatch then costs one stage, not the whole route.
- Rejected: driving gate-less neighbor wires straight from a victim copy. It gives
  every aggressor the victim's mirrored edge, which is wrong whenever rise and fall
  differ.
- Aligned needs phase 0 and stagger 0 on every same/opposite side: a staggered
  repeater sits part-way along the victim's stage and has no victim stage input
  to copy, and a phase would mean a lag at every stage, a different knob.
- The GUI explains the option in a tooltip.

## Design

- `SideRoutes.timing`: `"launched"` (default) or `"aligned"`; TOML `[sides]
  timing = "aligned"`; JSON records without it read `"launched"`.
  `effective()` keeps it only when a side is same/opposite, so it cannot split a
  probe key otherwise.
- Validation (`RouteError`, naming the field): aligned with a nonzero `phase_deg`
  or `stagger` on a same/opposite side.
- Deck, aligned only, for each same/opposite side:
  - Neighbor repeater k (1..N) takes its input from node `{side}a{k}`, driven by
    `E{side}a{k}`: opposite `E{side}a{k} {side}a{k} 0 vddn <victim stage-k input> 1`
    (VDD minus the victim's), same `E{side}a{k} {side}a{k} 0 <victim stage-k input> 0 1`.
    The victim's stage-k input is `in` for k = 1 and the victim's stage end k-1
    otherwise (the node its repeater k reads).
  - No `V{side}src` source; the neighbor's "at A" waveform signal is `v({side}a1)`.
  - Each neighbor stage end that no longer feeds a repeater keeps its via-down
    resistor and ends in `Cpin{side}{k}` = the cell's input pin capacitance, so the
    wire still sees its repeater's pin load. The neighbor's far end stays open.
  - The outer route does the same with the uninverted copy (`{side}xa{k}`,
    `E{side}xa{k}`, `Cpin{side}x{k}`); its end cell is unchanged.
- Launched decks are byte-identical to today's (goldens unchanged).
- GUI: the side-routes dialog gets a "Neighbor timing" choice, "Launched together"
  and "Re-aligned at every stage", with the tooltip below. Choosing re-aligned
  disables (and zeroes) the phase and stagger fields of same/opposite sides.
- Solve, sweep and optimize files read and write `timing` through
  `parse_sides_table` / `to_json`.

Tooltip (exact copy):

> Launched together: every route starts at A at the same time and the simulation
> decides where the edges meet. This is the real answer for a bus whose bits
> launch together.
>
> Re-aligned at every stage: each neighbor repeater is triggered by a copy of the
> victim's signal at the same stage (inverted for opposite polarity), so the
> aggressor edges meet the victim's at every stage, as STA assumes when timing
> windows overlap. Not physical: use it to see why STA reports more crosstalk
> delay than SPICE. Needs phase and stagger at 0.

## Not in scope

A per-stage lag (phase) in aligned mode; sweeping `timing` as a sweep axis; the
simulator timeout (dropped: hauls are simulated as shorter spans).
