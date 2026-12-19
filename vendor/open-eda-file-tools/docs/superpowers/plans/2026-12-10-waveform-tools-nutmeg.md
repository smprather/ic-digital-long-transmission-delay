# waveform_tools nutmeg Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add `waveform_tools` with a nutmeg (`.raw`) reader and core measurements (`value_at`, `through`/`through_all`, extrema), plus a `waveform-tools` CLI.

**Architecture:** Rust parser and measurements in `core/src/nutmeg.rs` behind `pub mod nutmeg`; thin PyO3 bindings in `src/nutmeg.rs` that delegate and convert errors spice-style (`ValueError`/`OSError`, plus typed `NoEventError`); Python package `waveform_tools` mirrors `spice_tools`/`pex_tools` layout. No new dependencies.

**Tech Stack:** Rust (std only in core), PyO3 0.28, Python 3.14, click via rich-click, pytest.

**Spec:** `docs/superpowers/specs/2026-12-10-waveform-tools-nutmeg-design.md`

## Global Constraints

- Core owns parsing; bindings never re-implement parser logic and convert errors outside `py.detach` closures.
- Std-only core code. No Cargo dependency changes; the vendored offline build stays untouched.
- Header counts are cross-checked against actual data before allocation. Checked multiplication on every count product.
- No-event is typed: core `through` returns `Result<Option<f64>>`; Python singular `through` raises `waveform_tools.NoEventError` (subclass of `LookupError`); `through_all` returns `[]`.
- `direction` values: `"rise"`, `"fall"`, `"cross"` (default). Anything else is `ValueError`.
- Tests are inline fixtures in `tmp_path` (binary via `struct.pack("<d", ...)`). No `.raw` files committed.
- Docs sync in the same change (see Task 5). No commit is made unless asked.

## Review Focus

- Windowed `through` where the only crossing sits outside `[start, stop]`: expected `NoEventError`, not the outside crossing and not a clamp to the window edge.
- Binary plot followed by a second plot header: expected both plots parsed, first title/date kept.
- Complex AC axis with a nonzero imaginary part: expected measurements raise `ValueError`, while `values()` still returns the pairs as written.
- Header claiming huge point counts against a tiny file: expected a named `ValueError` with no huge allocation.
- Decreasing axis with a rise-through query: expected the dy/dx meaning (value rises as x increases), pinned by test.

---

### Task 1: Core parser and measurements

**Files:**
- Create: `core/src/nutmeg.rs`
- Modify: `core/src/lib.rs` (add `pub mod nutmeg;` in alphabetical position)

**Interfaces:**
- Consumes: `crate::Error` (`Io` for unreadable, `Message` for malformed).
- Produces:
  - `pub fn parse_file(path: impl AsRef<Path>) -> Result<NutmegFile, Error>`
  - `pub struct NutmegFile { title: Option<String>, date: Option<String>, plots: Vec<Plot> }`
  - `pub struct Plot` with `name: String`, `complex: bool`, `variables: Vec<Variable>`, `points: usize`; methods `variable_index(&str) -> Option<usize>` (last match), `series(&self, index: usize) -> Series`, `axis_values(&self) -> Vec<f64>` (first-variable real parts).
  - `pub struct Variable { name: String, kind: String }`
  - `pub enum Values { Real(Vec<f64>), Complex(Vec<(f64, f64)>) }`
  - `pub enum Direction { Rise, Fall, Cross }` with `parse(&str) -> Option<Direction>`.
  - `pub enum Sample { Real(f64), Complex(f64, f64) }`
  - `pub struct Series` (owned column + axis) with `value_at(&self, x: f64) -> Result<Sample, Error>`, `through(&self, threshold: f64, direction: Direction, start: Option<f64>, stop: Option<f64>) -> Result<Option<f64>, Error>`, `through_all(...) -> Result<Vec<f64>, Error>`, `minimum/maximum(&self) -> Result<f64, Error>`, `first/last(&self) -> Result<Sample, Error>`, `magnitude(&self) -> Result<Series, Error>`.

- [ ] **Step 1: Write failing unit tests in `core/src/nutmeg.rs`** for: ASCII real parse, binary real parse, complex parse, multi-plot, count mismatch, truncated binary, `value_at` interpolation/out-of-range, `through` rise/fall/cross with window, endpoint/flat/tangent crossing rules, decreasing axis, non-monotonic axis error, empty series, `through` returning `Ok(None)` on no event.
- [ ] **Step 2: Run** `cargo test --offline -p open-eda-file-tools-core nutmeg` — expected FAIL (module missing).
- [ ] **Step 3: Implement** parser (whole-file bytes; header lines case-insensitive keywords, CRLF tolerated, `Command:`/unknown lines skipped; ASCII token stream with sequential index checks; binary via `from_le_bytes` with exact-count validation and checked products) and `Series` measurements per spec (sign-change crossing definition with zero runs, dy/dx direction, file-order results, finite/monotonic validation at measurement time, complex-axis imaginary check).
- [ ] **Step 4: Run** the same cargo test — expected PASS. Then `cargo fmt --all` on the new file.

### Task 2: PyO3 bindings and stubs

**Files:**
- Create: `src/nutmeg.rs`
- Modify: `src/lib.rs` (module registration following the `pex`/`spice` pattern)
- Modify: `liberty_tools/_native.pyi` (new classes, `parse_nutmeg`, `NoEventError`)

**Interfaces:**
- Consumes: Task 1 core types and `parse_file`.
- Produces: `_native.NutmegFile` (`title`, `date` properties; `plots()`, `plot(selector)`), `_native.NutmegPlot` (`name`, `complex`, `points`; `variables()`, `variable(name)`), `_native.NutmegVariable` (`name`, `kind`), `_native.NutmegSeries` (`name`, `kind`, `axis_name` properties; `values()`, `axis_values()`, `value_at(x)`, `through(threshold, direction="cross", start=None, stop=None)`, `through_all(...)`, `minimum()`, `maximum()`, `first()`, `last()`, `magnitude()`), `_native.parse_nutmeg(path)`, `_native.NoEventError` (created with `create_exception!`, base `PyLookupError`).

- [ ] **Step 1: Implement bindings** following `src/spice.rs` error mapping (`Io` keeps kind → `OSError` subclass, `Message` → `ValueError`), heavy work inside `py.detach` with conversion outside. `through` maps core `None` to `NoEventError` with series/threshold/direction/window in the message. `plot(selector)` accepts int or str; `bool` is rejected as a selector type error path via explicit check.
- [ ] **Step 2: Register** the module and exception in `src/lib.rs`; add `_native.pyi` declarations matching the Rust signatures.
- [ ] **Step 3: Run** `cargo check --workspace --offline` — expected PASS.

### Task 3: Python package and CLI

**Files:**
- Create: `waveform_tools/__init__.py`, `waveform_tools/cli.py`, `waveform_tools/version.py` (copy of `spice_tools/version.py` pattern), `waveform_tools/py.typed` (empty)
- Modify: `pyproject.toml` (`waveform-tools = "waveform_tools.cli:main"` script; `waveform_tools/*.py` and `waveform_tools/py.typed` in maturin `include`)

**Interfaces:**
- Consumes: Task 2 `_native` names.
- Produces: `waveform_tools.parse`, `NutmegFile`, `NutmegPlot`, `NutmegVariable`, `NutmegSeries`, `NoEventError`, `__version__`; CLI commands `summary`, `variables`, `measure` per spec.

- [ ] **Step 1: Write `__init__.py`** mirroring `spice_tools`: import native names, `parse()` thin wrapper with docstring stating scope and no-event behavior.
- [ ] **Step 2: Write `cli.py`** mirroring `spice_tools/cli.py`: `_parse_or_fail`/`ClickException` wrapping (including `LookupError`), selector tries int then name, `measure` requires exactly one of `--at/--through/--min/--max`.
- [ ] **Step 3: Run** `uv run maturin develop --release` then a python import smoke — expected PASS.

### Task 4: Python tests

**Files:**
- Create: `tests/test_waveform.py`

**Interfaces:** Consumes Tasks 1–3. Produces the spec's test list: ASCII/binary twins with equal answers, complex + `magnitude()`, multi-plot selection, malformed cases, crossing edge cases, decreasing axis, no-event (`NoEventError` is `LookupError`, not `ValueError`; `through_all == []`; windowed miss), CLI summary/variables/measure including failures without tracebacks.

- [ ] **Step 1: Write the tests** from the spec's Tests section verbatim in coverage.
- [ ] **Step 2: Run** `uv run pytest tests/test_waveform.py tests/test_spice.py -q` — expected PASS.

### Task 5: Docs sync and full gates

**Files:**
- Modify: `CLAUDE.md` (layout lines + Waveform package section), `README.md`, `docs/ai-api.md` (new section), `docs/cli.md`, `BUILD.md` only if a crate-count line is affected
- Create: `docs/waveform.md`, `docs/waveform/README.md` (referenced sources, no copied text)

- [ ] **Step 1: Write docs** from the implemented signatures (no aspirational entries).
- [ ] **Step 2: Run gates:** `cargo test --workspace --offline`, `cargo fmt --all --check`, `uv run pytest -q` (new + spice at minimum; full suite if time), `uv run ruff check .`, `uv run ty check`, `uv run --no-sync python scripts/check_vendored_crates.py` — expected all PASS, with any failure reported as-is.
- [ ] **Step 3: Rebuild sdist check** if `pyproject.toml` include changed: `maturin sdist`, confirm `waveform_tools/` files present in the tarball.

## Self-review

- Spec coverage: format scope → Task 1; data model/API → Tasks 1–3; measurements incl. window and direction → Task 1 + tests Task 4; no-event mechanism → Tasks 1–3 + Task 4 tests; validation → Task 1; registration checklist → Tasks 2–3; docs list → Task 5; tests list → Tasks 1 and 4. No spec section lacks a task.
- Type consistency: core names (`parse_file`, `NutmegFile`, `Plot`, `Series`, `Direction`, `Sample`, `Values`) match binding and Python names in Tasks 2–3 (`parse_nutmeg`, `NutmegPlot`, `NutmegSeries`, `NoEventError`).
- Review Focus items each map to a test: windowed miss (Task 4 no-event), second plot after binary (Task 4 multi-plot over binary), complex axis imag (Task 4), huge counts (Task 1 unit + Task 4 malformed), decreasing axis (Tasks 1 and 4).
