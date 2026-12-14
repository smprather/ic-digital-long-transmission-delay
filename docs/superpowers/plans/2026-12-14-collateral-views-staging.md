# Library Views and Farm Staging Through spice_tools Implementation Plan

**Goal:** Two places still tokenize collateral SPICE themselves:
- splitting a multi-cell prebuilt library into per-cell views (`lpe_library.py`);
- rewriting include paths in model files copied for the LSF farm (`lsf.py`).

Both should work from `spice_tools` records instead: names, ports, instances,
directives, line spans and source text.

**Architecture:** Both modules call `spice_read.parse_spice(path)`, the per-process
memoized parse already used by the catalog, so a library or model file parsed
elsewhere is not read again. The view builder works from records. The stager edits only
the line spans of include directives and keeps every other byte of the staged copy.

**Tech stack:** open-eda-file-tools ddd196e (pinned in feb5d39), pytest. Run everything
with `uv run`. Indent with spaces. No new ty or ruff findings against HEAD. Do not
commit.

**Workspace:** work ONLY in the git worktree
`/home/mylesp/ic-digital-long-transmission-delay-wt-views` (branch
`feature/collateral-views`). Never edit files under
`/home/mylesp/ic-digital-long-transmission-delay`: another agent is working there on
`cache.py`, `liberty.py`, `tech.py`, `reduce.py` and `spice_read.py`. Do not edit those
files. If you need a helper in `spice_read.py`, put a private one in your own module
instead.

API facts (verified):
- `SpiceFile`:
  - `.directives()` are top level; directives after `.end` are not records;
  - `.instances()` are top-level elements;
  - `.subckts()` are the subckts;
  - `.source` is the whole decoded text.
- `Subckt`: `name`, `ports` (list), `params` (`Param` with `name` and `value`), `line`,
  `end_line`, `source`, `instances()`, `directives()`, `statements()` (both, in line
  order).
- `Instance`: `name`, `kind` (`"X"` for a subckt call), `model_or_value` (the X
  target), `line`, `end_line`, `source`.
- `Directive`: `name` (lower case, no dot), `args` (quotes kept), `line`, `end_line`,
  `source`.
- `.lib <file> <section>` has 2 args; a `.lib <section>` header has 1.
- Each record's `source` is exactly
  `"".join(doc.source.splitlines(keepends=True)[line - 1:end_line])`.
- A nested `.subckt` raises ValueError, which `parse_spice` turns into a ConfigError
  naming the file. The input is decoded as UTF-8, or as Latin-1 if that fails.
- A subckt without `.ends` silently extends to EOF; the API cannot tell yet
  (open-eda-file-tools #41).

## Task 1: library views from records

`lpe_library.read_library(path)` keeps its signature, the `CellLibrary` API and every
error message text below. It reads `parse_spice(path)` and builds:

- **Carried cards**, from top-level directives in line order:
  - `include`/`inc` with at least 1 arg: `f".{name} {spice_include(_absolute(path, arg))}"`;
  - `lib` with at least 2 args:
    `f".lib {spice_token(_absolute(path, args[0]))} {' '.join(args[1:])}"`;
  - `param`, `global`, `model`: `d.source.rstrip("\n")` verbatim;
  - any other directive except `end`, including a `.lib <section>` header and `.endl`:
    the existing "unsupported top-level card" ConfigError, with `.{name}` and
    `d.line`.
- A top-level instance: the existing "top-level element" ConfigError, with its name
  and line.
- **Definitions**, one per subckt:
  - `name`; `header_tokens` = `ports` + `f"{p.name}={p.value}"` for each param;
    `line_no` = `line`;
  - `targets` = `model_or_value` of every `kind == "X"` instance, in order;
  - `body` = the physical lines of each statement's `source`, in order: comments
    inside the subckt are dropped; continuation lines are kept.
- **Unterminated subckt:** the last non-blank physical line of `sub.source` must
  start with `.ends` (case-insensitive). Otherwise raise the existing "has no .ends"
  ConfigError. Comment: `# until open-eda-file-tools #41 says so in the record`.
- Delete `_Logical`, `_logical_lines` and `_strip_inline`.
- Tests: the existing `lpe_library` tests pass. Change only assertions on the nested
  `.subckt` message: it now comes from the parser and still names the file. Add:
  - `test_a_latin1_library_splits`;
  - `test_view_drops_comments_but_keeps_continuations`;
  - `test_a_subckt_running_to_eof_is_refused`;
  - `test_a_lib_section_header_at_top_level_is_refused`.

## Task 2: farm staging edits include spans

In `lsf._stage`, for a followed file (`follow=True`), replace `read_text` +
`_rewrite_text` with:

1. `doc = parse_spice(source)`. A ConfigError propagates.
2. **References:** every `include`/`inc` directive with at least 1 arg and every `lib`
   with at least 2 args, top level and inside each subckt. The filename is
   `args[0]` with one pair of matching quotes stripped.
3. For each reference, call `_stage(Path(filename), staging, staged, True, source.parent)`.
   Replace the first occurrence of the raw `args[0]` token after the directive keyword
   in `d.source` with `_replacement(args[0], target)`.
4. **Rebuild the text:**
   - take `lines = doc.source.splitlines(keepends=True)`;
   - replace `lines[d.line - 1:d.end_line]` with the rewritten source, last directive
     first;
   - join.
5. **Write back, byte-exact outside the edited spans:**
   - `data = target.read_bytes()` (the staged copy);
   - `codec = "utf-8" if data == doc.source.encode("utf-8") else "latin-1"`;
   - if `data != doc.source.encode(codec)` (for example a gzipped file), raise
     `ConfigError(f"cannot stage {source}: not a plain text SPICE file")`;
   - write the rebuilt text with `codec` only if it changed.
- The deck text (`stage_inputs`, `absolute_inputs`, `_rewrite_text` on the deck) still
  uses `_references`. That text is longhaul's own output, not collateral. `pre_osdi`
  lines are matched only in the deck.
- Tests: the existing staging tests pass. Add:
  - `test_staging_rewrites_includes_inside_subckts_and_quoted_names`;
  - `test_staging_keeps_every_other_byte`: a model file with CRLF line endings and a
    Latin-1 comment. After staging, only the include lines differ from the original
    bytes;
  - `test_a_lib_section_header_in_a_model_file_is_left_alone`.

## Verification and report

- Full suite in the worktree: `uv run python -m pytest -q -n 8`, green.
- ty and ruff on the changed files: no new findings against HEAD (compare with a
  `git archive HEAD` copy).
- The demo `lsf.toml` config, if it can run here with the lsf-emulator dev dependency
  the tests already use: one solve, before and after, same results. Otherwise say
  why not.
- Write the report to
  `/tmp/claude-1000/s/493897740780/scratchpad/muse/views-report.md`: files, tests,
  suite, ty and ruff results, and the before/after view text for one test library.
  Then reply `worker2: views done`.
- If blocked, write
  `/tmp/claude-1000/s/493897740780/scratchpad/muse/views-question.md` and stop.
