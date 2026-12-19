# SPICE Netlist Placeholder Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add a deliberately small, read-only SPICE netlist reader that reuses the existing `spice-netlist-ls` parser instead of introducing a second grammar.

**Architecture:** Extract a std-only `spice-netlist-syntax` crate from `spice-netlist-ls`, add the full positional token list to its `Instance` IR, then build a thin `core::spice` model and `spice_tools` wrapper in this repository. The model exposes title, dialect, subcircuits/ports/params, top-level instances, and directives; it does not resolve hierarchy, follow includes, evaluate expressions, or build connectivity.

**Tech Stack:** Rust 2024, pyo3 0.28, maturin, Python 3.14, click/rich-click.

**Spec:** `docs/superpowers/specs/2026-12-08-spice-netlist-structural-reader-design.md`

## Global Constraints

- `core` stays a plain-Rust rlib with no pyo3, Arrow, or Parquet. Its dependency list stays minimal; the shared syntax crate must be std-only.
- **No SPICE grammar in this repository.** Tokenizing, continuations, comments, dialect detection, and statement parsing live in `spice-netlist-syntax`.
- Text inputs are opened with `core::input::open`; gzip is detected from file contents, not the extension.
- The pyo3 layer only converts and exposes core types. No parsing logic in `src/`.
- Python 3.14, Rust edition 2024, spaces only (no tabs), CalVer comes from installed metadata.
- Tests use inline netlists written to `tmp_path`; no netlist fixtures are committed.
- Documentation ships in the same change: `docs/spice.md`, `docs/ai-api.md`, `docs/cli.md`, `README.md`, `CLAUDE.md`, and package docstrings.
- Every task commits and pushes before the next task starts. The upstream tasks commit to `spice-netlist-ls`; this repository's tasks commit to `main`.

## Review Focus

- **First-line title vs code.** A CDL file starts with `.SUBCKT`; a flat deck starts with a title; a line starting with `R1` is a title, as a simulator treats it. Tested in Task 3 and Task 4.
- **Continuation-line span accounting.** A title or statement split across `+` lines must keep original line numbers and must not lose its continuation. Tested in Task 3 and Task 4.
- **`.control` / `.protect` interiors.** Simulator commands and encrypted bodies must never appear as instances or directives. Tested in Task 3 and Task 4.
- **Nested `.model` / `.param` ownership.** A directive inside a `.subckt` must be reachable from that subckt, not flattened into the file list. Tested in Task 3 and Task 4.
- **Five-terminal MOS positional loss.** The shared `nodes` heuristic truncates `M` to four nodes; `Instance.positional` must retain all tokens. Tested in Task 2, Task 3, and Task 4.

---

### Task 1: Extract the shared syntax crate

**Repository:** a checkout of `https://github.com/smprather/spice-netlist-ls.git` (MIT, same owner). Clone it to `/tmp/opencode/spice-netlist-ls` if it is not already available.

**Files:**
- Create: `syntax/Cargo.toml`
- Create: `syntax/src/lib.rs`
- Move: `src/ir.rs`, `src/parser.rs`, `src/dialect.rs`, `src/detect.rs`, `src/segments.rs` → `syntax/src/`
- Modify: `Cargo.toml`, `src/lib.rs`

**Interfaces:**
- Consumes: nothing.
- Produces: crate `spice-netlist-syntax` with the modules `ir`, `parser`, `dialect`, `detect`, `segments` and the public items `File`, `Stmt`, `Subckt`, `Instance`, `Directive`, `Param`, `Dialect`, `DialectKind`, `get_dialect`, `detect_dialect`, `score_dialect`, `DialectScores`, `parse_str`, `parse_str_spanned`.

- [ ] **Step 1: Clone and establish a green baseline**

```bash
if [ ! -d /tmp/opencode/spice-netlist-ls ]; then
  git clone https://github.com/smprather/spice-netlist-ls.git /tmp/opencode/spice-netlist-ls
fi
cd /tmp/opencode/spice-netlist-ls
cargo test --workspace
```

Expected: all upstream tests pass before any change.

- [ ] **Step 2: Create the syntax crate and move the modules**

```bash
mkdir -p syntax/src
git mv src/ir.rs src/parser.rs src/dialect.rs src/detect.rs src/segments.rs syntax/src/
```

Create `syntax/Cargo.toml`:

```toml
[package]
name = "spice-netlist-syntax"
version = "0.1.0"
edition = "2024"
license = "MIT"
description = "SPICE netlist syntax layer shared by spice-netlist-ls and open-eda-file-tools"

[dependencies]
```

Create `syntax/src/lib.rs`:

```rust
pub mod dialect;
pub mod detect;
pub mod ir;
pub mod parser;
pub mod segments;

pub use detect::{DialectScores, detect_dialect, score_dialect};
pub use dialect::{Dialect, DialectKind, get_dialect};
pub use ir::{Directive, File, Instance, Param, Stmt, Subckt};
pub use parser::{parse_str, parse_str_spanned};

/// Case-insensitive ASCII prefix check without allocating an uppercased copy.
pub(crate) fn starts_with_ci(s: &str, prefix: &str) -> bool {
    s.len() >= prefix.len() && s[..prefix.len()].eq_ignore_ascii_case(prefix)
}
```

The moved modules already refer to `crate::starts_with_ci`, `crate::dialect`, and
`crate::ir`; those paths now resolve inside the new crate.

- [ ] **Step 3: Make the cross-crate helpers public, then wire the root crate**

In `syntax/src/parser.rs`, change the `pub(crate)` helpers that the LSP calls
across the new crate boundary to `pub` (or `#[doc(hidden)] pub`):
`tokenize`, `element_node_count`, `find_param_start`, `inline_comment_start`,
and `scan_subckt_defs_and_includes`. `rename.rs` uses the first four;
`linter.rs` uses the last. `parse_str` and `parse_str_spanned` are already
public.

Add the workspace table at the top level of the root `Cargo.toml`, and add the
dependency line to the existing `[dependencies]` table (do not create a second
`[dependencies]` table):

```toml
[workspace]
members = ["syntax"]
resolver = "3"

# in the existing [dependencies] table:
spice-netlist-syntax = { path = "syntax" }
```

Replace the moved module declarations and re-exports in `src/lib.rs` with:

```rust
pub mod cli;
pub mod config;
pub use spice_netlist_syntax::{detect, dialect, ir, parser, segments};
pub mod formatter;
mod fx;
pub mod linter;
pub mod rename;
pub mod semantic_tokens;

pub use spice_netlist_syntax::{
    Dialect, DialectKind, DialectScores, Directive, File, Instance, Param, Stmt, Subckt,
    detect_dialect, get_dialect, parse_str, score_dialect,
};
```

Remove the old local `starts_with_ci` definition from `src/lib.rs`; it now
lives in the syntax crate. Run `rg "starts_with_ci"` and confirm no root
module still imports it.

- [ ] **Step 4: Verify the refactor changed no behavior**

```bash
cargo fmt --all
cargo test --workspace
cargo fmt --all --check
```

Expected: every upstream test passes and formatting is clean. The formatter's
snapshot tests are the guard that `parse_str` still produces the same tree.

- [ ] **Step 5: Commit, push, and record the revision**

```bash
git add Cargo.toml Cargo.lock src/lib.rs syntax
git commit -m "Extract shared SPICE syntax crate"
git push origin HEAD
git rev-parse HEAD
```

Record the printed SHA as `UPSTREAM_REV`. Task 3 uses it in `core/Cargo.toml`.

---

### Task 2: Keep the full positional token list on instances

**Repository:** `/tmp/opencode/spice-netlist-ls`.

**Files:**
- Modify: `syntax/src/ir.rs`
- Modify: `syntax/src/parser.rs`

**Interfaces:**
- Consumes: `Instance` from Task 1.
- Produces: `Instance.positional: Vec<Cow<'a, str>>` — every token after the instance name and before the first `name=value` parameter. `Instance.nodes`, `model_or_value`, and `params` keep their current formatter-oriented behavior.

- [ ] **Step 1: Write the failing upstream test**

Add to the `#[cfg(test)] mod tests` in `syntax/src/parser.rs`:

```rust
#[test]
fn keeps_full_positional_tokens_for_a_five_terminal_mos() {
    use crate::ir::Stmt;

    let input = "M1 d g s b t nch w=1u\n";
    let file = parse_str(input, hspice().as_ref());
    let Stmt::Instance(inst) = &file.stmts[0] else {
        panic!("expected an instance");
    };
    assert_eq!(
        inst.positional
            .iter()
            .map(|token| token.as_ref())
            .collect::<Vec<_>>(),
        ["d", "g", "s", "b", "t", "nch"]
    );
    assert_eq!(
        inst.nodes
            .iter()
            .map(|token| token.as_ref())
            .collect::<Vec<_>>(),
        ["d", "g", "s", "b"]
    );
    assert_eq!(inst.model_or_value.as_deref(), Some("t"));
}
```

- [ ] **Step 2: Run it and watch it fail**

```bash
cargo test -p spice-netlist-syntax keeps_full_positional_tokens_for_a_five_terminal_mos
```

Expected: compile error, `Instance` has no field `positional`.

- [ ] **Step 3: Add the field and populate every construction site**

In `syntax/src/ir.rs`, add `pub positional: Vec<Cow<'a, str>>` to `Instance`,
and map it in `Instance::into_owned`.

In `syntax/src/parser.rs`, compute the positional slice once per instance:

```rust
let param_start = find_param_start(rest).unwrap_or(rest.len());
let positional: Vec<Cow<'a, str>> = rest[..param_start]
    .iter()
    .map(|&token| Cow::Borrowed(token))
    .collect();
```

Add `positional` to every `Instance { ... }` literal (the R/C/L, X, dot-name,
and general branches). The field lists all tokens before parameters, including
the value for R/C/L and the model/subckt name for the other kinds. Do not
change `nodes`, `model_or_value`, or the formatter.

- [ ] **Step 4: Verify the whole upstream suite**

```bash
cargo fmt --all
cargo test --workspace
cargo fmt --all --check
```

Expected: the new test passes and every existing test still passes.

- [ ] **Step 5: Commit, push, and record the final revision**

```bash
git add syntax/src/ir.rs syntax/src/parser.rs
git commit -m "Keep full positional tokens on SPICE instances"
git push origin HEAD
git rev-parse HEAD
```

Record this SHA as `UPSTREAM_REV`. It is the revision this repository depends
on.

---

### Task 3: Add the shared dependency and the core structural model

**Files:**
- Modify: `core/Cargo.toml`
- Modify: `core/src/lib.rs`
- Create: `core/src/spice.rs`
- Create: `core/tests/spice_api.rs`
- Modify: `.cargo/config.toml`, `vendor/cargo/**` (via `cargo vendor`)

**Interfaces:**
- Consumes: `spice_netlist_syntax::{parse_str_spanned, detect_dialect, get_dialect, File, Stmt, Subckt, Instance, Directive, Param, DialectKind}`.
- Produces:

```rust
pub enum Dialect { Hspice, Ngspice, Spectre, Ltspice }
impl Dialect {
    pub fn as_str(self) -> &'static str;
    pub fn parse(value: &str) -> Option<Self>;
}

pub struct SpiceFile {
    pub title: Option<String>,
    pub dialect: Dialect,
    pub subckts: Vec<SubcktData>,
    pub instances: Vec<InstanceData>,
    pub directives: Vec<DirectiveData>,
}

pub struct SubcktData {
    pub name: String,
    pub ports: Vec<String>,
    pub params: Vec<ParamData>,
    pub instances: Vec<InstanceData>,
    pub directives: Vec<DirectiveData>,
    pub ends_name: Option<String>,
    pub line: usize,
}

pub struct InstanceData {
    pub name: String,
    pub kind: char,
    pub positional: Vec<String>,
    pub nodes: Vec<String>,
    pub model_or_value: Option<String>,
    pub params: Vec<ParamData>,
    pub line: usize,
}

pub struct DirectiveData {
    pub name: String,
    pub args: Vec<String>,
    pub params: Vec<ParamData>,
    pub line: usize,
}

pub struct ParamData { pub name: String, pub value: String }

pub fn parse(path: &Path, dialect: Option<Dialect>) -> Result<SpiceFile, Error>;
pub fn parse_text(text: &str, dialect: Option<Dialect>) -> Result<SpiceFile, Error>;
```

- [ ] **Step 1: Add the pinned dependency and vendor it**

Add to `core/Cargo.toml`:

```toml
spice-netlist-syntax = { git = "https://github.com/smprather/spice-netlist-ls.git", rev = "UPSTREAM_REV", package = "spice-netlist-syntax" }
```

Replace `UPSTREAM_REV` with the SHA recorded in Task 2. Then:

```bash
cargo vendor vendor/cargo
```

Paste the `[source."git+https://github.com/smprather/spice-netlist-ls.git?rev=..."]`
stanza printed by `cargo vendor` into `.cargo/config.toml`, with
`replace-with = "vendored-sources"`. Verify the offline build:

```bash
cargo check --offline
```

Expected: the dependency resolves from `vendor/cargo` with no network access.

- [ ] **Step 2: Write the failing core test**

Create `core/tests/spice_api.rs`:

```rust
use open_eda_file_tools_core::spice::{Dialect, parse_text};

#[test]
fn parses_title_subckt_instances_and_nested_directives() {
    let text = "RC lowpass\n\
        .subckt inv a y vdd vss w=1u\n\
        M1 y a vss vss nch w=1u\n\
        .model nch nmos level=1\n\
        .ends\n\
        X1 in out vdd vss inv\n\
        .end\n";
    let file = parse_text(text, None).unwrap();
    assert_eq!(file.title.as_deref(), Some("RC lowpass"));
    assert_eq!(file.dialect, Dialect::Hspice);
    assert_eq!(file.subckts.len(), 1);
    let sub = &file.subckts[0];
    assert_eq!(sub.name, "inv");
    assert_eq!(sub.ports, ["a", "y", "vdd", "vss"]);
    assert_eq!(sub.params[0].name, "w");
    assert_eq!(sub.params[0].value, "1u");
    assert_eq!(sub.instances.len(), 1);
    assert_eq!(sub.instances[0].positional, ["y", "a", "vss", "vss", "nch"]);
    assert_eq!(sub.instances[0].nodes, ["y", "a", "vss", "vss"]);
    assert_eq!(sub.instances[0].model_or_value.as_deref(), Some("nch"));
    assert_eq!(sub.directives.len(), 1);
    assert_eq!(sub.directives[0].name, "model");
    assert_eq!(file.instances.len(), 1);
    assert_eq!(file.instances[0].name, "X1");
    assert_eq!(file.instances[0].model_or_value.as_deref(), Some("inv"));
    assert!(file.directives.iter().any(|directive| directive.name == "end"));
}
```

- [ ] **Step 3: Run it and watch it fail**

```bash
cargo test --test spice_api
```

Expected: unresolved import `open_eda_file_tools_core::spice`.

- [ ] **Step 4: Implement the core model and parse pipeline**

Add `pub mod spice;` to `core/src/lib.rs`. Implement `core/src/spice.rs` with
the types above and this pipeline. Derive `Debug, Clone` on the data structs;
derive `Debug, Clone, Copy, PartialEq, Eq` on `Dialect`:

1. `parse` opens `path` with `crate::input::open`, reads to a `String`, and
   calls `parse_text`.
2. `parse_text` resolves the dialect: the caller's `Dialect`, or
   `detect_dialect(text)` mapped from `DialectKind`. It calls
   `parse_str_spanned(text, get_dialect(kind))`.
3. Before conversion, consume the title. Find the first statement that is not
   `Stmt::Blank` or `Stmt::Comment`. If it is a `Stmt::Subckt`, there is no
   title. Otherwise read its first physical line; if the trimmed line starts
   with `.`, `*`, `//`, `+`, or `simulator lang=` (ASCII case-insensitive),
   there is no title. Else remove that statement and its single span, and use
   the span's source lines joined by a single space (trimmed) as `title`, so
   a title continuation is not lost. The spans vector is parallel to the
   emission order, so the first content statement's span index equals its
   statement index when all preceding statements are blank or comments.
4. Convert statements with a `SpanCursor` that consumes spans in emission
   order. A `Subckt` consumes its header span, recursively converts its body,
   then consumes its `.ends` span (which may be the `(usize::MAX, usize::MAX)`
   sentinel for an EOF-closed subckt). A `Directive` or `Instance` consumes
   one span. `Blank` and `Comment` consume one span and produce nothing.
5. Convert `Instance` to `InstanceData`: `kind` is the uppercased first
   character of the name (`'?'` if it is not ASCII alphabetic), `positional`,
   `nodes`, `model_or_value`, and `params` copy the shared fields, and `line`
   is the 1-based start line.
6. Convert `Directive` to `DirectiveData`; convert `Param` to `ParamData`.
7. While walking a body, when a directive named `control` or `protect` is
   seen, keep the directive and skip subsequent statements until the matching
   `endc` or `unprotect` (which is kept). Skipped statements consume their
   spans but produce no records. A top-level directive named `end` is kept
   and stops conversion; later lines are ignored.
8. A `Stmt::Subckt` nested inside another subckt body is malformed for this
   reader; return `Error::Message` naming the nested subckt and its line.

`parse_text` is part of the plain-Rust API; Python only exposes `parse`.

- [ ] **Step 5: Run the core test and the block/title tests**

Run:

```bash
cargo test --test spice_api
```

Expected: PASS. Then add a second test in the same file:

```rust
#[test]
fn skips_control_and_protected_blocks_and_stops_at_end() {
    let text = "* deck\n\
        .control\nrun\n.endc\n\
        .protect\nRsecret a b 1k\n.unprotect\n\
        R1 a b 1k\n.end\nR2 c d 2k\n";
    let file = parse_text(text, None).unwrap();
    assert!(file.title.is_none());
    assert_eq!(file.instances.len(), 1);
    assert_eq!(file.instances[0].name, "R1");
    let names: Vec<_> = file.directives.iter().map(|d| d.name.as_str()).collect();
    assert_eq!(names, ["control", "endc", "protect", "unprotect", "end"]);
}
```

Run it, watch it pass. Add these two tests to the same file:

```rust
#[test]
fn keeps_mismatched_ends_name() {
    let file = parse_text(".subckt inv a y\n.ends foo\n", None).unwrap();
    assert_eq!(file.subckts[0].ends_name.as_deref(), Some("foo"));
}

#[test]
fn title_continuation_stays_with_the_title() {
    let file = parse_text("RC low\n+ pass\n.subckt inv a y\n.ends\n", None).unwrap();
    assert_eq!(file.title.as_deref(), Some("RC low pass"));
}

#[test]
fn keeps_full_positional_tokens_for_a_five_terminal_mos() {
    let file =
        parse_text(".subckt x d g s b t\nM1 d g s b t nch w=1u\n.ends\n", None).unwrap();
    let device = &file.subckts[0].instances[0];
    assert_eq!(device.positional, ["d", "g", "s", "b", "t", "nch"]);
    assert_eq!(device.nodes, ["d", "g", "s", "b"]);
    assert_eq!(device.model_or_value.as_deref(), Some("t"));
}
```

Run the whole core suite:

```bash
cargo test --workspace
cargo fmt --all
cargo fmt --all --check
```

- [ ] **Step 6: Commit and push**

```bash
git add core/Cargo.toml Cargo.lock core/src/lib.rs core/src/spice.rs core/tests/spice_api.rs .cargo/config.toml vendor/cargo
git commit -m "Add SPICE structural reader core"
git push origin main
```

---

### Task 4: Expose the model through pyo3 and `spice_tools`

**Files:**
- Create: `src/spice.rs`
- Modify: `src/lib.rs`
- Modify: `liberty_tools/_native.pyi`
- Create: `spice_tools/__init__.py`
- Create: `spice_tools/version.py`
- Create: `spice_tools/py.typed`
- Create: `tests/test_spice.py`

**Interfaces:**
- Consumes: `open_eda_file_tools_core::spice` from Task 3.
- Produces:
  - `_native.parse_spice(path: str, dialect: str | None) -> SpiceFile`
  - `_native.SpiceFile`, `SpiceSubckt`, `SpiceInstance`, `SpiceDirective`, `SpiceParam`
  - `spice_tools.parse(path, dialect="auto") -> SpiceFile`
  - `spice_tools.SpiceFile`, `.Subckt`, `.Instance`, `.Directive`, `.Param`

- [ ] **Step 1: Write the failing Python test**

Create `tests/test_spice.py` with this fixture and first test:

```python
from pathlib import Path

import spice_tools

FIXTURE = """RC lowpass
.subckt inv a y vdd vss w=1u
M1 y a vss vss nch w=1u l=0.1u
.model nch nmos level=1
.ends
X1 in out vdd vss inv
.include "models.sp"
.end
"""


def write_netlist(tmp_path: Path) -> Path:
    path = tmp_path / "cell.sp"
    path.write_text(FIXTURE, encoding="utf-8")
    return path


def test_parses_title_subckt_and_nested_model(tmp_path):
    netlist = spice_tools.parse(write_netlist(tmp_path))
    assert netlist.title == "RC lowpass"
    assert netlist.dialect == "hspice"
    assert [subckt.name for subckt in netlist.subckts()] == ["inv"]

    subckt = netlist.subckt("INV")
    assert subckt.ports == ["a", "y", "vdd", "vss"]
    assert [(param.name, param.value) for param in subckt.params] == [("w", "1u")]
    assert [instance.name for instance in subckt.instances()] == ["M1"]
    device = subckt.instances()[0]
    assert device.kind == "M"
    assert device.positional == ["y", "a", "vss", "vss", "nch"]
    assert device.nodes == ["y", "a", "vss", "vss"]
    assert device.model_or_value == "nch"
    assert [(param.name, param.value) for param in device.params] == [
        ("w", "1u"),
        ("l", "0.1u"),
    ]
    assert [directive.name for directive in subckt.directives()] == ["model"]
    assert subckt.directives()[0].args == ["nch", "nmos"]
    assert [
        (param.name, param.value)
        for param in subckt.directives()[0].params
    ] == [("level", "1")]
    assert [statement.name for statement in subckt.statements()] == ["M1", "model"]

    assert [instance.name for instance in netlist.instances()] == ["X1"]
    assert netlist.instances()[0].model_or_value == "inv"
    assert [directive.name for directive in netlist.directives()] == [
        "include",
        "end",
    ]
```

- [ ] **Step 2: Run it and watch it fail**

```bash
uv run pytest tests/test_spice.py -q
```

Expected: `ModuleNotFoundError: No module named 'spice_tools'`.

- [ ] **Step 3: Implement the pyo3 shell**

Create `src/spice.rs` with pyclasses `SpiceFile`, `SpiceSubckt`,
`SpiceInstance`, `SpiceDirective`, `SpiceParam` wrapping the core structs by
value (clone child records on access). Expose:

```rust
#[pyfunction]
#[pyo3(signature = (path, dialect=None))]
fn parse_spice(py: Python<'_>, path: PathBuf, dialect: Option<&str>) -> PyResult<SpiceFile>;
```

`parse_spice` maps `"auto"`/`None` to `None`, parses a known dialect string
with `core::spice::Dialect::parse`, raises `ValueError` for an unknown dialect,
calls `py.detach(|| core::spice::parse(&path, dialect))`, and maps core errors:
`InvalidData` I/O to `ValueError`, other I/O to `OSError`, and messages to
`ValueError`.

Add `pub mod spice;` to `src/lib.rs` and `spice::register(m)?;` before the
final `Ok(())` in `_native`. `register` adds the five classes and
`parse_spice`.

Add matching declarations to `liberty_tools/_native.pyi`: `SpiceParam`,
`SpiceDirective`, `SpiceInstance`, `SpiceSubckt`, `SpiceFile`, and
`parse_spice`. Each native getter mirrors the core field list above
(`kind` is `str`; `line` is `int`; `model_or_value` and `ends_name` are
`str | None`). This is required for `ty check` to accept the Python
wrapper.

- [ ] **Step 4: Implement the Python wrapper**

Create `spice_tools/version.py` with the same `get_version()` as
`pex_tools/version.py`; create an empty `spice_tools/py.typed`. Create
`spice_tools/__init__.py`:

```python
def parse(path: str | PathLike[str], dialect: str = "auto") -> SpiceFile:
    ...
```

Wrap the native classes. `SpiceFile` exposes `title`, `dialect`,
`subckts()`, `subckt(name)` (case-insensitive, last declaration wins),
`instances()`, `directives()`. `Subckt` exposes
`name`, `ports`, `params`, `instances()`, `directives()`, `ends_name`, `line`,
and `statements()` (merge `instances()` and `directives()` and sort by
`line`). `Instance` exposes `name`, `kind`, `positional`, `nodes`,
`model_or_value`, `params`, `line`. `Directive` exposes `name`, `args`,
`params`, `line`. `Param` exposes `name`, `value`.

- [ ] **Step 5: Build and run the Python tests**

```bash
uv run maturin develop --release
uv run pytest tests/test_spice.py -q
```

Expected: PASS. Add a continuation test:

```python
def test_continuation_keeps_device_and_line(tmp_path):
    path = tmp_path / "cont.sp"
    path.write_text(
        "demo\n.subckt inv a y\nM1 y a 0 0 nch\n+ w=1u\n.ends\n",
        encoding="utf-8",
    )
    netlist = spice_tools.parse(path)
    device = netlist.subckt("inv").instances()[0]
    assert [(param.name, param.value) for param in device.params] == [("w", "1u")]
    assert device.line == 3
```

Then add the remaining review-focus tests:

```python
def test_control_and_protected_blocks_are_skipped(tmp_path):
    path = tmp_path / "blocks.sp"
    path.write_text(
        ".control\nrun\n.endc\n.protect\nRsecret a b 1k\n.unprotect\nR1 a b 1k\n",
        encoding="utf-8",
    )
    netlist = spice_tools.parse(path)
    assert [instance.name for instance in netlist.instances()] == ["R1"]
    assert [directive.name for directive in netlist.directives()] == [
        "control",
        "endc",
        "protect",
        "unprotect",
    ]


def test_five_terminal_mos_keeps_positional(tmp_path):
    path = tmp_path / "mos.sp"
    path.write_text(
        ".subckt x d g s b t\nM1 d g s b t nch w=1u\n.ends\n",
        encoding="utf-8",
    )
    device = spice_tools.parse(path).subckt("x").instances()[0]
    assert device.positional == ["d", "g", "s", "b", "t", "nch"]
    assert device.nodes == ["d", "g", "s", "b"]


def test_first_line_subckt_has_no_title(tmp_path):
    path = tmp_path / "cdl.sp"
    path.write_text(".subckt inv a y\n.ends\n", encoding="utf-8")
    assert spice_tools.parse(path).title is None


def test_end_stops_the_file(tmp_path):
    path = tmp_path / "end.sp"
    path.write_text("demo\nR1 a b 1k\n.end\nR2 c d 2k\n", encoding="utf-8")
    netlist = spice_tools.parse(path)
    assert [instance.name for instance in netlist.instances()] == ["R1"]
```

Add `import gzip` at the top of the test file, then:

```python
def test_gzip_input(tmp_path):
    path = tmp_path / "cell.sp.gz"
    path.write_bytes(gzip.compress(FIXTURE.encode()))
    assert spice_tools.parse(path).subckt("inv").name == "inv"
```

Run the file again.

- [ ] **Step 6: Commit and push**

```bash
git add src/lib.rs src/spice.rs liberty_tools/_native.pyi spice_tools tests/test_spice.py
git commit -m "Expose SPICE netlist model in Python"
git push origin main
```

---

### Task 5: Add the `spice-tools` CLI and packaging

**Files:**
- Create: `spice_tools/cli.py`
- Modify: `pyproject.toml`
- Modify: `tests/test_spice.py` (CLI tests)

**Interfaces:**
- Consumes: `spice_tools.parse` and the wrapper classes from Task 4.
- Produces: `spice-tools summary FILE`, `spice-tools subckts FILE`,
  `spice-tools instances FILE [--subckt NAME]`; every command accepts
  `--dialect` and `--output PATH`.

- [ ] **Step 1: Write the failing CLI test**

Add to `tests/test_spice.py`:

```python
def test_cli_subckts_prints_inv(tmp_path):
    from click.testing import CliRunner
    from spice_tools.cli import main

    result = CliRunner().invoke(main, ["subckts", str(write_netlist(tmp_path))])
    assert result.exit_code == 0
    assert "inv" in result.output
    assert "a,y,vdd,vss" in result.output


def test_cli_summary_counts(tmp_path):
    from click.testing import CliRunner
    from spice_tools.cli import main

    result = CliRunner().invoke(main, ["summary", str(write_netlist(tmp_path))])
    assert result.exit_code == 0
    assert "subckts: 1" in result.output


def test_cli_instances_filters_subckt(tmp_path):
    from click.testing import CliRunner
    from spice_tools.cli import main

    result = CliRunner().invoke(
        main, ["instances", str(write_netlist(tmp_path)), "--subckt", "inv"]
    )
    assert result.exit_code == 0
    assert "M1" in result.output
    assert "X1" not in result.output
```

Run `uv run pytest tests/test_spice.py::test_cli_subckts_prints_inv -q`.
Expected: `ModuleNotFoundError` for `spice_tools.cli`.

- [ ] **Step 2: Implement the CLI**

Use `rich_click` like `pex_tools/cli.py`. `summary` prints `file`, `dialect`,
`title`, `subckts`, `instances`, and `directives`. `subckts` prints a header
row `name\tports\tparams\tinstances\tdirectives\tline` and one row per
subcircuit. `instances` prints
`subckt\tname\ttype\tnodes\tmodel_or_value\tparams\tline`; with
`--subckt NAME` it uses that subcircuit's instances, otherwise top-level
instances. Join `ports`, `params`, and `nodes` within their TSV columns with
commas. `--output` writes the rendered TSV to a file; otherwise print it.
All commands call `parse(path, dialect=dialect)`.

- [ ] **Step 3: Register the script and package files**

In `pyproject.toml`:

```toml
[project.scripts]
spice-tools = "spice_tools.cli:main"
```

Add to `[tool.maturin] include`:

```toml
"spice_tools/*.py",
"spice_tools/py.typed",
```

Update the project description to mention SPICE.

- [ ] **Step 4: Verify the CLI**

```bash
uv run spice-tools --help
printf 'demo\n.subckt inv a y\n.ends\n' > /tmp/opencode/example.sp
uv run spice-tools summary /tmp/opencode/example.sp
```

Expected: the help text lists all three commands, and `summary` prints
`dialect: hspice`, `title: demo`, and `subckts: 1`. Then run:

```bash
uv run pytest tests/test_spice.py -q
```

Expected: all Python and CLI tests pass.

- [ ] **Step 5: Commit and push**

```bash
git add pyproject.toml spice_tools/cli.py tests/test_spice.py
git commit -m "Add spice-tools CLI"
git push origin main
```

---

### Task 6: Documentation and final verification

**Files:**
- Create: `docs/spice.md`
- Create: `docs/spice/README.md`
- Modify: `docs/ai-api.md`
- Modify: `docs/cli.md`
- Modify: `docs/installation.md`
- Modify: `README.md`
- Modify: `CLAUDE.md`
- Modify: `docs/tools.md`

**Interfaces:**
- Consumes: the public API and CLI from Tasks 4 and 5.
- Produces: documentation only.

- [ ] **Step 1: Write the SPICE guide**

`docs/spice.md` covers: the placeholder scope, `parse(path, dialect="auto")`,
the title rule, what `.model`/`.include`/`.param` look like as generic
directives, nested directive ownership, `.control`/`.protect`/`.end` handling,
the five-terminal `positional` caveat, and the explicit non-goals (no
hierarchy, includes, expressions, connectivity, linting, or formatting). It
links to the shared `spice-netlist-ls` project.

`docs/spice/README.md` follows the `docs/pex/README.md` pattern: list the
ngspice reference (Modified BSD) and its manual (CC-BY-SA), state what is
referenced rather than copied, and note that the parser is the pinned
`spice-netlist-syntax` dependency (vendored under `vendor/cargo` for offline
builds), not a copy under `core/src`.

- [ ] **Step 2: Update the reference docs**

- `docs/ai-api.md`: add a `spice_tools` decision-table row, a typed API
  section as section 8, renumber the Rust core section to 9, and update the
  package/CLI counts from five/six to six/seven.
- `docs/cli.md`: add `spice-tools` to the command table and a command section.
- `docs/installation.md`: add `spice_tools` to the package list and the
  `spice-tools --version` smoke command.
- `README.md`: add SPICE to the format table, the intro, and a short tour.
- `CLAUDE.md`: add `core/src/spice.rs`, `src/spice.rs`, `spice_tools/` to the
  layout, and a key-behavior bullet stating that this repository consumes
  `spice-netlist-syntax` and contains no SPICE grammar.
- `docs/tools.md`: add the SPICE entry.
- `lib.rs` module docs: mention the new reader in the crate-level doc comment.

- [ ] **Step 3: Run every gate**

```bash
uv run maturin develop --release
uv run pytest -q
cargo test --workspace
cargo fmt --all --check
uv run ruff check .
uv run ty check
cargo clippy --workspace --all-targets --release
```

Expected: all tests pass; formatting, Ruff, and ty are clean; clippy reports
no warnings in `core/src/spice.rs` or `src/spice.rs` (the existing baseline
warnings elsewhere are unchanged). The full pytest suite includes the new
`tests/test_spice.py`.

- [ ] **Step 4: Commit and push**

```bash
git add docs/spice.md docs/spice/README.md docs/ai-api.md docs/cli.md docs/installation.md README.md CLAUDE.md docs/tools.md core/src/lib.rs
git commit -m "Document SPICE netlist support"
git push origin main
```

---

## Self-Review Notes

- **Spec coverage:** Tasks 1–2 produce the shared parser and `positional`;
  Task 3 produces the core model; Task 4 produces Python; Task 5 produces the
  CLI; Task 6 produces docs. The non-goals are enforced by omission.
- **Type consistency:** `SpiceFile`/`SubcktData`/`InstanceData`/`DirectiveData`/
  `ParamData` are used consistently between the core, pyo3, Python, and tests.
  `Instance.kind` is a Rust `char` and a Python `str`.
- **Deferred:** publishing `spice-netlist-syntax` to crates.io and any
  hierarchy/connectivity work are explicitly not in this plan.
