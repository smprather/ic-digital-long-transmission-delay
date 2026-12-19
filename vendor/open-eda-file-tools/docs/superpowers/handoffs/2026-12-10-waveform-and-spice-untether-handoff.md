# SPICE untether + waveform_tools nutmeg — context-flush handoff

Date: 2026-12-10
State: complete and pushed on `main` at `c038948`. This handoff file
itself is uncommitted until the user asks. Safe to flush context.

## Repository: open-eda-file-tools (`main`, synced with origin)

Session commits, oldest first:

- `50effa7` Maintain spice-netlist-syntax in-tree as a path crate
- `c038948` Add waveform_tools nutmeg reader with series measurements

Untracked `.claude/`, `.gemini`, `.mcp.json` pre-date this work; leave them.

## What shipped this session

### 1. SPICE grammar untethered from crates.io (`50effa7`)

- Reason: a deployment system cannot fetch the crates.io index
  itself, so a registry dependency for our own crate was the wrong
  call. This reverses the `7ba0acb` decision from 2026-12-09.
- `crates/spice-netlist-syntax/` is now our maintained stash: a
  workspace member, name/version/API unchanged (`0.1.0`), sources
  byte-identical to the vendored copy, manifest from the crate's
  original `Cargo.toml.orig` plus a stash note.
- `core` depends on it by path. `Cargo.lock` lost only its registry
  source+checksum. The registry copy under `vendor/cargo` is deleted
  (git recorded most files as renames). Every other crate stays
  vendored under `vendor/cargo` via `.cargo/config.toml`.
- Fixes made in the local crate do NOT flow to the crates.io
  publication or to spice-netlist-ls automatically. The crates.io
  0.1.0 still exists for spice-netlist-ls.
- Verified: offline workspace tests from a fresh `CARGO_HOME`,
  sdist contains `crates/spice-netlist-syntax` (9 files) and builds
  offline from the extracted tarball, vendor script passes with
  119 crates.
- Prior SPICE roadmap is unchanged (see the 2026-12-09 handoff):
  real-deck validation, then minimal hierarchy, then values/includes.

### 2. waveform_tools with nutmeg (`c038948`)

- New peer package under the umbrella, separate from `spice_tools`
  (netlists are structure; nutmeg is measured values). Future formats
  (VCD/FST) join as sibling readers with their own storage; event
  streams must never be crammed into the analog series container.
- `core/src/nutmeg.rs`: modern ngspice hybrid parser (ASCII header,
  then `Values:` or `Binary:` little-endian doubles, real or complex,
  all plots kept). Counts validated against actual data before
  allocation. `Command:` lines skipped, never executed.
- Measurements in Rust core: `value_at` (linear, never clamped),
  `through`/`through_all` (threshold, `direction="rise"|"fall"|"cross"`
  by slope dy/dx, optional `start`/`stop` window), min/max/first/last,
  `magnitude()`. Exact threshold hits count once; flat/tangent touches
  are not crossings.
- No-event is typed: core `through` returns `Ok(None)`; Python raises
  `waveform_tools.NoEventError` (LookupError subclass, not ValueError);
  `through_all` returns `[]`; CLI fails non-zero. Other measurement
  failures are `ValueError`. Complex axis uses real parts and any
  nonzero imaginary part raises.
- Bindings `src/nutmeg.rs` (delegate to core, spice-style errors,
  `py.detach`), stubs in `liberty_tools/_native.pyi`, package
  `waveform_tools/` (`parse`, CLI `summary|variables|measure`),
  registered in `pyproject.toml` including maturin sdist includes.
- Real ngspice-47 collateral committed at `tests/fixtures/nutmeg/`
  (ASCII + binary RC transient twins, binary complex AC, both decks
  kept as `*.cir.txt`, README with regeneration commands). This is
  the documented exception to the no-design-files rule; hashes in
  `docs/test-collateral.md`. Tests assert analytic RC behavior with
  tolerances (note: ngspice's first stored point is at 0.5 µs, not 0).
- Spec: `docs/superpowers/specs/2026-12-10-waveform-tools-nutmeg-design.md`.
  Plan: `docs/superpowers/plans/2026-12-10-waveform-tools-nutmeg.md`.
  Docs synced: CLAUDE waveform section, README, ai-api section 9
  (Rust core renumbered to 10), cli.md, `docs/waveform.md`,
  `docs/waveform/README.md`.

### Verification at `c038948`

- `cargo test --workspace --offline --locked`: pass (core lib 41
  tests incl. 10 nutmeg; spice crate 40).
- `cargo fmt --all --check`: pass. `ruff check .`, `ty check`: pass.
- Full pytest: 663 passed, 9 skipped (run before the final two
  assertion tweaks for ty; waveform suite re-ran after at 26 passed).
- `uv run maturin develop --release` rebuilds after any Rust change.
- Installed `waveform-tools` CLI smoke-tested on collateral.

## Open backlog: deep-review HIGH findings (NOT fixed)

A deep multi-agent review ran earlier this session (no consolidated
doc file; findings live in that session's record). Confirmed HIGH
items still open, roughly in fix order:

1. Input-hardening pack: `starts_with_ci` unchecked slice panic
   (now in OUR `crates/spice-netlist-syntax/src/lib.rs` — fix there);
   Liberty `bool_implies` uncapped 2^vars enumeration and recursion
   with no depth cap in `core/src/liberty.rs`; silent float-token
   drops in `parse_float_list`; PEX `NAME_MAP` allocation from
   unchecked IDs in `core/src/pex.rs`; no gzip decompressed-size cap
   in `core/src/input.rs`; DEF cache `read_string` untrusted length.
2. SDC Tcl has no timeout/output cap (`core/src/sdc/tcl.rs`) — an
   infinite loop hangs the parser. Also unknown SDC options silently
   become sources, and `inf` periods are accepted.
3. Viewer XSS: unescaped `innerHTML` sinks in `viewer/static/app.js`.
4. Silent-acceptance strictness: DEF `collect_*` accepting any END/EOF,
   duplicate OTD singleton headers last-wins vs spec, comparison
   malformed-table entries. OTD trailer has no negative tests.
5. CI/docs process: shipping `dist`/fat-LTO profile is never built in
   CI (`--release` in vendor.yml overrides pyproject profile —
   probe-proved); no `cargo fmt` step in CI; collateral tests silently
   pass/skip without local files; CLAUDE.md version/count drift
   (still says 2026.11.9 in places vs 2026.11.20 manifests).

Downgraded by the critic, do not re-escalate without new evidence:
OTD parser living in `src/otd.rs` (documented design, LOW),
`flat_index` overflow (theoretical LOW), PyErr-inside-`detach`
(MEDIUM, runtime effect never probed).

## Environment notes for the next session

- Sandbox: `~/.cargo` / uv cache may be read-only. Working pattern
  this session: `CARGO_HOME=/tmp/spice-offline-cargo-home3`,
  `UV_CACHE_DIR=/tmp/uv-cache-spice`, `CARGO_NET_OFFLINE=true`.
- ngspice 47 at `/usr/bin/ngspice`; tclsh present.
- Offline builds work from an empty `CARGO_HOME` via
  `vendor/cargo` + `.cargo/config.toml` plus the in-tree
  `crates/spice-netlist-syntax`. Engineering Loadout supplies the
  Rust toolchain on the deployment system. Python packages are NOT
  vendored; a bare machine needs them from a local cache.
- Never commit or push without the user's explicit ask in that
  session. Stage by naming files; `.claude/`, `.gemini`, `.mcp.json`
  untracked dirs are pre-existing and not ours.

## Suggested resume order if revisited

1. Deep-review input-hardening pack (item 1 above) — biggest risk.
2. SDC timeout + viewer escaping.
3. Real-deck SPICE validation, then hierarchy.
4. Waveform: gzip only if a consumer appears; pulse-width/delay
   composites stay caller-side via `through_all`; VCD/FST only with
   a concrete consumer, separate containers.
