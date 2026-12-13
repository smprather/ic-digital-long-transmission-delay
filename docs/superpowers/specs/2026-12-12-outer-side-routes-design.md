# Outer side routes: an aggressor for the aggressors

## Why

An active side route models the victim between two driven neighbors. Each
neighbor's outer side couples to ground (a quiet wire, Miller factor about 1),
while the victim has a switching neighbor on both sides. An opposite-polarity
neighbor is therefore lighter than the victim and runs ahead of it, and the lead
grows with every stage. The side-route waveform panel (5d0d4c7) measured this on
the demo (Metal4, drive 4, both neighbors opposite):

| route | rise-window lead at B | victim transition |
|---|---|---|
| 5 mm, 14 stages | 1612 ps | 311 ps |
| 20 mm, 54 stages | 5039 ps | 322 ps |

Once a neighbor leads by about a transition it has finished switching before the
victim does: it no longer pushes the victim's edge out, and the coupling reaches B
as a glitch ahead of the edge. Active results with opposite neighbors are
optimistic, increasingly so with length, and route length has no upper limit.
Same-polarity neighbors have the same imbalance the other way round.

## What (the user's decisions)

- Build the topology and let the simulation run; do not model the boundary with
  controlled sources or Miller factors.
- One extra pair of active routes is enough: an **outer route** beyond each
  neighbor whose mode is `same` or `opposite`. `static0` and `shield` sides get
  none.
- An outer route takes on the victim's properties: the victim's stimulus
  (polarity and phase) and the victim's physical placement (stagger 0, so a
  staggered layout alternates victim, neighbor, victim).

## Design

Each outer route is a copy of the victim chain on the common mesh:

- The same cell, `n_stages` repeaters at the victim's repeater positions, the same
  up and down via resistances, and the victim's resolved end (end load, or
  restorer plus fanout, or open), all on the neighbor rail `vddn`. Its first
  repeater is driven by the victim's ideal input source, node `in`.
- It couples laterally to its neighbor at every mesh node, the same way the
  victim couples to the neighbor (half the unscaled per-side coupling at each end
  of each piece). It has no coupling to the victim: the model stays
  nearest-neighbor.
- A neighbor with an outer route no longer gets the `+ couple_half` ground term
  for its outer side, because that side is now the outer route. The outer route
  carries `c_ground + couple_half`: its own far side couples to a quiet wire, as
  the neighbor's did.
- The deck saves two more waveform columns, one per side: the outer route's far
  end (its last mesh node). A side without an outer route saves a constant-zero
  placeholder node, as a shield side does today. The cycle file grows from 7 to
  9 columns.
- Nothing is measured on an outer route. The victim's measures, energy (VSENSE on
  the route rail) and load rail are unchanged in definition.

The GUI's side panel draws each outer route's far end and names its lead over
the victim in the panel title, next to the neighbors' leads. It still reads an
old 7-column cycle file.

## Builder's calls (mine)

- Node and element names: outer wire nodes `{side}xw{j}`, repeater tags
  `{side}x{k}`, stage ends `{side}xp{k}`, end cells `{side}xL` / `{side}xR` /
  `{side}xF`, placeholder `{side}xfar`.
- The neighbor itself keeps its current ending (open far end); only the outer
  route copies the victim's end.
- Active goldens are regenerated; the lumped goldens and run settings must not
  change.

## Not in scope

The calibration feature (next), and any coupling beyond the nearest neighbor.
