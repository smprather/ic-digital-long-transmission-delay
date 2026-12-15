# Issue #25: farm staging, relative planes, journal, config rewriting

Starts after the side-routes change lands. TDD, `uv run`, spaces only, do not commit.
Tasks 1-2 (`lsf.py`) and 3-4 (CLI) touch different files and can run in parallel.

## Task 1: stage library companions (P1)

`lsf.py`, `_stage`: a followed SPICE/Spectre file may name sidecars relative to itself
through `tmiInput`, `tmipath`, `etmiUsrInput`, `tmi_cfg`/`tmicfg`, `agePath`, on
`.option`, `options` or an instance line (match the key anywhere, any case, quoted or
bare). Scan the text already read; no second read of the file.

- A relative value that exists beside the source: copy a file, symlink a directory,
  at the same relative place beside the staged copy. Absolute values are left alone.
- Staging never writes through a link. Before copying or rewriting, if the target or
  any parent below the staging root is a link, do not write there.
- Tests: file and directory sidecars; a `.include` that reaches into a linked
  directory leaves the source tree byte-identical (compare digests); Spectre-syntax
  `options` line; missing sidecar is a warning, not a crash.

## Task 2: "are the same file" (P1)

Main creates no links while staging, so this failure is probably a side effect of the
reporter's companion patch. Task 1 adds links, so pin it: staging over an existing
link or file replaces it and never follows it (unlink, then copy). Test: pre-made link
to the source at the target path.

## Task 3: relative planes resolve against the final layer (P2)

`optimize_spec.py` already resolves per candidate layer. `cli.py` `_solve` and
`SolveFile.route` apply `layer` after `default_route` resolved the config's rules
against `cfg.layer`, so a Solve file naming only `layer` has the same fault.

- Build the route from rules: apply Solve-file and `--set` values first, then resolve
  `below_layer`/`above_layer` (the config's rule when nothing names them) against the
  final layer. An explicit layer name is never re-resolved.
- A relative value given by `--set above_layer=one_above` resolves too.
- Check the sweep planner and the GUI for the same order (neither calls
  `resolve_below`/`resolve_above`): write the failing test first, report if it passes.

## Task 4: candidates.csv exists from the start (P3)

`cli.py` optimize: write the header as soon as the run directory is known and before
waiting on any simulation. Order: the "already holds an optimization" refusal first,
then the header. If the run fails before its first row, remove the file we created, or
the next run with the same `--out` is refused for a study that never happened.

## Task 5: runs never write the config (P2) - decided 2026-12-14

User approved: "i can go with your recommendation on updates."

- Solve, sweep, optimize and the GUI never write the config. A missing option takes its
  default in memory. The CLI prints `<file> was not updated. This run uses the default
  value for each missing option:` with the list (the existing `uses_defaults` text) and
  names the command below. The GUI shows the same in its status bar.
- `longhaul check --config F --update` is the only writer: backup `F.bak`, add the
  missing options at their defaults, print `updated F: added N new option(s) ...`.
  `check` without `--update` still never writes. A config that fails validation is
  never updated.
- `[config] prompt_before_overwrite` is removed with the usual refusal:
  `config.prompt_before_overwrite was removed in 0.10.0: runs never write the config; run longhaul check --update to add new options`.
  Drop its option from `config_update.py`, the GUI dialog and `config update` README text.
- **Bad config hint (user's request):** every CLI command that stops on a `ConfigError`
  appends two lines after the error:
  `run: longhaul check --config <path>   (lists every problem and the options this config lacks)`
  `run: longhaul check --config <path> --update   (adds the missing options at their defaults; needs a config that otherwise validates)`
  The GUI shows the same two commands in its load-error message. Test: a config with an
  unknown key, a removed key, and a bad value each end with both lines, exit status 1.

## Task 6: doctor

Stage the sample deck with `stage_inputs()` and report companions that do not resolve.
The issue says doctor passed while every job failed; main's doctor submits the same
kind of deck a probe does, so reproduce that with a library fixture naming a sidecar
before claiming it is fixed.
