# SPICE support — published; context-flush handoff

Date: 2026-12-09
State: complete and pushed on all three repositories. Safe to flush context.

## Repositories (all `main`, synced with origin)

1. **open-eda-file-tools** (`/home/mylesp/open-eda-file-tools`)
   - `539327a` SPICE structural reader core (`core/src/spice.rs`)
   - `959f01e` Python exposure (`src/spice.rs`, `spice_tools/`)
   - `920575a` `spice-tools` CLI + packaging
   - `af8c4fc` Documentation
   - `f711ecb` Final-review fix pass (directive case, spaced params,
     phantom `//`/`simulator lang` records, `.control` recovery,
     clean CLI errors)
   - `46b93f0` Review deferrals resolved (dialect spellings uniform,
     empty `.subckt` name error, ASCII-only lookup, Spectre paren
     cleaning, spec CLI paragraph fix)
   - `7ba0acb` Depend on published `spice-netlist-syntax 0.1.0`
   - Untracked `.claude/`, `.gemini`, `.mcp.json` pre-date this work; leave them.
2. **spice-netlist-ls** (scratch clone `/tmp/opencode/spice-netlist-ls`)
   - `c623577` Extract shared SPICE syntax crate (std-only)
   - `0333a65` `Instance.positional`
   - `039356d` Depend on published syntax crate; in-tree `syntax/` removed
3. **spice-netlist-syntax** (new dedicated repo, scratch clone
   `/tmp/opencode/spice-netlist-syntax`)
   - History via `git subtree split --prefix=syntax` from spice-netlist-ls
     (extraction + positional commits), then `581ac8e` publish prep
   - Published to crates.io as **0.1.0**, tagged `v0.1.0`, verified live (HTTP 200)
   - Name deliberately avoids bare `spice`: that name belongs to the Spice
     programming language (spicelang/spice) and the taken crates.io `spice`
     crate; README disclaims both the Spice language and SPICE protocol.

## What shipped

- `spice_tools.parse(path, dialect="auto")` → `SpiceFile` (title, dialect,
  subckts/ports/params, top-level instances, directives); plain Rust API
  `open_eda_file_tools_core::spice::{parse, parse_text}`.
- `spice-tools summary|subckts|instances` CLI, TSV, `--dialect` with
  aliases and any casing on every surface, `--output`, `--subckt`.
- Placeholder scope only: no SPICE grammar in open-eda-file-tools, no
  hierarchy, include following, expression evaluation, or connectivity.
- Verified at `7ba0acb`: pytest 637 passed / 9 skipped, cargo workspace
  tests green (21 suites), fmt/ruff/ty clean, clippy 0 warnings in SPICE files.
  (Earlier viewer-frontend node timeouts were load-average-80 contention;
  they pass when the machine is idle. Not a code issue.)

## If work resumes

Spec: `docs/superpowers/specs/2026-12-08-spice-netlist-structural-reader-design.md`
(its "What comes later" section is the roadmap). Suggested order:

1. Validate against real CDL/HSPICE/ngspice/Spectre decks (mixed
   `simulator lang=` sections, `.include`/`.lib`, protected decks).
2. Minimal hierarchy: resolve `X` instances, port mapping, arity errors.
3. Numeric suffix / simple `.param` values, then include following.

Consumer hint already in repo: `docs/pg-grid-cell-lef-api.md` wants LEF
pins cross-checked against SPICE subcircuit ports.

## Environment notes for the next session

- Sandbox: `~/.cargo` and `~/.cache/uv` are read-only. Use
  `CARGO_HOME=/tmp/opencode/cargo-home` and
  `UV_CACHE_DIR=/tmp/opencode/uv-cache` for cargo/uv commands.
- A `CARGO_REGISTRY_TOKEN` was present in the environment for publishing;
  do not print or commit it.
- Scratch clones live under `/tmp/opencode/`; re-clone from GitHub if gone.
