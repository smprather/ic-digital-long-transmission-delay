# `gui --cache-from` Implementation Plan

**Goal:** `longhaul gui --cache-from 'longhaul/runs/*'` reuses probes other runs already simulated, read-only.

**Architecture:** the probe key stops depending on the run's cache path; a new `longhaul.cache_from` module expands patterns, classifies run dirs and reports; `Tech.cache_from` lists attached cache dirs that `probe()` and the sweep cache estimate read after the own cache misses; the GUI session attaches on every tech load and stores the patterns for `--resume`.

**Spec:** `docs/superpowers/specs/2026-12-19-cache-from-design.md` (read it first: every decision there is binding).

## Global Constraints

- Run Python only through `uv run` (e.g. `uv run pytest ...`), never `.venv/bin/python`.
- Spaces only, never tabs. ruff clean on touched lines. `uv run ty check` must not report more than 637 diagnostics.
- Never write into an attached cache: no `mkdir`, no journal append, no staging cleanup, no `_move_to_failed` there.
- Fast tests unmarked; anything running ngspice is `@pytest.mark.slow`.
- No commits. The reviewer commits.

## Review Focus

1. Two runs in **different roots with different run ids** must compute the same probe key (a same-second test hides run-id leaks).
2. A probe found in an attached cache whose `result.json` is unreadable or names a different key is a miss, never an error, and the attached dir is left untouched.
3. An attached run that is still being written (a `probes.jsonl` with a half-written last line) classifies without raising.
4. `--cache-from` with an unquoted glob (several values after one flag) parses; a pattern matching nothing warns but launches.
5. `gui --resume` without `--cache-from` re-expands the stored patterns; with it, the new patterns replace them.

---

### Task 1: Probe key independent of the run's cache dir

**Files:** Modify `src/longhaul/cache.py` (`probe_key_parts`, ~lines 499-604). Test: `tests/test_probe_key_coverage.py` or a new `tests/test_cache_from.py`.

- [ ] Failing test `test_probe_key_is_the_same_in_two_run_roots`: build two runs with `create_run_paths(root=<tmp a>)` / `create_run_paths(root=<tmp b>)` (force different run ids, e.g. patch the id or sleep past the second), `load_tech(DEMO_CONFIG, cache_dir=run.cache_dir, run=run)` each, same route (`default_route(...)` at `length_um=1000.0`), `N=3`; assert `probe_key(...)` equal. Reference script: `/tmp/claude-1000/s/729940237117/scratchpad/keytest.py` (shows the two differing parts: the cycle deck `sha256` and a `files` entry under `<cache>/lpe_reduced/`).
- [ ] Implement: in `probe_key_parts`, before `deck_digest(dealias_text(deck.text))`, replace the resolved `tech.cache_dir` path string with the literal token `$LONGHAUL_CACHE`; key the `files` map the same way (paths under the cache dir become `$LONGHAUL_CACHE/...`). Bump `PROBE_KEY_VERSION` by 1.
- [ ] Update any golden/key test that intentionally changes (say which in your report). Fast suite green.

### Task 2: `longhaul.cache_from` module

**Files:** Create `src/longhaul/cache_from.py`; Test: `tests/test_cache_from.py`.

**Produces:**
```python
SKIP_REASONS = ("this run", "not a run", "no probes", "other version")

@dataclass(frozen=True)
class AttachedRun:
    run_dir: Path
    cache_dir: Path
    probes: int          # probes recorded under this config's settings
    other: int           # probes recorded under other same-version settings

@dataclass(frozen=True)
class CacheFromReport:
    patterns: tuple[str, ...]
    matched: int                                  # distinct dirs the patterns matched
    attached: tuple[AttachedRun, ...]             # lookup order
    skipped: tuple[tuple[Path, str], ...]         # (dir, reason in SKIP_REASONS)
    empty_patterns: tuple[str, ...]               # patterns that matched nothing
    def summary(self) -> str: ...
    def warning(self) -> str | None: ...
    def details(self) -> str: ...                 # one line per run, for the tooltip/log

def classify(run_dir: Path, ours: dict) -> AttachedRun | str: ...
def resolve_cache_from(patterns: Sequence[str], ours: dict, *, own_run_dir: Path | None) -> CacheFromReport: ...
def attach(tech, report: CacheFromReport) -> None: ...   # sets tech.cache_from
def cache_dirs(tech) -> tuple[Path, ...]: ...            # (tech.cache_dir, *tech.cache_from)
```
`ours` is `run_settings(tech)`.

- Expansion: `os.path.expanduser`, then `glob.glob(p)` (sorted) when the pattern has glob characters, else the path itself if it exists. A path named `cache` whose parent has it as `cache/` normalises to the parent. Dedupe by resolved path. A pattern matching nothing goes in `empty_patterns`.
- `classify`: no `cache/` dir is `"not a run"`; missing/empty `cache/probes.jsonl` or no parseable record is `"no probes"`; skip undecodable lines (a run still writing). Compare `record["settings"]` with `ours`, both with the `"config"` key removed: `version` differs is other-version, equal is `probes`, else `other`. All records other-version is `"other version"`; otherwise attach.
- Order attached by `probes.jsonl` mtime, newest first.
- `summary()` exact form: `cache-from 'longhaul/runs/*': 41 runs, 9 attached (3120 probes for this config); skipped 25 other version, 6 no probes, 1 this run` (several patterns are joined with `, ` inside the quotes list: `cache-from 'a', 'b': ...`; omit `; skipped ...` when nothing was skipped; skip reasons in `SKIP_REASONS` order, zero counts omitted).
- `warning()`: `"cache-from: no run matched 'x'"` (one per empty pattern, joined by `; `) and/or `"cache-from: no usable run; probes will all be simulated"` when nothing is attached; else `None`.
- Tests (fast, fabricated dirs with hand-written `probes.jsonl` lines): each skip reason; this-run skip; `cache` dir normalisation; dedupe of overlapping patterns; truncated last line; ordering by mtime; exact `summary()` strings; `warning()` both cases.

### Task 3: Read-through in probe and sweep

**Files:** Modify `src/longhaul/tech.py` (`Tech`: new field `cache_from: tuple[Path, ...] = ()` at the end of the dataclass, never set by `load_tech`), `src/longhaul/probe.py` (`probe()` ~line 713), `src/longhaul/sweep.py` (`_records` ~947, `SolveHistory.uncached_limits` ~1010). Test: `tests/test_cache_from.py`.

- `probe()`: after the own-cache `_read_cached` misses and before the ledger block, try `_read_cached(d / "probes" / key, key=..., n_stages=..., end=...)` for each `d` in `tech.cache_from`; on a hit call `ledger.hit()` when a ledger is given, log debug `"... cache hit in %s"` with the run dir, and return it.
- `sweep._records`: read `solves.jsonl` of every dir in `cache_dirs(tech)`. `uncached_limits`: a key counts as cached when `probes/<key>` is a dir in any of `cache_dirs(tech)`.
- `accurate_tech` uses `copy.copy`, so `cache_from` carries over; confirm with a one-line assert in an existing accurate test.
- Tests: fast unit test with a fake published probe dir copied into an attached cache (reuse whatever fixture `tests/test_probe*.py` uses to fabricate a `result.json`; if none fits, make the test slow and run one real short probe in run A, then probe the same route from tech B with `cache_from=(A.cache_dir,)`: `result.cached is True`, B's `probes/` has no entry for the key, A's tree listing (paths + mtimes) is unchanged). Plus: a corrupt attached `result.json` is a miss; `uncached_limits` honours attached caches.

### Task 4: CLI flag, GUI session, status label, resume

**Files:** `src/longhaul/cli.py` (gui parser near `--resume` ~line 949; `_gui` ~791; resume block ~1037), `src/longhaul/gui/session.py` (`GuiSession.__init__`, `load` ~154), `src/longhaul/gui/main_window.py` (status bar ~639/733, `capture_state` / restore), tests in `tests/test_cli.py`, `tests/test_gui.py` (or a new `tests/test_gui_cache_from.py`).

- Parser: `p.add_argument("--cache-from", nargs="+", action="extend", default=None, metavar="PATTERN", help="read probes from other runs' caches (glob, quote it; repeatable); new probes still go to this run")` on `gui` only. Allowed with `--resume`/`--resume-last`.
- `GuiSession(..., cache_from: Sequence[str] = ())`, stored as `self.cache_from` (tuple). In `load()`, right after `load_tech`: when patterns are set, `report = resolve_cache_from(self.cache_from, run_settings(tech), own_run_dir=self.run.run_dir)`, `attach(tech, report)`, keep `self.cache_from_report = report`, log `report.summary()` at INFO, `report.details()` at DEBUG and `report.warning()` at WARNING. `_gui` passes `args.cache_from or <patterns from the resume state> or ()`; and prints `report.summary()` (and the warning) to stderr once after the first load if that is reachable without restructuring, else the log line is enough (say which in the report).
- Window: when the session has a report, a permanent `QLabel` in the status bar (`addPermanentWidget`), text `cache-from: N runs` (N attached), tooltip `summary()` + newline + `details()`; warning colour when `warning()` is not None (use the theme's existing warning colour helper, grep `warning` in `gui/theme.py`). Update after every reload.
- `capture_state()` adds `"cache_from": list(session.cache_from)`; resume reads it. Do not bump `GUI_STATE_VERSION` unless loading an old state without the key fails (it must not: treat missing as `()`).
- Tests: parser accepts `--cache-from a b --cache-from c` giving `["a","b","c"]`; resume with stored patterns and no flag uses them; flag replaces stored ones; offscreen window shows the label text and tooltip for a fabricated report; no label without `--cache-from`.

### Task 5 (docs worker, parallel): docs and skill in sync

**Files:** `README.md` (CLI section for `gui`, and the run-directory paragraph that says separate runs do not share caches), `src/longhaul/help_text.py` (gui epilog, and the cache/runs topic that mentions `probes.jsonl`), `skills/longhaul-debugging/SKILL.md` (one bullet), `AGENTS.md` ("Separate CLI runs do not share probe caches; reuse happens within one invocation, a GUI session, or `gui --resume`." gains `or gui --cache-from`), `docs/config-guide.md` only if it discusses run dirs.

- Describe exactly the spec's behaviour: read-only, glob, repeatable, unquoted works, skip rules and why other-version is lossless, one summary line + status-bar label, resume re-expands, key change means pre-existing caches from before this version miss.
- Use the `summary()` example string from Task 2 verbatim.
- `tests/test_help.py` and `tests/test_cli.py::test_every_cli_flag_is_documented_in_the_readme` must pass once Task 4 lands (the docs worker does not run tests; the reviewer does).
