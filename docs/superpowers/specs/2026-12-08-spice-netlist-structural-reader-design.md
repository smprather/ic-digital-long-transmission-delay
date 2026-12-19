# Design: SPICE netlist structural reader (placeholder)

## Intent and why

SPICE is the one major EDA text format this repository does not read. There
is no immediate downstream consumer; adding it now is for completeness, so
that a user or agent can inspect a netlist without leaving the toolkit.

SPICE is also the format most likely to be implemented badly several times
over. It has no single BNF grammar, every simulator accepts its own dialect,
and the long tail of vendor cards is not worth re-deriving. This repository
will therefore **not contain a SPICE grammar**. It will be a thin,
read-only consumer of the existing parser in `spice-netlist-ls`, which is
MIT, owned by the same author, and already handles HSPICE, ngspice,
Spectre-SPICE, and LTspice syntax.

The first slice is deliberately a placeholder: enough structure to answer
"what subcircuits and instances are in this file?" and no more.

## Goals

1. Parse one plain or gzipped SPICE-family file into a small structural
   model: title, dialect, subcircuits (ports and default parameters),
   top-level instances, and other directives.
2. Reuse the existing syntax layer. No new tokenizer, continuation rule,
   dialect detector, or device grammar in this repository.
3. Expose the model through `spice_tools` (Python), `spice-tools` (CLI), and
   `open_eda_file_tools_core::spice` (plain Rust).
4. Keep the model close to the shared parser's own IR. This is a view, not
   an interpretation layer.
5. Document the exact coverage and the deliberately deferred features.

## Non-goals (phase 1)

- No simulation, numerical analysis, or device-model semantics.
- No parameter expression evaluation; values stay as written.
- No `.include`/`.lib` following.
- No `X`-instance resolution, port/arity checking, or hierarchy.
- No net connectivity, terminal roles, or transistor counts.
- No linting, formatting, or source rewriting.
- No `.if` evaluation, `.scs` section routing, or native Spectre language.
- No numeric suffix parsing; a value is the token the file contains.
- No typed `.model` or `.include` records. They remain directives; a caller
  that needs them can filter by name.

## Anti-goals (failure modes)

- A second SPICE grammar in this repository.
- Pulling the formatter, linter, or language-server dependency tree into
  `open-eda-file-tools-core`.
- Dropping a card the reader does not recognize. Every logical line becomes
  a statement or is deliberately skipped as a control/protected block.
- Building hierarchy, connectivity, or an expression evaluator before a
  consumer exists.
- Re-emitting a netlist from the parsed model.

## Constraints

- The repository is MIT; `spice-netlist-ls` is MIT, so reuse is
  license-compatible.
- `core` stays a plain-Rust rlib with its small dependency list. The shared
  syntax crate must be std-only and must not bring in `clap`, `lsp-types`,
  `lsp-server`, `toml`, `globset`, or `serde_json`.
- Text inputs use `core::input::open`, so plain/gzip detection and the
  process-wide stream opener match the other readers.
- Parser logic lives outside the bindings. The pyo3 layer only converts and
  exposes the core model.
- The docs-sync mandate applies: `docs/ai-api.md`, `docs/cli.md`,
  `docs/spice.md`, `README.md`, `CLAUDE.md`, and the package docstring ship
  with the code.
- Tests use small inline netlists written to `tmp_path`; no design files are
  committed.

## Approaches considered

1. **Write a structural parser in `core`.** Full control, but duplicates a
   tested parser and is exactly the repeated work this change is meant to
   avoid. Rejected.
2. **Depend on the whole `spice-netlist-ls` crate.** Fastest to wire up, but
   the crate carries the formatter, linter, and LSP dependencies. `core`
   would compile `clap`, `lsp-types`, `toml`, and friends for a parser.
   Rejected.
3. **Copy the syntax modules into this repository.** Standalone, but creates
   two grammars that will drift. Rejected; it is the duplication the user
   explicitly wants to avoid.
4. **Extract a std-only `spice-netlist-syntax` crate from
   `spice-netlist-ls`, use it from both projects.** One grammar, no LSP
   dependencies in `core`, and the formatter/linter keep their behavior.
   Chosen.

## Decided how

### Shared syntax crate

`spice-netlist-ls` is split into two crates:

- `spice-netlist-syntax` (new, std-only): `ir`, `parser`, `dialect`,
  `detect`, `segments`, and the pure include-path scanner.
- `spice-netlist-ls` (existing): keeps the formatter, linter, config, LSP
  binary, and re-exports the syntax items under their old paths so its tests
  and public API stay green.

The extraction is mechanical and must keep `parse_str` output
byte-identical for the formatter. One additive IR field is required:
`Instance.positional`, the complete ordered token list after the instance
name and before `name=value` parameters. The existing `nodes` /
`model_or_value` split uses `element_node_count`, which truncates a
five-terminal MOS to four nodes and turns its model into a parameter;
`positional` keeps the full card without changing the formatter's fields.
`parse_str_spanned` supplies the line spans the CLI needs.

The shared crate is published to crates.io, or vendored from a pinned git
revision if publishing is not desired. Publishing is preferred because
`core` already builds from the vendored crates.io mirror.

If the extraction is blocked, SPICE support waits. We do not ship a copy of
the parser; that is the one decision this design is not willing to trade.

### Package and CLI

- Python package: `spice_tools`.
- CLI: `spice-tools`.
- Rust module: `open_eda_file_tools_core::spice`.
- pyo3 shell: `src/spice.rs`.
- Version: the existing CalVer `version.py` pattern.

### Parsing and title handling

`spice_tools.parse(path, dialect="auto")` reads a plain or gzipped file,
detects the dialect with the shared crate, and parses it. `dialect` accepts
`"auto"`, `"hspice"`, `"ngspice"`, `"spectre"`, and `"ltspice"`.

SPICE treats the first line as a title. The shared `File<Stmt>` has no
title field and `parse_str` does not skip line 1; the formatter treats the
first line as code. The wrapper therefore owns the title rule. It parses
the whole text first and then consumes the first content statement as the
title, which keeps every line span in its original coordinates:

- If the first content statement starts with `.`, `*`, `//`, `+`, or
  `simulator lang=`, it is not a title.
- Otherwise that statement is the title and is removed from the model.
- Blank lines and comments before the first statement are skipped for the
  title decision and stay comments.

This means a flat deck whose first line is `R1 a b 1k` is read as a title,
which is what a simulator does. A CDL file starting with `.SUBCKT` has no
title. The behavior is documented because it surprises readers who expect
every first line to be code.

`.control`/`.endc` interiors are simulator command language, not netlist
cards. They are skipped. `.protect`/`.unprotect` interiors are skipped for
the same reason. `.end` stops the file; content after it is ignored.

No other interpretation is added. `.model`, `.include`, `.lib`, `.param`,
`.global`, and unknown dot-cards are all `Directive` records with their
name, arguments, and `name=value` parameters. The caller can filter them.

### Model

The core model mirrors the shared IR:

- `SpiceFile`: `title`, `dialect`, `subckts`, top-level `instances`, and
  top-level `directives`.
- `Subckt`: `name`, `ports`, `params` (defaults), `statements`,
  `instances`, `directives`, `ends_name`, `line`.
- `Instance`: `name`, `kind` (uppercase letter), `positional`, `nodes`,
  `model_or_value`, `params`, `line`.
- `Directive`: `name` (without the dot), `args`, `params`, `line`.
- `Param`: `name`, `value` (raw).

`SpiceFile.instances()` and `SpiceFile.directives()` are **top-level
only**. A `.model` or `.param` inside a `.subckt` is reached through
`subckt.directives()` (or `subckt.statements()` for source order); it is
not flattened into the file-level list, so it always has a visible owner.
`summary` counts top-level directives only and reports body directive
counts per subcircuit.

The shared parser's statement variants map as follows: `Blank` and
`Comment` are not records (comments are not structural, and blank lines are
not statements); `Subckt`, `Instance`, and `Directive` become the three
record types; `Verbatim` is produced only by the formatter's rewrite pass
and never by `parse_str`. Every non-blank, non-comment logical line is
therefore one of the three records or is deliberately skipped as a control
or protected block.

`Subckt` bodies may contain nested `Directive` and `Instance` statements.
The shared parser already folds nested `.subckt` bodies; this placeholder
does not flatten or resolve them.

Lookups are case-insensitive and preserve the original spelling.
`spice_file.subckt("inv")` returns the last declaration when a name is
duplicated and raises `KeyError` when it is absent. There is no duplicate
diagnostic in this slice; the list keeps every declaration.

### Python API

```python
import spice_tools

netlist = spice_tools.parse("cells.cdl")        # or .cdl.gz
netlist = spice_tools.parse("design.sp", dialect="ngspice")

netlist.title                 # str | None
netlist.dialect               # "hspice" | "ngspice" | "spectre" | "ltspice"
netlist.subckts()             # list[Subckt], file order, duplicates kept
netlist.subckt("inv")         # case-insensitive; last declaration wins
netlist.instances()           # top-level instances only
netlist.directives()          # every other dot-card
```

`Subckt` exposes `name`, `ports`, `params`, `statements()`, `instances()`,
`directives()`, `ends_name`, and `line`. `statements()` merges the two
lists in line order; `ends_name` is set only when `.ends <name>` disagrees
with the declared name. `Instance` exposes `name`, `kind`,
`positional`, `nodes`, `model_or_value`, `params`, and `line`. `Directive`
exposes `name`, `args`, `params`, and `line`. `Param` exposes `name` and
`value`. All values are strings.

### CLI

```
spice-tools summary FILE
spice-tools subckts FILE [--output PATH]
spice-tools instances FILE [--subckt NAME] [--output PATH]
```

`summary` prints the dialect, title, subcircuit count, top-level instance
count, and directive count. `subckts` prints name, ports, params, instance
count, directive count, and line. `instances` prints subckt, name, type, nodes,
model/value, params, and line. Output is TSV, matching the PEX CLI;
`--output` writes a file instead of stdout. `--dialect` is accepted on every
command.

### Testing

- Inline fixtures in `tests/test_spice.py`: title/no-title, comments and
  continuations, `.subckt` ports and defaults, common device letters,
  `.model`/`.param`/`.include`/`.global` as directives, unknown cards,
  duplicate and unterminated subcircuits, `.control`/`.protect` skipping,
  `.end` stopping, gzip, and case-insensitive lookup.
- A test asserts that every non-comment, non-blank logical line appears
  exactly once in the statement tree, or is the consumed title line, or was
  deliberately skipped as a control/protected block.
- CLI tests cover the three commands and `--output`.
- A Rust integration test parses a small file through the plain-Rust API.

### Documentation

- `docs/spice.md`: supported syntax, dialect notes, placeholder limits, and
  examples.
- `docs/spice/README.md`: reference sources (ngspice Modified BSD license,
  manuals) and what is deliberately not copied.
- `docs/ai-api.md`: decision-table row and the exact `spice_tools` API.
- `docs/cli.md`: `spice-tools` commands and columns.
- `README.md`: SPICE in the tool table and tour.
- `CLAUDE.md`: architecture, the "no grammar here" rule, and key behaviors.
- `spice_tools/__init__.py` docstring and `py.typed`.

### What comes later, only when a consumer exists

Hierarchy resolution, net connectivity, include following, and expression
evaluation are natural next steps, but none is scheduled. Each would build
on the shared parser rather than add grammar here. The placeholder should
stay small until a real user asks for one of them.

## What is left to the builder

- Exact module split inside `core/src/spice/`, type names, and whether
  `parse_text` is exposed alongside `parse`.
- The exact CLI column layout and diagnostic-free error messages.
- Whether the shared crate is published or vendored from a pinned revision.
- How the shared parser's line spans are attached to the model records.

## Open dependency

Phase 1 depends on the `spice-netlist-syntax` extraction in
`spice-netlist-ls`. If that extraction is not done, this work waits; the
repository does not gain a second SPICE parser as a fallback.
