# Collateral Digests From the Parse Implementation Plan

**Goal:** Every Liberty, LEF and SPICE file is read exactly once per process, through
open-eda-file-tools. Its content digest comes from that same read, so longhaul's
separate sha256 pass and its regex include walk are gone.

**Architecture:** One memo per collateral type, keyed by file identity:
- Liberty: the existing `LibertyCache`;
- LEF: a new memo in `lef_read.py`;
- SPICE: `spice_read.parse_spice`.

`input_file_hashes` takes each digest from those parse results
(`doc.digest`, `library.digests[path]`, `netlist.digest`), all `blake3:<hex>`. The
include closure walks `spice_tools` directives. Only non-collateral files are still
hashed raw: OSDI binaries, GDS, the Magic tech file and `.magicrc` files, and the
reduction binary.

**Tech stack:** open-eda-file-tools ddd196e (pinned in feb5d39), pytest. Run everything
with `uv run`. Indent with spaces. No new ty or ruff findings against HEAD. Do not
commit. Leave `optimize.toml` and `.commandcode/` alone. Do not edit `lpe_library.py`
or `lsf.py`: another worker owns them.

API facts (verified):
- `spice_tools.parse(path)` gives `SpiceFile`:
  - `.directives()` are the top-level ones; `Subckt.directives()` are the ones inside
    a subckt;
  - a `Directive` has `name` (lower case, no dot), `args` (quotes kept, e.g.
    `'"a b.sp"'`), `line`, `end_line`, `source`;
  - `.lib <file> <section>` has 2 args; a `.lib <section>` header has 1;
  - `.digest` is `blake3:<hex>`.
- `lef_tools.parse_lef(paths).digests` is `dict[Path, str]`, keyed by the Paths
  passed in.
- `LibertyDocument.digest` is the same for any cell filter.

## Task 1: one LEF parse, shared

- New `src/longhaul/lef_read.py`:
  - `parse_lef_files(paths: Sequence[Path]) -> lef_tools.LefLibrary`: memoized with
    `functools.lru_cache(maxsize=64)` on `tuple((resolved path, cache._stamp(path)))`.
    Import `_stamp` lazily, as `spice_read` does.
  - `lef_digests(paths) -> dict[Path, str]`: resolved path to digest, from the same
    memoized parse.
- `tech._metadata` calls `parse_lef_files(cfg.lef_files)` instead of
  `lef_tools.parse_lef(...)`.
- Tests:
  - `test_lef_files_parse_once_and_again_when_touched` (count calls through a
    monkeypatched `lef_tools.parse_lef`; `os.utime` forces a reparse);
  - keep `test_one_lef_parse_gives_the_same_stack` passing.

## Task 2: Liberty digests from the LibertyCache

- `liberty.liberty_cell_pattern(cfg) -> str`: the anchored pattern `load_libraries`
  builds today (`f"^(?:{cfg.cell_regex})$"`). `load_libraries` uses it.
- `load_tech` creates a `LibertyCache()` when none is given and passes it to both
  `_metadata` and `Tech`, so a Tech always holds one.
- `input_file_hashes(cfg, liberty_cache: LibertyCache | None = None, workers: int | None = None)`:
  - Liberty digests are `doc.digest` for the docs from
    `liberty_cache.parse(paths, workers, cell_regex=liberty_cell_pattern(cfg))`;
  - with `liberty_cache=None` it uses a fresh `LibertyCache()`.
  - Every caller passes `tech.liberty_cache`: `Tech._begin_run`, `load_tech` and
    `cache.changed_inputs`.
- Order check: `load_tech` runs `_metadata` (which parses, with progress) before
  hashing, so hashing hits the cache. In `_begin_run`, hashing comes first and the
  `_metadata` that follows hits the cache. One parse either way.
- Test `test_liberty_is_parsed_once_for_load_and_hashes`: count
  `liberty_tools.parse_file` calls per path across `load_tech` + `begin_run` +
  `changed_inputs`. Expect 1 per file.

## Task 3: the SPICE closure through spice_tools

- `spice_read.spice_references(doc: spice_tools.SpiceFile) -> list[str]`:
  - the file arguments of every `.include`/`.inc` directive with at least 1 arg and
    every `.lib` with at least 2 args;
  - top level first, then each subckt's directives, in line order;
  - one pair of matching `'` or `"` quotes is stripped.
- `cache.file_closure(paths)` keeps its contract: the given files plus every file they
  include, recursively, sorted; a missing include is listed but not read; the symlink
  rule (`source.parent.resolve() / source.name`) is kept.
  - It reads each file with `parse_spice(path)` and resolves each reference as
    `path.parent / ref`.
  - A `ConfigError` from `parse_spice` propagates (a file spice_tools refuses is a
    config problem naming the file).
- Delete `_parse_includes`, `_file_includes` and `_includes`.
- `spice_file_reference` stays, for `lsf.py`'s deck text only. Its docstring says it
  reads longhaul's own generated deck, never collateral.
- Tests:
  - the existing closure tests pass;
  - add `test_closure_follows_includes_inside_subckts_and_quoted_names`;
  - add `test_closure_reads_a_latin1_model_file`;
  - add `test_a_lib_section_header_is_not_a_file_reference`.

## Task 4: input_file_hashes from the parses

- Roles and digests:

  | files | digest |
  |---|---|
  | Liberty (`find_libraries`) | from the LibertyCache docs |
  | `cfg.lef_files` | `lef_digests` |
  | SPICE: `file_closure(netlists, model paths, prebuilt sources, prebuilt libraries)` | `parse_spice(path).digest` |
  | everything else today's function adds (OSDI, magic_tech, lpe_gds, the magicrc technology files, reduce_binary) | `"sha256:" + hex` via the existing stat-stamped memo, renamed `_raw_digest` |

  - A path in more than one role takes the first role in that order.
  - A missing file stays `"missing"`.
- Bump `TECH_REVISION_VERSION` 5 to 6 and `PROBE_KEY_VERSION` 2 to 3, with comments
  saying the file digests moved to the parsers' BLAKE3.
- `reduce.py` line 46: the input netlist's digest becomes `parse_spice(path).digest`
  (it can be a prebuilt collateral netlist). The binary's digest (line 41) stays
  sha256.
- Tests:
  - `test_digests_name_their_algorithm`: every value is `missing`, or starts with
    `blake3:` or `sha256:`, and the demo's Liberty, LEF and netlists are `blake3:`;
  - `test_an_edited_include_changes_the_revision`;
  - existing cache and tech tests updated only where they assert digest formats.

## Task 5: the guard

New `tests/test_collateral_reads.py`.

`test_collateral_is_read_once_and_only_through_file_tools`:
- **Setup:**
  - clear the memos (`spice_read._parse_cached.cache_clear()`,
    `lef_read.parse_lef_files.cache_clear()`) and use a fresh LibertyCache;
  - count calls per resolved path of `liberty_tools.parse_file`, `lef_tools.parse_lef`
    and `spice_tools.parse`;
  - record every path opened from Python, by wrapping `pathlib.Path.read_text`,
    `Path.read_bytes`, `Path.open`, `builtins.open` and `io.open`.
- **Run:** `load_tech(DEMO_CONFIG, ...)`, then `tech.begin_run()`, then
  `changed_inputs(tech)`, then `probe_key_parts` for one lumped route. Use whatever
  tool-free backends the existing tests use, if load_tech needs them.
- **Assert:**
  - each Liberty file, the LEF set, and each SPICE file of the closure is parsed
    exactly once;
  - none of those paths appears among the Python-opened paths.
- The Magic tech file and `.magicrc` files are exempt (longhaul keeps its own reader
  for them), and so are binaries hashed raw.

## Verification and report

- Full suite: `uv run python -m pytest -q -n 8`, green, and the slow tests
  (`-m slow`).
- ty and ruff on the changed files: no new findings against HEAD.
- Run `longhaul solve --config src/longhaul/demo/demo.toml --json` twice with an empty
  cache dir: the first run simulates, the second is all cache hits. The results must
  equal the run before this change (key fields excepted).
- Timing: `load_tech(DEMO_CONFIG)`, median of 3 fresh processes, before and after.
- Write the report to
  `/tmp/claude-1000/s/493897740780/scratchpad/muse/digests-report.md`: files, tests,
  suite, ty and ruff results, the solve comparison, timings, and anything that
  surprised you. Then reply `worker: digests done`.
- If blocked, write
  `/tmp/claude-1000/s/493897740780/scratchpad/muse/digests-question.md` and stop.
