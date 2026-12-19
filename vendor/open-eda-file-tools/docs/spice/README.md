# SPICE documentation notes

Reference material for `spice-tools`, the structural SPICE netlist
reader. Nothing from a third-party source is copied into this
repository; the table below records what is referenced rather than
included.

## Referenced, not included

| Source | License | Notes |
| --- | --- | --- |
| [ngspice](https://ngspice.sourceforge.io) source | Modified BSD | The open-source SPICE dialect this reader most often meets in the wild; consulted for card syntax, not copied. |
| ngspice manual | CC-BY-SA | Dialect and device-card reference; linked, not redistributed. |
| HSPICE / Spectre vendor manuals | proprietary | Dialects are accepted via the shared parser's dialect detectors; vendor text is not reproduced here. |

## The parser used

The grammar this reader consumes is `crates/spice-netlist-syntax`, the
canonical copy maintained in this repository (originally extracted from
`spice-netlist-ls`, MIT, same author; now shared in-tree with
`spice-netlist-ls/`):
tokenizing, continuations, comments, dialect detection, and statement
parsing. Both `core` and `spice-netlist-ls/` depend on it by path, so SPICE
builds need no crates.io index or download, which matters on offline and
semi-online (crates.io-blocked) machines. Every other crate comes from
`vendor/cargo` (root) or `spice-netlist-ls/vendor/cargo` (LS). There is no
SPICE grammar under `core/src` — `core/src/spice.rs` maps the canonical
parser's statement tree onto the placeholder model described in
[`../spice.md`](../spice.md). Grammar fixes belong in
`crates/spice-netlist-syntax` and immediately serve both `core` and
`spice-netlist-ls/`. The old crates.io `0.1.0` publication is a historical
snapshot.
