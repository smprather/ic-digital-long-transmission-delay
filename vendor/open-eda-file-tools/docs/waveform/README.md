# Waveform documentation notes

Reference material for `waveform_tools`, the nutmeg reader. Nothing
from a third-party source is copied into this repository. The table
below records what is referenced rather than included.

## Referenced, not included

| Source | License | Notes |
| --- | --- | --- |
| [ngspice manual](https://ngspice.sourceforge.io/docs/ngspice-manual.pdf) | ngspice license terms | Raw output format as written by ngspice `write`/`wrdata` in ASCII and binary forms; consulted for layout, not copied. |
| `sconvert` man page (SPICE3 utilities) | BSD-style system documentation | Historical ASCII/binary layout summary, including the legacy pure-binary struct format this reader deliberately does not accept. |
| Spice3 / Berkeley SPICE documentation | University of California terms | Origin of the nutmeg plot format (`Title:`, `Plotname:`, `Flags:`, `Variables:`, `Values:`). |

## The format used

The grammar this reader consumes is the modern ngspice raw layout:
an ASCII header (`Title:`, `Date:`, `Plotname:`, `Flags:`,
`No. Variables:`, `No. Points:`, `Variables:`), then either ASCII
`Values:` or a `Binary:` section of little-endian doubles. Real and
complex plots are read, and every plot section in a file is kept in
order. There is no external parser crate for nutmeg; the reader is
`core/src/nutmeg.rs` in this repository, std-only, so offline builds
need nothing new. `Command:` header lines are skipped and never
executed. See [`../waveform.md`](../waveform.md) for the model and
the measurement semantics built on it.
