# Vendored: IHP SG13CMOS5L subset

The smallest part of the IHP Open Source PDK that the packaged demo needs.

- **Upstream:** https://github.com/IHP-GmbH/IHP-Open-PDK, checkout `e73adb40`
  (`Merge pull request #1344 from IHP-GmbH/dev`, 2026-11-10).
- **License:** Apache License 2.0 (see `LICENSE`; Copyright 2025 IHP PDK
  Authors). The individual files keep their own headers where they have them.

| Directory | What | Source |
|---|---|---|
| `liberty/` | The SS 1.08 V 125 C Liberty | `libs.ref/sg13cmos5l_stdcell/lib/` |
| `lef/` | Tech and standard-cell LEF | `libs.ref/sg13cmos5l_stdcell/lef/` |
| `spice/` | Transistor netlists (the catalog's `.subckt` port order) | `libs.ref/sg13cmos5l_stdcell/spice/` |
| `magic/` | Magic tech files, `.magicrc` and the Tcl closure it sources | `libs.tech/magic/` |
| `ngspice/models/` | Compact-model libraries, `.lib` sections | `libs.tech/ngspice/models/` |
| `lpe/` | Full-accuracy extracted cell netlists | generated from the standard-cell GDS by Magic |
| `osdi/` | `psp103.osdi`, `psp103_nqs.osdi` | compiled from `libs.tech/verilog-a/psp103/` |

## Prebuilt cell netlists (`lpe/`)

One file per catalog cell, named `<cell>.spice`, produced from
`libs.ref/sg13cmos5l_stdcell/gds/sg13cmos5l_stdcell.gds` by Magic extraction.
They are the full RC networks, not pre-reduced: the demo lists this directory
under `[spice.lpe] prebuilt`, so extraction is skipped, and reduces each netlist
to one lump at runtime with the vendored reducer in `../bin/`. The GDS itself is
not needed.

longhaul keys every probe on the content hash of each netlist it includes, so
an edited or stale file can never be served as another one's result. To
regenerate, remove `prebuilt` from the config, solve, and copy the cached
`<cell>.spice` files back here.

## OSDI models (`osdi/`)

Compiled from the PDK's PSP103 Verilog-A sources with OpenVAF. The PSP model
was co-developed by NXP Semiconductors, CEA-Leti and Delft University of
Technology; IHP distributes it under Apache-2.0 as part of the PDK. The OSDI
objects are statically linked and need no glibc version.

## Portability

Everything here is text or a data table except the OSDI objects, which are
glibc-agnostic. The vendored reducer binary (in
`vendor/spice-subckt-rc-reduce/bin/`) needs at most glibc 2.28, so the demo runs
on EL8.10 and newer; a test in `tests/test_packaging.py` enforces that floor.
