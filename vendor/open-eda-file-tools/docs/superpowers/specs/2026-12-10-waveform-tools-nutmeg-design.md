# waveform_tools: nutmeg reader with measurements — design

Status: approved. Owner decisions recorded 2026-12-10: full modern
variants (ASCII + Binary, real + complex), measurements ship in the
first cut, all plots kept with explicit selection, `direction="cross"`
supported, and the three Builder calls below
ratified as written.

## Intent and why

Add a new peer package, `waveform_tools`, under the `open-eda-file-tools`
umbrella. It starts with one format: nutmeg, the Spice3/ngspice simulation
output format (`.raw`). Future formats such as VCD or FST would join as
sibling readers inside the same package. They would not share storage.

Measurements are a first-class goal, not a later add-on. The point of
reading simulation output is to answer questions about it: the value at a
time, where a signal rises or falls through a threshold, the extrema.

## Goals

- Parse modern ngspice nutmeg files: ASCII header, then either ASCII
  `Values:` or a `Binary:` section of doubles. Real and complex plots.
  Multiple plots per file, all kept in file order.
- Expose the parsed data in Python as a file object with plots, variables,
  and per-variable series.
- Ship core measurements in the first cut, computed in Rust core:
  `value_at`, a `through` threshold-crossing measurement (threshold,
  direction, optional start/stop window on the axis), `through_all`
  for every crossing in the window, minimum, maximum, first, and last.
- Provide a `waveform-tools` CLI with `summary`, `variables`, and
  `measure` commands.
- Keep every repo mandate: core owns parsing, bindings stay thin, no new
  dependencies, no committed design files, docs in sync in the same change.

## Non-goals

- Other waveform formats (VCD, FST, GHW). They are future sibling readers
  under `waveform_tools`, each with its own core module and data types.
- The 1986 Spice3 pure-binary struct format from the `sconvert` man page.
  Modern ngspice raw files carry an ASCII header before the binary data.
  That hybrid is the target. A pure struct binary fails as malformed.
- Writing nutmeg files back out. Plotting. Expressions over variables.
- Resampling, decimation, FFT, or unit conversion. Values stay as written.
- Pulse-width, delay, or rise-time composites. Callers combine crossings.
- Any shared internal container across analog and event-based formats.
  Analog series are dense values. Digital formats are change events.
  Neither is ever squeezed into the other's storage.

## Constraints from the repo

- One `pyproject.toml`, one Cargo workspace, one CalVer version. The new
  package and CLI register there like `spice_tools` and `pex_tools`.
- Parsing lives in `core/` (`core/src/nutmeg.rs`). The PyO3 bindings in
  `src/nutmeg.rs` only delegate and convert. No parser logic in bindings.
- Std-only Rust. No new crates, so the vendored offline build is untouched.
- Malformed input is an error, never a guess. This repo reports what it
  cannot compare or read. Counts in the header are validated against the
  actual data before allocation. Nothing allocates from an unchecked
  point or variable count.
- Tests use inline fixtures written to `tmp_path`. No `.raw` files are
  committed. Binary fixtures are built with `struct.pack` in the test.
- Docs sync in the same change: `CLAUDE.md`, `README.md`,
  `docs/ai-api.md`, `docs/cli.md`, a new `docs/waveform.md`, and
  `docs/waveform/README.md` reference notes (sources linked, not copied).

## Approaches considered

**A. Core module plus `waveform_tools` package (chosen).** Mirror
`pex_tools`: `core::nutmeg` parses and measures, `src/nutmeg.rs` binds,
`waveform_tools` wraps with `parse()` and a CLI. Fits every layout rule
already in `CLAUDE.md`. Measurements in Rust serve both the Python API
and the CLI from one implementation.

**B. Python-only prototype parser (rejected).** Fast to start, but it
breaks the core-owns-parsing rule, duplicates work later in Rust, and
handles binary doubles and large sweeps poorly in pure Python.

**C. Extend `spice_tools` (rejected).** The user decided nutmeg is not
conflated with SPICE netlist support. Netlists are structure. Nutmeg is
measured values. Separate package, separate types.

**D. Separate `crates/nutmeg-syntax` crate (rejected).** The SPICE grammar
crate exists because `spice-netlist-ls` shares it. Nutmeg has no second
consumer. A core module is the right size.

## Format scope (first cut)

Modern ngspice layout, verified against ngspice output descriptions:

- Header text lines: `Title:`, `Date:`, `Plotname:`, `Flags:` (`real` or
  `complex`), `No. Variables:`, `No. Points:`, optional `Dimensions:`,
  optional `Command:` lines, then `Variables:` with one
  `<index> <name> <type>` line per variable. Header keywords match
  case-insensitively, surrounding whitespace and CRLF are tolerated,
  and `Command:` lines are skipped, never executed. Unknown header
  lines before `Variables:` are skipped. Required per plot: `Plotname`,
  `Flags`, both counts, the `Variables:` block, and a data section.
- Then `Values:` (ASCII) or `Binary:` (raw little-endian doubles,
  `from_le_bytes`). Test fixtures pack with `<d`.
- ASCII values are a whitespace token stream, not line-shaped: point
  index, then one value per variable, wrapping anywhere. Point and
  variable indices must be sequential from 0 or the file is malformed.
  Complex values are one `real,imag` token.
- Binary values: no point indices. One vector per point, in variable
  order. Complex values are consecutive real/imag double pairs.
- Repeated plot sections repeat the full header, including `Title:`.
  All plots are kept in file order. The first plot's title and date are
  the file-level fields. Later repeats never overwrite them.
- Gzip: not in the first cut. Nutmeg files are normally plain. The
  reader can add gzip-by-magic later through `core::input` if a consumer
  appears.

## Data model (Rust core, then Python)

- `NutmegFile { title: Option<String>, date: Option<String>, plots: Vec<Plot> }`
- `Plot { name: String (Plotname), complex: bool, variables: Vec<Variable>,
  points: usize, data }` where `Variable { name: String, kind: String }`
  stores the type word as written (`voltage`, `current`, `time`, ...).
- Storage is per-variable columns after the row-major input is read,
  as an enum: `Values::Real(Vec<f64>)` or
  `Values::Complex(Vec<(f64, f64)>)`, one column per variable, each of
  length `points`. Columns keep variable order and duplicates.
  Nothing is resampled.
- Core `Series` is an owned column plus its axis column, built by
  `Plot::series(index)`. Measurements are methods on core `Series`.
  The bindings wrap that owned series and delegate.
- The first variable is the independent axis by convention (time or
  frequency). The reader records that as `axis_index = 0` and does not
  renumber or sort anything. Measurements validate the axis instead.

Python surface, mirroring `spice_tools.parse` and `pex_tools.parse`:

- `waveform_tools.parse(path) -> NutmegFile`. Unreadable raises `OSError`.
  Malformed raises `ValueError` naming the file, plot, and line or byte
  offset where practical.
- `NutmegFile.plots()` returns all plots in file order. `plot(selector)`
  selects one plot explicitly: an `int` must satisfy
  `0 <= i < len(plots)` else `IndexError` (negative indices are not
  accepted). A `str` selects by plot name, last match wins, else
  `KeyError`. Any other type raises `TypeError`. There is no implicit
  first-plot default; callers pass a plot or use `plots()[0]` knowingly.
- `Plot.variables()` returns the variable list. `variable(name)` returns
  a `Series`, last exact name match wins (see Builder calls). Unknown
  name raises `KeyError`.
- `Series` exposes `name`, `kind`, and `axis_name` as properties (the
  `spice_tools` style), `values()` and `axis_values()` as methods, and
  the measurements below. For complex plots, values are Python
  `complex`. `magnitude()` keeps the same name and kind. No
  `set_threads` is exported. Parsing is single-threaded.
- Every core measurement failure raises Python `ValueError`, following
  the `spice` binding mapping, not the `pex` all-`RuntimeError` mapping.
  Layout mirrors `pex_tools`. Error types mirror `spice_tools`.

## Measurements (Rust core implements, bindings delegate)

All measurements take the axis series and a target series from one plot.
They never clamp, extrapolate, or guess.

- `value_at(x)`: linear interpolation between the bracketing axis
  points. An exact axis point returns its exact value. Outside the axis
  range is an error. For complex series, real and imaginary parts are
  interpolated separately and a complex value is returned.
- `through(threshold, direction="cross", start=None, stop=None)`:
  the first axis position where the series rises or falls through
  `threshold` inside the optional axis window `[start, stop]`. When
  no such event exists in the window it raises `NoEventError` (see
  "No-event handling" below). `through_all(...)` with the same
  arguments returns every such position in file point order, or an
  empty list when there are none. Direction is
  `rise`, `fall`, or `cross` (a pass in either direction).
  Anything else is a `ValueError`.
  `start`/`stop` default to the axis ends. `start > stop` is a
  `ValueError`. Positions are linearly interpolated in the bracketing
  segment. This is one measurement with a direction and a window, the
  shape of an ngspice `meas ... when ... from=... to=...` query.
- Crossing definition: a sign change of `y - threshold` along the axis.
  Runs of points exactly on the threshold count once, at the first
  such point, and only when the nearest nonzero points on both sides
  have opposite signs. Flat runs on the threshold, tangent touches,
  and threshold hits at the first or last point with no sign change
  are not crossings. Direction is the sign of the slope dy/dx, so
  a rise means the value increases as x increases even when points
  are stored with a decreasing axis.
- `minimum()` and `maximum()` return the extreme value. For complex
  series they raise `ValueError`; use `magnitude()` first.
- `magnitude()`: a real `Series` of `sqrt(re*re + im*im)` per point,
  with the same name and kind. On a real series it raises `ValueError`.
- `first()` and `last()` return the first and last values as written,
  including on complex series. On an empty series they raise
  `ValueError`.
- Axis rules: the axis must be finite and strictly monotonic (either
  direction). A non-monotonic, duplicate, or non-finite axis raises
  `ValueError` at measurement time. Parsing itself stays permissive
  and returns values as written. For a complex plot, the axis is the
  real parts of the first variable, and measurements raise `ValueError`
  if any axis imaginary part is nonzero (see Builder calls).
- Target values used by a measurement must be finite. A non-finite
  target value inside the measured window raises `ValueError` instead
  of producing a guess. A zero-point plot measures as: `through_all`
  returns `[]`, `through` raises `NoEventError`, `value_at`, `minimum`,
  `maximum`, `first`, and `last` raise `ValueError`.
- Crossings and extrema on complex series raise `ValueError`. Callers
  use `magnitude()` when that is the quantity they mean.

### No-event handling (designed, not a silent None)

A measurement that cannot be made and a measurement that was made and
found nothing are different outcomes. They get different signals:

- Rust core: `through` returns `Result<Option<f64>>`. `None` means no
  event in the window. `Err` means the measurement cannot be made
  (bad axis, bad window, complex series, non-finite values).
- Python: `Series.through()` maps core `None` to `NoEventError`, a
  subclass of `LookupError` defined in the bindings and re-exported
  as `waveform_tools.NoEventError`. Its message names the series,
  threshold, direction, and window. Core `Err` maps to `ValueError`
  as usual, so callers can branch: `LookupError` is "searched, not
  found"; `ValueError` is "cannot search".
- `through_all()` never raises for no-event. It returns `[]`.
  Callers that prefer a non-raising singular form can use
  `through_all(...)` and take the first entry themselves.
- CLI: `measure --through` on no event fails through the normal
  `ClickException` path, exit non-zero, message stating that no
  crossing was found. It never prints a guessed position or `none`
  as if it were a result.

CLI, following the `spice-tools` shape with errors as `ClickException`:

- `waveform-tools summary FILE`: title, plot count, and per-plot name,
  flags, variable count, and point count.
- `waveform-tools variables FILE [--plot SELECTOR]`: index, name, type.
  The selector tries an integer index first, then a plot name.
- `waveform-tools measure FILE VARIABLE [--plot SELECTOR]` with exactly
  one of `--at X`, `--through T`, `--min`, or `--max`. `--through` takes
  `--direction rise|fall|cross`, `--from X`, and `--to Y`, and
  prints the first crossing position. No event is a `ClickException`
  failure (see "No-event handling"), not a printed `none`. Output follows the
  `key: value` lines of `spice-tools`. Failures are `ClickException`
  with a non-zero exit and no traceback.

## Validation and failure behavior

- Header counts are cross-checked: `Variables:` lines must number
  `No. Variables`, ASCII value groups must number `No. Points`, and the
  binary section must hold exactly `points * variables` values (times
  two doubles when complex). Trailing bytes after a binary plot are the
  next plot header or an error, never silent junk.
- Checked arithmetic on every count product. No allocation is sized
  from header counts until the input length confirms them.
- Missing `Binary:`/`Values:` section, unknown `Flags:` value, bad
  float token, and truncated data are each named errors.
- Duplicate variable and plot names are kept in the full lists.
  Lookup by name returns the last match (see Builder calls).

## Tests

- Inline ASCII real fixture: known values, `value_at` interpolation and
  exact-point cases, `through` rise/fall/cross with hand-computed
  positions, windowed `through` (start/stop clipping, `start > stop`
  error), min/max/first/last, and out-of-range errors.
- Crossing edge cases: exact endpoint hit counted once, flat run on the
  threshold, tangent touch, first-point-on-threshold, no crossing, and
  a decreasing axis (Python `through` plus Rust unit tests), and
  `direction="cross"` matching both slopes.
- Binary fixture built with `struct.pack` in the test: same values,
  same measurement answers as the ASCII twin.
- Complex fixture: pairs preserved, `value_at` returns complex,
  `magnitude()` series measures cleanly, crossings on complex raise.
- Multi-plot fixture: both plots kept in order, selection by index and
  by name, unknown name raises `KeyError`.
- Malformed cases: truncated binary, wrong point count, unknown flag,
  bad float, missing values section, non-sequential point or variable
  indices. Each raises `ValueError`.
- Measurement failures: non-monotonic, duplicate, and non-finite axis;
  non-finite target value in the window; `--min` on a complex variable;
  empty-series measurements. Each raises `ValueError`.
- No-event handling: `through` with no matching crossing raises
  `NoEventError` (assert it is a `LookupError`, assert its message
  names the variable and threshold, and assert it is not a
  `ValueError`); `through_all` in the same window returns `[]`;
  CLI `--through` with no event exits non-zero naming the miss.
  A windowed `through` that finds an event only outside the window
  raises `NoEventError` too.
- Format tolerance: `Dimensions:` and `Command:` lines, unknown header
  lines, CRLF files, and a repeated full header on the second plot.
- CLI tests with `CliRunner` for `summary`, `variables`, and `measure`,
  including exactly-one-measure-flag validation, unknown plot and
  variable names, and a failing measure that exits non-zero with no
  traceback.
- Rust unit tests in `core/src/nutmeg.rs` for the crossing algorithm
  edge cases listed above.
- Full gates after implementing: `cargo test --workspace`,
  `cargo fmt --all --check`, `uv run pytest -q` for the new and spice
  suites, `ruff check`, `ty check`, and
  `uv run --no-sync python scripts/check_vendored_crates.py`.

## Registration checklist (same change)

1. `core/src/nutmeg.rs` plus `pub mod nutmeg` in `core/src/lib.rs`.
2. `src/nutmeg.rs` bindings plus registration in `src/lib.rs`, and the
   new classes in `liberty_tools/_native.pyi`.
3. `waveform_tools/__init__.py`, `cli.py`, `version.py`, `py.typed`.
4. `pyproject.toml`: `waveform-tools` script entry and `waveform_tools`
   entries in the maturin `include` list. No Cargo dependency changes.
5. Docs: `CLAUDE.md` layout and a Waveform section, `README.md`,
   `docs/ai-api.md`, `docs/cli.md`, `docs/waveform.md`,
   `docs/waveform/README.md`.
6. Tests: `tests/test_waveform.py` and core unit tests.

## Builder calls made here (correct them at approval)

- Complex measurements are restricted to `value_at` and `magnitude()`.
- Complex axis: the axis is the real part of the first variable. Any
  nonzero axis imaginary part makes measurements raise `ValueError`.
  The imaginary part is never silently ignored. (Decided.)
- Rise and fall are defined by the slope dy/dx. Crossings are
  returned in file point order. (Decided.)
- Duplicate plot and variable names: lookup by name returns the last
  match, matching `spice_tools.subckt()` and LEF duplicate macros.
  (Decided.)
- `value_at` outside the axis range errors instead of clamping.
- No event is a typed outcome: singular `through` raises
  `NoEventError` (a `LookupError`), while `through_all` returns `[]`.
  Core keeps the distinction as `Ok(None)` versus `Err`.
- Gzip support waits for a real consumer.
- The pure-binary 1986 `sconvert` struct format is out of scope.

