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
| [ngspice command switches](https://github.com/imr/ngspice/blob/master/src/main.c) and [manual](https://ngspice.sourceforge.io/docs/ngspice-46-manual.pdf) | upstream project | Short and long options, argument roles. |
| [Synopsys HSPICE Quick Reference K-2015.06](https://www.synopsys.com/content/dam/synopsys/verification/datasheets/hspice_quickref_Jun2015.pdf) and [HSPICE command reference](https://cseweb.ucsd.edu/classes/wi10/cse241a/assign/hspice_cmdref.pdf) | proprietary | HSPICE input, output, HDL and checkpoint switches. |
| [Spectre netlist syntax](https://wyz569.github.io/virtuoso/doc/spectreuser/chap4.html) and [command reference](https://wyz569.github.io/virtuoso/doc/spectreref/spectreref.pdf) | proprietary | Native statements, library selection and command-line forms. |
| [Cadence DSPF guidance](https://community.cadence.com/cadence_blogs_8/b/cic/posts/spectre-tech-tips-using-dspf-post-layout-netlists-in-spectre-circuit-simulator), [vector inputs](https://community.cadence.com/cadence_technology_forums/f/custom-ic-design/38258/var-syntax-in-digital-vector-file) and [parameter limits](https://community.cadence.com/cadence_blogs_8/b/cic/posts/spectre-parameters-check) | Cadence | Roles of external files. |
| [Spectre netlist discussion](https://community.cadence.com/cadence_technology_forums/f/custom-ic-skill/65786/virtuoso-simulation-through-asi-command-is-failing/1407881) and [public invocation](https://community.cadence.com/cadence_technology_forums/f/custom-ic-design/48402/about-user-command-line-options-in-environment-options) | Cadence Community | Native controls, sections, ordered settings and output paths. |

The fingerprint reader draws on [ngspice input paths and code models](https://nmg.gitlab.io/ngspice-manual/print.html)
and [HSPICE search directories](https://dartec.com/MIC4120/SPICE/hspice_sim_analysis.pdf#page=113).
The [SPICE reader guide](../spice.md) lists the supported file roles.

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
parser's statement tree onto the structural model described in
[`../spice.md`](../spice.md). Grammar fixes belong in
`crates/spice-netlist-syntax` and immediately serve both `core` and
`spice-netlist-ls/`. The old crates.io `0.1.0` publication is a historical
snapshot.
