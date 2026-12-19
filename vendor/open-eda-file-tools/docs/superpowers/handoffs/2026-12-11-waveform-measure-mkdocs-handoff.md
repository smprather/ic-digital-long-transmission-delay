# Handoff: waveform measurements implemented + MkDocs site (2026-12-11)

State: **nothing committed or pushed.** All work below sits in the
working tree for user review. Never commit/push without explicit ask.
Pre-existing untracked user files (`.claude/`, `.gemini`, `.mcp.json`,
the 2026-12-10 handoff) were left untouched.

## What happened this session

1. Designed a Python measurement front end for `waveform_tools`
   (prototypes first), inspired by SPICE `.MEAS` / HSPICE `.MEASURE`.
2. User renamed `through` to `event` ("that was a bad name"), asked
   about units, kind filtering (`signals(plot, kind="voltage")`),
   complex AC handling, and the `abs()` virtual-point corner case
   (user debugged that class of bug at AMD ~20 years ago).
3. User said "ok, go" with "just make it work first, performance
   sweeps later", then asked for many tests with ngspice decks,
   then chose MkDocs (over Great Docs) plus its llms/SKILL ideas.

## Breaking rename: through -> event

- Rust core `core/src/nutmeg.rs`: `Series::through` ->
  `Series::event`, `through_all` -> `all_events` (signatures and
  semantics unchanged; singular returns `Option<f64>`, plural `Vec<f64>`).
- Bindings `src/nutmeg.rs` pymethods renamed; stub
  `liberty_tools/_native.pyi` updated the same way.
- CLI flag `--through` -> `--event` in `waveform_tools/cli.py`.
- Tests, `docs/waveform.md`, `docs/ai-api.md`, `docs/cli.md`,
  `README.md`, and the waveform bullets in `CLAUDE.md` updated.
- No alias remains. `hasattr(series, "through")` is False (tested).

## New module: waveform_tools/measure.py (~1290 lines)

Python-side `Signal` layer over the Rust series kernel. Exports in
`waveform_tools/__init__.py`: `Signal`, `Window`, `Crossing`,
`Extremum`, `Bandwidth`, `Report`, `get_signal`, `signals`.

- `Signal`: piecewise-linear view of one series or expression.
  Arithmetic `+ - * /` (Signal or scalar, reflected forms incl.
  `__rtruediv__`), unary `-`. Same axis range required; refined
  axes resample by interpolation (exact under the model); real
  and complex never mix (`ValueError`). `sig[x]` = `value_at`,
  `sig[window]` = `slice`. `kind` property carried from series.
- `Window(start=None, stop=None)` inclusive, SPICE `FROM`/`TO`;
  `Window.between`, `resolved(axis_min, axis_max)`.
- Statistics: `average`/`integral`/`rms`/`stdev` are trapezoidal
  with edge interpolation (`average` = integral/width, never a
  sample mean; zero-width raises `ValueError`, including for
  `integral`). `median` is a sample median over the slice.
  `minimum_in`/`maximum_in` -> `Extremum(x, value)` (first in
  file order wins ties), `peak_to_peak`, `peak` = `maximum_in`.
- Events mirror the Rust algorithm exactly (sign change of
  `y - threshold`; exact-threshold runs count once at first point
  only when neighbor signs differ; direction = slope dy/dx):
  `crossings`, `all_events` (alias), `event(..., nth=1)` -> 
  `Crossing` (SPICE `RISE=n`), `event_after` (`TD` role; filters
  axis-value `>= x`), `crossing_between`/`crossings_between`
  (difference-zero), `delay`, `delay_between`.
- Timing: `rise_time`/`fall_time` (levels are fractions of the
  window span; a clipped rise still measures; flat windowspan
  raises), `pulse_width(s)`, `period(s)`, `duty_cycle`.
- Frequency: `peak`, `bandwidth(level_db=-3.0)` -> `Bandwidth`
  (`NoEventError` if a side never falls to the level; level 0 ok
  only degenerately), `gain_db_at` (zero -> `-inf`).
- Transforms: `abs()` inserts a virtual zero point at each
  interpolated sign-change root; `magnitude()` inserts each
  complex segment's closest-approach point. Other transforms stay
  sample-wise: `phase` (per-point `atan2`, degrees default, **no
  unwrapping**), `real`, `imag`, `db` (20log10 default,
  `power=True` 10log10, negative power raises, zero -> `-inf`),
  `derivative` (one-sided ends; <2 points raises),
  `cumulative_integral`, `deriv_at`.
- Helpers: `as_signal`, `get_signal`, `signals(plot, kind=None)`
  (case-insensitive kind filter, duplicates kept by index),
  `combine`, module twins for every method, `Report` (named
  results, overwrite wins), unit scalers `ns/us/ms/hz/khz/mhz/ghz`
  (input readability only; file units stay canonical floats).
- Deferred on purpose: string `evaluate()` expressions (operators
  are the expression language), phase unwrapping, performance
  tuning (user said correctness first).

## Tests and ngspice collateral

- `tests/test_waveform_measure.py`: original Signal suite plus
  ~30 synthetic edge cases (empty/single-point, bad/non-monotonic
  and imaginary axes, non-finite inside/outside windows, boundary
  crossings, decreasing-axis slices, abs/magnitude virtual points,
  db/phase edges, reflected ops, fall pulses, duty subsets,
  bandwidth edges, duplicates, no-`through` guard) and 3
  collateral tests. Waveform test files total 74 tests.
- New decks in `tests/fixtures/nutmeg/` (ngspice-47, `/usr/bin/ngspice`;
  regenerate with `ngspice -b <deck>` in that directory):
  - `pulse_rc.cir.txt` -> `pulse_rc.raw` (binary, 3299 pts,
    105897 B): PULSE 50us/100us through 1k/1n (tau 1us). Tests pin
    pulse width/period/duty 0.625 and rise/fall = tau*ln(9).
  - `ac_rlc.cir.txt` -> `ac_rlc_complex.raw` (binary complex,
    401 pts, 38883 B): series RLC L=100n C=25.3p R=10 probed
    across R. Tests pin fres ~100 MHz, peak 1.0, BW = fres/Q
    (Q~6.29), gain 0 dB, phase ~0 at resonance.
  - `sum_inputs.cir.txt` -> `sum_inputs.raw` (ASCII, 280 pts,
    47311 B): 2V/1us and 1V/0.47us RC steps. Tests pin the
    closed-form windowed average of the sum and kind lists.
- Sizes/sha256 recorded in `docs/test-collateral.md`;
  `tests/fixtures/nutmeg/README.md` updated (table, regeneration,
  circuit expectations). Two dead upstream links in
  `docs/pex/opentimer-parser-spef/README.md` became code spans
  (targets were never vendored).

## MkDocs site (+ stolen llms/SKILL ideas)

- `mkdocs.yml`: Material theme, nav mirrors existing guides
  (23 public pages incl. new `docs/index.md` landing).
  `exclude_docs` is a **multiline gitignore-style string**
  (`superpowers/` + `pex/local/`), not YAML list/regex.
- `scripts/build_llms.py`: MkDocs `on_post_build` hook and
  standalone CLI. Writes `llms.txt` (index with descriptions)
  and `llms-full.txt` (all pages concatenated) into `site/`.
  `PAGES` list must stay in sync with public docs files;
  `tests/test_llms_build.py` guards it (incl. missing-file and
  tmp-tree behavior).
- Root `SKILL.md`: agent skill (name `open-eda-file-tools`)
  pointing at `docs/ai-api.md`, commands, and rules.
- `.github/workflows/docs.yml`: builds `--strict` on PRs/push,
  deploys to GitHub Pages on main. **Not yet run on GitHub**;
  Pages may need repo Settings -> Pages -> GitHub Actions.
- Dev deps added via `uv add --dev mkdocs mkdocs-material`
  (mkdocs 1.6.1, mkdocs-material 9.8.2; `uv.lock` updated).
  `site/` is gitignored. Local view: `uv run mkdocs serve`
  then http://127.0.0.1:8000/ (not run in sandbox; ports there
  do not reach the host browser).
- Great Docs (Posit, Quarto-based) was evaluated and deferred:
  package-first/docstring-generated vs this repo's curated
  docs-first mandate, nine top-level packages, Quarto binary
  outside the uv lock, pre-1.0 churn. Borrowed only llms files
  + SKILL.md. Revisit at Great Docs 1.0 or single-package focus.
- Material prints an end-of-life banner (May 2027, successor
  Zensical, same team, config-compatible claim). Revisit before
  May 2027.

## Verification (observed this session)

- `uv run pytest -q`: **714 passed, 9 skipped** (includes the 3
  llms tests). Waveform files alone: 74 passed.
- `cargo test --workspace`: pass. `cargo fmt --all --check`: clean.
- `uv run ruff check .` and `uv run ty check`: clean (this caught
  the stale `_native.pyi` names and float-union sites; fixed with
  a `_to_float` helper in measure.py).
- `uv run mkdocs build --strict`: pass locally; superpowers
  absent from `site/`; `llms-full.txt` has 23 `source:` sections.
  Pre-existing INFO anchor notices (ai-api anchors from
  def/lef/pex/sdc pages) remain, non-failing.
- `uv run maturin develop --release`: built OK after the rename.

## Environment

Sandbox needs `UV_CACHE_DIR=/tmp/uv-cache-spice` and
`CARGO_HOME=/tmp/spice-offline-cargo-home3` for uv/maturin
(default `~/.cache` is read-only in the sandbox). Python 3.14
venv in `.venv`. One earlier probe script remains at
`/tmp/probe_collateral.py` (scratch, not committed).

## Resume order

1. Review `git status` / `git diff` (17 modified files + new:
   `waveform_tools/measure.py`, `tests/test_waveform_measure.py`,
   `tests/test_llms_build.py`, `scripts/build_llms.py`,
   `mkdocs.yml`, `docs/index.md`, `SKILL.md`,
   `.github/workflows/docs.yml`, 3 decks + 3 raw files).
2. User decides commit split (natural: rename / measure+tests /
   mkdocs+skill) and commits. Do not commit unasked.
3. First push triggers the docs workflow; confirm Pages deploy.
4. Later, user-directed only: performance sweeps of measure.py
   (hotspots: `crossings` sign loop, `_window_pairs`/`slice`
   repeated `value_at`, `_combine` resampling), `evaluate()`
   string expressions, phase unwrapping, Zensical migration.
5. Older backlog from the 2026-12-10 handoff still stands
   (deep-review HIGH findings); untouched this session.
