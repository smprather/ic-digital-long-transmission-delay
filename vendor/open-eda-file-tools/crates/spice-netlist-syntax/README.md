# spice-netlist-syntax

Parser and syntax IR for Berkeley SPICE netlists — the 1970s
circuit-simulation netlist format (HSPICE, ngspice, Spectre-SPICE, and
LTspice dialects). Not the Spice programming language, and not the SPICE
display protocol.

This is the std-only syntax layer extracted from `spice-netlist-ls`
(now in-tree at `spice-netlist-ls/`):
tokenizing, line continuations, comments, dialect detection, and
statement parsing into a small IR (`File`/`Stmt`/`Subckt`/`Instance`/
`Directive`/`Param`). No simulation, expression evaluation, or
formatting lives here.

## Canonical source

`crates/spice-netlist-syntax` in `open-eda-file-tools` is the canonical copy.
Both `core` (root workspace) and `spice-netlist-ls/` (federated standalone
workspace) depend on it by path, so grammar fixes take effect in both consumers
immediately and require no crates.io index or download. The crates.io `0.1.0`
release and the archived `smprather/spice-netlist-syntax` repository are
historical snapshots.

## Use

```toml
[dependencies]
spice-netlist-syntax = { path = "crates/spice-netlist-syntax" }
```

```rust
use spice_netlist_syntax::{detect_dialect, get_dialect, parse_str};

let text = "demo\nR1 a b 1k\n";
let file = parse_str(text, get_dialect(detect_dialect(text)));
```

Consumers: `spice-netlist-ls` (`spice-netlist-ls/`, formatter/linter/LSP) and
`open-eda-file-tools` (structural reader, `core::spice`).

## License

MIT
