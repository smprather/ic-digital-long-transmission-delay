# Liberty Cell Filter Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Parse only the Liberty cells the catalog can use, in one pass, through `liberty_tools.parse_file(path, cell_regex=...)`. This was added for us in open-eda-file-tools #36 / PR #37, at commit `c7f598442923bfaa82c8d5a8b37756a7fded22c2`.

**Architecture:** `liberty._parse_files` passes the catalog's `cells.regex`, anchored for full-match, to every parse. `LibertyCache` keys each document on the pattern as well as the file identity. A pattern the Rust engine refuses falls back to a full parse. Nothing downstream changes, because the catalog already reads only `cells.regex` matches. The cells-whitelist measurement (worker report, 2026-12-14) showed that every Liberty reader is covered.

**Tech Stack:** Python 3.14+, open-eda-file-tools (`liberty_tools`), pytest (at most `-n 8`), ty, ruff.

**Spec:**
- The user's go-ahead (2026-12-14) on the measured recommendation: plain files are about 9.5× faster and gzipped about 1.9×, with about 70% less peak memory.
- open-eda-file-tools PR #37: `cell_regex=` uses Rust regex *search* semantics. An invalid pattern, or one combined with `cells=`, raises `ValueError` before any file I/O.

## Global Constraints

- Pin open-eda-file-tools at `c7f598442923bfaa82c8d5a8b37756a7fded22c2` in `pyproject.toml` and in the README's pin text, then run `uv lock` and `uv sync`.
- Spaces only, never tabs. Use `uv run`. No new ty findings. ruff clean on touched lines.
- Golden decks are unchanged and the catalog is identical. The tests prove it.

## Decisions (mine, final)

1. **Anchoring.** The catalog uses `re.fullmatch(cfg.cell_regex, name)`, and the parser searches. Pass `f"^(?:{cfg.cell_regex})$"`. Python's `(?P<name>...)` groups, which the demo uses, are valid in Rust.
2. **Fallback.** Python and Rust regex dialects differ: lookarounds and backreferences exist only in Python. When `parse_file` raises `ValueError` for the pattern, retry that file with no filter. Also log a single warning per load through the existing logger, naming the pattern and saying the parse is unfiltered. Result order and progress reporting are unchanged.
3. **Cache key.** `LibertyCache` entries become `(identity, pattern)` → document. A changed `cells.regex` with unchanged files re-parses them all, because a filtered document must never be served for a different pattern.
4. **Scope.** Every load filters, CLI and GUI alike. `load_libraries` gets the pattern from `cfg`, so there is no new parameter on `load_tech`.
5. **Doc.** In the README, in the `cells.regex` section, one sentence: only matching cells are parsed (one pass), so a cell the regex misses is absent from the catalog, not just unused.

## Review Focus

- A regex with a lookahead (`^(?!.*_lp)sg13...`) still loads with the identical catalog via the fallback, and warns once.
- Changing `cells.regex` in the config and doing File > Reload config: the catalog reflects the new regex, with no stale filtered document from the cache.
- A `.lib.gz` library loads the same catalog as its plain twin.
- The end-load and restorer cells (which must already match `cells.regex`) are present.
- The progress bar still fills within each file with the filter on.

---

### Task 1: Pin, filter, cache key, fallback

**Files:**
- Modify: `pyproject.toml`, `uv.lock`, `README.md` (pin text, plus decision 5's sentence)
- Modify: `src/longhaul/liberty.py` (`_parse_files`, `LibertyCache.parse`, `load_libraries`)
- Test: `tests/test_liberty.py`, `tests/test_tech.py`

- [ ] **Step 1: Write the failing tests:**
  - `load_tech(CONFIG)` builds a catalog equal to one built from unfiltered documents. Build the comparison by monkeypatching the filter off.
  - A counting wrapper on `liberty_tools.parse_file` sees `cell_regex="^(?:<cfg regex>)$"` on every call.
  - Synthetic library (`helpers.write_synthetic_lib`, or the measurement's generator idea, kept small): with extra non-matching cells, the parsed document's `cells()` holds only the matches.
  - Lookahead regex: it falls back to an unfiltered parse, the catalog is equal, and exactly one warning is logged (`caplog`).
  - `LibertyCache`: the same file with two different patterns gives two parses and distinct documents, and the same pattern twice parses once.
  - A `.gz` twin of the synthetic library gives the same catalog.
- [ ] **Step 2:** Run them and see them fail.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Full suite (`-n 8`), with golden decks unchanged. Then measure on the measurement's synthetic 500 MB library (`~/.cache/longhaul/research/cells-whitelist-2026-12-13/`): `load_libraries` wall time and peak RSS, filtered against unfiltered, plain and `.gz`, median of 3. Run it alone, never next to the suite.
- [ ] **Step 5:** Report to `/tmp/claude-1000/s/493897740780/scratchpad/muse/cell-filter-report.md`, with the measurement table. Do not commit.
