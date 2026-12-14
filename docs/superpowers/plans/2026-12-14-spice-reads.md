# Plan: SPICE subckt reads through spice_tools, one LEF parse

Work ONLY in the git worktree /home/mylesp/ic-digital-long-transmission-delay-wt-spice
(branch feature/spice-reads). Never edit files under
/home/mylesp/ic-digital-long-transmission-delay (another agent is working there).
Run everything with `uv run` from the worktree. Indent with spaces only. Do not commit.

Rule behind this job: every read of a collateral file goes through an
open-eda-file-tools API call (`spice_tools`, `lef_tools`, `liberty_tools`), once per
file per process. No hand-written tokenizing of SPICE or LEF.

## Task 1: one memoized SPICE parse

New module `src/longhaul/spice_read.py`:

```python
def parse_spice(path: Path) -> spice_tools.SpiceFile
```
- Memoized with `functools.lru_cache(maxsize=4096)` on `(resolved path, stat stamp)`.
  Use `cache._stamp(path)`, the same stamp `cache._file_digest` uses, so an edited file
  is parsed again.
- `OSError` propagates unchanged.
- `ValueError` from spice_tools (non-UTF-8 input, nested .subckt) becomes
  `ConfigError(f"cannot read SPICE file {path}: {exc}")`.
- `def first_subckt(doc, name) -> Subckt | None`: the FIRST subckt whose name matches
  case-insensitively. `SpiceFile.subckt()` returns the LAST one; callers need the first.

Tests in `tests/test_spice_read.py`:
- the same path and stamp parse once (count calls with monkeypatch on `spice_tools.parse`);
- a touched file (`os.utime` with a new mtime) parses again;
- a non-UTF-8 file raises ConfigError naming the path;
- `first_subckt` picks the first of two definitions.

## Task 2: catalog and netlist port checks use it

- `catalog._scan_subckts(paths)`:
  - same return value: `{lower-cased name: ports}` and `{names defined more than once}`;
  - built from `parse_spice(path).subckts()`;
  - ports are `tuple(s.ports)` (params are already separate in spice_tools);
  - a later definition wins, and repeats go into the duplicate set.
- `tech._wired_netlist(path, cell)`:
  - same behaviour, from `first_subckt(parse_spice(path), cell.name)`;
  - a missing file still returns `path` (catch `FileNotFoundError` only);
  - no matching subckt also returns `path`;
  - the case-ambiguity check and the port-order check read `sub.ports`.
- Delete the old line loops. Keep every existing error message text unchanged.
- Existing tests in `tests/test_catalog.py` and the tech/netlist tests must pass unchanged.
- Add these tests:
  - `test_subckt_ports_join_continuations`: a header continued on `+` lines;
  - `test_a_netlist_title_line_is_not_a_subckt`: a first line that is plain text.

## Task 3: the LEF is parsed once

- `techlef.py`:
  - add `def layer_stack(library: lef_tools.LefLibrary) -> LayerStack`, holding today's
    body of `read_tech_lef` after the parse;
  - keep `read_tech_lef(path)` as `return layer_stack(lef_tools.parse_lef([Path(path)], macros=[]))`,
    because tests use it.
- `catalog.build_catalog(cfg, libraries, lef: lef_tools.LefLibrary | None = None)`:
  - parses `cfg.lef_files` only when `lef` is None.
- `tech.load_tech`:
  - parse `lef_tools.parse_lef(list(cfg.lef_files))` once, before "Building the cell
    catalog";
  - pass it to `build_catalog(cfg, libs, lef=lef)`;
  - build the stack with `layer_stack(lef)`;
  - keep the progress phase names.
- Test `test_one_lef_parse_gives_the_same_stack`, on the demo config:
  - `layer_stack(parse_lef(all lef files))` equals `read_tech_lef(cfg.lef_files[0])`,
    comparing layer names, cuts, cut ohms and every RoutingLayer field;
  - `load_tech` calls `lef_tools.parse_lef` exactly once (monkeypatch a counting wrapper).

## Out of scope (do NOT change)

- `cache.file_closure`, `cache._parse_includes`, `cache.input_file_hashes`;
- `lpe_library.py`, `lsf.py`;
- the Magic readers.

These wait for open-eda-file-tools #38 and #39.

## Verification and report

- `uv run python -m pytest -q -n 8` in the worktree: full suite green.
- `uv run ty check` on the changed files: no findings beyond those at HEAD (compare by
  running the same command on a `git stash`-free HEAD copy, `git archive HEAD | tar -x -C /tmp/...`).
- Time `load_tech(DEMO_CONFIG)` before and after (median of 3 fresh processes).
- Write the report to /tmp/claude-1000/s/493897740780/scratchpad/muse/spice-reads-report.md:
  files changed, tests added, suite and ty results, timings.
- Then reply in your pane exactly: `worker2: spice reads done`.
- If blocked, write /tmp/claude-1000/s/493897740780/scratchpad/muse/spice-reads-question.md and stop.
