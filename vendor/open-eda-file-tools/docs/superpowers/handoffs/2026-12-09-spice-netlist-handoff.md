# SPICE netlist placeholder — handoff

Date: 2026-12-09
Repository: `/home/mylesp/open-eda-file-tools`
Branch: `main`, clean and synced with `origin/main`

## What is done

- Issue #31 (Liberty LVF sigma tables) is implemented, committed, pushed, and
  closed. Commit: `f29db32`.
- The SPICE placeholder design and implementation plan are committed and
  pushed. Commit: `1998192`.
  - Design: `docs/superpowers/specs/2026-12-08-spice-netlist-structural-reader-design.md`
  - Plan: `docs/superpowers/plans/2026-12-08-spice-netlist-placeholder.md`
- No SPICE implementation code exists yet. The plan is the source of truth.

## Current decision point

The user has approved the design but has not chosen an execution method for
the plan. Ask for one of:

- **Subagent-driven** — fresh subagent per task, fresh reviewer between tasks.
- **Native** — implement the tasks in this session, then one fresh reviewer.

Recommendation: **Native**. The upstream crate split and the pyo3 conversion
are sequential and interface-sensitive; the plan already pins the exact names
and tests.

Once chosen:

- Native → use the `executing-plans` skill.
- Subagent-driven → use the `subagent-driven-development` skill.

## Plan shape (6 tasks)

1. Extract the std-only `spice-netlist-syntax` crate from `spice-netlist-ls`
   (upstream repo).
2. Add `Instance.positional` to the shared IR (upstream repo).
3. Add the pinned git dependency, vendor it, and implement
   `core/src/spice.rs` + `core/tests/spice_api.rs`.
4. Add `src/spice.rs`, `liberty_tools/_native.pyi`, `spice_tools/`, and
   `tests/test_spice.py`.
5. Add `spice_tools/cli.py`, the `spice-tools` script, and packaging.
6. Documentation and full verification.

## Hard constraints

- **No SPICE grammar in this repository.** The shared parser is extracted from
  `spice-netlist-ls`; if that extraction is blocked, SPICE support waits.
- Placeholder scope only: title, dialect, subckts/ports/default params,
  top-level instances, directives. No hierarchy, include following,
  expression evaluation, connectivity, linting, or formatting.
- `core` stays a plain-Rust rlib with its minimal dependency list; the shared
  syntax crate is std-only.
- Text inputs use `core::input::open` (gzip by magic bytes).
- Tests use inline netlists in `tmp_path`; no committed design files.
- Commit and push after each task. The user's "always commit, push and close"
  rule applies when handling an issue; this is a plan, not an issue.

## Upstream repository

- `https://github.com/smprather/spice-netlist-ls` (MIT, same owner).
- Scratch clone: `/tmp/opencode/spice-netlist-ls`, currently pristine at
  `35f51ed`.
- Task 1 must make the cross-crate helpers public in `syntax/src/parser.rs`:
  `tokenize`, `element_node_count`, `find_param_start`,
  `inline_comment_start`, `scan_subckt_defs_and_includes`. The LSP's
  `rename.rs` and `linter.rs` call them across the new crate boundary.
- Task 2 adds `positional: Vec<Cow<'a, str>>` to `Instance`; `nodes` and
  `model_or_value` keep their existing formatter-oriented behavior.

## Verification commands

```bash
uv run maturin develop --release
uv run pytest -q
cargo test --workspace
cargo fmt --all --check
uv run ruff check .
uv run ty check
cargo clippy --workspace --all-targets --release
```

## Resume here

Ask the user which execution method they want, then start Task 1 of the plan.
