# Lump star model for multi-terminal islands

Date: 2026-12-07
Status: proposed

## Intent

`-a lump` currently models only resistor islands with at most two boundary
terminals; islands with three or more are copied through unchanged. Digital
PEX nets routinely have many terminals per net, so most RC survives untouched.
This change makes lump reduce every resistor island to a compact model: the
existing behavior for at most two endpoints, and a fitted star for three or
more.

The target audience is digital CMOS timing (multi-GHz designs on advanced
nodes), but the model is technology-agnostic. The guiding rule is "quick and
dirty reduction I don't have to think about": closed-form fits, no optimizer,
no AC target, no per-design tuning.

## Why a star

A k-terminal resistor network is exactly a k x k conductance matrix, i.e.
k(k-1)/2 pairwise conductances. A star has only k spokes, so it is exact only
for k = 3 (Y-Delta) or rank-1 terminal behavior; otherwise it is a
least-squares approximation. That is the accepted trade: compact, always
reducible, and the residual is reported.

Measured on real extractions (throwaway prototype, relative effective
resistance error):

- SG13 flip-flop `dfrbpq_1` (112 R): exact at k=3, 0.4-6.2% at k=4, 9.4-9.8%
  at k=5-7, 27% at k=22.
- sky130 buffer `isobufsrckapwr_16` (532 R): power-distribution islands at
  k=20-40 fit at 90-226%. Large mesh-like nets are where the star is weak,
  which is why the residual must be visible.

Timing context: with the current all-resistors-removed lump, CLK->Q delay on
the flip-flop moved by less than 1% at 500 MHz, while setup/hold arcs moved by
picoseconds. At 4+ GHz those picoseconds matter, so preserving terminal
resistance is the point of the star.

## Endpoint definition (full lump mode)

An endpoint is any node of a non-RC element:

- subcircuit ports, protected nodes, node 0, and `.global` nodes;
- the intrinsic terminals of every non-RC, non-capacitor element: M, X, D,
  Q, J, V, I, E, F, G, H, B, S, W, T, O, L, and any future type. Intrinsic
  count comes from the element type, never from `Element::nodes`, because the
  parser appends `V(...)` probe references to that vector.

Resistors and numeric capacitors are RC and are not endpoints. A non-numeric
(modeled) capacitor is held in place and its nodes are endpoints.

Nodes referenced only by a `V(...)` probe expression are **not** endpoints in
v1. They stay in the existing "observed" set, so an island whose only special
feature is a probe is contracted or retained exactly as today and the probe
gets its zero-volt source. Making them endpoints would keep every probed
internal resistor, which is a separate decision.

The endpoint rule changes classification, not the two-terminal algorithm. An
island between two device terminals was previously contracted (it had zero
boundaries); it is now a two-endpoint island and becomes one equivalent
resistor. Contracting still applies to islands with at most one endpoint.

Threshold mode (`--short-device-resistors`) keeps its current boundary/active
logic unchanged. This design applies to full lump mode (`threshold = None`).

## Model

For an island with k endpoints:

- k <= 2: existing behavior unchanged (contract, or the two-terminal
  feedthrough with capacitance projection).
- k >= 3: a star with one synthetic center node, one spoke resistor from the
  center to each endpoint, and capacitors on the star nodes.

The center node gets a generated name (`lump_center_NNNN`) reserved
case-insensitively against every node name in the subcircuit.

Hard-safety retention stays as today: an island is retained when it contains
a resistor without a finite positive conductance (modeled, zero, or
negative), when a voltage source spans it, or when a current-probed resistor
is involved (still an error in full lump). Otherwise every k >= 3 island
becomes a star; there is no residual-based fallback in this version.

### DC fit

Eliminate all interior nodes exactly (the existing conductance-elimination
loop) to get the mesh Laplacian `G` on the k endpoints. Compute the effective
resistance matrix from the grounded-Laplacian inverse:

    R_ij = G+_ii + G+_jj - 2 G+_ij

Fit spoke resistances `r_i >= 0` to minimize

    sum over i<j of w_ij (r_i + r_j - R_ij)^2,  w_ij = 1 / R_ij^2

using the normal equations plus a nonnegative active set. Pairs with
`R_ij = 0` are skipped. Spoke conductance is `g_i = 1 / max(r_i, r_floor)`.
This is exact at k = 3.

### Capacitance

v1 keeps the existing projection: every numeric capacitor is projected
through its terminals' harmonic weights and added to the endpoint pairs that
admit nonnegative capacitors. The projection is generalized to any number of
endpoints. The unrepresentable share is counted per star island and reported
as unmatched capacitance.

A centre capacitor fitted to the residual first moment was considered and
deferred. Measurement on the SG13 flip-flop showed the intra-island residual
is a positive-semidefinite block that one rank-1 centre term can only
approximate, sometimes overshooting the diagonal; the reported residual is
the signal for revisiting it. The star's value in v1 is the resistance model.

No new reference to ground is introduced when the subcircuit does not
already use node 0. Caps are never negative.

### Residual reporting

Each star island emits a diagnostic comment with k, the worst relative
effective-resistance error, and unmatched capacitance. Verbose output prints
the same. `--explain` JSON changes are out of scope for this version.

## Non-goals

- Changing threshold mode.
- AC-band or delay-domain fitting, nonlinear optimization.
- Voltage-source supernode merging.
- A mesh fallback or residual-gated fallback (future work, informed by the
  reported residuals).

## Testing

- k = 3 star reproduces the exact effective resistances.
- k = 4 star residual is reported and the fitted spokes match the
  least-squares optimum.
- The two-terminal algorithm is unchanged; its classification under the new
  endpoint rule is covered by a two-device-terminal island and an opaque
  resistor that must be retained.
- Capacitance projects to the endpoints with no node 0 when the subcircuit
  has none, and never produces negative capacitors.
- Center node names never collide with existing nodes (case-insensitive).
- Threshold mode output is unchanged.
- Existing `--jobs` determinism test keeps passing.

## Validation

- `validation/port-response.py` on the SG13 flip-flop and sky130 buffer,
  comparing full, lump and (once implemented) star.
- Single-point lctime characterization of the flip-flop on the star netlist,
  comparing CLK->Q, setup and hold against the golden
  `dfrbpq_1_lpe_typ_1p20V_25C.lib` at min and max load/slew.
- `cargo test`, `cargo fmt --check`, `cargo clippy --all-targets`.
