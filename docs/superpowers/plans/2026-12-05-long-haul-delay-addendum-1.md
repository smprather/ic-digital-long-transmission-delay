# Addendum 1 Implementation Plan: polarity, energy, waveform, results panel, LPE, step policy

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development
> (recommended) or superpowers:executing-plans to implement this plan task-by-task.
> Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Extend `longhaul` 0.2.0 with the six items of design addendum 1 and the
carry-over fixes, then run the netlist sensitivity study.

- **A.** Polarity for inverter routes: keep the smallest passing N when it is
  even, otherwise choose between a restorer cell at point B and the smallest
  passing even N above it.
- **B.** Energy per transition from the route supply, with leakage subtraction
  and an ideal-switching ratio.
- **C.** End-of-line waveform written by each deck and plotted in the GUI.
- **D.** A grouped results panel, chart tabs and a "Copy results" button, all
  reading through a new output registry.
- **E.** LPE cell netlists extracted at runtime, optionally reduced with the
  vendored `spice-subckt-rc-reduce`.
- **F.** An `"auto"` transient step policy.
- **G.** The carry-over fixes from the first build's reviews.
- **Last task:** the netlist sensitivity study (schematic, full LPE, TICER,
  merge, lump) with a report and a recommendation.

**Architecture deltas:**

- `EndSpec` names the structure at point B (`open`, `end_load`, `restorer`) and
  travels through `build_deck`, `probe_key` and `simulate`. A restorer probe is
  a distinct cache entry because the deck text differs.
- The deck grows two ideal supplies with 0 V sense sources: a **route** rail
  (drive cell, repeaters, restorer) and a **load** rail (end-load cell, or the
  restorer's fanout load). Route energy integrates the route rail only.
- `RouteFacts` carries the electrical facts the output registry needs, so
  `outputs.py` stays a pure `SolveResult -> value` vocabulary.
- `Tech.cell_netlists()` resolves which files a deck `.include`s: the configured
  schematic library, or per-cell LPE netlists reduced on demand. `Deck.includes`
  feeds their content hashes into the probe key.

**Tech stack:** unchanged (Python 3.14, uv, `open-eda-file-tools`, ngspice 46,
Magic 8.3, PyQt6, matplotlib, pytest, pytest-qt), plus Rust 1.96+/cargo for the
vendored reducer.

**Specs (read the cited sections first):**

- `docs/superpowers/specs/2026-12-04-long-haul-delay-design.md` (main design)
- `docs/superpowers/specs/2026-12-04-long-haul-delay-addendum-1.md` (this work)
- `docs/superpowers/specs/2026-12-04-sweep-plot-design.md` section 6 (the output
  registry vocabulary; the sweep tool is built after this plan)
- `docs/superpowers/2026-12-04-handoff.md` (state, environment facts)

**Plan home in the repo:** copy this file to
`docs/superpowers/plans/2026-12-05-long-haul-delay-addendum-1.md` as the first
execution step, and open the ledger at
`.superpowers/sdd/2026-12-05-long-haul-delay-addendum-1/progress.md`
(git-ignored) holding briefs, reports, review packages and every ruling with
what it costs if wrong.

**Models:** Sonnet for implementers and most reviewers; Opus for multi-file or
subtle reviews and fix waves. **Never Fable.**

---

## Global Constraints

- **Indentation.** Spaces only, never tabs: 4 spaces in Python and TOML arrays,
  2 in Markdown and YAML.
- **Python >= 3.14** (`.python-version` = `3.14`). Package `longhaul` in
  `src/longhaul/`, CLI entry point `longhaul = "longhaul.cli:main"`.
- **`open-eda-file-tools`** comes from the sibling checkout
  (`../open-eda-file-tools`, editable). After pulling it, run
  `uv sync --reinstall-package open-eda-file-tools`.
- **Read-only inputs.** Never modify `~/pdk/IHP-Open-PDK` or
  `~/SG13CMOS5L-custom-cells`. The LPE flow is reimplemented inside `longhaul`;
  the external `magic_lpe.tcl` and `fix_lpe.py` are references, not dependencies.
- **ngspice** is invoked as `ngspice -b deck.sp` in the deck's own directory.
  Decks load OSDI with `pre_osdi` inside `.control`, never through `.spiceinit`.
  Every deck keeps `set num_threads=1` in its first `.control` block.
- **Magic** is invoked as `magic -dnull -noconsole -rcfile <rc> script.tcl`,
  bounded by a timeout, with its process group killed on timeout.
- **Units inside the engine are SI** (seconds, ohms, farads, volts, joules).
  Configs and the GUI use um, ns, ohms and aF/um as labelled.
- **A probe is accepted only when** the rise and fall delays, all stage-end
  transition times, and the energy measurements (`t_settle`, `q_route`,
  `i_init`) are present and finite. ngspice's exit status is never taken as
  success.
- **The max-transition limit is never part of a probe's cache key.**
- **Cache root:** `$XDG_CACHE_HOME/longhaul/` (default `~/.cache/longhaul/`).
  It holds `probes/<key>/`, `probes/failed/`, `magic/<key>.json`,
  `lpe/<key>.spice`, `lpe_reduced/<key>.spice`, `probes.jsonl`, `solves.jsonl`.
- **Tests that need ngspice, Magic, cargo or the PDK** are marked
  `@pytest.mark.slow`. `uv run pytest -m "not slow"` must pass with none of them
  installed. Reading PDK files in unmarked tests is allowed.
- **Never** run `tmux kill-server`, `killall tmux` or `pkill tmux`.
- **Commits** on branch `design/long-haul-delay`, never pushed without asking.
  Messages end with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`;
  subagents use their own harness trailer.
- **Shared test helpers** live in `tests/helpers.py`, shared fixtures in
  `tests/conftest.py`. Extend them; never fork a second copy. During parallel
  waves only the controller edits those two files (see Waves).

---

## Review Focus

1. **Energy is measured on the right supply, over the right window, with the
   right sign.** Route cells only; the end-load and the restorer's fanout load
   sit on a separate ideal source. Integration runs from the input edge to
   `t_settle` (99% of swing), and the leakage term subtracts the mean of this
   deck's `i_init` and the *other* deck's `i_init`. A sign error or a load
   rail counted twice will not fail any test that only checks "positive".
   Tasks 3, 4, 10, 15.
2. **Probe-key integrity.** The deck text hash (fix C1) covers the restorer
   structure, the sense sources, the meas lines, the `wrdata` line and the auto
   step. It does **not** cover the content of an included file, so every
   generated or reduced cell netlist a deck includes must be hashed into the
   key. The max-transition limit must still never appear. Tasks 2, 6, 7, 11, 12.
3. **Polarity never drives the search.** The smallest passing N is still found
   on the base end structure. The restorer probe is an extra probe at that N and
   is discarded, with a warning naming `[polarity]`, when any of its transitions
   exceeds the limit. The even-N scan must respect `max_stages`, cancellation
   and the batch accounting. Tasks 11, 13.
4. **Old cache entries must degrade to a miss, never to a crash.** New required
   fields in `ProbeResult.from_json` raise `KeyError`, which `_read_cached`
   already treats as a miss. Never give the new fields defaults in `from_json`.
   Task 2.
5. **LPE and reduction failures are typed errors.** A Magic timeout, a missing
   GDS, a missing or unbuildable reducer binary, a reducer exit status of 1 and
   an unreadable cached netlist must each surface as `ConfigError` or
   `SimulationFailed` naming the file or key, never as a traceback from deep
   inside a solve. Tasks 6, 7, 12.
6. **The GUI degrades gracefully.** The panel must render `None` values (a
   probe without energy, a `cannot_meet` result, `probe is None`), keep the
   "(stale)" marking, and never dereference a missing waveform file. Tasks 13.
7. **The slider fixes must not move the quantized grid.** Anchoring, step
   snapping, the max box and the tick/label layout are covered by existing
   tests; the carry-over fixes change rejection behaviour, page stepping and
   paint cost only. Task 8.
8. **The fast suite still passes with no tools installed.** Every new test that
   shells out to ngspice, Magic or cargo is marked slow. Tasks 4, 6, 7, 15.

---

## Calls this plan makes (not fixed by the addendum)

Each is a builder's call; correct it in review if it is wrong.

1. **`EndSpec` replaces the `route.end_load` boolean inside the deck.** The
   route keeps its checkbox; `end_spec(cfg, catalog, route, kind=None)` derives
   the structure. `kind="restorer"` ignores `route.end_load`: the restorer
   always sits at B with its fanout load.
2. **Two ideal supplies with 0 V sense sources**, not one. `VSENSE vdd vdd_r 0`
   feeds the route rail, `VSENSEL vddl vddl_r 0` feeds the load rail. Current
   through a series sense source is positive into the circuit, so `q_route`
   needs no sign flip.
3. **`t_settle`, `q_route` and `i_init` are required measurement names**, so a
   missing one triggers the existing stop-time retry (addendum B).
4. **`C_sw` counts every input a route cell drives**, including the end-load
   input and the restorer's fanout inputs (`fanout x input_cap_f`), because the
   route supply charges them. The load cells' own supply is still excluded.
5. **The Elmore estimate** is
   `(drive_ohms + via_up + via_down_end) * (C_wire + C_end_in) + 0.5 * R_wire * C_wire`,
   labelled "estimate". `R_wire` and `C_wire` are the wire only; via resistance
   enters through the driver term.
6. **`[solve] tran_step` replaces `tran_step_ps`**, with an optional
   `[solve] tran_step_scale` (default 1.0) so the convergence test can halve an
   auto step. The scale applies *after* the 1-10 ps clamp, otherwise halving a
   1 ps step would be a no-op and the test vacuous.
7. **A new status is not introduced.** When N is odd and no fix is available
   (the even scan is exhausted and the restorer fails its limit), the result
   stays `status = "met"` with `polarity_fix = "none"` and a warning naming
   `[polarity]`, so the sweep tool's status vocabulary is unchanged.
8. **The output registry carries panel-only entries** beyond the sweep's 19
   plottable names (Elmore, wire R/C, worst-transition stage and edge,
   polarity). They are marked `plottable = False` so the sweep tool can filter.
9. **The catalog still reads the schematic netlists** for `.subckt` ports;
   `netlist_source` changes only what the deck includes. LPE ports are
   reordered to the schematic order.
10. **The reducer's identity is the sha256 of its binary**, not a `--version`
    flag (the tool has none).
11. **`vendor/spice-subckt-rc-reduce` is pinned at `8b80671`** as the addendum
    says. The local clone's `main` is `87918d7`; if the pinned commit is not
    reachable, Task 7 vendors `main` instead and records which one it used in
    `vendor/PINNED.md` (decision 5).
12. **The sensitivity study is a script plus a report** (`scripts/netlist_study.py`,
    `docs/superpowers/reports/...`). It changes no shipped default.

---

## Decisions on the open spikes (no blocking spikes)

The addendum and the specs leave a few things unproven. Each is **decided here**
so no task blocks on an experiment. Every decision is recorded in the ledger, and
where it changes shipped behaviour it appears in the code as a named constant or
an exact assertion with a comment. **If an implementer finds a decision wrong, it
flips the named constant or the assertion, records the measured value in the
ledger, and carries on. No step in this plan waits for an experiment to
succeed.**

1. **Chained measurement (Task 4).** The deck writes
   `meas tran q_route integ i(vsense) from=1e-10 to=$&t_settle`. ngspice's
   control language substitutes `$&vector` before a command runs, and a `meas`
   inside `.control` leaves its result as a vector in the current plot, so the
   earlier `t_settle` resolves. The module constant is
   `SETTLE_REF = "$&t_settle"` in `deck.py`.
   - **Safety net:** if the idiom were silently unsupported, the integration
     window would collapse and `q_route` would come back as 0 or fail to parse.
     `probe` rejects a non-positive `q_route` and a `t_settle` at or before the
     input edge, so a wrong idiom fails loudly instead of reporting a plausible
     wrong energy.
   - **Decided fallback:** `SETTLE_REF = "tstop"`, with `probe` subtracting
     `i_final * (tstop - t_settle)`, which is exact once the node has settled.
2. **Current sign (Task 4).** `VSENSE vdd vdd_r 0` sits in series between the
   ideal rail and the route cells, so `i(vsense)` is positive when the circuit
   draws current. `q_route` and `i_init` are positive as written and `probe`
   asserts it. There is no sign flip anywhere in the engine.
3. **Waveform decimation (Tasks 4 and 10).** **The deck writes the full
   waveform and Python decimates it**; no in-deck ngspice index trick.
   - Task 4 writes `<edge>_wave_full.dat` with `wrdata`, `wr_singlescale` and
     `wr_vecnames`: three columns, time, `v(in)`, `v(<target>)`.
   - Task 10 reads it, keeps at most 2000 rows preserving the first and last
     sample, writes `<edge>_wave.dat` into the staging directory, and deletes
     the full file before publishing so the cache does not grow.
   - **Cost:** one extra file write per deck and a small Python pass.
     **Benefit:** no dependence on an ngspice vector-slicing idiom, and the
     measurements cannot be disturbed because decimation runs after ngspice has
     exited.
   - This deviates from the addendum's literal "each deck writes ... decimated".
     The published probe directory still holds a decimated `<edge>_wave.dat`,
     which is what the GUI and any later consumer read.
4. **LPE pinned counts (Task 6).** Implement the flow exactly as
   `magic_lpe.tcl` sets it and assert the addendum's numbers for
   `sg13cmos5l_buf_4`: 44 resistors, 23 capacitors, devices `sg13_lv_nmos` and
   `sg13_lv_pmos`. If this machine's Magic returns different counts, record the
   actual numbers and the Magic version in `lpe.py` and in the ledger, and keep
   the assertion exact. Never weaken it to "greater than zero". The LPE cache
   key covers the Magic identity, so a Magic upgrade invalidates the cached
   netlists anyway.
5. **Reducer pin (Task 7).** Vendor `8b80671` as the addendum says, with
   `--squash`. If that commit is not reachable from the local clone or origin,
   **vendor the local `main` (`87918d7`) instead and record the substitution**.
   Either way, write `vendor/PINNED.md` with the commit actually vendored, the
   source and the date, so a later agent can see the pin without reading git
   history.
6. **Stop-time sizing (Task 5).** **Keep the sum (ruling R16) and add a settle
   term**; do not switch to `max(driver, wire)`. The term is
   `SETTLE_TAIL * (drive_ohms * (c_stage + end_cap_f) + 0.5 * r_stage * c_stage)`
   with `SETTLE_TAIL = 4.0`, the 99%-versus-50% tail of an RC step (about
   3.9 tau). Task 5 still measures the run-time cost on three routes and
   reports it; a cost above 10% becomes a recorded follow-up, not a blocker and
   not a reason to change the formula mid-wave.

---

## File Structure

```
pyproject.toml                          unchanged (no new Python deps)
configs/sg13cmos5l_slow.toml            + [polarity], [spice.lpe], [spice.lpe.reduce],
                                        [spice] netlist_source, [solve] tran_step/_scale
src/longhaul/__init__.py                version 0.3.0
src/longhaul/config.py                  new keys, tran_step union, default_max_tran_ns check
src/longhaul/model.py                   + EndSpec, RouteFacts, end_spec(), route_facts(),
                                        wire_model(..., end_cell=None)
src/longhaul/outputs.py                 NEW: the output registry and SI formatting
src/longhaul/deck.py                    end structures, two rails, includes, energy meas,
                                        wrdata, auto step, tstop revisit
src/longhaul/lpe.py                     NEW: Magic LPE per cell, port reorder, cache
src/longhaul/reduce.py                  NEW: vendored reducer driver, cache
src/longhaul/probe.py                   energy assembly, waveform, end spec, netlists
src/longhaul/solve.py                   polarity candidates, facts, warnings, flat outputs
src/longhaul/tech.py                    restorer and LPE startup checks, cell_netlists()
src/longhaul/cache.py                   probe_key(end=, netlists=), new config settings,
                                        generated-netlist hashing
src/longhaul/ngspice.py                 cancel skips reaped processes
src/longhaul/cli.py                     registry-driven summary
src/longhaul/gui/widgets.py             slider carry-over fixes
src/longhaul/gui/main_window.py         results panel, tabs, waveform plot, Copy results
vendor/spice-subckt-rc-reduce/          NEW: git subtree pinned at 8b80671
vendor/PINNED.md                        NEW: the commit actually vendored, its source, the date
scripts/netlist_study.py                NEW: the sensitivity study runner
docs/superpowers/reports/<date>-netlist-sensitivity.md   NEW: study report
tests/test_outputs.py                   NEW
tests/test_lpe.py                       NEW
tests/test_reduce.py                    NEW
tests/test_energy.py                    NEW (slow)
tests/test_convergence.py               auto-step points
tests/test_*.py                         extended per task
```

---

## Waves and file ownership

Parallel waves run in separate worktrees. **Inside a wave, an implementer edits
only the files listed for its tasks.** No implementer edits
`tests/helpers.py`, `tests/conftest.py`, `pyproject.toml` or
`configs/sg13cmos5l_slow.toml` during a parallel wave; the controller applies
those at merge.

| Wave | Implementer | Tasks | Owns |
|---|---|---|---|
| 1 | A (sequential) | 1, 2 | `config.py`, `outputs.py`, `model.py`, `deck.py` (fields only), `probe.py` (fields only), `solve.py` (fields only), `cache.py`, `__init__.py`, `configs/*.toml`, `tests/helpers.py`, `tests/conftest.py`, `tests/test_config.py`, `tests/test_outputs.py`, `tests/test_model.py`, `tests/test_cache.py`, `tests/test_probe.py`, `tests/test_solve.py`, `tests/test_deck.py` |
| 2 | A (sequential) | 3, 4, 5 | `deck.py`, `tests/test_deck.py` |
| 2 | B | 6 | `lpe.py`, `tests/test_lpe.py` |
| 2 | C | 7 | `vendor/**`, `.gitignore`, `reduce.py`, `tests/test_reduce.py` |
| 2 | D | 8 | `gui/widgets.py`, `tests/test_gui.py` (slider tests only) |
| 2 | E | 9 | `ngspice.py`, `tests/test_ngspice.py` |
| 3 | A (sequential) | 10, 11 | `probe.py`, `solve.py`, `tests/test_probe.py`, `tests/test_solve.py` |
| 3 | B | 12 | `tech.py`, `tests/test_tech.py` |
| 3 | C | 13 | `gui/main_window.py`, `tests/test_gui.py` (panel tests only) |
| 4 | A (sequential) | 14, 15, 16, 17, 18 | `cli.py`, `tests/test_cli.py`, `tests/test_convergence.py`, `tests/test_energy.py`, `README.md`, `configs/*.toml` (comments), `scripts/netlist_study.py`, `docs/superpowers/reports/**` |

**Merge gate after every wave:** the controller merges each worktree, then runs
`uv run pytest -m "not slow"` on the merged tree. A wave is not closed until
that passes.

---

## Task 1: Config surface for addendum 1, version bump

**Files:**
- Modify: `src/longhaul/config.py`, `src/longhaul/__init__.py`,
  `src/longhaul/cache.py`, `configs/sg13cmos5l_slow.toml`,
  `tests/test_config.py`, `tests/test_cache.py`, `tests/helpers.py`
- Create: none

**Interfaces:**
- Produces, in `config.py`:
  - New `Config` fields (no defaults; every key is mandatory unless marked
    optional):
    - `polarity_policy: str` (`[polarity] policy`)
    - `restore_family: str`, `restore_drive: int`, `restore_fanout: int`
      (`[polarity] restore_family`, `restore_drive`, `restore_fanout`)
    - `netlist_source: str` (`[spice] netlist_source`)
    - `lpe_gds: Path` (`[spice.lpe] gds`)
    - `reduce_algorithm: str`, `reduce_tau: float`, `reduce_max_fill: int`,
      `reduce_r_threshold: float`, `reduce_short_body_to_rail: bool`,
      `reduce_binary: Path` (`[spice.lpe.reduce] ...`)
    - `tran_step_ps: float | None` and `tran_step_auto: bool`
      (`[solve] tran_step`, which is either the string `"auto"` or a number in
      ps). The old `tran_step_ps` config key is gone.
    - `tran_step_scale: float` (`[solve] tran_step_scale`, **optional**,
      defaults to 1.0)
  - Validation, each raising `ConfigError` naming the dotted key:
    - `polarity.policy` in `{"auto", "even", "restorer"}`
    - `polarity.restore_drive >= 1`, `polarity.restore_fanout >= 1`
    - `spice.netlist_source` in `{"schematic", "lpe"}`
    - `spice.lpe.reduce.algorithm` in `{"none", "ticer", "merge", "lump"}`
    - `spice.lpe.reduce.tau` finite and > 0; `max_fill >= 0`;
      `r_threshold` finite and >= 0
    - `solve.tran_step`: `"auto"`, or a finite number > 0
    - `solve.tran_step_scale`: finite and > 0
    - `solve.default_max_tran_ns`: finite and > 0 (carry-over G3)
    - `spice.lpe.reduce.binary`: expanded like every other path, and when
      relative resolved against the config file's directory
- `__init__.py`: `__version__ = "0.3.0"` (invalidates every cached probe).
- `cache._config_settings` records, in place of `tran_step_ps`:
  `tran_step_ps`, `tran_step_auto`, `tran_step_scale`, `polarity`,
  `netlist_source`, `lpe_gds`, `reduce`.
- `tests/helpers.py` gains `config_with_tran_step`, `config_with_polarity`,
  `config_with_netlist_source`, `config_with_reduce`, each a regex edit of the
  reference TOML in the existing `_config_copy` style.

**Rules:**
- `tran_step` is read with a new `_step_policy(root, "solve.tran_step")`
  helper: a string must be exactly `"auto"`; a number must be finite and > 0;
  anything else raises `ConfigError` naming `solve.tran_step`.
- A config that still carries `solve.tran_step_ps` fails with
  `ConfigError` naming `solve.tran_step`, because the key is now missing.
- The reference config ships `[solve] tran_step = "auto"`,
  `[solve] tran_step_scale = 1.0`, `[polarity] policy = "auto"`,
  `restore_family = "inv"`, `restore_drive = 2`, `restore_fanout = 3`,
  `[spice] netlist_source = "schematic"`, `[spice.lpe] gds = "~/pdk/.../gds/sg13cmos5l_stdcell.gds"`,
  and `[spice.lpe.reduce] algorithm = "lump"`, `tau = 1e-14`, `max_fill = 6`,
  `r_threshold = 0.0`, `short_body_to_rail = true`,
  `binary = "vendor/spice-subckt-rc-reduce/target/release/spice-subckt-rc-reduce"`.
- Add the new config-only inputs to the `CONFIG_ONLY` dict in
  `tests/test_cache.py`, so the existing key-sensitivity test covers them.

- [ ] **Step 1: Write the failing tests** in `tests/test_config.py`:

```python
def test_reference_config_addendum_values():
    cfg = load_config(CONFIG)
    assert (cfg.polarity_policy, cfg.restore_family, cfg.restore_drive, cfg.restore_fanout) == ("auto", "inv", 2, 3)
    assert cfg.netlist_source == "schematic" and cfg.lpe_gds.name == "sg13cmos5l_stdcell.gds"
    assert (cfg.reduce_algorithm, cfg.reduce_tau, cfg.reduce_max_fill) == ("lump", 1e-14, 6)
    assert cfg.reduce_r_threshold == 0.0 and cfg.reduce_short_body_to_rail is True
    assert cfg.reduce_binary.is_absolute() and cfg.reduce_binary.name == "spice-subckt-rc-reduce"
    assert cfg.tran_step_auto is True and cfg.tran_step_ps is None and cfg.tran_step_scale == 1.0

def test_numeric_tran_step():
    cfg = load_config(config_with_tran_step(tmp_path, 5.0))
    assert cfg.tran_step_auto is False and cfg.tran_step_ps == 5.0

@pytest.mark.parametrize("value", ["fast", 0, -1.0, "10p"])
def test_bad_tran_step(value, tmp_path):
    with pytest.raises(ConfigError, match=r"solve\.tran_step"):
        load_config(config_with_tran_step(tmp_path, value))

@pytest.mark.parametrize("key,value", [
    ("polarity.policy", "sometimes"), ("polarity.restore_fanout", 0),
    ("spice.netlist_source", "cdl"), ("spice.lpe.reduce.algorithm", "gp"),
    ("spice.lpe.reduce.tau", 0.0), ("solve.tran_step_scale", 0.0),
    ("solve.default_max_tran_ns", 0.0), ("solve.default_max_tran_ns", float("nan")),
])
def test_new_keys_rejected_naming_them(key, value, tmp_path):
    with pytest.raises(ConfigError, match=re.escape(key)):
        load_config(config_with_key(tmp_path, key, value))

def test_old_tran_step_key_is_gone(tmp_path):
    with pytest.raises(ConfigError, match=r"solve\.tran_step"):
        load_config(config_with_key(tmp_path, "solve.tran_step_ps", 10.0))

def test_version_is_0_3_0():
    assert longhaul.__version__ == "0.3.0"
```

- [ ] **Step 2: Run them to make sure they fail**

  Run: `uv run pytest tests/test_config.py tests/test_cache.py -v`
  Expected: FAIL.

- [ ] **Step 3: Implement** the config surface, the version bump, the
  `tests/helpers.py` additions and the `cache._config_settings` update.

- [ ] **Step 4: Run the tests to make sure they pass**

  Run: `uv run pytest tests/test_config.py tests/test_cache.py -v`
  Expected: PASS. Then `uv run pytest -m "not slow" -q` to catch the
  `tran_step_ps` rename in `tests/test_convergence.py` (that file is slow; fix
  its `tran_step_ps=5.0` refinement to `tran_step_scale=0.5` here so wave 2
  starts clean).

- [ ] **Step 5: Commit** with the message "Add the addendum 1 config surface
  and bump to 0.3.0".

---

## Task 2: Result schema and the output registry

This task defines the contracts every later task codes against. It adds fields
and signatures with inert defaults; behaviour lands in Tasks 3-13.

**Files:**
- Create: `src/longhaul/outputs.py`, `tests/test_outputs.py`
- Modify: `src/longhaul/model.py`, `src/longhaul/deck.py`,
  `src/longhaul/probe.py`, `src/longhaul/solve.py`, `src/longhaul/cache.py`,
  `tests/test_model.py`, `tests/test_deck.py`, `tests/test_probe.py`,
  `tests/test_solve.py`, `tests/test_cache.py`

**Interfaces:**
- `model.py`:
  - `@dataclass(frozen=True) class EndSpec: kind: str; cell: Cell | None = None; fanout: int = 1`
    with `kind` in `{"open", "end_load", "restorer"}`.
  - `def end_spec(cfg, catalog, route, kind: str | None = None) -> EndSpec`:
    `kind=None` gives `"end_load"` when `route.end_load` else `"open"`;
    `"restorer"` uses `catalog.get(route.vth, cfg.restore_family, cfg.restore_drive)`
    and `cfg.restore_fanout`; `"open"` has `cell=None`.
  - `@dataclass(frozen=True) class RouteFacts` with fields `vdd: float`,
    `r_ohm_per_um: float`, `c_f_per_um: float`, `c_ground_f_per_um: float`,
    `c_couple_f_per_um: float`, `r_total_ohm: float`, `c_total_f: float`,
    `c_sw_f: float`, `drive_ohms: float`, `via_up_ohm: float`,
    `via_down_end_ohm: float`, `end_input_cap_f: float`,
    `cell_name: str`, `cell_width_um: float`, `cell_height_um: float`,
    `restorer_cell: str | None`.
  - `def route_facts(cfg, pvt, catalog, route, wire, end: EndSpec) -> RouteFacts`.
    `c_ground = (down + up + sub) * 1e-18 * cap_multiplier`,
    `c_couple = couple * 1e-18 * cap_multiplier`,
    `r_total = r_ohm_per_um * length_um`, `c_total = c_f_per_um * length_um`,
    and
    `c_sw = c_total + (n_stages - 1) * cell.input_cap_f + end_input_cap_f`
    where `end_input_cap_f` is the end-load input cap, or
    `restorer.input_cap_f * (1 + fanout)` for a restorer end.
    Note `route_facts` needs `n_stages`, so its signature is
    `route_facts(cfg, pvt, catalog, route, wire, end, n_stages)`.
  - `wire_model(..., end_cell: Cell | None = None)`: the last stage's
    `via_down_end_ohm` uses `end_cell`'s pin layer when given, else the
    end-load cell's.
- `deck.py`: `Deck` gains `includes: tuple[Path, ...] = ()`,
  `tran_step_ps: float | None = None`, `end: EndSpec | None = None` (all
  defaulted so existing construction still works), and `build_deck` gains
  `end: EndSpec | None = None` and `netlists: Mapping[str, Path] | None = None`.
- `probe.py`: `ProbeResult` gains, with defaults so existing tests still
  construct it:
  `end_kind: str = "end_load"`, `end_cell: str | None = None`,
  `end_fanout: int = 1`, `energy_rise_j: float | None = None`,
  `energy_fall_j: float | None = None`, `i_init_rise_a: float | None = None`,
  `i_init_fall_a: float | None = None`, `t_settle_rise_s: float | None = None`,
  `t_settle_fall_s: float | None = None`, `tran_step_ps: float | None = None`.
  `to_json` writes every new field; **`from_json` requires them all** (a
  `KeyError` makes an old entry a miss). `simulate` gains
  `end: EndSpec | None = None` and `netlists: Mapping[str, Path] | None = None`.
- `solve.py`: `SolveResult` gains `facts: RouteFacts | None = None`,
  `polarity_fix: str | None = None`, `polarity_delay_even_s: float | None = None`,
  `polarity_delay_restorer_s: float | None = None`,
  `warnings: tuple[str, ...] = ()`. `to_json` adds `facts`, the polarity
  fields, `warnings`, and **every registry name as a flat top-level key**
  computed through `outputs.values(self)`.
- `cache.py`: `probe_key(tech, route, n_stages, wire=None, end=None, netlists=None)`
  hashes the deck text as today plus
  `"includes": {str(path): sha256(path) for path in deck.includes}`.
- `outputs.py`:
  - `@dataclass(frozen=True) class Output` with `name: str`, `label: str`,
    `unit: str`, `group: str`, `derive: Callable[[SolveResult], float | None]`,
    `kind: str = "number"` (`"number" | "integer" | "text"`),
    `display: tuple[str, float] | None = None`, `template: str | None = None`,
    `plottable: bool = True`.
  - `REGISTRY: tuple[Output, ...]`, `names() -> tuple[str, ...]`,
    `plottable_names() -> tuple[str, ...]`, `by_name(name) -> Output`,
    `groups() -> tuple[str, ...]`, `values(result) -> dict[str, float | None]`,
    `format_si(value, unit) -> str`, `format_output(output, value) -> str`.

**The registry (30 entries; 19 plottable):**

| name | label | unit | group | kind / display | derivation |
|---|---|---|---|---|---|
| `delay_rise_s` | Rise delay | s | timing | number | `probe.delay_rise_s` |
| `delay_fall_s` | Fall delay | s | timing | number | `probe.delay_fall_s` |
| `delay_worst_s` | Worst delay | s | timing | number | `max(rise, fall)` |
| `delay_per_um_s` | Delay per length | s/um | timing | number, display `("ps/um", 1e12)` | `delay_worst_s / length_um` |
| `velocity_m_per_s` | Signal velocity | m/s | timing | number, display `("mm/ns", 1e-6)` | `length_um * 1e-6 / delay_worst_s` |
| `worst_tran_s` | Worst transition | s | timing | number | `probe.worst_tran_s()` |
| `elmore_delay_s` | Elmore estimate (unrepeated) | s | timing | number, panel only | see call 5 |
| `worst_tran_stage` | Worst transition stage | "" | timing | integer, panel only | index of the worst transition |
| `worst_tran_edge` | Worst transition edge | "" | timing | text, panel only | `"rise"` or `"fall"` |
| `n_stages` | Stages | "" | repeaters | integer | `probe.n_stages` |
| `repeaters` | Repeaters | "" | repeaters | integer | `n_stages - 1` |
| `stage_length_um` | Stage length | um | repeaters | number | `probe.stage_length_um` |
| `cells` | Cells | "" | repeaters | integer | `result.cell_count` |
| `area_um2` | Area | um2 | repeaters | number, display `("um2", 1.0)` | `result.cell_area_um2` |
| `area_per_mm_um2` | Area per mm | um2/mm | repeaters | number, display `("um2/mm", 1.0)` | `area_um2 / (length_um / 1000)` |
| `energy_rise_j` | E(0->1) | J | energy | number | `probe.energy_rise_j` |
| `energy_fall_j` | E(1->0) | J | energy | number | `probe.energy_fall_j` |
| `energy_cycle_j` | Energy per cycle | J | energy | number | `rise + fall` |
| `power_per_ghz_w` | Power per toggle rate | W/GHz | energy | number | `energy_cycle_j * 1e9` |
| `energy_per_mm_j` | Energy per mm | J/mm | energy | number | `energy_cycle_j / (length_um / 1000)` |
| `ideal_ratio` | Energy vs ideal | "" | energy | number, template `"{value:.2f}x ideal"` | `energy_cycle_j / (c_sw_f * vdd**2)` |
| `leakage_w` | Leakage power | W | energy | number | `vdd * (i_init_rise + i_init_fall) / 2` |
| `r_ohm_per_um` | Wire R per um | ohm/um | wire | number, panel only | `facts.r_ohm_per_um` |
| `c_f_per_um` | Wire C per um | F/um | wire | number, panel only | `facts.c_f_per_um` |
| `c_ground_f_per_um` | C to ground per um | F/um | wire | number, panel only | `facts.c_ground_f_per_um` |
| `c_couple_f_per_um` | Coupling C per um | F/um | wire | number, panel only | `facts.c_couple_f_per_um` |
| `r_total_ohm` | Total wire R | ohm | wire | number, panel only | `facts.r_total_ohm` |
| `c_total_f` | Total wire C | F | wire | number, panel only | `facts.c_total_f` |
| `polarity_fix` | Polarity fix | "" | polarity | text, panel only | `result.polarity_fix or "none"` |
| `polarity_alt_delay_s` | Alternative fix delay | s | polarity | number, panel only | the unchosen candidate's delay |

**Rules:**
- Every `derive` returns `None` when its inputs are missing (no probe, no
  facts, no energy), never raises.
- `format_si(value, unit)`: pick the prefix from the value's magnitude on a
  ladder anchored at the unit's canonical base (`s`, `m`, `J`, `W`, `F`, `ohm`,
  `V`, `A`, with `um` = 1e-6 m and `um2` = 1e-12 m2), render 3 significant
  digits, and never emit a mantissa of `1000` (bump the prefix instead). `0`
  renders `0 <unit>`; `None` renders an em dash; a value whose leading token is
  not prefixable renders with no prefix.
- `format_output` uses `template` when present, else `display`, else
  `format_si`; `kind == "integer"` renders `f"{int(v)}"`; `kind == "text"`
  renders the string.
- The 19 `plottable_names()` are exactly the sweep design's list; assert that
  in a test so a future rename cannot silently break the sweep tool.

- [ ] **Step 1: Write the failing tests** in `tests/test_outputs.py`:

```python
SWEEP_NAMES = {"delay_rise_s", "delay_fall_s", "delay_worst_s", "delay_per_um_s",
    "velocity_m_per_s", "worst_tran_s", "n_stages", "repeaters", "stage_length_um",
    "cells", "area_um2", "area_per_mm_um2", "energy_rise_j", "energy_fall_j",
    "energy_cycle_j", "power_per_ghz_w", "energy_per_mm_j", "ideal_ratio", "leakage_w"}

def test_plottable_names_match_the_sweep_design():
    assert set(outputs.plottable_names()) == SWEEP_NAMES
    assert set(outputs.names()) - SWEEP_NAMES == {
        "elmore_delay_s", "worst_tran_stage", "worst_tran_edge", "r_ohm_per_um",
        "c_f_per_um", "c_ground_f_per_um", "c_couple_f_per_um", "r_total_ohm",
        "c_total_f", "polarity_fix", "polarity_alt_delay_s"}

def test_groups():
    assert outputs.groups() == ("timing", "repeaters", "energy", "wire", "polarity")

def test_derived_values(result):          # fixture: a synthetic SolveResult with facts
    v = outputs.values(result)
    assert v["delay_worst_s"] == pytest.approx(max(result.probe.delay_rise_s, result.probe.delay_fall_s))
    assert v["delay_per_um_s"] == pytest.approx(v["delay_worst_s"] / result.route.length_um)
    assert v["velocity_m_per_s"] == pytest.approx(result.route.length_um * 1e-6 / v["delay_worst_s"])
    assert v["repeaters"] == result.probe.n_stages - 1
    assert v["area_per_mm_um2"] == pytest.approx(result.cell_area_um2 / (result.route.length_um / 1000))
    assert v["energy_cycle_j"] == pytest.approx(v["energy_rise_j"] + v["energy_fall_j"])
    assert v["power_per_ghz_w"] == pytest.approx(v["energy_cycle_j"] * 1e9)
    assert v["energy_per_mm_j"] == pytest.approx(v["energy_cycle_j"] / (result.route.length_um / 1000))
    assert v["ideal_ratio"] == pytest.approx(v["energy_cycle_j"] / (result.facts.c_sw_f * result.facts.vdd ** 2))
    assert v["leakage_w"] == pytest.approx(result.facts.vdd * (result.probe.i_init_rise_a + result.probe.i_init_fall_a) / 2)

def test_elmore_matches_the_hand_formula(result):
    f = result.facts
    expected = (f.drive_ohms + f.via_up_ohm + f.via_down_end_ohm) * (f.c_total_f + f.end_input_cap_f) \
        + 0.5 * f.r_total_ohm * f.c_total_f
    assert outputs.values(result)["elmore_delay_s"] == pytest.approx(expected)

def test_missing_inputs_give_none(result):
    bare = replace(result, probe=None, facts=None)
    assert all(v is None for v in outputs.values(bare).values())

@pytest.mark.parametrize("value,unit,text", [
    (0.0, "s", "0 s"), (1e-12, "s", "1.00 ps"), (999.6e-12, "s", "1.00 ns"),
    (3.37198e-10, "s", "337 ps"), (1234.0, "ohm", "1.23 kohm"),
    (5000.0, "um", "5.00 mm"), (0.2, "um", "200 nm"), (1.1e-18 * 500, "F/um", "550 aF/um"),
    (-1.5e-12, "s", "-1.50 ps"), (2.5e-15, "J", "2.50 fJ"),
])
def test_format_si(value, unit, text):
    assert outputs.format_si(value, unit) == text

def test_format_output_display_and_template():
    assert outputs.format_output(outputs.by_name("delay_per_um_s"), 1.2e-12) == "1.20 ps/um"
    assert outputs.format_output(outputs.by_name("velocity_m_per_s"), 1.5e8) == "150 mm/ns"
    assert outputs.format_output(outputs.by_name("ideal_ratio"), 1.337) == "1.34x ideal"
    assert outputs.format_output(outputs.by_name("polarity_fix"), "restorer") == "restorer"
    assert outputs.format_output(outputs.by_name("cells"), 12.0) == "12"
```

- [ ] **Step 2: Write the failing schema tests** in `tests/test_model.py`,
  `tests/test_deck.py`, `tests/test_probe.py`, `tests/test_solve.py`,
  `tests/test_cache.py`:

```python
# tests/test_model.py
def test_end_spec_variants(cfg, catalog, route):
    assert end_spec(cfg, catalog, route).kind == "end_load"
    assert end_spec(cfg, catalog, replace(route, end_load=False)).kind == "open"
    r = end_spec(cfg, catalog, route, "restorer")
    assert (r.kind, r.cell.name, r.fanout) == ("restorer", "sg13cmos5l_inv_2", 3)

def test_route_facts_splits_and_c_sw(cfg, pvt, catalog, route, wire):
    f = route_facts(cfg, pvt, catalog, route, wire, end_spec(cfg, catalog, route), 4)
    assert f.c_f_per_um == pytest.approx(f.c_ground_f_per_um + f.c_couple_f_per_um)
    assert f.r_total_ohm == pytest.approx(wire.r_ohm_per_um * route.length_um)
    cell = catalog.get(route.vth, route.family, route.drive)
    load = catalog.get(route.vth, cfg.end_load_family, cfg.end_load_drive)
    assert f.c_sw_f == pytest.approx(f.c_total_f + 3 * cell.input_cap_f + load.input_cap_f)

# tests/test_probe.py
def test_from_json_requires_the_new_fields(probe_json):
    d = dict(probe_json)
    for name in ("energy_rise_j", "end_kind", "tran_step_ps"):
        d.pop(name)
    with pytest.raises(KeyError):
        ProbeResult.from_json(d, Path("/tmp"))

# tests/test_cache.py
def test_probe_key_follows_the_included_netlist(tmp_path, fake_tech):
    net = tmp_path / "cell.spice"; net.write_text("* a\n")
    k1 = probe_key(fake_tech, route(), 2, netlists={"sg13cmos5l_buf_4": net})
    net.write_text("* b\n")
    k2 = probe_key(fake_tech, route(), 2, netlists={"sg13cmos5l_buf_4": net})
    assert k1 != k2

# tests/test_solve.py
def test_to_json_carries_every_registry_name(tmp_tech):
    r = solve(tmp_tech, route(), 0.020, simulate_fn=fake({1: 10}))
    assert set(outputs.names()) <= set(r.to_json())
    assert r.to_json()["n_stages"] == outputs.values(r)["n_stages"]
```

- [ ] **Step 3: Run them to make sure they fail**

  Run: `uv run pytest tests/test_outputs.py tests/test_model.py tests/test_deck.py tests/test_probe.py tests/test_solve.py tests/test_cache.py -v`
  Expected: FAIL.

- [ ] **Step 4: Implement** `outputs.py`, the `EndSpec`/`RouteFacts`/`end_spec`/
  `route_facts` additions, the `Deck`/`ProbeResult`/`SolveResult` fields and
  `probe_key` extension. Keep every new behaviour inert: `route_facts` is not
  yet called by `solve`, `end_spec` is not yet used by `build_deck`, and the
  energy fields stay `None`.

- [ ] **Step 5: Run the tests to make sure they pass**

  Run: `uv run pytest -m "not slow" -q`
  Expected: PASS, with no behaviour change anywhere.

- [ ] **Step 6: Commit** with the message "Add the result schema and the output
  registry".

---

## Task 3: Deck end structures, includes and the auto step

**Files:**
- Modify: `src/longhaul/deck.py`, `tests/test_deck.py`

**Interfaces:**
- Consumes: `EndSpec`, `Config.tran_step_*`, `Cell.input_cap_f`, `Cell.drive_ohms`
- Produces:
  - `build_deck(cfg, pvt, th, catalog, route, wire, n_stages, edge, tstop_s=None, end=None, netlists=None) -> Deck`
  - `def stage_transition_estimates(wire, route, n_stages, cell, end_cap_f) -> tuple[float, ...]`
  - `def auto_tran_step_ps(cfg, wire, route, n_stages, cell, end_cap_f, ramp_s) -> float`
  - `Deck.includes` is the resolved include paths, `Deck.tran_step_ps` the step
    written, `Deck.end` the structure used.

**Rules:**
- `end=None` derives `end_spec(cfg, catalog, route)`, so today's behaviour is
  `open` or `end_load`.
- **Rails and sense sources**, written right after the existing `VDD` line:

  ```
  VDD vdd 0 <V>
  VSENSE vdd vdd_r 0
  VDDL vddl 0 <V>
  VSENSEL vddl vddl_r 0
  ```

  Route cells (stages 1..N and the restorer) connect to `vdd_r`; end-load
  cells connect to `vddl_r`. `_cell_lines` takes the rail as a parameter. When
  `supply_pin_ohms == 0` the cell connects straight to the rail node, never to
  `vdd`/`0`.
- **`open`:** the last stage ends at `w{N}_m`; delay target is that node; no
  end-load lines.
- **`end_load`:** unchanged shape. `XL` with `RvpL`/`RvgL` on the load rail,
  output `eo` left open; delay target is the load's input node.
- **`restorer`:** `XR` on the **route** rail at the last stage's end node, its
  output node `ro`; then `XF` on the **load** rail driven by `ro`, written as
  one instance with `m=<fanout>`, output `eo` left open. The delay target is
  `ro`. One extra transition measurement `tr_{N+1}` is taken at `ro`, with the
  edge opposite to the arrival at the restorer input.
- **Includes.** `netlists=None` includes every `cfg.netlists` path, as today.
  A mapping includes exactly those files, one `.include` per distinct cell. The
  deck never includes both a schematic library and a per-cell file for the same
  cell. `Deck.includes` records the paths actually written.
- **Auto step.** When `cfg.tran_step_auto`:

  ```python
  est = min(stage_transition_estimates(wire, route, n_stages, cell, end_cap_f))
  step = min(max(min(ramp_s, est) / 20.0, 1e-12), 10e-12) * cfg.tran_step_scale
  ```

  Otherwise `step = cfg.tran_step_ps`. The step is written as both `tstep` and
  `tmax` with `f"{step * 1e12:g}p"`, and stored on `Deck.tran_step_ps`.
- `stage_transition_estimates` uses the same terms as `initial_tstop`:
  `r_stage = r*L/N + via_up + via_down`, `c_stage = c*L/N`, and per stage
  `drive_ohms * (c_stage + cin_k) + 0.5 * r_stage * c_stage`, with `cin_k` the
  repeater input cap except for the last stage, which uses `end_cap_f`. The
  auto step takes the minimum ("the fastest stage").
- `initial_tstop` is untouched in this task.

- [ ] **Step 1: Write the failing tests** in `tests/test_deck.py`:

```python
def test_two_rails_and_sense_sources(ctx):
    t = build_deck(*ctx.args, route=ctx.route, wire=ctx.wire, n_stages=2, edge="rise").text
    assert re.search(r"^VDD vdd 0 1\.08$", t, re.M) and re.search(r"^VSENSE vdd vdd_r 0$", t, re.M)
    assert re.search(r"^VDDL vddl 0 1\.08$", t, re.M) and re.search(r"^VSENSEL vddl vddl_r 0$", t, re.M)
    assert re.search(r"^Rvp1 vdd_r vp1 ", t, re.M) and re.search(r"^RvpL vddl_r vpL ", t, re.M)

def test_zero_supply_ohms_uses_the_rail_node(ctx):
    t = build_deck(*ctx.args, route=replace(ctx.route, supply_pin_ohms=0.0), wire=ctx.wire, n_stages=1, edge="rise").text
    assert not re.search(r"^Rv[pg]", t, re.M)
    assert re.search(r"^X1 .* vdd_r 0 sg13cmos5l_buf_4$", t, re.M)

def test_restorer_structure(ctx):
    end = end_spec(ctx.cfg, ctx.catalog, ctx.route, "restorer")
    d = build_deck(*ctx.args, route=ctx.route, wire=ctx.wire, n_stages=3, edge="rise", end=end)
    t = d.text
    assert re.search(r"^XR .* vdd_r .* sg13cmos5l_inv_2$", t, re.M) and re.search(r"^RvpR vdd_r vpR ", t, re.M)
    assert re.search(r"^XF .* vddl_r .* sg13cmos5l_inv_2 m=3$", t, re.M)
    assert "targ v(ro)" in t and d.names[-1] == "tr_4"
    assert "tr_4" in t and re.search(r"meas tran tr_4 trig v\(ro\)", t)
    assert d.end == end

def test_open_end_has_no_load(ctx):
    end = end_spec(ctx.cfg, ctx.catalog, replace(ctx.route, end_load=False))
    t = build_deck(*ctx.args, route=ctx.route, wire=ctx.wire, n_stages=1, edge="rise", end=end).text
    assert "XL" not in t and "v(w1_100)" in t

def test_includes_from_a_mapping(ctx, tmp_path):
    a, b = tmp_path / "a.spice", tmp_path / "b.spice"
    d = build_deck(*ctx.args, route=ctx.route, wire=ctx.wire, n_stages=2, edge="rise",
                   netlists={"sg13cmos5l_buf_4": a, "sg13cmos5l_buf_4 ": b})
    assert d.includes == (a,) and f".include {a}" in d.text
    assert not any(str(n) in d.text for n in ctx.cfg.netlists)

def test_auto_step_short_and_long(ctx):
    short = build_deck(*ctx.auto_args, route=replace(ctx.route, length_um=50.0), wire=ctx.wire_short,
                       n_stages=1, edge="rise")
    assert 1e-12 <= short.tran_step_ps <= 3e-12
    assert re.search(rf"^tran {short.tran_step_ps * 1e12:g}p \S+ 0 {short.tran_step_ps * 1e12:g}p$", short.text, re.M)
    long = build_deck(*ctx.auto_args, route=ctx.route, wire=ctx.wire, n_stages=20, edge="rise")
    assert long.tran_step_ps == pytest.approx(10e-12)

def test_auto_step_scale_halves_after_the_clamp(ctx):
    half = replace(ctx.cfg, tran_step_scale=0.5)
    d = build_deck(*ctx.args_with(half), route=ctx.route, wire=ctx.wire, n_stages=20, edge="rise")
    assert d.tran_step_ps == pytest.approx(5e-12)

def test_fixed_step_reproduces_today(ctx):
    d = build_deck(*ctx.args_with(replace(ctx.cfg, tran_step_auto=False, tran_step_ps=10.0)),
                   route=ctx.route, wire=ctx.wire, n_stages=2, edge="rise")
    assert "tran 10p" in d.text and d.tran_step_ps == pytest.approx(10e-12)

def test_stage_transition_estimates(ctx):
    est = stage_transition_estimates(ctx.wire, ctx.route, 3, ctx.buf4, ctx.load.input_cap_f)
    assert len(est) == 3 and est[0] == pytest.approx(est[1]) and est[2] > est[0]
```

- [ ] **Step 2: Run them to make sure they fail**

  Run: `uv run pytest tests/test_deck.py -v`
  Expected: FAIL.

- [ ] **Step 3: Implement** the end structures, the rails and sense sources, the
  include resolution and the auto step in `deck.py`. Update the existing deck
  tests that assert `Rv[pg]L`/`XL`/`tran 10p` to the new rail names.

- [ ] **Step 4: Run the tests to make sure they pass**

  Run: `uv run pytest tests/test_deck.py tests/test_cache.py -v`
  Expected: PASS.

- [ ] **Step 5: Commit** with the message "Build restorer, open and end-load
  end structures with the auto transient step".

---

## Task 4: Deck energy measurements and the end-of-line waveform

**Files:**
- Modify: `src/longhaul/deck.py`, `tests/test_deck.py`

**Interfaces:**
- Produces, in the deck's second `.control` block and in `Deck.names`:
  - `t_settle`, `q_route`, `i_init`
  - a `wrdata` line writing `<edge>_wave_full.dat` with the input node and the
    end-of-line node (decimation happens in `probe`, decision 3)
- Module constants in `deck.py`: `SETTLE_REF = "$&t_settle"` (decision 1).
- `QUIET_S` (100 ps) stays the input edge time and the quiet interval.

**Rules:**
- Measurement lines, for the arriving edge at the target node (`rise` or
  `fall`):

  ```
  meas tran t_settle when v(<target>)=<0.99*V or 0.01*V> <edge>=1
  meas tran i_init avg i(vsense) from=0 to=1e-10
  meas tran q_route integ i(vsense) from=1e-10 to=$&t_settle
  ```

  The `to=` argument is built from `SETTLE_REF`, not written literally, so the
  documented fallback is a one-line change.
- All three names go into `Deck.names`, so a missing measurement raises
  `MeasurementMissing` and the existing stop-time retry applies.
- `i_init` is the mean route-rail current over the quiet interval before the
  edge, which is the deck's DC operating point.
- The waveform block runs **after** the measurements. It sets `wr_singlescale`
  and `wr_vecnames` and writes `<edge>_wave_full.dat` with three columns: time,
  `v(in)`, `v(<target>)`. The target is the delay target node: the end-load
  input, the open end, or the restorer output. Decimation is **not** done in
  ngspice (decision 3): `probe` reads this file and writes the decimated
  `<edge>_wave.dat`.

- [ ] **Step 0: Confirm the idioms, never block on them.** Run one deck by hand
  in the scratchpad and check the three things the decisions rest on:
  `q_route` comes back positive, `t_settle` is after the input edge, and
  `<edge>_wave_full.dat` has three columns. If any of them is wrong, apply the
  documented fallback (decision 1 or 3), record what you measured in the ledger,
  and continue. This step never stops the task.

- [ ] **Step 1: Write the failing tests** in `tests/test_deck.py`:

```python
def test_energy_meas_lines(ctx):
    t = build_deck(*ctx.args, route=ctx.route, wire=ctx.wire, n_stages=2, edge="rise").text
    assert "meas tran t_settle when v(p2)=1.0692 rise=1" in t
    assert "meas tran i_init avg i(vsense) from=0 to=1e-10" in t
    assert "meas tran q_route integ i(vsense) from=1e-10 to=$&t_settle" in t

def test_falling_deck_settle_threshold(ctx):
    t = build_deck(*ctx.args, route=ctx.route, wire=ctx.wire, n_stages=2, edge="fall").text
    assert "meas tran t_settle when v(p2)=0.0108 fall=1" in t

def test_energy_names_are_required(ctx):
    d = build_deck(*ctx.args, route=ctx.route, wire=ctx.wire, n_stages=2, edge="rise")
    assert {"t_settle", "q_route", "i_init"} <= set(d.names)

def test_waveform_line(ctx):
    t = build_deck(*ctx.args, route=ctx.route, wire=ctx.wire, n_stages=2, edge="rise").text
    assert "set wr_singlescale" in t and "set wr_vecnames" in t
    assert "wrdata rise_wave_full.dat" in t and "v(in)" in t and "v(p2)" in t
    assert t.index("meas tran delay") < t.index("wrdata")

@pytest.mark.slow
def test_one_deck_measures_energy_and_writes_the_full_waveform(ctx, tmp_path):
    d = build_deck(*ctx.args, route=replace(ctx.route, length_um=1000.0), wire=ctx.wire, n_stages=2, edge="rise")
    _, out = run_with_retry(lambda t: replace(d, tstop_s=t) if t else d, tmp_path, None)
    assert out.values["q_route"] > 0 and out.values["t_settle"] > 1e-10
    assert 0 < out.values["i_init"] < 1e-3
    rows = (tmp_path / "rise_wave_full.dat").read_text().splitlines()
    assert len(rows) >= 2 and len(rows[0].split()) == 3
    assert float(rows[1].split()[0]) == pytest.approx(0.0, abs=1e-12)
    assert not (tmp_path / "rise_wave.dat").exists()          # probe writes the decimated one
```

- [ ] **Step 2: Run them to make sure they fail**

  Run: `uv run pytest tests/test_deck.py -v`
  Expected: FAIL.

- [ ] **Step 3: Implement** the three measurements and the waveform block.

- [ ] **Step 4: Run the tests to make sure they pass**

  Run: `uv run pytest tests/test_deck.py -v -m "slow or not slow"`
  Expected: PASS.

- [ ] **Step 5: Commit** with the message "Measure route supply charge and
  write the end-of-line waveform".

---

## Task 5: Stop-time sizing revisited

**Files:**
- Modify: `src/longhaul/deck.py`, `tests/test_deck.py`

**Interfaces:**
- `initial_tstop(wire, route, n_stages, ramp_s, cell, end_cap_f)` keeps its
  signature and gains a settle requirement.

**Rules:**
- The first stop time must now cover `t_settle` (99% of swing), not just the
  delay target at the swing percentage, or every probe pays a retry.
- Measure before changing anything: for `inv_4` over 50 um, `buf_4` over
  3000 um and `buf_4` over 10 mm, record the current `initial_tstop`, the
  measured `t_settle`, the number of ngspice runs and the wall time.
- **Decided (decision 6): keep the sum and add a settle term.** The term is
  `SETTLE_TAIL * (drive_ohms * (c_stage + end_cap_f) + 0.5 * r_stage * c_stage)`
  with `SETTLE_TAIL = 4.0`, the 99%-versus-50% tail of an RC step (about
  3.9 tau). It is derived from the same driver and wire terms already in
  `initial_tstop`, not tuned to one route. Do not switch to
  `max(driver, wire)` in this wave.
- Measure the run-time cost on the three routes and report it. A cost above 10%
  is recorded as a follow-up with the numbers; it does not change the formula
  and does not block the task. Never loosen a tolerance to make a number look
  better.

- [ ] **Step 1: Record the baseline measurements** in the ledger (three routes,
  `initial_tstop`, `t_settle`, runs, seconds).

- [ ] **Step 2: Write the failing test**

```python
@pytest.mark.slow
@pytest.mark.parametrize("family,length_um", [("inv", 50.0), ("buf", 3000.0), ("buf", 10000.0)])
def test_first_tstop_covers_the_settle_point(tech, family, length_um, tmp_path):
    route = replace(default_route(tech.cfg, tech.catalog, tech.stack), family=family, length_um=length_um)
    wire = tech.wire(route)
    cell = tech.catalog.get(route.vth, family, route.drive)
    probe = simulate(tech, route, 2)
    assert probe.ngspice_runs == 2, "the first stop time was too short"
    assert probe.t_settle_rise_s < initial_tstop(wire, route, 2, ramp_seconds(cell, tech.th, "rise"),
                                                 cell, end_cap) * 0.95
```

- [ ] **Step 3: Run it to make sure it fails**

  Run: `uv run pytest tests/test_deck.py -v -m slow -k tstop`
  Expected: FAIL on at least the long route.

- [ ] **Step 4: Implement** the settle term with `SETTLE_TAIL = 4.0` and
  re-measure the three routes. Record the before and after numbers in the
  ledger. If the added run time exceeds 10%, add a follow-up entry with the
  measured cost; do not change the formula and do not stop.

- [ ] **Step 5: Run the tests to make sure they pass**

  Run: `uv run pytest tests/test_deck.py -v -m "slow or not slow"`
  Expected: PASS.

- [ ] **Step 6: Commit** with the message "Size the first stop time to cover
  the 99% settle point".

---

## Task 6: LPE cell netlists

**Files:**
- Create: `src/longhaul/lpe.py`, `tests/test_lpe.py`

**Interfaces:**
- Produces:
  - `LPE_SCRIPT_VERSION: str` (bumped whenever the Tcl text changes)
  - `def lpe_key(cell: str, gds: Path, magicrc: Path, magic_id: str) -> str`
  - `def reorder_subckt_ports(text: str, cell: str, ports: Sequence[str]) -> str`
  - `def count_elements(text: str) -> tuple[int, int, tuple[str, ...]]`
    (resistors, capacitors, sorted device model names)
  - `def extract_cell_lpe(cell: str, gds: Path, magicrc: Path, cache_dir: Path, magic_id: str, ports: Sequence[str], timeout_s: float = 120.0) -> Path`

**Rules:**
- The Tcl mirrors `~/SG13CMOS5L-custom-cells/scripts/magic_lpe.tcl`: `gds read`,
  `load <cell>`, `select top cell`, `extresist threshold 0`,
  `extresist minres 0`, `extresist mindelay 0`, `extract do local`,
  `extract do capacitance`, `extract do resistance`, `extract all`,
  `ext2spice extresist on`, `ext2spice rthresh 0`, `ext2spice cthresh 0`,
  `ext2spice subcircuit top on`, `ext2spice format ngspice`, `ext2spice -o <out>`.
  Paths are inlined into the generated script; no environment variables.
- Invocation and failure handling copy `magic_cap._run_magic`:
  `magic -dnull -noconsole -rcfile <magicrc> <script.tcl>` with
  `start_new_session=True`, a timeout, `os.killpg` on timeout, and the log kept
  next to the output. A non-zero exit, a timeout or a missing netlist raises
  `ConfigError` naming the cell and the log path.
- The port reorder reimplements `fix_lpe.py`: rewrite the `.subckt <cell>` line
  to `ports` in order, append any extra extracted ports after them, and raise
  `ConfigError` when a required port is missing or the subckt is absent.
- Cache: `cache_dir/lpe/<key>.spice` plus `<key>.json` holding the element
  counts, the device names, the script version and the timestamp. The key
  hashes the cell name, the GDS sha256, the magicrc closure digest (reuse
  `magic_cap._tech_digest`), the Magic identity and `LPE_SCRIPT_VERSION`.
  A cached entry whose sidecar is unreadable is a miss, not a crash.
- Writes are atomic (temporary file plus `os.replace`).
- **Pinned counts (decision 4).** The slow test asserts the addendum's numbers
  for `sg13cmos5l_buf_4`: 44 resistors, 23 capacitors, devices `sg13_lv_nmos`
  and `sg13_lv_pmos`. If this machine's Magic returns different counts, record
  the actual numbers and the Magic version in `lpe.py` and in the ledger, and
  keep the assertion exact. Do not weaken it to "greater than zero", and do not
  stop the task to investigate.

- [ ] **Step 1: Write the failing tests** in `tests/test_lpe.py`:

```python
RAW = """* extracted
.subckt sg13cmos5l_buf_4 VSS A X VDD
R1 A n1 100
C1 n1 VSS 1.5f
X1 n1 X VDD VSS sg13_lv_nmos
.ends
"""

def test_reorder_ports():
    out = reorder_subckt_ports(RAW, "sg13cmos5l_buf_4", ("X", "A", "VDD", "VSS"))
    assert out.splitlines()[1] == ".subckt sg13cmos5l_buf_4 X A VDD VSS"

def test_reorder_keeps_extra_ports_last():
    out = reorder_subckt_ports(RAW, "sg13cmos5l_buf_4", ("X", "A", "VDD"))
    assert out.splitlines()[1] == ".subckt sg13cmos5l_buf_4 X A VDD VSS"

def test_reorder_rejects_missing_port():
    with pytest.raises(ConfigError, match="VDD"):
        reorder_subckt_ports(RAW, "sg13cmos5l_buf_4", ("X", "A", "VDD", "VSS", "SUB"))

def test_reorder_rejects_missing_subckt():
    with pytest.raises(ConfigError, match="sg13cmos5l_inv_2"):
        reorder_subckt_ports(RAW, "sg13cmos5l_inv_2", ("Y", "A", "VDD", "VSS"))

def test_count_elements():
    assert count_elements(RAW) == (1, 1, ("sg13_lv_nmos",))

def test_key_follows_every_input(tmp_path):
    gds = tmp_path / "cells.gds"; gds.write_bytes(b"gds")
    rc = tmp_path / "a.magicrc"; rc.write_text("# rc\n")
    base = lpe_key("c", gds, rc, "magic 8.3")
    assert base != lpe_key("d", gds, rc, "magic 8.3")
    gds.write_bytes(b"gds2"); assert base != lpe_key("c", gds, rc, "magic 8.3")
    assert base != lpe_key("c", tmp_path / "cells.gds", rc, "magic 8.3.710")

@pytest.mark.slow
def test_buf4_extraction_matches_the_pinned_counts(tmp_path):
    path = extract_cell_lpe("sg13cmos5l_buf_4", GDS, MAGICRC, tmp_path, magic_identity(),
                            ("X", "A", "VDD", "VSS"))
    r, c, devices = count_elements(path.read_text())
    assert (r, c) == (44, 23) and devices == ("sg13_lv_nmos", "sg13_lv_pmos")
    assert path.read_text().splitlines()[1].startswith(".subckt sg13cmos5l_buf_4 X A VDD VSS")

@pytest.mark.slow
def test_second_call_is_cached(tmp_path, monkeypatch):
    first = extract_cell_lpe("sg13cmos5l_buf_4", GDS, MAGICRC, tmp_path, magic_identity(), PORTS)
    monkeypatch.setattr(lpe.subprocess, "Popen", lambda *a, **k: pytest.fail("Magic re-run"))
    assert extract_cell_lpe("sg13cmos5l_buf_4", GDS, MAGICRC, tmp_path, magic_identity(), PORTS) == first
```

- [ ] **Step 2: Run them to make sure they fail**

  Run: `uv run pytest tests/test_lpe.py -v`
  Expected: FAIL (ImportError).

- [ ] **Step 3: Implement `lpe.py`.**

- [ ] **Step 4: Run the tests to make sure they pass**

  Run: `uv run pytest tests/test_lpe.py -v -m "slow or not slow"`
  Expected: PASS.

- [ ] **Step 5: Commit** with the message "Extract LPE cell netlists with Magic
  and cache them per cell".

---

## Task 7: Vendor the reducer and reduce LPE netlists

**Files:**
- Create: `vendor/spice-subckt-rc-reduce/` (git subtree), `src/longhaul/reduce.py`,
  `tests/test_reduce.py`
- Modify: `.gitignore`

**Interfaces:**
- Produces:
  - `def reducer_id(binary: Path) -> str`: the sha256 of the binary.
  - `def reduce_netlist(binary: Path, algorithm: str, settings: ReduceSettings, src: Path, dst: Path, timeout_s: float = 120.0) -> Path`
  - `@dataclass(frozen=True) class ReduceSettings: algorithm: str; tau: float; max_fill: int; r_threshold: float; short_body_to_rail: bool`
  - `def reduce_key(src: Path, settings: ReduceSettings, reducer: str) -> str`
  - `def reduced_cell_netlist(cfg, cache_dir: Path, src: Path) -> Path`:
    `algorithm == "none"` returns `src` untouched and never touches the binary.

**Rules:**
- Vendor with
  `git subtree add --prefix vendor/spice-subckt-rc-reduce <source> 8b80671 --squash`.
  If `8b80671` is not reachable from the local clone or origin, **do not stop**:
  vendor the local `main` (`87918d7`) instead and record the substitution
  (decision 5). Never vendor an unpinned working tree.
- Write `vendor/PINNED.md` with the commit actually vendored, the source it came
  from and the date, so a later agent can see the pin without reading git
  history. This file is outside the subtree and is committed.
- Build with
  `cargo build --release --manifest-path vendor/spice-subckt-rc-reduce/Cargo.toml`;
  the binary lands at `vendor/spice-subckt-rc-reduce/target/release/spice-subckt-rc-reduce`.
  Add `vendor/**/target/` to `.gitignore`.
- Argument construction, one input and one output per invocation:
  `<binary> <src> -o <dst> -a <algorithm>` plus `--tau <tau>` and
  `--max-fill <n>` for `ticer`, `--r-threshold <r>` for `merge`, and
  `--short-body-to-rail` when set. `--subckt <name>` is passed when the source
  holds more than one subcircuit.
- A non-zero exit (1 = a file failed, 2 = a command-line error) raises
  `SimulationFailed` carrying stderr and the input path; a missing or
  non-executable binary raises `ConfigError` naming `spice.lpe.reduce.binary`
  and the cargo command that builds it.
- Cache: `cache_dir/lpe_reduced/<key>.spice`, key over the source content hash,
  the settings and `reducer_id`. Atomic write.

- [ ] **Step 1: Vendor and build the reducer.** Pin `8b80671`; if it is not
  reachable from the local clone or origin, vendor the local `main` (`87918d7`)
  and say so in `vendor/PINNED.md`. Then confirm
  `vendor/spice-subckt-rc-reduce/target/release/spice-subckt-rc-reduce --help`
  lists `-a lump`.

- [ ] **Step 2: Write the failing tests** in `tests/test_reduce.py`:

```python
def test_argv_per_algorithm(tmp_path, fake_binary):
    src, dst = tmp_path / "in.spice", tmp_path / "out.spice"
    reduce_netlist(fake_binary, "ticer", ReduceSettings("ticer", 1e-13, 4, 0.0, True), src, dst)
    assert fake_binary.argv == [str(fake_binary), str(src), "-o", str(dst), "-a", "ticer",
                                "--tau", "1e-13", "--max-fill", "4", "--short-body-to-rail"]
    reduce_netlist(fake_binary, "lump", ReduceSettings("lump", 1e-14, 6, 0.0, False), src, dst)
    assert fake_binary.argv[4:] == ["-a", "lump"]

def test_none_returns_the_source(tmp_path):
    src = tmp_path / "in.spice"; src.write_text("* x\n")
    assert reduced_cell_netlist(cfg_with_reduce(tmp_path, "none"), tmp_path, src) == src

def test_key_follows_source_settings_and_binary(tmp_path):
    src = tmp_path / "in.spice"; src.write_text("* a\n")
    s = ReduceSettings("lump", 1e-14, 6, 0.0, False)
    base = reduce_key(src, s, "abc")
    src.write_text("* b\n"); assert base != reduce_key(src, s, "abc")
    assert base != reduce_key(tmp_path / "in.spice", s, "def")
    assert base != reduce_key(src, replace(s, short_body_to_rail=True), "abc")

def test_failed_reduction_raises_with_stderr(tmp_path, failing_binary):
    with pytest.raises(SimulationFailed, match="in.spice"):
        reduce_netlist(failing_binary, "lump", ReduceSettings("lump", 1e-14, 6, 0.0, False),
                       tmp_path / "in.spice", tmp_path / "out.spice")

def test_missing_binary_names_the_key_and_the_build_command(tmp_path):
    with pytest.raises(ConfigError, match=r"spice\.lpe\.reduce\.binary"):
        reduce_netlist(tmp_path / "nope", "lump", ReduceSettings("lump", 1e-14, 6, 0.0, False),
                       tmp_path / "in.spice", tmp_path / "out.spice")

@pytest.mark.slow
def test_lump_on_buf4(tmp_path):
    src = extract_cell_lpe("sg13cmos5l_buf_4", GDS, MAGICRC, tmp_path, magic_identity(), PORTS)
    out = reduced_cell_netlist(cfg_with_reduce(tmp_path, "lump"), tmp_path, src)
    r, c, devices = count_elements(out.read_text())
    assert r == 0 and c == 10 and set(devices) == {"sg13_lv_nmos", "sg13_lv_pmos"}
```

- [ ] **Step 3: Run them to make sure they fail**

  Run: `uv run pytest tests/test_reduce.py -v`
  Expected: FAIL.

- [ ] **Step 4: Implement `reduce.py`** and the `.gitignore` entry.

- [ ] **Step 5: Run the tests to make sure they pass**

  Run: `uv run pytest tests/test_reduce.py -v -m "slow or not slow"`
  Expected: PASS.

- [ ] **Step 6: Commit** with the message "Vendor the RC reducer at its lump
  commit and reduce LPE netlists per cell".

---

## Task 8: Slider carry-over fixes

**Files:**
- Modify: `src/longhaul/gui/widgets.py`, `tests/test_gui.py` (slider tests only)

**Interfaces:**
- `FloatSlider.setBounds(low, high)` now rejects a range that spans less than
  one step, and reports it: it returns `bool` and sets a tooltip on the max box.
- `_Slider` handles PageUp/PageDown itself and lands on labelled indices.
- `_TickStrip` paints in O(visible ticks).

**Rules:**
- **Single-value range.** A max box edited to a value that would leave the
  slider with a single snapped value reverts to the previous max and sets the
  max box's tooltip to "range must span at least one step". The slider never
  holds an out-of-range value.
- **Page stepping.** PageUp and PageDown move to the next and previous value in
  `labelled_values()`, not by a fixed index stride. From an unlabelled index
  PageUp goes to the next labelled value above it; PageDown to the next below.
  At the ends the value clamps and nothing is emitted.
- **Paint cost.** `_TickStrip` must not build a rectangle per step. Labelled
  rects come from the stride (`O(n / stride)`), and minor ticks are drawn with a
  stride of at least `ceil(MIN_DRAWN_TICK_PX / px_per_step)`. A 10 000-step range
  must paint without an O(steps) allocation.
- Existing behaviour is unchanged: grid anchoring at `rng.min`, step snapping,
  the max box revert rules, `label_stride`, the end-label clamp and tick
  alignment.

- [ ] **Step 1: Write the failing tests** in `tests/test_gui.py`:

```python
def test_single_value_range_is_rejected_with_a_reason(qtbot):
    s = FloatSlider("Width", "x min", Range(1.0, 1.0, 10.0, 0.5)); qtbot.addWidget(s)
    s.setValue(8.0); box = s.findChild(QLineEdit, "max")
    box.setText("1.2"); box.editingFinished.emit()
    assert s.maximum() == 10.0 and s.value() == 8.0
    assert "one step" in box.toolTip()

def test_page_keys_land_on_labelled_values(qtbot):
    s = FloatSlider("Cap", "x", Range(1.0, 1.0, 2.0, 0.05)); qtbot.addWidget(s)
    s.setValue(1.13)
    s.slider.keyPressEvent(QKeyEvent(QEvent.KeyPress, Qt.Key_PageUp, Qt.NoModifier))
    assert s.value() in s.labelled_values() and s.value() > 1.13
    s.slider.keyPressEvent(QKeyEvent(QEvent.KeyPress, Qt.Key_PageDown, Qt.NoModifier))
    assert s.value() in s.labelled_values()

def test_paint_is_not_linear_in_steps(qtbot, monkeypatch):
    s = FloatSlider("Width", "x min", Range(1.0, 1.0, 501.0, 0.05)); qtbot.addWidget(s)
    s.setBounds(1.0, 501.0)                      # 10000 steps
    calls = []
    monkeypatch.setattr(s.track.strip, "_rects", lambda *a: calls.append(a) or [])
    s.track.strip.repaint()
    assert calls == [] and len(s.track.strip.label_rects()) <= 40

def test_integer_ticks_and_label_multiples(qtbot):
    s = FloatSlider("Drive", "", Range(1.0, 1.0, 16.0, 1.0)); qtbot.addWidget(s)
    s.setBounds(1.0, 16.0)
    assert all(abs(v - round(v)) < 1e-9 for v in s.labelled_values())
    assert all(round(v / 1.0) == v / 1.0 for v in s.labelled_values())
    for v in s.labelled_values():
        assert s.track.slider.tick_x(s._index(v)) == pytest.approx(s.track.slider.tick_x(s._index(v)), abs=0.5)
```

- [ ] **Step 2: Run them to make sure they fail**

  Run: `uv run pytest tests/test_gui.py -v -k "slider or page or single or paint or tick or label"`
  Expected: FAIL on the new tests.

- [ ] **Step 3: Implement** the three fixes in `widgets.py`.

- [ ] **Step 4: Run the tests to make sure they pass**

  Run: `uv run pytest tests/test_gui.py -v`
  Expected: PASS, including every pre-existing slider test.

- [ ] **Step 5: Commit** with the message "Fix slider range rejection, page
  stepping and paint cost".

---

## Task 9: Cancel only live processes

**Files:**
- Modify: `src/longhaul/ngspice.py`, `tests/test_ngspice.py`

**Interfaces:**
- `CancelToken.cancel()` kills only processes whose `returncode` is `None`.
- `_kill(proc)` re-checks `proc.returncode` before `os.killpg`.

**Rules:**
- A process that has already been reaped must never reach `os.killpg`, because
  a reused PID could take an unrelated process group with it.
- `track()` keeps its "cancelled before start" behaviour: a process tracked
  after `cancel()` is still killed immediately.

- [ ] **Step 1: Write the failing tests** in `tests/test_ngspice.py`:

```python
def test_cancel_skips_reaped_processes(monkeypatch):
    killed = []
    monkeypatch.setattr(ngspice.os, "killpg", lambda pid, sig: killed.append(pid))
    token = CancelToken()
    proc = subprocess.Popen(["true"]); proc.wait()
    token.track(proc); token.cancel()
    assert killed == [] and token.cancelled

def test_cancel_still_kills_a_live_process(monkeypatch):
    killed = []
    monkeypatch.setattr(ngspice.os, "killpg", lambda pid, sig: killed.append(pid))
    token = CancelToken()
    proc = subprocess.Popen(["sleep", "30"], start_new_session=True)
    token.track(proc); token.cancel(); proc.wait()
    assert killed == [proc.pid]
```

- [ ] **Step 2: Run them to make sure they fail**

  Run: `uv run pytest tests/test_ngspice.py -v -k cancel`
  Expected: FAIL on the reaped-process test.

- [ ] **Step 3: Implement** the guard.

- [ ] **Step 4: Run the tests to make sure they pass**

  Run: `uv run pytest tests/test_ngspice.py -v -m "slow or not slow"`
  Expected: PASS, including the existing process-group test.

- [ ] **Step 5: Commit** with the message "Skip already-reaped processes when
  cancelling".

---

## Task 10: Probe energy, waveform and end-structure assembly

**Files:**
- Modify: `src/longhaul/probe.py`, `tests/test_probe.py`

**Interfaces:**
- `simulate(tech, route, n_stages, cancel=None, end=None, netlists=None) -> ProbeResult`
- `ProbeResult` carries `end_kind`, `end_cell`, `end_fanout`, the energy
  values, both `i_init` values, both `t_settle` values and `tran_step_ps`.
- The published run directory holds `rise.sp`, `fall.sp`, `rise.log`,
  `fall.log`, `rise_wave.dat`, `fall_wave.dat` and `result.json`. The
  `<edge>_wave_full.dat` files the decks write are consumed and deleted before
  publishing.

**Rules:**
- Resolve `end` and `netlists` once and pass them to both `probe_key` and
  `build_deck`, so the key and the simulation can never disagree.
- Energy, per edge deck, with `t_edge = QUIET_S`:

  ```python
  E = vdd * q_route - vdd * (i_init_this + i_init_other) / 2 * (t_settle - t_edge)
  ```

  `i_init_other` is the **other** deck's `i_init`, because that deck starts in
  this deck's final state.
- Validation before publishing: `t_settle > t_edge`, `q_route > 0`, both
  `i_init` finite. A violation raises `SimulationFailed` naming the edge and
  the value, and the staging directory moves to `probes/failed/`.
- The waveform files are written by the deck into the staging directory. After
  both decks succeed, read `<edge>_wave_full.dat`, keep at most 2000 rows
  preserving the first and last sample, write `<edge>_wave.dat` and delete the
  full file (decision 3). A missing or unparsable full file leaves
  `<edge>_wave.dat` absent and appends a warning; it never fails the probe. A
  retry overwrites both, so the published files always belong to the accepted
  run.
- The restorer probe is a distinct key because its deck text differs; nothing
  else about the key changes.

- [ ] **Step 1: Write the failing tests** in `tests/test_probe.py`:

```python
def test_energy_formula(monkeypatch, fake_tech):
    rise = run_output({"delay": 1e-10, "tr_1": 1e-11, "t_settle": 4e-10, "q_route": 2e-13, "i_init": 1e-6})
    fall = run_output({"delay": 1.1e-10, "tr_1": 1.2e-11, "t_settle": 4.2e-10, "q_route": 1.8e-13, "i_init": 3e-6})
    monkeypatch.setattr(probe, "run_with_retry", lambda make, wd, cancel: (make(None), rise if "rise" in wd.name or True else fall))
    p = simulate(fake_tech, route(), 1)
    vdd = fake_tech.pvt.voltage
    assert p.energy_rise_j == pytest.approx(vdd * 2e-13 - vdd * (1e-6 + 3e-6) / 2 * (4e-10 - 1e-10))
    assert p.energy_fall_j == pytest.approx(vdd * 1.8e-13 - vdd * (3e-6 + 1e-6) / 2 * (4.2e-10 - 1e-10))
    assert p.i_init_rise_a == 1e-6 and p.i_init_fall_a == 3e-6

def test_bad_settle_time_fails_the_probe(monkeypatch, fake_tech):
    bad = run_output({"delay": 1e-10, "tr_1": 1e-11, "t_settle": 5e-11, "q_route": 1e-13, "i_init": 1e-6})
    monkeypatch.setattr(probe, "run_with_retry", lambda make, wd, cancel: (make(None), bad))
    with pytest.raises(SimulationFailed, match="t_settle"):
        simulate(fake_tech, route(), 1)

def test_restorer_probe_has_its_own_key(fake_tech):
    base = probe_key(fake_tech, route(), 2, end=end_spec(fake_tech.cfg, fake_tech.catalog, route()))
    rest = probe_key(fake_tech, route(), 2, end=end_spec(fake_tech.cfg, fake_tech.catalog, route(), "restorer"))
    assert base != rest

@pytest.mark.slow
def test_probe_publishes_energy_and_waveforms(tech, tmp_path):
    r = replace(default_route(tech.cfg, tech.catalog, tech.stack), length_um=2000.0)
    p = simulate(tech, r, 2)
    assert p.energy_rise_j > 0 and p.energy_fall_j > 0
    assert p.t_settle_rise_s > 1e-10 and p.tran_step_ps is not None
    for name in ("rise_wave.dat", "fall_wave.dat"):
        rows = (p.run_dir / name).read_text().splitlines()
        assert 2 <= len(rows) <= 2000
    assert not list(p.run_dir.glob("*_wave_full.dat"))
    again = simulate(tech, r, 2)
    assert again.cached and again.energy_rise_j == p.energy_rise_j
```

- [ ] **Step 2: Run them to make sure they fail**

  Run: `uv run pytest tests/test_probe.py -v`
  Expected: FAIL.

- [ ] **Step 3: Implement** the assembly in `probe.py`.

- [ ] **Step 4: Run the tests to make sure they pass**

  Run: `uv run pytest tests/test_probe.py -v -m "slow or not slow"`
  Expected: PASS.

- [ ] **Step 5: Commit** with the message "Assemble probe energy, waveform and
  end-structure results".

---

## Task 11: Solve polarity fixes, route facts and flat outputs

**Files:**
- Modify: `src/longhaul/solve.py`, `tests/test_solve.py`

**Interfaces:**
- `solve(tech, route, max_tran_ns, cancel=None, progress=None, simulate_fn=simulate) -> SolveResult`
- `SolveResult` carries `facts`, `polarity_fix`, `polarity_delay_even_s`,
  `polarity_delay_restorer_s` and `warnings`; `to_json` adds them plus every
  registry name as a flat key.

**Rules:**
- The base scan is unchanged: batches of `max(1, workers // 2)` counts from 1,
  whole batch evaluated, smallest passing N wins, `max_stages` bounds it.
- After the base scan:
  - A non-inverting cell, or an even N: `polarity_fix = None`, no extra probes.
  - An odd N with an inverting cell: build the candidates the policy allows.
- **Even candidate:** the smallest passing even count above N. Reuse a probe
  already in `done` (usually N + 1 from the same batch); otherwise keep
  scanning even counts in batches, bounded by `max_stages`, honouring
  cancellation. Its delay is `max(delay_rise_s, delay_fall_s)`.
- **Restorer candidate:** one extra probe at N with
  `end_spec(..., "restorer")`. It is usable only when **every** transition in
  that probe, the restorer's output included, is at or below the limit.
  Otherwise it is discarded and a warning is appended that names `[polarity]`
  and the offending value.
- `policy = "auto"` evaluates both and keeps the lower delay;
  `"even"` and `"restorer"` evaluate only their own.
- No usable candidate: `status` stays `"met"`, `polarity_fix = "none"`, and a
  warning naming `[polarity]` says the polarity is inverted.
- `probe` is the chosen candidate's probe, so every registry output (N, cells,
  area, energy) is the chosen candidate's value. `cell_count` and
  `cell_area_um2` add the restorer cell when the restorer fix wins.
- `probe_keys`, `simulated`, `cached` and `ngspice_runs` include every extra
  probe, including a discarded restorer probe.
- `facts` is `route_facts(...)` for the chosen end structure and N.
- The max-transition limit never enters a probe key.

- [ ] **Step 1: Write the failing tests** in `tests/test_solve.py`:

```python
def test_buffer_route_is_unchanged(tmp_tech, buf_route):
    r = solve(tmp_tech, buf_route, 0.020, simulate_fn=fake({1: 50, 2: 30, 3: 18}))
    assert (r.status, r.n_stages, r.polarity_fix) == ("met", 3, None)

def test_even_n_needs_no_fix(tmp_tech, inv_route):
    r = solve(tmp_tech, inv_route, 0.020, simulate_fn=fake({1: 50, 2: 30, 3: 18, 4: 22}))
    assert (r.n_stages, r.polarity_fix, r.warnings) == (2, None, ())

def test_odd_n_picks_the_lower_delay(tmp_tech, inv_route):
    sim = fake_with_delays({3: (18, 3.0e-10, 3.2e-10), 4: (22, 2.0e-10, 2.1e-10)},
                           restorer={3: (15, 2.6e-10, 2.7e-10)})
    r = solve(tmp_tech, inv_route, 0.020, simulate_fn=sim)
    assert (r.n_stages, r.polarity_fix) == (3, "restorer")
    assert r.polarity_delay_even_s == pytest.approx(2.1e-10)
    assert r.polarity_delay_restorer_s == pytest.approx(2.7e-10)
    assert r.cell_count == 4                       # N route cells plus the restorer

def test_even_candidate_reuses_the_batch(tmp_tech, inv_route):
    seen = []
    sim = fake_with_delays({1: (50, 1e-9, 1e-9), 2: (30, 1e-9, 1e-9), 3: (18, 3e-10, 3e-10),
                            4: (22, 2e-10, 2e-10)}, restorer={3: (19, 4e-10, 4e-10)}, seen=seen)
    r = solve(tmp_tech, inv_route, 0.020, simulate_fn=sim)
    assert (r.n_stages, r.polarity_fix) == (4, "even")
    assert sorted(seen) == [1, 2, 3, 4]             # no re-probe of N+1

def test_even_scan_continues_past_a_failing_n_plus_one(tmp_tech, inv_route):
    sim = fake_with_delays({3: (18, 1e-9, 1e-9), 4: (30, 1e-9, 1e-9), 5: (25, 1e-9, 1e-9),
                            6: (17, 2e-10, 2e-10)}, restorer={3: (19, 4e-10, 4e-10)})
    r = solve(tmp_tech, inv_route, 0.020, simulate_fn=sim)
    assert (r.n_stages, r.polarity_fix) == (6, "even")

def test_restorer_over_the_limit_warns_and_is_not_used(tmp_tech, inv_route):
    sim = fake_with_delays({3: (18, 3e-10, 3e-10), 4: (22, 2e-10, 2e-10)},
                           restorer={3: (25, 2.6e-10, 2.7e-10)})
    r = solve(tmp_tech, inv_route, 0.020, simulate_fn=sim)
    assert (r.n_stages, r.polarity_fix) == (4, "even")
    assert any("[polarity]" in w for w in r.warnings)

def test_policy_even_ignores_the_restorer(tmp_tech, inv_route):
    sim = fake_with_delays({3: (18, 3e-10, 3e-10), 4: (22, 2e-10, 2e-10)},
                           restorer={3: (15, 1e-10, 1e-10)})
    r = solve(tmp_tech_with_policy("even"), inv_route, 0.020, simulate_fn=sim)
    assert r.polarity_fix == "even" and r.polarity_delay_restorer_s is None

def test_no_candidate_keeps_met_and_warns(tmp_tech, inv_route):
    sim = fake_with_delays({3: (18, 3e-10, 3e-10)}, restorer={3: (25, 1e-10, 1e-10)})
    r = solve(tmp_tech, inv_route, 0.020, simulate_fn=sim)      # max_stages = 3
    assert (r.status, r.polarity_fix) == ("met", "none")
    assert any("[polarity]" in w for w in r.warnings)

def test_extra_probes_are_recorded(tmp_tech, inv_route):
    r = solve(tmp_tech, inv_route, 0.020, simulate_fn=fake_with_delays(...))
    assert len(r.probe_keys) == 4 and r.simulated + r.cached == 4

def test_cancel_during_the_even_scan(tmp_tech, inv_route):
    tok = CancelToken()
    sim = fake_with_delays({3: (18, 1e-9, 1e-9)}, restorer={3: (19, 1e-9, 1e-9)}, cancel_after=1, token=tok)
    assert solve(tmp_tech, inv_route, 0.020, cancel=tok, simulate_fn=sim).status == "cancelled"

def test_facts_and_flat_outputs(tmp_tech, inv_route):
    r = solve(tmp_tech, inv_route, 0.020, simulate_fn=fake({1: 10}))
    assert r.facts is not None and r.facts.vdd == pytest.approx(1.08)
    assert set(outputs.names()) <= set(r.to_json())
```

- [ ] **Step 2: Run them to make sure they fail**

  Run: `uv run pytest tests/test_solve.py -v`
  Expected: FAIL.

- [ ] **Step 3: Implement** the candidate search, the facts, the warnings and
  the flat outputs.

- [ ] **Step 4: Run the tests to make sure they pass**

  Run: `uv run pytest tests/test_solve.py -v -m "slow or not slow"`
  Expected: PASS, including every pre-existing solve test.

- [ ] **Step 5: Commit** with the message "Choose the polarity fix and report
  route facts and registry outputs".

---

## Task 12: Tech startup checks and cell netlists

**Files:**
- Modify: `src/longhaul/tech.py`, `tests/test_tech.py`

**Interfaces:**
- `Tech` gains:
  - `def end_spec(self, route, kind: str | None = None) -> EndSpec`
  - `def wire(self, route, end_cell: Cell | None = None) -> WireModel`
  - `def cell_netlists(self, cells: Iterable[Cell]) -> dict[str, Path]`:
    schematic paths when `cfg.netlist_source == "schematic"`, otherwise one
    LPE (and, unless `algorithm == "none"`, reduced) netlist per cell name.
  - `def cells_for(self, route, end: EndSpec) -> tuple[Cell, ...]`: the route
    cell plus the end structure's cell, de-duplicated by name.
- `load_tech` gains `_check_restorer` and `_check_lpe`.

**Rules:**
- `_check_restorer` mirrors `_check_end_load`: the restorer cell must exist for
  every catalog Vth, otherwise `ConfigError` naming `[polarity]`.
- `_check_lpe` runs only when `netlist_source == "lpe"`:
  - the GDS must exist, else `ConfigError` naming `spice.lpe.gds`;
  - when `reduce.algorithm != "none"`, the binary must exist and be
    executable, else `ConfigError` naming `spice.lpe.reduce.binary` and giving
    the cargo command that builds it.
- `cell_netlists` caches per cell name in-process, so a solve that touches the
  same cell repeatedly extracts once.
- `load_tech`'s check order keeps its existing property: every check that can
  run without ngspice, Magic or cargo still runs without them.

- [ ] **Step 1: Write the failing tests** in `tests/test_tech.py`:

```python
def test_missing_restorer_cell_named(tmp_path):
    with pytest.raises(ConfigError, match=r"polarity"):
        load_tech(config_with_key(tmp_path, "polarity.restore_drive", 3))

def test_missing_gds_named(tmp_path):
    with pytest.raises(ConfigError, match=r"spice\.lpe\.gds"):
        load_tech(config_with_key(tmp_path, "spice.lpe.gds", "/tmp/no_such.gds"))

def test_missing_reducer_binary_names_the_build_command(tmp_path):
    with pytest.raises(ConfigError, match=r"spice\.lpe\.reduce\.binary"):
        load_tech(config_with_key(tmp_path, "spice.lpe.reduce.binary", "/tmp/no_such_reducer"))

def test_schematic_source_returns_the_configured_netlists(tech):
    cell = tech.catalog.get("std", "buf", 4)
    assert tech.cell_netlists([cell]) == {cell.name: tech.cfg.netlists[0]}

@pytest.mark.slow
def test_lpe_source_returns_one_generated_file_per_cell(tech_lpe, tmp_path):
    cells = [tech_lpe.catalog.get("std", "buf", 4), tech_lpe.catalog.get("std", "buf", 4)]
    nets = tech_lpe.cell_netlists(cells)
    assert list(nets) == ["sg13cmos5l_buf_4"] and nets["sg13cmos5l_buf_4"].exists()
    assert "sg13cmos5l_buf_4" in nets["sg13cmos5l_buf_4"].read_text()
```

- [ ] **Step 2: Run them to make sure they fail**

  Run: `uv run pytest tests/test_tech.py -v`
  Expected: FAIL.

- [ ] **Step 3: Implement** the checks and the accessors.

- [ ] **Step 4: Run the tests to make sure they pass**

  Run: `uv run pytest tests/test_tech.py -v -m "slow or not slow"`
  Expected: PASS.

- [ ] **Step 5: Commit** with the message "Wire LPE netlists and the restorer
  cell into Tech".

---

## Task 13: Results panel, chart tabs and Copy results

**Files:**
- Modify: `src/longhaul/gui/main_window.py`, `tests/test_gui.py` (panel tests only)

**Interfaces:**
- `MainWindow` gains:
  - `self.tabs: QTabWidget` with "Results", "Stage transitions" and
    "End-of-line waveform"
  - `self.copy_button: QPushButton` ("Copy results")
  - `result_text() -> str` now returns the panel's plain-text rendering
  - `panel_values() -> dict[str, str]`, the formatted label/value pairs
- The existing `self.figure` / `self.canvas` attributes stay, so `_clear_result`
  and the stale redraw keep working; the waveform gets its own figure and
  canvas.

**Rules:**
- The Results tab is a grid of bold group headings (`timing`, `repeaters`,
  `energy`, `wire`, `polarity`) with label/value pairs, every value formatted
  through `outputs.format_output`. A `None` value renders an em dash.
- `result_text()` renders the same content as text, one `label: value` per
  line, grouped. `tests/test_gui.py::test_result_line_format` is replaced by a
  test on this rendering; do not keep a second format alive.
- **Stage transitions tab:** the existing bar chart, with the legend moved out
  of the bars' way (place it outside the axes or use `loc="best"` with a
  headroom margin) and the y label no longer clipped at a 600 px window width.
- **End-of-line waveform tab:** both edges against time in ns, read from
  `probe.run_dir / "<edge>_wave.dat"`. It marks the VDD/2 level and the
  `delay_target_swing_pct` level and annotates each delay. A missing file
  leaves the tab empty with a status note, never an exception.
- **Copy results** puts the text rendering and the JSON (`result.to_json()`,
  indented) on the clipboard as one text payload, in that order.
- The "(stale)" suffix, the debounce, cancellation and the status line behave
  exactly as before. A `cannot_meet` or `failed` result clears the panel.
- A polarity warning appears in the status line.

- [ ] **Step 1: Write the failing tests** in `tests/test_gui.py`:

```python
def test_panel_groups_and_values(qtbot, gui_tech):
    w = MainWindow(gui_tech, solve_fn=fake_solve, debounce_ms=0); qtbot.addWidget(w)
    qtbot.waitUntil(lambda: w.last_result is not None, timeout=3000)
    assert [w.tabs.tabText(i) for i in range(w.tabs.count())] == ["Results", "Stage transitions", "End-of-line waveform"]
    values = w.panel_values()
    assert {"Rise delay", "Worst transition", "Stages", "Energy per cycle", "Wire R per um"} <= set(values)
    assert values["Stages"] == "3" and values["Rise delay"].endswith("ns") or values["Rise delay"].endswith("ps")

def test_missing_energy_renders_a_dash(qtbot, gui_tech):
    w = MainWindow(gui_tech, solve_fn=fake_solve_without_energy, debounce_ms=0); qtbot.addWidget(w)
    qtbot.waitUntil(lambda: w.last_result is not None, timeout=3000)
    assert w.panel_values()["Energy per cycle"] == "—"

def test_waveform_tab_plots_both_edges(qtbot, gui_tech, tmp_path):
    w = MainWindow(gui_tech, solve_fn=fake_solve_with_waveforms(tmp_path), debounce_ms=0); qtbot.addWidget(w)
    qtbot.waitUntil(lambda: w.last_result is not None, timeout=3000)
    assert len(w.wave_axes.lines) >= 2 and w.wave_axes.get_xlabel() == "time (ns)"

def test_legend_clear_of_the_last_bar_and_label_inside(qtbot, gui_tech):
    w = MainWindow(gui_tech, solve_fn=fake_solve, debounce_ms=0); qtbot.addWidget(w); w.resize(600, 500)
    qtbot.waitUntil(lambda: w.last_result is not None, timeout=3000)
    w.tabs.setCurrentIndex(1)
    fig = w.figure
    legend = fig.axes[0].get_legend().get_window_extent()
    last_bar = max(p.get_window_extent() for p in fig.axes[0].patches)
    assert not legend.intersects(last_bar)
    assert fig.axes[0].get_yaxis().get_label().get_window_extent().x0 >= 0

def test_copy_results_puts_text_and_json(qtbot, gui_tech):
    w = MainWindow(gui_tech, solve_fn=fake_solve, debounce_ms=0); qtbot.addWidget(w)
    qtbot.waitUntil(lambda: w.last_result is not None, timeout=3000)
    w.copy_button.click()
    clip = QGuiApplication.clipboard().text()
    assert "Rise delay" in clip and json.loads(clip[clip.index("{"):])["status"] == "met"

def test_polarity_warning_in_the_status(qtbot, gui_tech):
    w = MainWindow(gui_tech, solve_fn=fake_solve_with_polarity_warning, debounce_ms=0); qtbot.addWidget(w)
    qtbot.waitUntil(lambda: w.last_result is not None, timeout=3000)
    assert "[polarity]" in w.status_text()

def test_stale_suffix_survives_the_panel(qtbot, gui_tech):
    w = MainWindow(gui_tech, solve_fn=slow_fake_solve, debounce_ms=0); qtbot.addWidget(w)
    qtbot.waitUntil(lambda: w.last_result is not None, timeout=3000)
    w.length_edit.setText("4000"); w.length_edit.editingFinished.emit()
    assert "stale" in w.result_text()
```

- [ ] **Step 2: Run them to make sure they fail**

  Run: `uv run pytest tests/test_gui.py -v`
  Expected: FAIL.

- [ ] **Step 3: Implement** the panel, the tabs, the waveform plot, the copy
  button and the chart fixes.

- [ ] **Step 4: Run the tests to make sure they pass**

  Run: `uv run pytest tests/test_gui.py -v`
  Expected: PASS.

- [ ] **Step 5: Launch it by hand**

  Run: `uv run longhaul gui --config configs/sg13cmos5l_slow.toml`
  Expected: a solve completes, the Results tab shows grouped values with SI
  prefixes, the waveform tab shows both edges with the level markers, the
  legend does not cover the last bar, and Copy results pastes text and JSON.

- [ ] **Step 6: Commit** with the message "Replace the result line with a
  grouped results panel and chart tabs".

---

## Task 14: CLI summary and JSON

**Files:**
- Modify: `src/longhaul/cli.py`, `tests/test_cli.py`

**Interfaces:**
- `_print_summary(result)` prints the status line, then the `timing`,
  `repeaters` and `energy` groups as `label: value` lines through
  `outputs.format_output`, then any warnings.
- `--json` is unchanged in shape; it now carries every registry name, the
  facts, the polarity fields and the warnings, because `to_json` does.

**Rules:**
- A polarity warning goes to stdout as a `warning: ...` line, so it is visible
  without `--json`.
- Exit codes are unchanged: 0 for `met` and `cannot_meet`, 1 otherwise, 2 for
  config and route errors, 130 for an interrupt.

- [ ] **Step 1: Write the failing tests** in `tests/test_cli.py`:

```python
@pytest.mark.slow
def test_summary_has_the_headline_metrics(capsys):
    assert main(["solve", "--config", str(CONFIG), "--set", "length_um=2000"]) == 0
    out = capsys.readouterr().out
    for label in ("Rise delay", "Worst delay", "Worst transition", "Stages", "Energy per cycle", "Energy vs ideal"):
        assert label in out

@pytest.mark.slow
def test_json_carries_every_registry_name(capsys):
    assert main(["solve", "--config", str(CONFIG), "--set", "length_um=2000", "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert set(outputs.names()) <= set(doc)
```

- [ ] **Step 2: Run them to make sure they fail**

  Run: `uv run pytest tests/test_cli.py -v -m slow`
  Expected: FAIL.

- [ ] **Step 3: Implement** the summary.

- [ ] **Step 4: Run the tests to make sure they pass**

  Run: `uv run pytest tests/test_cli.py -v -m "slow or not slow"`
  Expected: PASS.

- [ ] **Step 5: Commit** with the message "Print the registry headline metrics
  in the CLI summary".

---

## Task 15: Auto-step convergence and energy sanity tests

**Files:**
- Modify: `tests/test_convergence.py`
- Create: `tests/test_energy.py`

**Interfaces:**
- Consumes: `load_tech`, `simulate`, `solve`, `default_route`, `outputs`

**Rules:**
- **Convergence, two points.** The long point stays as it is (`buf_4`,
  Metal4, 3000 um). The new short point is `inv_4` over 50 um, where the final
  review measured 0.6-0.7% error at a 10 ps step against 1 ps.
- At each point: find N* at `max_tran_ns=0.5`, then re-simulate N* and N*-1 with
  a `Tech` whose cfg has `tran_step_scale = 0.5`. Assert, at `rel=5e-3`:
  - the worst transition at N* matches the baseline;
  - `delay_rise_s` and `delay_fall_s` at N* match the baseline;
  - the chosen N stays N*, when the baseline's worst transitions at N* and
    N*-1 are each more than 0.5% away from the limit. Assert that precondition
    and pick another limit if it does not hold.
- The existing `max_pi_segment_um` refinement test stays.
- **Energy sanity** in `tests/test_energy.py`, all slow:
  - `energy_rise_j > 0` and `energy_fall_j > 0`;
  - `energy_cycle_j == energy_rise_j + energy_fall_j`;
  - a 10 um, N=1, `supply_pin_ohms = 0` route gives `0.7 < ideal_ratio < 1.3`
    (short-circuit current is the only excess);
  - a 3000 um route gives `0.8 < ideal_ratio < 6.0`;
  - `leakage_w` is positive and below 1 mW;
  - `t_settle_rise_s > delay_rise_s` for both edges.
- If a bound fails, report the measured numbers; never widen a bound to make a
  test pass without recording a ruling.

- [ ] **Step 1: Write the tests** (both files).

- [ ] **Step 2: Run them**

  Run: `uv run pytest tests/test_convergence.py tests/test_energy.py -v -m slow`
  Expected: PASS. If one fails, report the numbers and do not loosen the
  tolerance silently.

- [ ] **Step 3: Commit** with the message "Add auto-step convergence and energy
  sanity tests".

---

## Task 16: README and config comments

**Files:**
- Modify: `README.md`, `configs/sg13cmos5l_slow.toml` (comments only)

**Rules:**
- README covers: polarity policy and the two fixes; the energy quantities and
  which supply they come from; the waveform files in a probe directory; the
  results panel and the output registry; `[spice] netlist_source`, the LPE
  flow, the reducer build command
  (`cargo build --release --manifest-path vendor/spice-subckt-rc-reduce/Cargo.toml`),
  and the reduction algorithms; `[solve] tran_step` and `tran_step_scale`; the
  new cache directories `lpe/` and `lpe_reduced/`; and the fact that a probe
  key now hashes the content of every generated netlist a deck includes.
- Fix the carry-over wording (G2): a solve that **raises** (for example on a
  Magic timeout during the warm-up) is not recorded in `solves.jsonl`; only a
  solve that returns is.
- Add comments to the new TOML sections in the same voice as the existing ones,
  including that `tau` and `max_fill` apply to `ticer`, `r_threshold` to
  `merge`, and that `lump` ignores all three.
- Do not change any value in the config in this task.

- [ ] **Step 1: Write the README sections and the config comments.**
- [ ] **Step 2: Run `uv run pytest -m "not slow" -q`** and expect PASS.
- [ ] **Step 3: Commit** with the message "Document addendum 1 in the README
  and the config".

---

## Task 17: Netlist sensitivity study

**Files:**
- Create: `scripts/netlist_study.py`,
  `docs/superpowers/reports/<date>-netlist-sensitivity.md`

**Interfaces:**
- `scripts/netlist_study.py` is a runnable script, not a package module. It
  takes `--config`, `--out` and `--max-tran-ns`, and writes a CSV plus the
  markdown report.

**Rules:**
- Matrix: netlist source in {schematic, lpe+none, lpe+ticer, lpe+merge,
  lpe+lump} x route length in {50 um, 1000 um, 10000 um} x family in
  {buf, inv} x drive in {1, 4, 16}. That is 120 solves.
- Each point records: N, stage length, delay rise, delay fall, worst delay,
  worst transition, energy per cycle, ideal ratio, leakage, ngspice runs,
  wall seconds, and the polarity fix for inverter routes.
- Each variant runs through a config copy (the script writes a temporary TOML
  per variant and calls `load_tech` + `solve`), so nothing in
  `configs/sg13cmos5l_slow.toml` changes.
- The report states, per metric, the spread across the five sources at each
  point, and answers directly: does reduction, even to lump, move long-route
  results? It ends with a recommendation for the RSM default and says what
  would have to be true for that recommendation to be wrong.
- **No shipped default changes in this task.** The recommendation is for the
  user to accept.
- Runs are slow; mark any test that exercises the script as slow, and keep the
  script itself out of the test suite (a single smoke test that runs a 2-point
  matrix is enough).

- [ ] **Step 1: Write the script** with a `--points` filter so a small matrix
  can be smoke-tested.

- [ ] **Step 2: Smoke-test it**

  Run: `uv run python scripts/netlist_study.py --config configs/sg13cmos5l_slow.toml --out /tmp/study --points 2`
  Expected: a CSV and a markdown table for two points.

- [ ] **Step 3: Run the full matrix** in the background and write the report
  from the CSV. Report the numbers; do not editorialise beyond what they show.

- [ ] **Step 4: Commit** with the message "Add the netlist sensitivity study
  and its report".

---

## Task 18: Full suite, version and branch state

**Files:** none (verification only)

- [ ] **Step 1: Run the whole suite**

  Run: `uv run pytest -v`
  Expected: all PASS, slow tests included.

- [ ] **Step 2: Confirm the cache and key invariants**

  Run: `uv run pytest tests/test_cache.py tests/test_probe.py -v -m "slow or not slow"`
  Expected: PASS, including "the max-transition limit is not in the key" and
  "the probe key follows an included netlist's content".

- [ ] **Step 3: Confirm the tree state**

  Run: `git status --short` and `git log --oneline -20`
  Expected: a clean tree on `design/long-haul-delay`, one commit per task, no
  push.

- [ ] **Step 4: Close the ledger** with the final rulings, the measured numbers
  from Tasks 5 and 17, and the list of deferred minors.

---

## Verification

**Per task:** the task's own `Run:` commands, then
`uv run pytest -m "not slow" -q`.

**Per wave:** after merging the worktrees, `uv run pytest -m "not slow" -q` on
the merged tree.

**End to end:**

```
uv run pytest -v                                     # everything, slow included
uv run longhaul check --config configs/sg13cmos5l_slow.toml
uv run longhaul solve --config configs/sg13cmos5l_slow.toml --set length_um=3000
uv run longhaul solve --config configs/sg13cmos5l_slow.toml --set family=inv --set length_um=3000 --json
uv run longhaul gui --config configs/sg13cmos5l_slow.toml
```

Expected from the last three: a solve that reports energy and a polarity fix
for the inverter route; JSON carrying every registry name; a GUI whose Results
tab is grouped, whose waveform tab plots both edges, and whose Copy results
button pastes text and JSON.

**Invariants to re-check by hand before closing:**

1. `uv run pytest -m "not slow"` passes with ngspice, Magic and cargo absent.
2. No probe key contains the max-transition limit.
3. A deck's included generated netlists are hashed into its probe key.
4. An old cached probe (0.2.0) is a miss, not a crash.
5. Route energy comes from the route rail only.
6. The restorer fix never drives the N search.
7. A published probe directory holds a decimated `<edge>_wave.dat` and no
   `_wave_full.dat`.
8. `vendor/PINNED.md` names the commit that is actually in the tree.
