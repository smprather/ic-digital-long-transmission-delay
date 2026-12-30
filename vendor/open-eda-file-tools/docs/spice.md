# SPICE Tools (`spice_tools` / `spice-tools`)

`spice_tools` reads one plain or gzipped SPICE-family netlist
(`.sp`, `.cdl`, `.net`, `.cir`, `.dspf`, `.scs`) into a small structural model:
title, dialect, subcircuits with ports and default parameters, top-level
instances, and directives. It accepts both SPICE dot-card subcircuits
(`.subckt` / `.ends`) and Spectre keyword subcircuits (`[inline] subckt` /
`ends`). It also reads native Spectre devices, controls, analyses,
library sections and direct file references.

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
netlist.directives()        # top-level dot-cards and native controls
netlist.references()        # direct inputs and search directories, in line order
netlist.highlight_tokens()  # sorted, non-overlapping HighlightToken(start, end, kind)
spice_tools.highlight_tokens(text, dialect="auto")  # highlight arbitrary SPICE/Spectre text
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

Native Spectre accepts code on line one. SPICE uses the following title rule. The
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

## Native Spectre netlists

Auto mode uses Spectre for `.scs` and `.scs.gz` files. A first-line device is
code. An explicit dialect selects the initial language. The `simulator lang=`
headers switch the grammar within a file.

```spectre
include "process models.scs" section=tt
global 0 vdd
parameters bias=1.2
Drive (in 0) vsource type=pwl file="pulse.pwl"
stage (in out vdd 0) buffer
RunFast tran stop=20n
save out
```

The example has two instances. Spectre uses the last positional field as
the master regardless of the instance name. `stage` has four nodes and master
`buffer`. The analysis appears as a directive with `name="tran"` and
`label="RunFast"`. Unlabeled statements have `label=None`. Quoted paths,
bracketed vectors and parenthesized expressions stay intact.

The reader recognizes library and section boundaries, model and parameter
declarations, globals, saves, common named analyses and options, and
statistical and conditional block markers. Block contents stay in source
order in the current file or subcircuit. The reader collects both sides of
conditions. Unrecognized native statements fall back to instance syntax.

### Direct file references

`netlist.references()` returns `FileReference(line, kind, path, section)`
records, including subcircuit bodies. The line is 1-based. Paths lose one
pair of surrounding quotes, with variables and relative components preserved.
The example above yields `process models.scs` with section `tt`, then
`pulse.pwl` as a leaf. Classification follows the referring statement.

| Kind | Recognized sources |
| --- | --- |
| `netlist` | Spectre `include` with optional section, SPICE `.include`, `.inc` and external `.lib FILE CORNER` |
| `leaf` | Spectre `vec_include`, `dspf_include`, `file` on vsource/isource/nport, `readic` and `readns` on tran/dc/options, HSPICE `.vec`, and ngspice `pre_osdi` (in `.control` blocks), `filesource`, `d_source` and `d_state` inputs |
| `verilog` | Spectre `ahdl_include` and `vlog_include`, HSPICE `.hdl`. These inputs can have preprocessor includes. |
| `search` | HSPICE `.option search=...` directories |

Each call inspects one parsed file. The section on an include records the
requested corner. References from all sections in a library file are visible.
Use `fingerprint_manifest` to expand these dependencies recursively.

### Syntax-highlighting token spans

`spice_tools.highlight_tokens(text, dialect="auto")` and
`netlist.highlight_tokens()` return sorted, non-overlapping
`HighlightToken(start, end, kind)` spans using 0-based Python character offsets
into the decoded string (`text[tok.start:tok.end]`). Classification comes from
the shared `crates/spice-netlist-syntax` crate (the same dialect- and
arity-aware token model used by `spice-netlist-ls`'s LSP semantic tokens),
leaving color palettes and HTML/ANSI/TUI rendering to the caller.

`kind` is one of `"variable"` (nets/ports), `"type"` (subckt/model names,
unquoted args), `"function"` (instance names, named Spectre labels),
`"keyword"` (directives, Spectre keywords, `.control` verbs/`endc`),
`"property"` (parameter keys), `"string"` (quoted paths/strings, `{expr}`),
`"number"` (numeric/suffixed values), `"comment"`, or `"operator"` (`=`, `(`,
`)`, `+`, `\`).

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

- `.control` … `.endc` (or bare `endc`) interiors are simulator command language, not
  netlist cards. They are skipped; the boundary cards are kept as
  directives, while ngspice `pre_osdi` loads inside `.control` are collected
  as `leaf` references. A `.control`/`.protect` block with no closing card is an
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

## Simulator command lines

```python
from spice_tools import parse_command

run = parse_command(["spectre", "-I", "my models", "top.scs", "+mt=8", "+log", "run.log"])
run.profile       # "spectre-1"
run.netlists      # ("top.scs",)
run.arguments     # ordered Argument(option, value, role) records
```

Use a token sequence for exact argument boundaries. A string uses POSIX
quoting. With `simulator="hspice"` pass only arguments after the executable.
The parser retains the original tokens, including repeated options, and
never executes the command. Profile IDs track revisions of the parser tables.
They cover a subset of the documented switches.

| Profile | Selected options and roles |
| --- | --- |
| ngspice-1 | Positional decks, `-c` circuit, `-D` define, `-o` and `-r` outputs, short clusters and long spellings |
| hspice-1 | `-i` deck, `-o` output, `-hdl` HDL, `-hdlpath` search directory, `-restore` checkpoint |
| spectre-1 | `-I` search directory, `-D` define, `+pre_config` and `+config` decks, `+param` limits file, `+log` and `-raw` outputs |

Unknown flags and scalar settings get the `unknown` role. An unknown
option with a path-like operand raises `UnknownFileOption` with the option
and value. The heuristic recognizes separators, extensions, environment
prefixes and file-like option names. A lone deck-shaped positional argument
after a new switch is treated as the deck. Use `--` to force positional inputs.
An extensionless filename can be indistinguishable from a scalar.

## Fingerprinting a run

```python
from spice_tools import fingerprint, fingerprint_manifest

key = fingerprint("top.scs", command=["spectre", "top.scs", "+mt=8"])
fast = fingerprint("top.scs", mode="metadata", cache="models.sqlite")
report = fingerprint_manifest("top.scs", mode="metadata", cache="models.sqlite")
assert fast == report["fingerprint"]
for item in report["files"]:
    print(item["path"], item["size"], item["mtime_ns"])
```

`fingerprint` returns one `blake3:` key with 64 lowercase hex digits.
`fingerprint_manifest` adds an ordered reference graph, file identities,
search paths and settings. For example, find a changed stimulus in `files`.
Follow its `references` entries back through each parent and source line to
the top deck. `SpiceFile.digest` continues to identify the source file alone.

| Mode | Input identity | Repeat calls |
| --- | --- | --- |
| `checksum` (default) | BLAKE3 of each input's stored bytes, including compressed bytes for gzip | Reads every file. An optional cache can skip parsing after verifying the digest. |
| `metadata` | Size in bytes and modification time in nanoseconds | Checks file metadata. Reuses the references for unchanged decks. Data leaves only need a stat. |

Use `checksum` when same-size edits with restored timestamps must change the
key. Metadata mode can miss those edits. The first pass uses the shared Rust
grammar to discover dependencies, skipping ordinary device cards before
tokenizing. Both modes cache scans in process. Use `cache=` for a persistent
SQLite cache across CLI invocations. It stores unresolved statements, including
paths and section selectors. Each walk repeats filename lookup to catch
new files earlier on the search path.

### Resolution and run identity

- The top deck and command arguments resolve against `cwd`, which defaults
  to the current directory. Relative references try the referring file's
  logical parent directory (keeping a symlink's parent directory for relative
  lookup while using the resolved target path for content identity and
  deduplication), ordered search directories, then `cwd`. Supply search directories
  with `search_paths=` or `-I`. The walker also recognizes simulator search
  flags, HSPICE `.option search` and ngspice `NGSPICE_INPUT_DIR`.
- Native Spectre `include ... section=tt` and SPICE `.lib FILE TT` select
  the matching section and shared statements. Only those statements contribute
  child references. Each reached file contributes its full identity, including
  unselected library text. Repeated includes and cycles retain their edges.
  A file, reader kind and section combination is expanded once.
- Vector, waveform and other data inputs are leaves. HDL follows literal
  Verilog preprocessor includes, skipping comments and strings. Missing files,
  unresolved HDL include macros, missing sections and unset variables used
  in paths raise `FingerprintError` with source context.
- Paths accept `$NAME`, `${NAME}`, `$(NAME)` and `~/`. An explicit `env=`
  mapping replaces the process environment. Referenced variables contribute
  automatically. Use `env_vars=["CORNER"]` to include additional settings.
  Unset and empty values have distinct keys. The JSON shows hashes for tracked
  values and command arguments. Resolved paths remain visible.
- The key includes schema, mode, absolute canonical paths, ordered edges,
  sections, dialect, profile revision, search directories and ordered command
  tokens, including unknown scalar switches. A command pins the simulator
  dialect and working directory. `simulator_version=` adds a specific build
  identifier. Command input files enter the graph. Output contents are ignored.
  The parser never runs the simulator.
- Pass `path_aliases={prefix: token}` (or repeatable `--path-alias PREFIX=TOKEN`
  on the CLI) to rewrite directory or file prefixes—longest prefix first—to
  logical tokens across `files`, `references`, `search_paths`,
  `working_directory`, tracked `environment` values, and command tokens before
  hashing, so callers can reuse the top-level `fingerprint` digest as a
  portable cross-run cache key.

This is static discovery. It conservatively scans both sides of unevaluated
conditions. Computed filenames, implicit startup scripts, runtime script I/O
and vendor-specific switches outside the documented profiles can require
additional inputs. Use the manifest to check coverage on a new setup.

## CLI

```
spice-tools command -- spectre top.scs +mt=8 -raw run.raw
spice-tools references FILE
spice-tools fingerprint top.scs --mode metadata --cache stack.sqlite
spice-tools fingerprint top.scs --command "spectre top.scs +mt=8" --env CORNER --manifest
spice-tools fingerprint top.cir --path-alias /path/to/run=<run> --path-alias /path/to/pdk=<pdk>
spice-tools summary FILE
spice-tools subckts FILE [--output PATH]
spice-tools instances FILE [--subckt NAME] [--output PATH]
```

File commands accept `--dialect auto|hspice|ngspice|spectre|ltspice`
(aliases `hsp`/`ng`/`lt`/`specter`, any casing, on every surface)
(default `auto`, detected). `subckts`/`instances` print TSV and accept
`--output`; within a TSV column, ports/nodes/params are comma-joined.

## Errors

An unreadable file raises `OSError`. An unknown dialect name, nested
`.subckt`, empty `.subckt` name, or unterminated `.control`/`.protect` block
raises `ValueError`.
`SpiceFile.subckt(name)` raises `KeyError` when absent. The CLI turns
these into a one-line `Error:` message with exit code 1.

## Scope

No simulation or device-model semantics, no parameter expression
evaluation, no `X`-instance resolution
or port/arity checking, no hierarchy, no net connectivity or terminal
roles, no linting/formatting/source rewriting, no `.if` evaluation, and
no numeric suffix parsing (a value is the token the file contains).
Reference sources and licensing notes are in
[`docs/spice/README.md`](spice/README.md).
