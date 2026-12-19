# SPICE Tools (`spice_tools` / `spice-tools`)

`spice_tools` reads one plain or gzipped SPICE-family netlist
(`.sp`, `.cdl`, `.net`, `.cir`, `.dspf`, `.scs`) into a small structural model:
title, dialect, subcircuits with ports and default parameters, top-level
instances, and directives. It accepts both SPICE dot-card subcircuits
(`.subckt` / `.ends`) and Spectre keyword subcircuits (`[inline] subckt` /
`ends`). This is a deliberately small placeholder slice — enough to answer
"what subcircuits and instances are in this file?" and no more.

Tokenizing, continuations, comments, and dialect detection live in the
canonical `spice-netlist-syntax` crate at `crates/spice-netlist-syntax`
(shared with the in-tree `spice-netlist-ls/` formatter, linter, and language
server — same author, MIT). Both `core` and `spice-netlist-ls/` depend on it
by path, not from crates.io, so SPICE builds need no registry index. Every
other crate comes from `vendor/cargo` (root) or `spice-netlist-ls/vendor/cargo`
(LS). `core/src/spice.rs` only maps the parser's statement tree onto owned
records, and the pyo3 layer in `src/spice.rs` only exposes that model.

## Python API

```python
import spice_tools

netlist = spice_tools.parse("cells.cdl")          # or .cdl.gz
netlist = spice_tools.parse("design.sp", dialect="ngspice")

netlist.title               # str | None
netlist.dialect             # "hspice" | "ngspice" | "spectre" | "ltspice"
netlist.digest              # blake3:<hex> of the original file bytes
netlist.source              # complete decoded text, preserving line endings
netlist.subckts()           # list[Subckt], file order, duplicates kept
netlist.subckt("inv")       # ASCII case-insensitive; last wins; KeyError if absent
netlist.instances()         # top-level instances only
netlist.directives()        # every other top-level dot-card
```

`Subckt` exposes `name`, `ports`, `params`, `ends_name`, and `line`, plus
`instances()`, `directives()`, and `statements()` (the two merged in line
order). `Instance` exposes `name`, `kind` (the uppercased first letter),
`positional`, `nodes`, `model_or_value`, `params`, and `line`.
`Directive` exposes `name` (without the dot), `args`, `params`, and
`line`. `Param` exposes `name` and `value`. All values are strings
exactly as written; nothing is evaluated.

`Subckt`, `Instance`, and `Directive` expose `line`, `end_line`, and `source`.
Both line numbers are 1-based and inclusive, and `source` is exactly
`"".join(netlist.source.splitlines(keepends=True)[record.line - 1:record.end_line])`
for each record. A subcircuit includes its `.ends` card or extends through
EOF. `Subckt.ends_line` gives the 1-based first line of its closing `.ends`
card and is `None` for a block that reaches EOF without that card.
Continuations, whitespace, comments inside a block, and missing final
newlines are preserved. The reader decodes UTF-8 first and falls back to
Latin-1 for the entire file. DSPF `*|` cards are retained as source comments.
The digest includes the compressed bytes for gzip input.

The plain-Rust API is `open_eda_file_tools_core::spice` with
`parse(path, dialect)` and `parse_text(text, dialect)`.

## Title rule

SPICE treats the first line as a title, and so does this reader. The
first content statement is consumed as the title unless its first
physical line starts with `.`, `*`, `//`, `+`, `simulator lang=`,
`subckt`, `inline subckt`, or `parameters`.
Blank lines and comments before it are skipped for the decision and stay
comments. A continuation (`+` line) of the title stays with the title.

So a CDL file starting with `.SUBCKT` (or a Spectre file starting with
`subckt`/`inline subckt`) has no title, and a flat deck whose first line
is `R1 a b 1k` reads that card as its title — which is what a simulator
does. This surprises readers who expect every first
line to be code, so it is called out here rather than hidden.

`//` comment lines and orphan `+` continuations produce no records in
any dialect, and a `simulator lang=` header line (either spacing) is
likewise not an instance.

## Spectre subcircuits, continuations, and mixed sections

Spectre-syntax definitions are recognized directly, with or without a
`simulator lang=spectre` header:

```spectre
subckt INV (A Y VDD VSS) w=1u
  parameters w=1u l=0.1u
  M1 (Y A VSS VSS) nch w=1u
ends INV
```

- `[inline] subckt NAME` opens a subcircuit and `ends [NAME]` closes it.
  A mismatching `ends NAME` is reported through `ends_name` exactly like a
  mismatching `.ends NAME`. Parenthesized port lists are stripped of their
  `(` / `)` tokens; header `name=value` tokens are parameters, not ports.
- `parameters name=value ...` inside a subcircuit body appends its values to
  `Subckt.params` in source order (the same list as `.subckt` header
  defaults) and does not produce an instance or directive record.
- A line ending in `\` continues onto the next physical line; leading `+`
  continuations keep working in every dialect. Inline comments (`//` under
  Spectre, plus the dialect's own marker) are stripped from each physical
  line **before** continuations are joined, so a comment on the first line
  cannot swallow tokens from a continued line.
- `simulator lang=spice` and `simulator lang=spectre` switch the dialect per
  section, so a `.scs`/`.sp` file can mix dot-card and Spectre subcircuit
  syntax mid-file. The `--dialect` option selects the fallback dialect for
  the implicit pre-switch section only; `simulator lang=` header lines are
  not records.

## Directives and ownership

`.model`, `.include`, `.lib`, `.param`, `.global`, and unknown dot-cards
are all generic `Directive` records (`name`, `args`, `name=value`
params); filter by `name` for the ones you need. There are no typed
`.model`/`.include` records in this slice.

`SpiceFile.instances()` and `SpiceFile.directives()` are top-level only.
A `.model` or `.param` inside a `.subckt` is reached through
`subckt.directives()` (or `subckt.statements()` for source order); it is
not flattened into the file-level list, so every record has a visible
owner.

`name=value` tokens are split into `Param(name, value)` at the first
`=`, and the spaced spellings (`w = 1u`, `w= 1u`, `w =1u`) merge the same
way. Tokens the parser leaves valueless (flags) appear with an empty
`value`.

## Control blocks, protected blocks, and `.end`

- `.control` … `.endc` interiors are simulator command language, not
  netlist cards. They are skipped; the boundary cards are kept as
  directives. A `.control`/`.protect` block with no closing card is an
  error rather than a silent truncation; if the closer appears inside
  an unterminated `.subckt` in the block, parsing recovers after it.
- `.protect` … `.unprotect` interiors are skipped the same way.
- A top-level `.end` is kept as a directive and stops the file; content
  after it remains available through `SpiceFile.source`.

Nested `.subckt` inside a `.subckt` body is an error naming the nested
subcircuit and its line. A duplicated subcircuit name is not diagnosed:
every declaration is kept in `subckts()`, and `subckt(name)` returns the
last one.

## The five-terminal caveat

`Instance.nodes` / `model_or_value` follow the shared parser's
formatter-oriented per-element heuristic, which truncates a
five-terminal MOS to four nodes and calls the fifth token its model.
`Instance.positional` keeps the full card — every token after the
instance name and before the first `name=value` parameter — so prefer
`positional` when the whole card matters:

```python
device.positional    # ["d", "g", "s", "b", "t", "nch"]
device.nodes         # ["d", "g", "s", "b"]
device.model_or_value  # "t" (the fifth node, per the heuristic)
device.params        # [("nch", ""), ("w", "1u")] — real model left valueless
```

Spectre parenthesized node lists (`M1 (d g s b) nch`) are cleaned:
the listing parens are stripped from `nodes` and `positional`.

## CLI

```
spice-tools summary FILE
spice-tools subckts FILE [--output PATH]
spice-tools instances FILE [--subckt NAME] [--output PATH]
```

Every command accepts `--dialect auto|hspice|ngspice|spectre|ltspice`
(aliases `hsp`/`ng`/`lt`/`specter`, any casing, on every surface)
(default `auto`, detected). `subckts`/`instances` print TSV and accept
`--output`; within a TSV column, ports/nodes/params are comma-joined.

## Errors

An unreadable file raises `OSError`. An unknown dialect name, nested
`.subckt`, empty `.subckt` name, or unterminated `.control`/`.protect` block
raises `ValueError`.
`SpiceFile.subckt(name)` raises `KeyError` when absent. The CLI turns
these into a one-line `Error:` message with exit code 1.

## Explicit non-goals (placeholder scope)

No simulation or device-model semantics, no parameter expression
evaluation, no `.include`/`.lib` following, no `X`-instance resolution
or port/arity checking, no hierarchy, no net connectivity or terminal
roles, no linting/formatting/source rewriting, no `.if` evaluation, and
no numeric suffix parsing (a value is the token the file contains).
Spectre support covers keyword subcircuits, backslash continuations,
`//` comments, and `parameters` lines; other Spectre-specific statements
remain ordinary instance/directive records. Hierarchy,
connectivity, include following, and expression evaluation are natural
later steps, added only when a consumer exists — each building on the
shared parser rather than adding grammar here.

Reference sources and licensing notes are in
[`docs/spice/README.md`](spice/README.md).
