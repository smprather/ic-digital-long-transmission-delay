# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

`open-eda-file-tools` is a single project with one `pyproject.toml`, one
`Cargo.toml`, and one version (`2026.11.9` CalVer) that ships several Python
libraries and command-line tools under the `open-eda-file-tools` umbrella:

- `liberty_tools` — Liberty `.lib` parser, writer, viewer and formatter
  (`liberty-view`, `liberty-tools format`, and the `liberty-format` wrapper).
- `lef_tools` — cell and technology LEF parser and queries (`lef-tools`).
- `def_tools` — DEF parser, binary cache and design queries (`def-tools`).
- `timing_data` — shared clock/data roles, reader discovery, reports, and OTD (`sta-tools`).
- `sdc_tools` — SDC clock extraction (`sdc-tools`), evaluated in a real Tcl
  interpreter with stubbed SDC commands.
- `pex_tools` — SPEF/DSPF parasitic parser (`pex-tools`), parallel net-block
  parsing with a streaming low-memory mode.
- `spice_tools` — structural SPICE netlist reader (`spice-tools`), placeholder
  scope over the canonical `crates/spice-netlist-syntax` grammar crate (shared
  by path with the federated `spice-netlist-ls/` formatter/linter/LSP).
- `waveform_tools` — waveform file readers (`waveform-tools`); starts with
  nutmeg (ngspice raw) output and series measurements. Future formats join
  as sibling readers with their own storage.

## Repository Layout

```
pyproject.toml, Cargo.toml  Single project manifest; Cargo.toml is a workspace root
                            (members = ["core"]) and the bindings crate
core/                       Plain-Rust rlib `open-eda-file-tools-core` (issue #12):
core/src/lib.rs             Crate root: public re-exports and `Error`
core/src/liberty.rs         Liberty lexer/parser/evaluator/data model + LibraryIndex + public API
core/src/def.rs             DEF scanner, bbox/net-shape/clock logic, cache (no Arrow)
core/src/def/hierarchy.rs   Mapped multi-DEF hierarchy and top-level instance transforms
core/src/lef/               Shared LEF/DEF tokenizer (`lexer.rs`) + cell LEF parser (`cell_lef.rs`)
core/src/pex.rs             SPEF/DSPF parser, summaries, and per-net RC data
core/src/spice.rs           SPICE structural model over `spice-netlist-syntax` (no grammar here)
core/src/nutmeg.rs          Nutmeg (ngspice raw) parser and analog series measurements
core/src/threads.rs         Process-wide CPU limit (`set_threads`)
crates/spice-netlist-syntax/  Canonical SPICE grammar crate (path dep for both `core` and `spice-netlist-ls/`)
spice-netlist-ls/             Federated offline SPICE formatter/linter/LSP (own workspace, lockfile, vendor/cargo)
src/                        The `_native` cdylib (pyo3 shell over core):
src/lib.rs                  Liberty pyclasses/pyfunctions + pymodule registration
src/def.rs                  DEF pyclasses/pyfunctions + the Arrow/Parquet writer
src/lef/                    LEF pyclasses/pyfunctions (python.rs)
src/pex.rs                  SPEF/DSPF pyclasses and pyfunctions
src/spice.rs                SPICE pyclasses and pyfunctions over core
src/nutmeg.rs               Nutmeg pyclasses, `parse_nutmeg`, and `NoEventError`
src/otd.rs                  OTD reader and Python bindings
src/threads.rs              `set_threads`/`get_threads` pyfunctions over core
liberty_tools/              Liberty Python wrapper and comparison module
viewer/, liberty_format/, logic2svg/
                            Browser viewer (`liberty-view`), formatter (`liberty-tools format`), symbol layout
lef_tools/                  Cell LEF Python package and `lef-tools` CLI
def_tools/                  DEF Python package, `def-tools` CLI, SDC reader, IO configurator
sdc_tools/                  SDC clock extraction, `sdc-tools` CLI (Tcl stub evaluator)
pex_tools/                  SPEF/DSPF parser, `pex-tools` CLI
spice_tools/                SPICE structural reader, `spice-tools` CLI
waveform_tools/             Waveform readers and measurements, `waveform-tools` CLI (nutmeg first)
tests/                      Unified pytest suite (Liberty, LEF, DEF, SDC, PEX, SPICE, and `tests/gen/design_gen.py`)
core/tests/                 Rust integration tests for the plain-Rust public API
otd-design/                 Design workspace for the next OTD version (non-normative; `docs/otd.md` is the spec)
docs/                       AI-agent and per-tool Markdown documentation (`docs/ai-api.md`, `docs/cli.md`, `docs/*.md`)
```

**Shared input compression.** Use `core/src/input.rs` for Rust text-format
readers and `liberty_tools._text_input.open_text` for Python text-format
readers. Both use the same gzip signature check. Code that already has the
input bytes can call `has_gzip_magic` in Rust or `_native._has_gzip_magic` in
Python. Compression detection is independent of parser selection and output
naming. For gzipped streams, `core/src/input.rs` uses direct `zlib-rs`
(`flate2::Decompress::new_gzip`) with zero-copy inflation into large caller
buffers (`FastGzReader`, 256 KiB input / 512 KiB output buffers, multi-member
support) and streaming wave-based parallel block decompression (`BgzfStreamReader`)
for RFC 1952 BGZF (`FEXTRA` `BC`) inputs when `threads::budget() > 1`, so
early-exit scans stop without decompressing trailing sections.

Liberty, LEF, SPICE, and PEX document readers expose a `blake3:<hex>` digest
computed from bytes already read by the parser. Gzip digests cover compressed
bytes, and a custom Rust stream opener supplies the bytes for its own digest.
Run performance benchmarks locally. The Liberty release-mode benchmarks
cover same-read hashing, table packing, and CCS waveform access. Run them with
`RAYON_NUM_THREADS=4 cargo test --offline --locked --release -p open-eda-file-tools-core --lib 'liberty::' -- --ignored --nocapture --test-threads=1`.
Use `scripts/liberty_bench.py storage INPUT --threads 4` with the release Python
extension to measure full-parse time and memory on local inputs.
Pull requests and pushes run scoped checks for affected components. Run the
local benchmark for Liberty parser changes. Use the Tests workflow's manual
dispatch for full functional release verification.

## Documentation Synchronization Mandate (REQUIRED)

These tools are primarily consumed by AI coding agents. **Documentation MUST be
kept in sync with the code at all times** — never ship a CLI flag, subcommand,
output column, Python function, class, or behavioral change without updating the
corresponding documentation in the same change:

- `docs/ai-api.md` — single-page token-dense AI Agent Reference (decision table,
  typed Python signatures for all five packages, CLI invocations, invariants,
  and multi-tool recipes).
- `docs/cli.md` — command-line reference for all `[project.scripts]` entry
  points.
- `docs/{liberty,lef,def,sdc,pex,otd,tools,installation}.md` — per-tool and setup guides.
- `README.md` and `CLAUDE.md` — repository overview and architectural invariants.
- `.pyi` type stubs (`liberty_tools/__init__.pyi`, `liberty_tools/_native.pyi`)
  and package docstrings.

## Commands

```bash
uv sync --dev
uv run maturin develop --release   # required after any Rust change (thin LTO; wheels use the fat-LTO `dist` profile)
scripts/build-wheel-el8.sh         # release wheels: ALWAYS via AlmaLinux 8.10 (manylinux_2_28); never ship host-built wheels to RHEL 8.10

# Tests
uv run pytest -q                   # Python tests across Liberty, LEF, and DEF (testpaths = tests/)
cargo test --workspace              # Rust unit tests (core + bindings)
cargo fmt --all --check            # Rust format check
cargo check --workspace             # Rust type check

# Single test
uv run pytest tests/test_extraction_api.py::test_1d_2d_and_3d_table_extraction -q

# Lint / type check
uv run ruff check .
uv run ty check
```
The large-file smoke tests need `generic80_ss_125c_1p116v_0p84v.lib` in the repo root; they skip otherwise.

Frontend-only sanity checks:

```bash
node --check viewer/static/app.js
node --check viewer/static/symbol.js
node --check logic2svg/src/layout.js
node --check logic2svg/src/render.js
uv run pytest -q tests/test_symbol_render.py
```

## Screen grabs

When the user says "look at the grab" or references a current screen grab, view the most recently modified image file in `~/Pictures/Screenshots`.

## Architecture

This is a **maturin/PyO3 hybrid over a plain-Rust core**: all parsing and
data storage lives in `core/` (`open-eda-file-tools-core`, an rlib with no
pyo3/Arrow/Parquet); the root crate is the thin `_native` cdylib whose
pyclasses delegate to or convert from core types. **The bindings never
re-implement parser logic**. They call `core::def`, `core::lef`,
`core::liberty`, and `core::pex`. A handful of accessors and writer shims
exist on both sides because pymethods call them on the pyclass. The Liberty
writer machinery (surgical attribute edits) is pure Rust in
`core::liberty` (`apply_edits_to_source`, `read_source_text`,
`write_source_text`, …); the bindings' pyclass methods delegate to it and
never hold a second copy of its logic.

```
core/src/liberty.rs        Rust: Liberty lexer, parser, boolean evaluator, data model, LibraryIndex
src/lib.rs                 pyo3: pyclasses/pyfunctions wrapping core, module `_native`
liberty_tools/__init__.py  Python wrapper classes (LibertyDocument, Cell, Pin, …)
liberty_tools/comparison.py  Python library comparison (arc matching, grid alignment)
liberty_tools/__init__.pyi Type stubs
tests/                     Pytest integration tests (inline fixture strings, no large files)
```

### Rust layer (`core/src/liberty.rs`)

The Liberty machinery is a single core file (plain Rust; the pyo3 shell in
`src/lib.rs` wraps it); it contains:
- **`Lexer`** — byte-level streaming tokenizer with a 32 KiB refill buffer; handles `#`, `//`, `/* */` comments, quoted strings, backslash line continuation
- **`Parser`** — recursive descent; builds `*Data` structs (plain Rust) by consuming tokens
- **`BoolParser` / `BoolExpr` / `bool_implies`** — Liberty Boolean expression parser and implication checker for `when` filters; uses brute-force truth-table enumeration
- **`*Data` types, `Document`, `LibraryIndex`** — the parsed data model and the cell-offset index (`LibraryIndex::open`, `cell`, `cell_source`, ...)

The PyO3 bindings in `src/lib.rs` build a first-occurrence name index over
the ordered cells. `src/liberty_data.rs` provides shared, immutable data views
for cell and child handles. Handle-local scalar edits and the document edit
log carry mutable state. Core parsing and the binding's document construction
run with the GIL released.

Liberty bindings pack eligible numeric samples during cell parsing and share
bit-identical grids, table metadata, packed table value payloads, and
concatenated CCS wave stream pairs when publishing the document. Small tables
are packed whenever `PackedValues` saves bytes (there is no 64-value floor).
Table blocks use exact-decimal packing with sparse raw-exception rescue on raw
fallbacks and min-choice on large blocks; wave streams use strict
production-first sparse rescue. Dense CCS groups share slew/load grids and one
reference time per slew where applicable, and repeated single-wave values keep
their shared representation. The lazy wave handles keep the immutable streams
alive independently of the document. Binding code reads table axes and values
through the `table_*` accessors on `TimingTableData`. The Rust
`LibraryIndex::cell` API returns owned table and waveform fields.

### Python layer (`liberty_tools/__init__.py`)

Each Python class wraps its native object via `self._native`. The document's
list-of-dicts methods and Polars export share the ordered table traversal.
`src/liberty_rows.rs` builds bounded Arrow record batches for Polars, which
reads the IPC stream in memory. `liberty_tools/comparison.py` implements
`compare()` and its result types, re-exported from the package.

### Browser viewer (`viewer/`)

`viewer/server.py` is the FastAPI backend. `viewer/data.py` converts native
Liberty objects into JSON payloads for the static SPA in `viewer/static/`.
The server publishes a single lazy index per process. Each tree request parses
its cell once and uses table shape metadata to group curves. The frontend
retains recent source under a size budget and loads Plotly on its first chart
request.

Static asset roles:

- `viewer/static/index.html` owns the shell layout. It must include
  `#content-grid`, `#view`, `#symbol-column #cell-symbol`, `#wave-section`, and
  `#source-section`; `app.js` and `style.css` assume that structure.
- `viewer/static/app.js` renders the tree, tables, Plotly plots, source pane,
  and cell-symbol panel.
- `viewer/static/symbol.js` is a hand-synced browser port of `logic2svg/src/*`.
  When logic-symbol parse/lower/layout/render behavior changes, update both
  copies and run `tests/test_symbol_render.py`.

2D table views keep the heatmap visible at the top. The lower plot defaults to
the existing 3D surface and can toggle to 2D wave families grouped by either
axis. `dc_current` remains special in 3D mode: current surface plus derived
resistance surface; 2D mode plots only raw current values.

Logic-symbol rendering lessons learned:

- Prefer output bubbles over input bubbles when an inverted child is a gate.
  Only leaf/variable inversion stays as an input bubble.
- Bubble radius is fixed at 4 SVG units; never derive it from row spacing.
- Equation text must never drive symbol/card width. Width comes from SVG
  geometry only; equation titles wrap/clamp inside that width and expose the
  full equation via `title`.
- Check actual screenshots/pixels for symbol work. Numeric tests catch geometry
  regressions, but visual badness has shown up before syntax/tests failed.

### Key behaviors to preserve

- **`when` filter uses implication, not equality**: `when="A"` matches `"A & B"` and `"A & !B"` but not `"A | B"`. Any changes to `bool_implies` must preserve this semantics.
- **Parse-time cell filter** (`cells=[...]` in `parse_file`) skips unselected group bodies with the lexer’s byte scanner.
- **`timing_tables()` / `to_polars()` search pins inside buses and bundles** in addition to top-level cell pins (see `Document::visit_tables`).
- **3D table flattening**: values stored row-major across `(index_1 × index_2 × index_3)`; `table_position()` reconstructs `(i, j, k)`. The Polars column is `depth`, not `index_3_pos`.
- **`internal_power` is energy, not power**: the `rise_power`/`fall_power` table values are switching *energy* in joules. Scale = `voltage_unit × current_unit × time_unit` (`Document::energy_unit_joules`, exposed as `doc.energy_unit_joules()`); ASAP7 = `1e-15` (fJ). Extract via `internal_power_tables()` / `to_polars(kind="power")` (rows carry `related_pg_pin`; reuses `table_position`/`TimingTableData`). **Non-propagating energy** (input pin switches, no output switch) lives in input-pin `internal_power` groups with no `related_pin` and a 1-D table over input transition — these are included, with `related_pin` null.
- **One top-level group**: a valid library is a single `library` group. A second top-level group (typically a `cell` orphaned by a premature `library` close) is reported as an `unbalanced braces` error pointing at that group, not skipped — see the stray-`}` guard in `Parser::parse_document`. The ASAP7 SIMPLE-group libs ship with this exact defect (spurious `}` after `XOR2xp5r`, dropping `NAND5xp2R`).
- **CCSN noise data** lives *inside* `timing()` groups as `ccsn_first_stage` / `ccsn_last_stage`, parsed into `CcsnStageData`/`CcsnStage` (not the `tables` list) via `parse_ccsn_stage_body` — captures the scalars (`is_inverting`, `miller_cap_*`, `stage_type`, …), the 2-D `dc_current` IV surface, and `output_voltage_rise`/`_fall` vector sets (reuses `parse_timing_table_body`'s `.vectors`). `propagated_noise_*` is **deferred** (4-D, would need an `index_4` on the table primitive). Exposed as `arc.ccsn_stages()`, and the same stages declared directly on a pin as `pin.ccsn_stages()` (`PinData.ccsn_stages`); template resolution is shared via `resolve_stages`.
- **LVF sigma tables are a separate timing-arc list.** Every `ocv_sigma_*` group inside `timing()` is parsed with `parse_timing_table_body` into `TimingArcData.sigma_tables`, not `tables`, so nominal `arc.tables()`/`arc.table(name)` and `timing_tables()`/`to_polars()` are unchanged. `TimingTableData.sigma_type` is `None` for nominal tables and defaults to `early_and_late` for sigma groups when the attribute is absent; early and late groups share a name, so `arc.sigma_table(name)` raises `ValueError` unless `sigma_type` selects one. Template resolution covers `sigma_tables` too. Exposed as `arc.sigma_tables()` / `arc.sigma_table(name, sigma_type=...)`. The moment groups (`ocv_mean_shift_*`/`ocv_std_dev_*`/`ocv_skewness_*`) join the same lists via `is_sigma_table_group` in both `timing()` and `internal_power()`; on the power group they live in `InternalPowerData.sigma_tables`, exposed as name-list `power.sigma_tables()` plus `power.sigma_table(name, sigma_type=None)` with the identical disambiguation, and stay out of `tables`/`internal_power_tables()`/`to_polars(kind="power")`.
- **Multi-bit state keeps every group**: `CellData.ffs`/`latches` hold all `ff`/`ff_bank`/`latch`/`latch_bank` groups in file order, with the singular `ff`/`latch` mirroring the first for back-compat (`cell.ff()`/`cell.latch()`; `cell.ffs()`/`cell.latches()` for all). `bank_width` is the third header arg of the `_bank` forms; `clear_preset_var1/2`, latch `enable_also`/`power_down_function` and full `attributes` ride along. `sequential_flags`, `cell_attributes` (`is_sequential`) and both clock-role models (`clocked_on_also` per ff, `enable_also` per latch, in declaration order) inspect every group, never just the first.
- **Timing and power groups carry their attributes**: `TimingArcData.attributes` and `InternalPowerData.attributes` record every simple/complex attribute in source order (honoring `project_cells` and `skip_tables` like pin attributes), exposed as `attributes()`/`get(key)` plus the `related_bus_pins`/`mode`/`equal_or_opposite_output` convenience properties.
- **Receiver capacitance has two homes**: a pin-level `receiver_capacitance () { ... }` wrapper parses into `PinData.receiver_capacitances` (`pin.receiver_capacitances()`); the same wrapper inside `timing()` appends its four tables to the arc's nominal `tables` (so exports include them), via the shared `parse_receiver_capacitance_body`. Template resolution covers pin receiver tables (`resolve_pins`).
- **Template keywords are open-ended**: `ocv_table_template`, `iv_table_template`, `propagation_lut_template`, `em_lut_template` and `compact_lut_template` register name/axes in `Document.templates` exactly like `lu_table_template`/`power_lut_template`/`output_current_template`, late declarations included.
- **GIL released during heavy work**: `parse_file`, `LibraryIndex::open`, `LibraryIndex::cell`, and `LibraryIndex::cell_source` run their pure-Rust parse/extract inside `py.detach(...)` (pyo3 0.28's renamed `allow_threads`) and convert `io::Error`/`ParseError` to `PyErr` **outside** the closure (error enums `ParseLoadError`/`CellLookupError`/`CellSourceError`). This lets many libraries parse concurrently; keep new heavy entry points GIL-free the same way.
- **High-throughput parallel Liberty parsing (`core/src/liberty/simd_scan.rs`, `core/src/liberty/gzip_pipe.rs`)**: `parse_file` (`core::liberty::parse_file_document`) reads into memory (using Unix parallel `pread` for uncompressed files >= 8 MiB when `threads::budget() > 1`) and parses via the zero-copy slice lexer (`TokenKind::Borrowed(&[u8])`) honoring the shared `threads` CPU limit (`set_threads` / `get_threads`). When `budget() <= 1`, it runs strictly single-threaded with no Rayon calls; when `budget() > 1` and the input is >= 64 KiB, Stage-1 cell-boundary discovery uses runtime-dispatched AVX2 + PCLMULQDQ 64-byte structural brace skipping (and speculative inductively-verified parallel chunk scanning for >= 4 MiB inputs, shared with `LibraryIndex::open`), followed by parallel cell parsing and 4-lane striped parallel chunked source hashing (`fast_source_hash`) inside `threads::install`. For `.lib.gz` inputs, `gzip_pipe.rs` uses exact RFC 1952 `ISIZE`-preallocated in-memory `zlib-rs` inflation, parallel block-level decompression for BGZF (`FEXTRA` `BC`) streams, and an overlapped single-buffer producer-consumer pipeline (`try_parse_gzip_pipelined`) for standard single-member `.lib.gz` >= 128 KiB that overlaps raw DEFLATE inflation with concurrent AVX2 cell scanning, parallel cell parsing, `fast_source_hash`, and GF(2)-combined CRC32 verification. Timing/CCST/CCSN table bodies use a direct `&[u8]` fast path (`try_parse_timing_table_slice`) with bit-exact Clinger ASCII `f64` parsing and flat `CcsVectorSet` storage (`#[doc(hidden)]` compact vector arenas, resolved once per wave container and materialized on demand in Python bindings or eagerly in `LibraryIndex::cell()`), preserving file-order cells, `cell_spans`, `cells=[...]`, `skip_tables=True`, and surgical `to_string()`/`write()`.
- **Immutable table/wave storage is bit-exact and O(1) per value.** `PackedValues` blocks are raw, exact-decimal, or sparse-exception: sparse blocks keep an exact-value bitmap, base/slope residuals, and raw exception `f64` bits in the words arena under the unchanged 24-byte header. Table values attempt sparse rescue on raw fallback blocks and min-choice on blocks >= 64 values; wave streams use strict rescue only (accepted decimal blocks are never replaced). Packed table payloads are hash-consed by exact bits via `Arc`; concatenated CCS wave stream pairs are interned by sampled fingerprint plus exact bit equality, with `Stream::Repeated` only ever matching another `Repeated` stream. `try_pack` / `try_pack_strict` keep the codec deterministic; no lossy f32 path.
- **Flat table values are row-major with `index_1` slowest**: `values[i * len(index_2) + j]` for 2-D, `values[i * len(index_2) * len(index_3) + j * len(index_3) + k]` for 3-D. `table_position()` and `flat_index()` must stay consistent with this; `TimingTable::lookup`/`value_at` are the supported way to read a point.
- **Timing-table interpolation runs in the native layer.** The new lookups
  share the exact lookup's axis roles. Axes must be finite and strictly
  increasing. Batch interpolation validates once and releases the GIL.
  `interpolate_ex` and `interpolate_many` report whether any input
  coordinate exceeded its axis range, even when it was clamped.
- **Axis order is per-table, not fixed**: which axis is the load and which is the transition comes from the table's `lu_table_template` and differs between libraries. `resolve_axis_vars` fills `TimingTableData::axis_vars` after the whole library body is parsed (templates may be declared after the cells that use them). `liberty_tools/comparison.py` aligns grids by that role — keep both sides in sync.
- **The writer is surgical**: `Document::to_string`/`write` re-read the original source and rewrite only the attributes changed through `Cell::set_attribute`/`Pin::set_attribute`; everything else stays byte for byte. The parser therefore records byte spans (`cell_spans`) and a source hash. Never re-emit a document from the parsed model — the model is lossy (comments, unknown groups, formatting) and would silently drop data.
- **Only the last edit of an attribute counts**: the edit log keeps every edit, but `apply_edits_to_source` walks it backwards and keeps the first occurrence of each `(cell, pin, container, key)` — the last edit made. Applying two edits to the same span would make the second land inside the first one's text.
- **The writer patches the entity the caller addressed**: a cell edit lands in the cell group, a pin edit in that pin's group, and a bus/bundle edit (`pin: None` with `container: Some((Bus|Bundle, name))`) directly in that `bus`/`bundle` group — never in a nested pin group (`resolve_container_group`). A pin edit that names its container (`bus`/`bundle`) is patched inside that container; a pin edit without one is patched in the only pin group of that name, and `resolve_pin_group` refuses (`ValueError`) when the name matches more than one group — never patch an arbitrary one. A pin from a `pin (A, B) { ... }` list shares the first pin's source group: editing a later name fails the write rather than guessing.
- **Attribute values are written unquoted only when they match `^[A-Za-z0-9_+.\-]+$`**: every other value is written as a quoted string with `\` and `"` escaped (`render_attribute_value`), so the file parses back to exactly the value that was set. The rule is a safe pattern, not a blacklist of dangerous characters.
- **Attribute edits need an owning document**: `set_attribute` on a cell/pin/bus/bundle that is not attached to a document raises `RuntimeError` rather than accepting an edit that could never be written back.
- **The compare module is `liberty_tools/comparison.py`**: the package re-exports it, so `lt.compare` is the *function* and `liberty_tools.comparison.Comparison` is the class. Keep the re-export (and the `.pyi` re-export) in place — the package attribute must stay the function.
- **Compare reports what it cannot compare, it never guesses**: a table whose unit dimension (time, capacitive load, voltage) differs between the two libraries is reported in `Comparison.unit_mismatches` as a `UnitMismatch`; a table whose axis roles are known on both sides but do not correspond is reported in `Comparison.axis_role_mismatches` as an `AxisRoleMismatch` (matching positionally would compare different quantities); a table whose `values` length does not match its grid is reported in `Comparison.malformed_tables` as a `MalformedTable`. None of them is diffed or interpolated. `Comparison.has_differences` is true for any of those, and `summary()` counts every kind of difference.
- **`value_at` raises `IndexError` for a negative position**: a negative `row`/`col`/`depth` is out of range like any other position, so it is reported as an `IndexError` and not as a conversion overflow. `lookup()` matches *axis values* (not grid positions) and returns `None` for a coordinate that is not an axis value; `value_at()` is the by-grid-index accessor.
- **`cell_regex` is a prefilter; look-around widens instead of failing.**
  Rust `regex` lacks look-around, so a pattern whose only error is look-around
  has `(?=...)`, `(?!...)`, `(?<=...)`, and `(?<!...)` groups stripped to a
  wider regex. Removing assertions never under-selects; Python emits a
  `UserWarning` naming both patterns. Invalid remaining patterns still raise
  `ValueError` before file I/O.
- **`max_memory_bytes` is a Linux process-RSS ceiling.** When set, the parser
  preflights large input/decompression allocations and runs a small monitor
  thread that cancels the parse when `VmRSS` exceeds the positive limit,
  returning `ParseLoadError::Memory` (`MemoryError` in Python) instead of
  letting the process OOM-abort. Without the limit no monitor thread starts.
- **Large parses hand freed heap back (`core::alloc::release_free_memory`).**
  glibc keeps freed memory resident, so `parse_file` of an input >= 4 MiB
  calls `malloc_trim(0)` when it ends (success or failure), and the binding's
  `Document` trims on drop when it held the last view of a large document's
  cells (`Shared::is_unique`; clones and documents with live handles skip it).
  `liberty_tools.release_memory()` trims on demand.
- **`memory="low"` streams and compacts (`core/src/liberty/streaming.rs`).**
  A top-level scanner with `Lexer::skip_braces` semantics (strings, `#`,
  `//`, `/* */`, bare-word `\` escapes; a `#` inside a word is not a comment)
  copies the header, library-level items and selected `cell`/`scaled_cell`
  groups into a compacted text; unselected groups leave only their
  newlines. `skip_braces_fast` jumps a group inside the window; the byte
  state machine carries the one straddling a boundary. After the ordinary
  slice parse, `cell_spans` map back through `(kept, source)` segments and
  `source_len`, `source_hash` (streamed `fast_source_hash`) and `digest`
  describe the full input: low documents must equal fast ones, writer
  included (`tests/test_liberty_streaming.py`).
- **`index_dir` = cell-range index (`core/src/liberty/range_index.rs`).**
  The build pass is the streaming compactor in recording mode
  (`Compactor::recording`: every depth-1 cell's source range from its
  statement start, newline count, kept range) fed by `CheckpointReader`, a
  raw zlib-rs inflater (`__internal-api`: `Z_BLOCK`, `data_type`, `prime`,
  `set_dictionary`) that records zran checkpoints. Segments must tile the
  text exactly (`RangeIndex::is_consistent`); a hit rebuilds the very
  compacted text `memory="low"` would, so documents equal full parses
  (`tests/test_liberty_range_index.py`). The index format is private and
  versioned by its magic (`LTCRIDX1`); bump it on any layout change.
- **`input_info` never parses** (`core/src/liberty/input_info.rs`): plain
  size from `st_size`, BGZF from block ISIZEs (18 + XLEN + 4 bytes read per
  block), gzip from `text_size_from_parts` over the header, trailer and at
  most 4 MiB. `floor_bytes` (text + compressed for gzip) is what every parse
  holds; `TABLE_PARSE_FACTOR` / `STRUCTURE_PARSE_FACTOR` are measured upper
  factors. `parse_files` (Python) admits parses by those estimates under one
  shared ceiling and refuses a file whose floor exceeds the budget.
- **`.lib.gz` text size comes from `gzip_pipe::single_member_text_size`.**
  `ISIZE` is the size mod 2^32: it is exact while a second wrap would exceed
  a 64:1 ratio, else the stream's first 8 MiB of output picks the multiple.
  Both the pipeline and `decompress_gzip_slice` preallocate that size with
  `try_reserve_exact` (no size cap, no abort on refusal) and fall back on a
  length mismatch; never reintroduce a fixed preallocation cap, which sent
  text over 1 GiB to a doubling buffer at ~2x the text in RSS.
  `progress` cancellation is unchanged; a memory cancellation is distinguished
  by the flag on `ParseProgress`.
- **`skip_tables=True` is the structural parse.** It keeps cells, pins, arcs
  and scalars identical but skips floating-point table bodies at the byte
  level; the lexer's skipper honors strings and comments and still updates
  line/column and the source hash. Table lists come back empty. Measured on
  the IHP sg13g2 standard-cell library: 23.8 ms → 15.3 ms (36% faster) with
  identical structural output.
- **`skip_kinds` byte-skips selected table kinds without dropping containers.**
  `TableSkip` resolves documented family aliases (`cell_delay`, `transition`,
  `constraint`, `output_current`, `ccst`, `ccsp`, `retaining`,
  `receiver_capacitance`, `internal_power`, `ocv_sigma`, `ccsn`,
  `driver_waveform`, `electromigration`, `dynamic_current`) and exact table
  group names; unknown kinds raise before file I/O. Timing arcs,
  internal_power groups, CCSN stage scalars, electromigration groups, and
  dynamic_current/pg_current containers stay present with their skipped table
  or vector lists empty, matching `skip_tables=True` when every kind is
  skipped. Unknown kinds are validated even with `skip_tables=True`.
  The policy flows through sequential, parallel, gzip-pipeline, and late-item
  parsing, and exact `vector` skipping bypasses the slice table fast path so
  nested vector groups behave identically on all readers. `skip_tables=True`
  remains the all-kinds fast path (no table packing or storage sharing pass).
- **Minimum pulse width has two forms**: the `min_pulse_width_high`/`_low` pin attributes and a `min_pulse_width` timing arc with `rise_constraint`/`fall_constraint` tables. `pin.min_pulse_width()` normalizes both and reports which form it read in `MinPulseWidth.source`; the attribute form wins.
- **Cells with a `memory` group are clock-role memories**: `cell.memory()` exposes `type`/`address_width`/`word_width` plus every attribute, and the role model treats any cell with a memory group as a memory. Pins, buses and bundles carry `memory_read`/`memory_write` ports (`address`/`clocked_on`/`enable`).
- **`test_cell` reuses the cell-body parsers**: pins, buses, bundles, ff/latch and a nested statetable parse with the same functions as a cell body, so test pins get named forms and test buses resolve host-cell types first, then library types. Test-cell handles have no document, so `set_attribute` raises `RuntimeError` like any unattached handle.
- **`voltage_map` has two representations**: the pre-existing attribute rendering (`doc.get("voltage_map") == "VDD, 0.8"`) is unchanged, and the typed `doc.voltage_maps()` list carries the same rails. Both are populated on every parse path; `LibraryIndex` exposes the same pass-through.
- **Scaled cells live outside `cells`**: `scaled_cell` groups parse with the full cell parser but are never added to `cells`/`cell_spans`, so `timing_tables()`/`to_polars()` and the surgical writer are unchanged. `doc.scaled_cells()` lists `(operating_condition, cell_name)`; the `cells=[...]` filter matches the base name. The parallel path defers scaled spans and parses them after the cell pass, in file order.
- **Buses and bundles are full attribute owners**: `BusData`/`BundleData` carry `three_state`, `power_down_function`, `internal_powers`, `attributes` and `units` (set in `apply_units`), parse `internal_power` groups like a pin, and resolve their templates in `resolve_table_templates`. `visit_tables` passes their `internal_powers`, so `internal_power_tables()`/`to_polars(kind="power")` include bus/bundle energy under the container name in the `pin` column. The Python `Bus`/`Bundle` mirror every pin scalar accessor.
- **Cell-local `type` and bit-name resolution is a parse post-pass**: a cell may declare its own `type (...)` groups (`CellData.bus_types`, `cell.bus_types()`/`bus_type(name)`); library types stay on `Document`/`LibraryIndex`. `resolve_bus_types` runs beside `apply_units`/`resolve_table_templates` in `parse_document`, after deferred-cell assignment in the parallel path, and in `LibraryIndex::parse_cell_by_name` (against `header.bus_types`), so `bus.bit_names()` (cell-local type first, then library, formatted with `doc.bus_naming_style`, default `"%s[%d]"`) is identical on the sequential, parallel and indexed paths. `BusTypeData::bit_indices` prefers an explicit `bit_from`..`bit_to` range over `bit_width`/`downto`, capped at 65536.
- **Bus/bundle child pins inherit after the whole body**: `direction`, `three_state` and `power_down_function` fill from the container only when the pin declares none (explicit wins), so `direction` may follow `members(...)` or the pin groups. `members_from_args` splits on commas and whitespace, so `members ("A, B, C")` has no trailing commas. `pin_index_for_name` backs `Bus.pin`/`Bundle.pin`: an exact name always wins, else `BASE[IDX]` matches a slice pin `BASE[HI:LO]` containing `IDX` (`read_value` parses the slice form).
- **Pin-list syntax shares one body**: `pin (A, B, C) { ... }` in a cell/bus/bundle and `pg_pin (VDD1, VDD2) { ... }` parse once and clone under each remaining name (respecting `project_cells`). Clock roles see nested bus/bundle pins with their inherited directions, and a bus/bundle with no nested pins contributes itself under its own name (`cell_clock_role` in `core/src/liberty/clock_roles.rs` and the mirrored model in `def_tools/clock_roles.py`).

## LEF package (`lef_tools/`)

`lef_tools` owns the cell LEF parser and the shared tokenizer:

```
core/src/lef/lexer.rs     streaming LEF/DEF tokenizer (also used by `core/src/def.rs`)
core/src/lef/cell_lef.rs  MACRO / PIN / PORT / RECT model in microns
lef_tools/           Python wrapper and `lef-tools` CLI
```
### Key behaviors to preserve

- **LEF coordinates stay in microns.** `parse_lef` never applies a DEF's
  `UNITS DISTANCE MICRONS`; DEF-derived outputs stay in database units (DBU).
- **Python loads the technology stack alongside cell macros.** `parse_lef`
  exposes layer and via metadata from the Rust core. The macro filter applies
  only to macro bodies.
- **Routing-rule lookups live in the core.** `spacing_um` is the first
  unqualified scalar spacing. `min_spacing` uses the parallel run-length grid
  when supplied, and `min_cuts` returns a width-only count for a via on the
  wire. Other spacing table kinds and full cut qualifiers remain visible.
- **Technology layer subtypes supplement the base kind.** `LayerData.lef58_type`
  records the uppercase subtype from the first `TYPE` statement of the quoted
  `LEF58_TYPE` property (multi-statement values and a missing space before
  `;` still parse). Passivation layers keep their cut kind and stack order.
  `LayerData.cut_classes` records each quoted `LEF58_CUTCLASS` entry
  (`CutClassData`: name, `width_um`, optional `length_um`) in declaration order.
- **LEF 5.8 point syntax is accepted everywhere.** `RECT ( x y ) ( x y )` and
  parenthesized `POLYGON` vertices parse wherever a point appears; generated
  `VIARULE`s may list two layers (`cut_layer` is then `None`); a macro without
  `SIZE` parses with `has_size = false` and zero dimensions, and nested `TIMING`
  groups inside a macro are skipped without ending the macro.
- **Port polygons are collected; other unsupported geometry is flagged.**
  `RECT`s return from `port.rects()` and `POLYGON`s (layer, mask, bbox,
  points) from `port.polygons()` / Rust `polygons`, in both the legacy and
  options-based port paths; `port.layers()` lists each geometry layer once
  (rect layers first). `PATH`, `VIA` and `ITERATE` set
  `port.has_unsupported_geometry` while the supported shapes are still
  returned. Rects are normalized so `x0 <= x1` and `y0 <= y1`, but negative
  and out-of-boundary values are preserved — power rails routinely extend past
  the macro boundary.
- **Duplicate macros: the last definition wins**, and every duplicated name is
  reported once by `library.duplicate_macro_names()`.
- **Zero-copy slice lexing and intra-file parallel LEF parsing (`core/src/lef/cell_lef.rs`).**
  `parse_metadata_file` loads plain/gzip/BGZF/custom LEF inputs into a
  contiguous byte buffer (using parallel `pread` for uncompressed local files
  >= 4 MiB, `FastGzReader` / parallel `BgzfStreamReader` for `.lef.gz`), then
  parses with the zero-copy `LefLexer<'a>` (`SliceToken<'a>`, AVX2 `find_delim4`
  statement skipping, bit-exact Clinger `parse_ascii_f64_trimmed`, and
  `FastHashMap` internal indices). When `threads::budget() > 1` and the buffer
  is >= 128 KiB, macros after the tech header are speculatively parsed in
  parallel chunks split at `\nMACRO` candidates and inductively verified against
  exact chunk end offsets so comments, quoted strings, `BEGINEXT`, and mid-file
  declarations produce 100% identical output and errors to single-threaded mode.
- **Errors name the input.** Malformed LEF raises `ValueError` naming file,
  macro and pin; unreadable files raise an `OSError` subclass; unknown
  `library.macro()` / `macro.pin()` names raise `KeyError`.
- **`__version__` is the installed distribution version, with no git fallback.**
  CalVer releases (`YYYY.M.D`, same-day `YYYY.M.D.N`) ship the release version
  on HEAD until the next release, so `version.py` reads installed metadata and
  nothing else.

## DEF package (`def_tools/`)

`def_tools` owns the DEF pipeline and uses `crate::lef` for macro sizes:

```
core/src/def.rs           DEF parser, streaming reads, binary cache
core/src/def/hierarchy.rs Mapped multi-DEF definitions and top-level instance transforms
src/def.rs                DEF pyclasses/pyfunctions and the Arrow/Parquet writer (CSV/table writers are core's `write_*_impl`)
def_tools/cli.py          click CLI (`def-tools <command>`)
def_tools/instances.py    instance bbox dumper (`def-tools instances`, CSV/Parquet/table in microns)
def_tools/sdc.py          clock roots for `clock-instances` (adapter over `sdc_tools.clocks`)
def_tools/clock_roles.py  Liberty cell clock roles (through pins, endpoints, clock gates)
def_tools/timing_instances.py  DEF/Liberty instance resolution
timing_data/clock_data.py reader contract, discovery, and source selection
timing_data/otd.py        OTD (Open Timing Data) reader/writer over `src/otd.rs`
timing_data/report.py     clock role and domain CSV report
timing_data/cli.py        source-only reports (`sta-tools`)
def_tools/io_config.py    storage benchmark / IO policy config
tests/gen/design_gen.py   synthetic LEF/DEF/SDC design generator
```

### Key behaviors to preserve

- **No design files are committed.** Tests generate inputs with
  `tests/gen/design_gen.py`; assertions compare against the generator's
  `manifest.json`, never against values recomputed in the test — a parser bug
  and a generator bug must not cancel out. Details in
  `docs/test-collateral.md`. One exception: the tiny ngspice-generated
  nutmeg files under `tests/fixtures/nutmeg/` (decks kept beside them)
  are committed collateral, because real simulator output is the
  conformance target for that reader.
- **Two fixture kinds are not interchangeable.** Inline synthetic DEF/LEF
  written to `tmp_path` for one construct; generated designs for scale, cell
  mix and section proportions. `tests/test_real_world_def.py` and
  `tests/test_perf.py` use the generator. Tests marked `perf` are skipped
  without `--runperf`.
- **Instance bboxes need LEF macro sizes.** `instance_bboxes` calls
  `crate::lef::parse_library` for `SIZE`/`ORIGIN` and converts to the DEF's
  database units; it does not expose the LEF classes.
- **Instance columns are conditional on their inputs.** The canonical six
  (`instance,base_cell,llx,lly,urx,ury`) need only DEF+LEF; `is_seq` exists
  only when a Liberty library is supplied (`ff`/`latch` groups) and `is_clock`
  only when a clock source is supplied with `--clock-data`. Selecting a column whose input is absent is an error, never a
  silent false column. `is_seq` parses each
  library with `skip_tables=True`, one thread per library; only structural
  fields are needed.
- **Hierarchical instance dumps use explicit macro-to-DEF mappings.**
  The hierarchy caches one component list per file and traverses placements
  in pre-order. It anchors each child to its DIEAREA footprint and composes
  rotations and mirrors in the common DBU scale. CSV, Parquet, and table
  share the flat dump's column formatting. Clock net and pin resolution
  reads top-level connectivity.
- **Timing-data backends supply roles and domains.** A `timing_data` backend
  maps one file to a role (`c`/`d`/`u`/`z`) per net, pin or instance in
  `ClockData`. `def_tools.timing_instances` resolves those objects to instances
  using DEF and Liberty. Built-ins are `otd` and `names`. Any
  other backend name is a plug-in via the
  `open_eda_file_tools.clock_data` entry-point group, the
  `OPEN_EDA_CLOCK_DATA_BACKENDS` env var, or `register_backend`. Built-in
  names cannot be replaced.
- **External readers select their own formats.** Use `BACKEND:PATH` for
  plug-ins. OTD has its own specification and native reader
  (`docs/otd.md`, `src/otd.rs`).
- **OTD groups are independent, and the reader depends on it.** The body is
  `n` groups and `i` groups (`i <instance>` then its `p` lines); `w` lines
  belong to the object above them. `parse_otd` (`src/otd.rs`) cuts the input
  at lines starting with `n`/`i`/`e` and parses the blocks with rayon, one
  `Sink` per block, merged in file order. Never add a record that refers to
  another group or that makes group order significant — that needs a new
  format version. `docs/otd.md` is the normative spec; change it with the
  reader.
- **Challenge OTD schema additions.** Weigh what a consumer can do with a
  field against data duplicated from the design, the risk of stale values,
  and the cost of writing and reading the field. Define what omission means.
  A net's optional `driver_instance` and `driver_pin` pair names the driver
  in the design, including in a net-only OTD file.
- **OTD body numbers are fixed-point decimals** (no exponent); `real` with an
  exponent is used for numeric header fields. The reader validates
  decimals by byte scan and never converts window values.
- **The OTD `end <nets> <pins> <windows>` trailer is mandatory** and checked:
  no `end` means truncated, wrong counts or trailing records are errors.
- **An OTD file is one analysis corner.** Header values (`corner`, `process`,
  `voltage`, `temperature`) are single-valued; multi-corner data is one file
  per corner, never best/typ/worst triples in one file.
- **Backend missing and source malformed are distinct, and neither yields a
  column.** `ClockDataBackendError` exits 3, `ClockDataFormatError` exits 4;
  `is_clock` is never written as all-false for an unreadable source. Clock
  objects absent from the DEF and instances whose macro has no Liberty cell
  are reported (`ClockInstances.unmatched_*`, `.unclassified`), never guessed.
- **One role per object; clock dominates.** An OTD object is declared once.
  A backend whose source has several records per object must report `c` when
  any record is a clock record (real per-edge files tag every clock net as
  data too).
- **Clock nets mark their drivers, including sequential endpoints.**
  `clock_object_instances` in `core/src/def.rs` also marks explicitly
  selected output and clock-through pins. An endpoint's input never marks
  it. Names compare with DEF backslash escapes removed.
- **The binary cache is versioned.** Magic headers and `CACHE_VERSION` guard
  the on-disk format; components, raw net records, a fixed-offset net index, a
  name index and connectivity live in separate files so single-net queries read
  only matching records. Bump `CACHE_VERSION` when the layout changes.
- **Heavy work releases the GIL** via `py.detach(...)`; batch and parallelize
  in Rust (rayon), never by loading a whole DEF into Python.
- **All parallel native work runs inside `crate::threads::install`** (or
  `install_for`). That is what makes `set_threads(n)` / `--threads N` a real
  CPU cap: the default is all logical CPUs, and the limit works even after
  rayon's global pool has started (`RAYON_NUM_THREADS` does not). A new
  `par_iter` outside it silently ignores the user's limit. CLIs call
  `set_threads` before any native work, Liberty parsing included.
  `install`/`install_for` are re-entrant: on a thread that already belongs to
  one of our pools they run the work as is, so a nested install keeps the
  outer budget and never starts a second pool. Hence every `pub` helper that
  runs rayon work installs itself (`parse_components`, `render_rows`,
  `process_net_record_batch`, ...) with no cost when the caller already did.
- **The core crate has three visibility tiers.** Documented API (plain `pub`,
  listed in `docs/ai-api.md` section 10); items the bindings use but that are
  not supported API (`#[doc(hidden)] pub`, free to change in any release); and
  everything else, `pub(crate)` or private. A new item starts in the third
  tier; promote it only when the bindings or the documented API need it, and
  a type that appears in a documented signature or field is documented too.
- **Scan and parse overlap only within the limit.** `for_each_flat_batch`
  (and `for_each_batch` in `core/src/def.rs`) runs the sequential scanner on
  its own thread one batch ahead using a ping-pong pair of recycled
  `FlatRecordBatch` contiguous buffers (eliminating per-record `Vec<u8>`
  allocations) and gives the parallel part `n - 1` workers; with `n = 1`
  nothing overlaps. On uncompressed local DEF files >= 4 MiB with
  `threads::budget() > 1` and no custom opener, CSV and table writers use a
  32 MiB windowed parallel `pread` direct-slice fast path (verifying no `"` or
  `#` in the window, splitting on unescaped `;`, fusing parse + pure-integer
  DBU-to-micron CSV rendering per slice, and overlapping file writes on a
  dedicated writer thread), falling back seamlessly to `DefScanner` if quotes,
  comments, or stray tokens appear.
- **Output never depends on batching or thread count.** Batches parse in
  parallel chunks and are reassembled in record order; the first error in
  record order is the one reported. Long connection lists split only at a
  `(` that follows `)` (`split_connection_list`), never inside quotes.
- **The tokenizer scans slices with SIMD, not bytes.** `core/src/lef/lexer.rs`
  uses runtime-dispatched single-pass AVX2 delimiter finders (`find_delim4` for
  `;`/`"`/`#`/`\` and `find_delim5` adding `+` to prevent quadratic escape
  rescans), single-pass AVX2 `count_parens`, zero-alloc `next_token_into`,
  `skip_section_fast`, and `read_records_into_flat_batch`; records the caller
  does not need are skipped without copying, and a `-` record outside the
  sections a pass reads is skipped whole, so names like `NETS` inside
  VIAS/PINS records are never read as section keywords. The connectivity pass
  keeps only a net's connection list (`read_until_plus_or_semicolon`), never
  its routing. Hot internal DEF tables (`MacroMap`, `net_map`, PDN layer/net
  maps, and `ConnectivityBuilder` interners) use `hashbrown` with `FxBuildHasher`,
  and `ConnectivityBuilder::add_nets` parallelizes within giant power nets.
- **Section record counts are advisory.** Like the reference parser, DEF readers
  parse records to each section's `END` marker (`next_record` in `core/src/def/
  pdn.rs`); stale counts in `COMPONENTS`, `PINS`, `VIAS`, `NETS`, `SPECIALNETS`
  and `NONDEFAULTRULES` are accepted, and `read_width_rules`/`ViaTable::read_section`
  do not bound loops by them.
- **Connectivity is flat and id-based** (`core/src/connectivity.rs`). Instance
  ids `0..component_count` follow COMPONENTS order (duplicates keep both
  entries; nets resolve to the last definition); names seen only in nets get
  later ids in first-seen order; `PORT = u32::MAX` is `( PIN name )`. Adjacency
  lists entries in net order, then connection order, and is built sequentially.
  `+ SYNTHESIZED` connections are accepted. A single COMPONENTS section after
  NETS/SPECIALNETS is fine (their records are held until it ends); a second
  COMPONENTS section, once nets were resolved, is an error naming the byte, in
  the DEF-backed readers and in cache creation alike. Clock trace, clock-object resolution
  and `clock-instances` all run on it; do not add per-connection strings.
- **Single-net scans and the cache share route geometry.** `parse_net_shapes_record`
  (`core/src/def.rs`) drives the direct scan, the Python iterator and the cache
  query. The optional `width_rules.bin` sidecar preserves DEF nondefault and
  taper-rule widths and older caches can be opened without it.
  `read_route_point` resolves `*` against the previous point (an error
  when there is none), optional extension values, `VIRTUAL` (previous point
  updated, no shape) and `MASK`; `RECT ( dx dy dx dy )` deltas and net-level
  `+ RECT layer pt pt` both yield `shape_type = "RECT"` rows with normalized
  corners and `width = 0`; after a via the layer is unknown until the next
  `NEW`/status keyword, and those segments are skipped and counted. Route
  pieces the reader cannot place are counted (`after_via`, `polygon`,
  `subnet` for subnets that carry wiring), never attributed to a guessed
  layer; the CLI warns when any count is non-zero, and the writers/iterator
  return/expose the counts. Net-level `+ SHAPE`, `+ STYLE` and `+ MASK`
  continue the current path; a status followed by a layer starts one; every
  other net-level keyword ends it. A status with no layer (DEF 5.8
  `+ FIXED + RECT ...`) starts no path: it is the `route_status` of the next
  `+ RECT`/`+ POLYGON`/`+ VIA` only, and a `+ RECT` without one is `ROUTED`,
  as in the DEF reference parser (`def.y`). Bare words outside a path are
  ignored. The compact Rust PDN parser shares point and wire-bound arithmetic,
  resolves via transitions with the unified via table, and stores polygons,
  diagonal endpoints, and via arrays without expanding them. It skips regular
  `NETS` ahead of `SPECIALNETS` and stops at `END SPECIALNETS`. Repeated
  special-net records share a net ID and keep the first supplied value for
  each metadata field. The parser merges independent route chunks in source order.
  Coordinate arithmetic is checked: out-of-range values are errors
  naming the DEF byte, never wrapped.
- **`__version__` is the installed distribution version, with no git fallback.**
  CalVer releases (`YYYY.M.D`, same-day `YYYY.M.D.N`) ship the release version
  on HEAD until the next release, so `version.py` reads installed metadata and
  nothing else.

## SDC package (`sdc_tools/`)

`sdc_tools` extracts the clocks an SDC creates:

```
core/src/sdc/       tclsh >= 8.6, safe interpreter, stub prelude
core/src/sdc.rs     create_clock / create_generated_clock records
sdc_tools/clocks.py Python wrapper and clock dataclass
sdc_tools/clock_tree.py  forward trace from clock roots through DEF connectivity
sdc_tools/cli.py     `sdc-tools clocks` / `sdc-tools clock-cells`
```

### Key behaviors to preserve

- **SDC runs in a real Tcl interpreter, never a subset parser.** The file is
  evaluated in `interp create -safe`; SDC commands are stubs that record their
  arguments, and a `proc unknown` inside the slave records every unimplemented
  command and returns `{}`, so `set_clock_groups`, `set_false_path` and vendor
  commands never abort a run.
- **Tcl >= 8.6 is an environment prerequisite.** `TCLSH` overrides discovery;
  otherwise `tclsh8.6`, then `tclsh`. There is no static-parser fallback.
- **Collections stay symbolic**: `port:clk`, `pin:div/Q`, `net:clk`,
  `cell:u1`. Resolving names against DEF/LEF/Liberty is a separate pass.
- **The Tcl prelude emits length-prefixed UTF-8 fields.** Keep it Tcl
  8.6-compatible and preserve symbolic collections as separate endpoints.
- **Clock-tree cells come from connectivity.** `def::clock_tree_cells` seeds
  nets from SDC roots and follows combinational cells from input to output.
  Endpoint inputs stop the trace. An endpoint that drives a clock net is
  included. Each instance's nets are expanded on the first visit, so the
  queue stays O(nets + connections) here and in `traverse_clock_instances`.
- **One Liberty clock-role model, shared.** `def_tools/clock_roles.py`
  (`CellClockRole`) feeds both the SDC trace and clock-data resolution. An
  endpoint is a non-ICG cell with `ff`/`latch` or a `clock : true` pin
  (memories). Pins nested in buses/bundles count with their inherited
  directions; a bus/bundle with no nested pins contributes itself under
  its own name (the Rust mirror is `core/src/liberty/clock_roles.rs`). An integrated clock gate (`clock_gating_integrated_cell`) is
  *not* an endpoint: its only clock-through input is its clock pin, so the
  trace passes CK→GCK and a clock on the enable/test pin never marks it.
  `is_seq` is unchanged (ICGs have a latch, so they are `is_seq`).
- **The trace is pruned to clock pins by default.** The backward pass in
  `def::clock_tree_cells` keeps paths reaching clock pins. Sequential
  drivers on explicit clock roots are also kept. `prune=False` or
  `--no-prune` keeps every touched candidate.
- **Liberty metadata parses one thread per library.** Workers in
  `def_tools/clock_roles.py` return small role or sequential-flag mappings.
  The native parser releases the GIL. Merging mappings in input order gives
  later libraries precedence for duplicate cell names.
- **The safe interpreter hides `exec`, `open`, `source`, and `load`.**

## PEX package (`pex_tools/`)

`pex_tools` reads SPEF and DSPF:

```
core/src/pex.rs        SPEF/DSPF parser: parallel pread / FastGzReader / BGZF, zero-copy
                       *NAME_MAP, single-pass parallel chunk parsing & 4 MiB overlapped streaming
src/pex.rs             PyO3 bindings over core::pex
pex_tools/__init__.py  Python API (`header`, `summaries`, `histogram`, `parse`)
pex_tools/cli.py       `pex-tools summary|histogram|nets`
docs/pex/              format notes; MIT Parser-SPEF docs; `local/` is gitignored
```

### Key behaviors to preserve

- **Header and `*NAME_MAP` are sequential; net blocks are parallel.**
  `SummaryMode::Parallel` loads the file (parallel Unix `pread` for
  uncompressed local files >= 4 MiB, `FastGzReader` / parallel
  `BgzfStreamReader` for `.spef.gz`), borrows `*NAME_MAP` slices directly from
  the buffer (`BorrowedNameMap`), splits at `*D_NET`/`*R_NET`/`*D_PNET`/`*R_PNET`
  line boundaries without a separate `index_blocks` pass, and parses chunks in
  parallel with Rayon using SIMD `memchr` line/`$` scanning and bit-exact
  Clinger `parse_ascii_f64_trimmed`; results keep exact source order.
  `SummaryMode::Stream` uses a flat `OwnedNameMap` arena and processes bounded
  4 MiB complete-net batches (overlapped reader + parallel chunk parse when
  `threads::may_overlap()`, strictly single-threaded when `budget() == 1`).
- **SPEF and DSPF share the section skeleton.** DSPF is distinguished by
  connection attributes (`*C x y`, `*L`, `*S`, `*D cell`) and `$` comments;
  both are parsed.
- **`$` extensions are preserved verbatim** on caps, resistors and
  connections (`ext`), so layer/coordinate metadata is not lost. `//` and
  `/* ... */` comments are accepted.
- **Names resolve through `*NAME_MAP`** using the header delimiter; unresolved
  tokens stay as written.
- **Physical (`*D_PNET`/`*R_PNET`) and reduced-RSPF sections are skipped**;
  they are not silently interpreted as electrical nets.

## SPICE package (`spice_tools/`)

`spice_tools` reads SPICE-family netlists at placeholder scope:

```
core/src/spice.rs    structural model over `spice-netlist-syntax` (title, dialect,
                     subckts/ports/params, instances, directives)
crates/spice-netlist-syntax/  Canonical SPICE grammar (tokenizer, parser, IR, dialect
                     detection); path crate shared by `core` and `spice-netlist-ls/`
spice-netlist-ls/    Federated standalone offline crate (`spicefmt` + LSP);
                     own workspace, `Cargo.lock`, `vendor/cargo`, version, release train
src/spice.rs         SPICE pyclasses and pyfunctions
spice_tools/         Python wrapper and `spice-tools` CLI
docs/spice/          reference notes (sources referenced, not copied)
```

### Key behaviors to preserve

- **SPICE grammar has one canonical copy.** Tokenizing, continuations,
  comments, dialect detection, and statement parsing live in
  `crates/spice-netlist-syntax` (extracted from `spice-netlist-ls`, MIT;
  originally published on crates.io as `0.1.0` by the same author).
  Both `core` and `spice-netlist-ls/` depend on it by path, never by
  registry version, so SPICE builds need no crates.io index or download.
  Grammar fixes go in `crates/spice-netlist-syntax` (not `core/src/spice.rs`)
  and serve both consumers immediately; `crates/spice-netlist-syntax` changes
  also trigger the LS test suite in `scripts/test_changed.py`.
- **`spice-netlist-ls/` stays isolated from the root package.** It is its own
  Cargo workspace with `spice-netlist-ls/vendor/cargo/` (redirected via
  `spice-netlist-ls/.cargo/config.toml`). Always run Cargo for it with
  `cwd = spice-netlist-ls/`, never `--manifest-path` from the root. It must
  stay excluded from root `Cargo.toml`, `Cargo.lock`, `vendor/cargo`, wheel,
  sdist (`[tool.maturin] exclude`), `ruff`, `ty`, and `.dockerignore`.
  Releases use `spice-netlist-ls-v*` tags (disjoint from root `vYYYY.M.P`).
- **Placeholder scope only:** title, dialect, subckts/ports/default
  params, top-level instances, directives. No hierarchy resolution,
  `.include` following, expression evaluation, connectivity, linting,
  or formatting. Values stay exactly as written.
- **Spectre keyword subckts use the same parser model.** The syntax crate
  parses `[inline] subckt NAME [(ports)] params` / `ends [NAME]` alongside
  `.subckt`/`.ends` (works under any dialect override), cleans wrapper parens
  from ports, splits header params with `find_param_start`, and preserves
  style fields on `Subckt` for the formatter. Backslash line continuation and
  leading `+` join through `logical_line_spans`; inline comments are stripped
  per physical line before joining so comments never swallow continued
  tokens. `simulator lang=spice`/`spectre` headers switch dialect per section
  in `parse_str` (mixed files work; `--dialect` is the pre-switch fallback).
  A Spectre `parameters ...` line in a subckt body is folded into
  `SubcktData.params` in source order and yields no instance/directive.
- **The wrapper owns the title rule.** The first content statement is
  the title unless its first physical line starts with `.`, `*`, `//`,
  `+`, `simulator lang=`, `subckt`, `inline subckt`, or `parameters` (a
  flat deck's first card is its title, as in a simulator).
  `.control`/`.endc` and `.protect`/`.unprotect` interiors are skipped
  (boundaries kept as directives); a top-level `.end` is kept and stops
  the file.
- **Top-level lists are top-level only.** `SpiceFile.instances()` /
  `directives()` never flatten subckt bodies; nested directives belong
  to their subckt. A nested `.subckt` inside a body is an error naming
  it. Duplicate subckt names are kept; `subckt(name)` is
  ASCII case-insensitive and returns the last declaration. An empty
  `.subckt` name is an error naming its line.
- **`positional` is the full card.** `nodes`/`model_or_value` keep the
  shared parser's formatter heuristic (it truncates a five-terminal MOS
  to four nodes and leaves the real model as a valueless param);
  `positional` keeps every token before the first `name=value`.
  Spaced `w = 1u` spellings are merged during conversion, and Spectre
  parenthesized node lists are stripped of their listing parens. Directive
  names are lowercased during conversion; `//` lines, orphan `+`
  continuations, and `simulator lang` headers are not records; an
  unterminated `.control`/`.protect` block is an error. Spectre `parameters`
  body lines contribute to `Subckt.params`, leaving `instances()` /
  `statements()` free of a `parameters` pseudo-instance.

## Waveform package (`waveform_tools/`)

`waveform_tools` reads waveform files: signal values against time or
frequency. It starts with nutmeg (ngspice raw output). It is not part
of `spice_tools`: netlists are structure, waveform files are measured
values, and the packages stay separate.

```
core/src/nutmeg.rs   nutmeg parser (ASCII header, Values:/Binary:) and series measurements
src/nutmeg.rs        Nutmeg pyclasses, parse_nutmeg, NoEventError (bindings delegate to core)
waveform_tools/      Python wrapper and `waveform-tools` CLI
docs/waveform/       reference notes (sources referenced, not copied)
```

### Key behaviors to preserve

- **Modern hybrid layout only.** ASCII header, then ASCII `Values:` or a
  `Binary:` section of little-endian doubles, real or complex, with
  every plot section kept in file order. The 1986 pure-binary struct
  format is malformed input here, not a supported variant. `Command:`
  header lines are skipped and never executed.
- **Counts are validated before allocation.** `No. Variables` and
  `No. Points` are cross-checked against the variables and values
  actually present, indices must be sequential, and binary length is
  checked with checked multiplication. A huge claimed count against a
  tiny file is a named error, never a huge allocation. Values stay
  exactly as written; no resampling or unit conversion.
- **One series per variable, axis is the first variable.** Measurements
  validate the axis at measure time (finite, strictly monotonic in
  either direction). For a complex plot the axis is the real parts of
  the first variable, and any nonzero axis imaginary part makes
  measurements raise rather than be silently ignored.
- **`event` is one measurement with direction and window.**
  `event(threshold, direction="cross", start=None, stop=None)` finds
  the first sign change of `value - threshold` in the window;
  `all_events` returns every one in file point order. Direction is
  the slope dy/dx (`"rise"` / `"fall"` / `"cross"`), so it stays
  correct on a decreasing axis. Exact threshold hits count once;
  flat runs and tangent touches are not crossings. `value_at` never
  clamps or extrapolates.
- **No-event is typed, not a silent None.** Core `event` returns
  `Ok(None)` for no event and `Err` when the search cannot be made.
  Python maps `None` to `waveform_tools.NoEventError`, a `LookupError`
  subclass (not `ValueError`); `all_events` returns `[]`. The CLI
  fails non-zero with no traceback. Never print a guessed position.
- **The Signal layer composes in Python.** `waveform_tools/measure.py`
  wraps series as piecewise-linear `Signal`s with SPICE `.MEAS`
  vocabulary: `Window` replaces `FROM`/`TO`, `nth` replaces
  `RISE=n`, and results are typed records (`Crossing`,
  `Extremum`, `Bandwidth`). `average` is the trapezoidal
  integral over the window divided by its width, never a sample
  mean. `signals(plot, kind=...)` filters by the as-written kind
  case-insensitively. Operators are the expression language;
  there is no string evaluator. `phase` is per-point with no
  unwrapping.
- **`abs` and `magnitude` insert virtual axis points.** Sample-wise
  `abs` hides the zero dip between sign-changing samples and
  corrupts minima, averages, and events downstream. `abs`
  inserts the interpolated root and `magnitude` inserts each
  complex segment's closest-approach point. Refined axes
  resample exactly under the piecewise-linear model, so
  expression arithmetic still composes. Other nonlinear
  transforms stay sample-wise between points.
- **Duplicates are kept, lookup returns the last match.** Plot and
  variable lists keep every duplicate in file order; `plot(name)` and
  `variable(name)` return the last match, as `spice_tools.subckt()`
  and LEF duplicate macros do.
- **Real ngspice collateral is committed.** `tests/fixtures/nutmeg/`
  holds ngspice-generated `.raw` files (ASCII twin, binary twin, and a
  complex AC sweep) with the generating decks beside them. Tests
  assert analytic circuit behavior with tolerances, never exact
  header bytes. Provenance and hashes live in `docs/test-collateral.md`.
- **Future formats do not share this container.** VCD/FST-style event
  streams will be sibling readers under `waveform_tools` with their
  own core modules and types. Dense analog series (`Values`) must
  never absorb value-change events, or vice versa.

## Liberty spec reference

The authoritative Liberty syntax/semantics reference is `Liberty_User_Guides_and_Reference_Manual_Suite_Version_2017.06.pdf` (1458 pages, gitignored — local only). When parser behavior is ambiguous, consult it instead of guessing.

The PDF's printed TOC uses chapter-relative page numbers (e.g. `2-3`), which the Read tool can't use. Two gitignored sidecars map topics to **absolute** PDF pages (`pypdf` is a dev dependency; regenerate if missing):

- `liberty_spec_toc.txt` — section title → absolute page, from the PDF outline. Grep this first for "where is the section on X". Regenerate: walk `PdfReader(pdf).outline`, use `get_destination_page_number(item)+1`.
- `liberty_spec.txt` — full text dump for exhaustive keyword sweeps. Pages are `\f`-separated, so awk record number = absolute page. Regenerate: `pdftotext -layout <pdf> liberty_spec.txt`.

```bash
grep -i bus_naming_style liberty_spec_toc.txt                                   # section → page
awk -v RS='\f' 'tolower($0) ~ /bus_naming_style/ {print "page " NR}' liberty_spec.txt  # every mention → page
```

Then `Read` the PDF at that page range (`pages: "N-M"`, ≤20 pages/request) to see tables/figures rendered.
