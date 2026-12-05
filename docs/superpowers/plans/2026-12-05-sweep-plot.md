# Sweep and Plot Tool Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Sweep one route input across its range with up to three group-by
parameters, solve every point, and plot each output, from a GUI tab and from
`longhaul sweep`, through one shared engine. First apply the user's ruling of
2026-12-05: each cell has one netlist source, and only the reduction varies.

**Architecture:** A sweep file (`sweep_spec.py`) is planned by a pure function
(`sweep.plan_sweep`) into distinct routes on the slider grids. `sweep.run_sweep`
solves them one at a time through the existing `solve`, tagging every
`solves.jsonl` record with a `sweep_id`. `sweep_io.py` writes the run directory
(`sweep.toml`, `points.csv`) and `sweep_plot.py` draws one plot per output with
matplotlib (PNG and the GUI) and plotly (HTML). The CLI and the GUI's Sweep tab
are thin shells over these modules.

**Tech Stack:** Python 3.14, PyQt6 and pytest-qt, matplotlib (Agg for files,
QtAgg in the GUI), plotly (HTML export only), and `tomllib`. Simulation goes
through the existing ngspice, Magic and reducer path.

**Spec:** `docs/superpowers/specs/2026-12-04-sweep-plot-design.md`. Read it
alongside this plan. The section numbers below (§n) refer to it.

## Global Constraints

- Indent with spaces, never tabs (Makefile recipes are the only exception).
- Commit only on branch `feature/sweep-plot`, and never push. Every commit
  message ends with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.
  Never use the Fable model.
- `uv run pytest -m "not slow"` passes with ngspice, Magic and cargo absent
  from PATH. Any test that needs those tools is marked `slow`.
- Output names are the registry names (`outputs.names()`), which are also the
  `SolveResult` JSON field names. The CSV columns, the sweep file's `outputs`
  list and the plot titles all use them.
- The only new dependency is `plotly`, and only for HTML export. Do not add
  kaleido: static images come from matplotlib.
- Values the spec pins:
  - `max_points` defaults to 200;
  - a numeric group-by takes `count = 5` values by default;
  - the time estimate falls back to 2 s per route;
  - plots sit in 3 columns, with at most 3 group-by rows;
  - the new key is `[path] length_step_um = 100.0`.
- A run directory is `<cache_dir>/sweeps/<YYYYmmdd-HHMMSS>-<name>/`, or the
  directory given with `--out`.
- CLI exit codes:
  - 0: every point is `met` or `cannot_meet`;
  - 1: any point failed;
  - 2: a config, plan or route error;
  - 130: Ctrl-C, after cancelling and writing the partial results.
- Every `pytest.approx` on an SI-scale value passes `abs=0.0`.
- The version is 0.4.0 after Task 1 and 0.5.0 from Task 1b onwards, and
  `pyproject.toml` carries the same version.
- **The deck text is frozen after Task 1b,** and so is `run_settings`. SPICE
  sims for the RSM run all day against that commit's decks, and any change
  makes every one of their probes miss. No later task may change either.

## Decisions this plan makes beyond the spec

These are the builder's calls, stated so they can be corrected:

1. **One netlist source per cell** (the user's ruling, Task 1).
   - `[spice] netlist_source` is removed, and a config that still sets it is
     refused, with a message.
   - Every deck includes one extracted (and reduced) netlist per cell it uses.
   - `[spice] netlists` still supplies the catalog's cells and their `.subckt`
     port order, but decks never include it.
2. **Rules instead of plane and over sweeps.** A plan that sweeps
   `ground_plane` or `over_layer` while `layer` also varies is refused. The
   `plane` and `over` rules cover that case.
3. **At most 32 curves.**
   - Curve `i` takes palette slot `i % 8` and dash style `i // 8` (solid,
     dashed, dotted, dash-dot), in fixed order.
   - A plan with more than 32 curves is refused.
4. **Legends.** Every PNG carries its own legend, so each file stands alone.
   The GUI shows one legend above the plot grid. Status and polarity keys
   appear in a legend only when such a point exists.
5. **Provenance digests.** `sweep.toml` stores one sha256 digest per top-level
   `run_settings` key, so a replay can name the keys that changed.
6. **"Cached" in the preview is an estimate.** A route counts as cached when
   all of these hold:
   - `solves.jsonl` holds a `met` or `cannot_meet` record of the same route,
     with equal `settings`;
   - that record's limit is no looser than the route's tightest limit;
   - the record names at least one probe, and every probe directory it names
     still exists.
7. **GUI runs are recorded.** A GUI Run writes `sweep.toml` and `points.csv` to
   the sweeps directory, as the CLI does. Export copies them and adds the PNGs
   and the HTML to a chosen directory.
8. **Skipped points.** A point is skipped at plan time when its cell does not
   exist, its limit falls outside the cell's max-tran span, or no via-cut
   choice is feasible. Skipped points are listed in the preview, the summary
   and `sweep.toml`, never in `points.csv`. A plan where every point is
   skipped is refused with the first reason.
9. **Failed points.** A failed point is drawn on the bottom axis, as a × in the
   status critical colour `#dc3c3d`. Cannot-meet points sit there too, as
   hollow circles.

## Review Focus

These are the five failure modes most likely to bite a user, each with the
test that pins it:

1. **An output with no value on any point** (every point cannot meet or
   failed, or the output is None). The plot must say "no data" and not raise.
   Task 7, `test_an_output_with_no_values_says_no_data`.
2. **A sweep name with spaces, slashes or `..`.** It must become a safe
   directory name inside the sweeps directory. Task 6, `test_safe_name`.
3. **Closing the window while a sweep runs.** The window must cancel the
   sweep, wait for it and close without hanging. Task 10,
   `test_closing_the_window_mid_sweep_cancels_it`.
4. **Editing the main tab during a sweep.** Afterwards the main tab must solve
   the edited inputs, once. Task 10,
   `test_the_main_tab_pauses_during_a_sweep_and_solves_the_edits_after`.
5. **Grid floats.** A sweep's grid values must equal the GUI slider's for the
   same index, or the GUI and sweeps stop sharing probes. Task 2,
   `test_slider_values_are_the_sweep_grid`.

## File map

| File | Responsibility |
|---|---|
| `src/longhaul/grid.py` (new) | Grid arithmetic shared by the sliders and the planner |
| `src/longhaul/sweep_spec.py` (new) | Sweep file: types, parsing, validation, TOML output |
| `src/longhaul/sweep.py` (new) | `plan_sweep`, `preview`, `run_sweep`, and the plan and point types |
| `src/longhaul/sweep_io.py` (new) | Run directory, `sweep.toml` provenance, `points.csv`, replay check |
| `src/longhaul/sweep_plot.py` (new) | Drawing one output, the legend, the PNGs and the HTML |
| `src/longhaul/gui/sweep_tab.py` (new) | The Sweep tab and its worker thread |
| `src/longhaul/errors.py` | `PlanError` |
| `src/longhaul/{config,tech,cache,deck,probe,solve,model,outputs,cli}.py` | Changes as each task says |
| `src/longhaul/gui/{main_window,widgets}.py` | Top-level tabs, pausing auto-solve, the shared grid |

---

### Task 1: One netlist source per cell

**Files:**
- Modify:
  - `src/longhaul/config.py`: remove `netlist_source`; refuse the old key.
  - `src/longhaul/tech.py`: `cell_netlists` always extracts; `_check_lpe` always runs.
  - `src/longhaul/cache.py`: drop `"netlist_source"` from `_config_settings`.
  - `src/longhaul/deck.py`: `build_deck` requires a netlist for every cell.
  - `src/longhaul/probe.py`: update the comment at line 172.
  - `src/longhaul/solve.py`: warm the cell netlists before the scan.
  - `src/longhaul/__init__.py` and `pyproject.toml`: version 0.4.0.
  - `configs/sg13cmos5l_slow.toml` and `README.md`.
  - `scripts/netlist_study.py` and `docs/superpowers/reports/2026-12-05-netlist-sensitivity.md`.
- Test:
  - `tests/test_config.py`, `tests/test_deck.py`, `tests/test_tech.py`,
    `tests/test_cache.py`, `tests/test_solve.py`, `tests/test_study.py`;
  - `tests/helpers.py`.

**Interfaces:**
- Produces:
  - `build_deck(cfg, pvt, th, catalog, route, wire, n_stages, edge, tstop_s=None, end=None, *, netlists: Mapping[str, Path]) -> Deck`.
    - `netlists` is keyword-only and required.
    - It raises `ValueError(f"no netlist for cell {name}")` when the route
      cell or the end cell is missing from it.
    - `Deck.includes` is exactly the mapped files, with duplicates removed.
  - `Tech.cell_netlists(cells) -> dict[str, Path]`: always the extracted and
    reduced netlist, one per cell.
  - `tests/helpers.fake_tech(...).cell_netlists` maps every cell to
    `pdk.cfg.netlists[0]`. It stands in for the extraction, because the fast
    suite has no Magic.
  - `tests/helpers._config_copy` (and so `config_with_key`) rewrites the
    shipped relative `binary = "../vendor/..."` line to this tree's absolute
    vendor path, so every config copy finds the reducer the way the shipped
    config does.

- [ ] **Step 1: Write the failing tests**

```python
# tests/test_config.py
def test_netlist_source_key_was_removed(tmp_path):
    text = CONFIG.read_text().replace("[spice]\n", '[spice]\nnetlist_source = "schematic"\n', 1)
    bad = tmp_path / "bad.toml"
    bad.write_text(text)
    with pytest.raises(ConfigError, match=r"spice\.netlist_source was removed in 0\.4\.0"):
        load_config(bad)


def test_version_is_0_4_0():
    assert longhaul.__version__ == "0.4.0"
    pyproject = tomllib.loads((CONFIG.parents[1] / "pyproject.toml").read_text())
    assert pyproject["project"]["version"] == longhaul.__version__


# tests/test_deck.py
def test_a_deck_includes_exactly_its_cells_netlists(ctx):
    route = ctx.route(end_load=False)
    d = ctx.deck(route, 2, netlists={"sg13cmos5l_buf_4": Path("/x/buf_4.sp")})
    assert d.includes == (Path("/x/buf_4.sp"),)
    assert all(str(p) not in d.text for p in ctx.cfg.netlists)


def test_a_cell_without_a_netlist_is_refused(ctx):
    with pytest.raises(ValueError, match="no netlist for cell sg13cmos5l_buf_4"):
        ctx.deck(ctx.route(end_load=False), 2, netlists={})


# tests/test_solve.py: use this module's existing passing-probe helper for fake_sim
def test_solve_extracts_the_cells_before_the_first_probe(pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)
    events = []
    tech.cell_netlists = lambda cells: events.append(
        ("netlists", tuple(c.name for c in cells))) or {}
    # fake_sim records ("sim", n) and returns a passing probe
    solve(tech, route(pdk), 0.5, simulate_fn=fake_sim)
    assert events[0] == ("netlists", ("sg13cmos5l_buf_4",))
    assert events[1][0] == "sim"
```

Edit the existing tests:

- `test_config.py`:
  - drop `cfg.netlist_source` from `test_reference_config_addendum_values`;
  - drop the `("spice.netlist_source", "cdl")` case;
  - replace `test_version_is_0_3_1`.
- `test_tech.py`:
  - delete `test_schematic_source_needs_no_gds_or_cargo`,
    `test_schematic_source_generates_no_cell_netlists` and
    `test_a_schematic_deck_includes_every_configured_netlist`;
  - the GDS and reducer tests use `config_with_key` on any harmless key, with
    no `netlist_source` edit;
  - `_absolute_lpe_config` disappears into the helper;
  - the LPE Tech test (`netlist_source == "lpe"` and its asserts) now runs on
    the shipped config and asserts the paths lie under
    `tech.cache_dir / "lpe_reduced"`.
- `test_cache.py`: drop the `netlist_source` variation, and assert
  `"netlist_source" not in s`.
- `test_study.py`: the first row's variant is `"lpe+none"`.
- `helpers.py`: remove `config_with_netlist_source`.
- In `test_deck.py`, `Ctx.deck` passes
  `netlists={name: self.cfg.netlists[0]}` for the route cell and its end cell
  when the test passes none.

- [ ] **Step 2: Run the tests to confirm they fail**

Run: `uv run pytest tests/test_config.py tests/test_deck.py tests/test_solve.py -q`

Expected: the new tests FAIL, because the key is still accepted, the deck
falls back to `cfg.netlists`, and solve calls `simulate` first.

- [ ] **Step 3: Implement**

- `config.py`: remove the `netlist_source` field. A present
  `spice.netlist_source` raises this ConfigError:
  `spice.netlist_source was removed in 0.4.0: every cell netlist is extracted from [spice.lpe] gds; vary [spice.lpe.reduce] algorithm instead ("lump" is the most reduced)`.
- `tech.py`: `cell_netlists` loses its schematic branch. `_check_lpe` checks
  the GDS always, and the binary unless `algorithm = "none"`.
- `deck.py`: `includes = tuple(dict.fromkeys(netlists[c.name] for c in cells))`
  over the route cell and the end cell, raising as stated above.
- `solve.py`: right after the existing `tech.wire(...)` warm-up, add
  `tech.cell_netlists(tech.cells_for(route, end_spec(tech.cfg, tech.catalog, route)))`.
  Comment that a cold batch would otherwise extract the same cell in every
  worker at once.
- Config: remove the `netlist_source` line and its comment. Re-word the
  `[spice] netlists` comment as "the catalog's cells and their `.subckt` port
  order; decks include the extracted netlists, never these". Remove the "Only
  read when netlist_source = lpe" sentence.
- `README.md`: rewrite "LPE netlists and RC reduction":
  - every cell netlist is extracted, and the reduction is the only netlist
    setting;
  - `lump` is the shipped default and the most reduced;
  - cargo is needed unless `algorithm = "none"`;
  - drop "By default the decks include the schematic library".
- `scripts/netlist_study.py`:
  - drop the `schematic` variant, `schematic_vs_lpe`, and every report line
    built from it (source spread, `src_delay`/`src_n`, and the "LPE vs
    schematic" verdict and recommendation);
  - the reduction analysis stays.
- In the report, add one line under its header:
  `> Since 0.4.0 the schematic source is gone (user ruling 2026-12-05: one netlist source per cell; only the reduction varies); scripts/netlist_study.py now compares the four reductions only.`
- Versions: `__version__ = "0.4.0"`, and `version = "0.4.0"` in `pyproject.toml`.

- [ ] **Step 4: Run the fast suite, then the slow suite**

- Run `uv run pytest -m "not slow" -q`. Expected: all pass.
- Run `uv run pytest -m slow -q`. Every slow test now simulates LPE netlists
  (the study measured about 11% slower at 10 mm, and N = 28 against 26 for
  the inverter).
  - For each slow failure, record the old and new value and the reason in the
    ledger.
  - Change an expectation only when the new value is consistent with slower
    extracted cells. Any other failure is a bug: fix it.
- Expected: all pass.

- [ ] **Step 5: Commit**

```bash
git add -A src tests configs scripts README.md pyproject.toml docs/superpowers/reports
git commit -m "One netlist source per cell: always extract, vary only the reduction"
```

---

### Task 1b (inserted 2026-12-05): Per-stage delays, `.nodeset`, version 0.5.0

This task was inserted by controller ruling, from the RSM spec
(`../specs/2026-12-05-rsm-design.md` §4), so the all-day RSM sims could start
on a final deck. It was delivered in commits 62e4c5b and 2d02ab5:

- Every deck measures `d_1 … d_M`, the stage-end-to-stage-end delays at the
  delay-target level. `Σ d_k = delay` to ngspice's 6-digit print precision.
- Probes carry `stage_delay_rise_s` and `stage_delay_fall_s`.
- **`.nodeset`** (user, 2026-12-05). Every standard-cell output gets a
  `.nodeset` at its settled level, to help the operating point converge.
  `.ic` was tried and dropped, because releasing the held nodes biased the
  leakage current by up to 32%. `.nodeset` changes no measurement.
- The version is 0.5.0.

---

### Task 2: Shared grid arithmetic, the length step, and tran bounds

**Files:**
- Create: `src/longhaul/grid.py`
- Modify:
  - `src/longhaul/gui/widgets.py`: `_decimals` moves to `grid.decimals`, and
    `_at` and `_index` call `grid.value_at` and `grid.index_of`;
  - `src/longhaul/gui/main_window.py`: `_tran_bounds` calls
    `model.tran_bounds_ns`;
  - `src/longhaul/model.py`;
  - `src/longhaul/config.py`;
  - `configs/sg13cmos5l_slow.toml`.
- Test: `tests/test_grid.py` (new), `tests/test_model.py`, `tests/test_gui.py`,
  `tests/test_config.py`

**Interfaces:**
- Produces:
  - `grid.decimals(step: float) -> int`: the body of `widgets._decimals`.
  - `grid.value_at(anchor: float, step: float, index: int) -> float`:
    `round(anchor + index * step, decimals(step))`.
  - `grid.index_of(value: float, anchor: float, step: float) -> int`:
    `round((value - anchor) / step)`.
  - `grid.snap(value, anchor, step, low, high) -> float`: the grid value
    nearest `value` among the grid points inside `[low, high]`.
    - The indices run from `ceil((low - anchor)/step - 1e-9)` to
      `floor((high - anchor)/step + 1e-9)`, and `high` may be `math.inf`.
    - It raises `ValueError` when no grid point lies inside the range.
  - `grid.spaced(first: int, last: int, count: int) -> list[int]`: `count`
    indices spread evenly from `first` to `last` inclusive.
    - Use Python `round()`, de-duplicate, and sort ascending.
    - `count == 1` gives `[first]`; `count < 1` raises `ValueError`.
  - `model.tran_bounds_ns(cfg, th, cell) -> tuple[float, float]`: the GUI's
    current `_tran_bounds` arithmetic, with both ends taken from
    `grid.value_at(0.0, cfg.max_tran_step_ns, k)`.
  - `Config.length_step_um: float`, read with `_positive` from
    `[path] length_step_um`.

- [ ] **Step 1: Write the failing tests**

```python
# tests/test_grid.py
import math

import pytest

from longhaul.grid import decimals, index_of, snap, spaced, value_at


def test_decimals():
    assert (decimals(0.05), decimals(0.5), decimals(10.0), decimals(100.0)) == (2, 1, 0, 0)


def test_value_at_is_exact_on_the_grid():
    assert value_at(1.0, 0.05, 2) == 1.1  # not 1.1000000000000001
    assert value_at(0.0, 0.05, 7) == 0.35
    assert index_of(1.1, 1.0, 0.05) == 2


@pytest.mark.parametrize("value, anchor, step, low, high, expected", [
    (1.12, 1.0, 0.05, 1.0, 2.0, 1.1),
    (0.5, 1.0, 0.05, 1.0, 2.0, 1.0),
    (7.0, 1.0, 0.5, 1.0, 5.0, 5.0),
    (1012.0, 0.0, 100.0, 100.0, math.inf, 1000.0),
    (20.0, 0.0, 100.0, 100.0, math.inf, 100.0),
    (0.33, 0.0, 0.05, 0.05, 2.5, 0.35),
])
def test_snap(value, anchor, step, low, high, expected):
    assert snap(value, anchor, step, low, high) == expected


def test_snap_with_no_grid_point_inside_raises():
    with pytest.raises(ValueError):
        snap(1.5, 0.0, 1.0, 1.2, 1.8)


@pytest.mark.parametrize("first, last, count, expected", [
    (0, 10, 3, [0, 5, 10]), (0, 9, 4, [0, 3, 6, 9]), (0, 3, 10, [0, 1, 2, 3]),
    (2, 2, 5, [2]), (10, 200, 2, [10, 200]), (4, 9, 1, [4]),
])
def test_spaced(first, last, count, expected):
    assert spaced(first, last, count) == expected


# tests/test_model.py
def test_tran_bounds_of_buf_4(pdk):
    cell = pdk.catalog.get("std", "buf", 4)
    assert tran_bounds_ns(pdk.cfg, pdk.th, cell) == (0.05, 2.5)


# tests/test_gui.py
def test_slider_values_are_the_sweep_grid():
    s = FloatSlider("Cap", "", Range(1.1, 1.0, 2.0, 0.05))
    for k in range(21):
        s.setValue(value_at(1.0, 0.05, k))
        assert s.value() == value_at(1.0, 0.05, k)


def test_tran_bounds_match_the_model(qtbot, gui_tech):
    w = window(qtbot, gui_tech)
    cell = gui_tech.catalog.get("std", "buf", 4)
    assert (w.tran_slider.minimum(), w.tran_slider.maximum()) == tran_bounds_ns(
        gui_tech.cfg, gui_tech.th, cell)
```

In `test_config.py`, assert `cfg.length_step_um == 100.0` in
`test_loads_reference_config`. Add the case
`("length_step_um = 100.0", "0.0", r"path\.length_step_um")` to
`test_out_of_range_value_names_key`.

Use whatever accessors `FloatSlider` actually has for its bounds. If it has no
`minimum()`, compare what `setBounds` received instead.

- [ ] **Step 2: Run the tests to confirm they fail**

Run: `uv run pytest tests/test_grid.py tests/test_model.py tests/test_gui.py tests/test_config.py -q`

Expected: the new tests FAIL on an ImportError (`longhaul.grid`), a missing
`tran_bounds_ns`, and a missing config key.

- [ ] **Step 3: Implement** the interfaces above.
  - In the config, put `length_step_um = 100.0` in `[path]`, with the comment
    "Sweeps snap route lengths to multiples of this (um)".

- [ ] **Step 4: Run the tests to confirm they pass**

Run: `uv run pytest -m "not slow" -q`

Expected: all pass. The GUI tests are unchanged in behaviour.

- [ ] **Step 5: Commit**

```bash
git add -A src tests configs
git commit -m "Share the slider grid arithmetic and add [path] length_step_um"
```

---

### Task 3: The sweep file

**Files:**
- Create: `src/longhaul/sweep_spec.py`
- Modify: `src/longhaul/errors.py` (add `class PlanError(Exception)`)
- Test: `tests/test_sweep_spec.py` (new)

**Interfaces:**
- Produces:
  - Parameter lists:
    - `NUMERIC = ("length_um", "width_factor", "spacing_factor", "cap_multiplier", "supply_pin_ohms", "max_tran_ns")`
    - `CATEGORICAL = ("vth", "family", "drive", "layer", "ground_plane", "over_layer", "via_cuts", "end_load")`
    - `PARAMS = NUMERIC + CATEGORICAL`, which is exactly the `RouteInputs`
      fields plus `max_tran_ns`.
  - Defaults: `MAX_GROUP_BY = 3`, `DEFAULT_MAX_POINTS = 200`, `DEFAULT_COUNT = 5`.
  - `@dataclass(frozen=True) class Axis`:
    - `param: str`;
    - `values: tuple | None = None`;
    - `start: float | None = None` (`from` in the file);
    - `stop: float | None = None` (`to` in the file);
    - `count: int | None = None`.
  - `@dataclass(frozen=True) class Provenance`:
    - `config: str`, `version: str`, `sweep_id: str`;
    - `settings: dict[str, str]`;
    - `x_values: tuple`, `curves: tuple[str, ...]`, `skipped: tuple[str, ...]`.
  - `@dataclass(frozen=True) class SweepSpec`:
    - `name: str`, `max_points: int`;
    - `x: Axis`, `group_by: tuple[Axis, ...]`;
    - `plane: str`, `over: str`;
    - `outputs: tuple[str, ...]`;
    - `fixed: dict[str, Any]`;
    - `provenance: Provenance | None = None`.
  - `parse_sweep(doc: dict) -> SweepSpec`, `load_sweep(path: Path) -> SweepSpec`
    and `dump_sweep(spec: SweepSpec) -> str`.
    - `dump_sweep` writes TOML that round-trips through `tomllib` and
      `parse_sweep`. Write the emitter by hand: strings via `json.dumps`,
      floats via `repr`, lowercase bools, arrays, and inline tables for axes.
  - `value_from_text(param: str, text: str, key: str) -> Any`: GUI text to a
    typed value. It raises `PlanError` naming `key`.
- Behaviour:
  - `outputs = "all"` expands to `outputs.plottable_names()`.
  - A numeric group-by range with no `count` gets `DEFAULT_COUNT`.
  - Field types: `drive` and `via_cuts` are int; `end_load` is bool; the other
    `NUMERIC` parameters are float (an int is accepted and converted); the
    rest are str.
  - Every refusal is a `PlanError` whose message starts with the dotted key,
    for example `sweep.group_by[1].param: ...`.

- [ ] **Step 1: Write the failing tests**

```python
# tests/test_sweep_spec.py
import tomllib
from dataclasses import replace

import pytest

from longhaul import outputs
from longhaul.errors import PlanError
from longhaul.sweep_spec import Axis, Provenance, dump_sweep, load_sweep, parse_sweep, value_from_text

EXAMPLE = '''
[sweep]
name = "drive-vs-length"
max_points = 200
x = { param = "length_um", from = 1000.0, to = 20000.0 }
group_by = [
  { param = "drive", values = [1, 4, 16] },
  { param = "layer", values = ["Metal3", "TopMetal1"] },
]
plane = "one_below"
over = "top"
outputs = "all"

[sweep.fixed]
family = "buf"
max_tran_ns = 0.5
'''


def test_parses_the_spec_example():
    spec = parse_sweep(tomllib.loads(EXAMPLE))
    assert (spec.name, spec.max_points) == ("drive-vs-length", 200)
    assert spec.x == Axis("length_um", start=1000.0, stop=20000.0)
    assert spec.group_by == (Axis("drive", values=(1, 4, 16)),
                             Axis("layer", values=("Metal3", "TopMetal1")))
    assert (spec.plane, spec.over) == ("one_below", "top")
    assert spec.outputs == outputs.plottable_names()
    assert spec.fixed == {"family": "buf", "max_tran_ns": 0.5}


def test_defaults():
    spec = parse_sweep({"sweep": {"x": {"param": "drive"}}})
    assert (spec.name, spec.max_points, spec.plane, spec.over, spec.group_by, spec.fixed) == (
        "sweep", 200, "one_below", "top", (), {})


def test_a_numeric_group_by_range_takes_five_values_by_default():
    spec = parse_sweep({"sweep": {"x": {"param": "drive"}, "group_by": [
        {"param": "length_um", "from": 1000.0, "to": 5000.0}]}})
    assert spec.group_by[0].count == 5


def test_fixed_values_take_their_field_types():
    spec = parse_sweep({"sweep": {"x": {"param": "drive"},
                                  "fixed": {"length_um": 5000, "drive": 4, "end_load": False}}})
    assert spec.fixed == {"length_um": 5000.0, "drive": 4, "end_load": False}
    assert type(spec.fixed["length_um"]) is float


def test_dump_round_trips():
    spec = parse_sweep(tomllib.loads(EXAMPLE))
    assert parse_sweep(tomllib.loads(dump_sweep(spec))) == spec
    recorded = replace(spec, provenance=Provenance(
        config="/c.toml", version="0.4.0", sweep_id="20261205-120000-x",
        settings={"pvt": "ab12", "reduce": "cd34"}, x_values=(1000.0, 2000.0),
        curves=("drive=1, layer=Metal3",), skipped=("drive=16: no such cell",)))
    assert parse_sweep(tomllib.loads(dump_sweep(recorded))) == recorded


@pytest.mark.parametrize("param, text, expected", [
    ("drive", "4", 4), ("end_load", "false", False), ("length_um", "5e3", 5000.0),
    ("layer", " Metal3 ", "Metal3"),
])
def test_value_from_text(param, text, expected):
    assert value_from_text(param, text, "k") == expected


def test_value_from_text_names_the_key():
    with pytest.raises(PlanError, match=r"^fixed\.drive"):
        value_from_text("drive", "four", "fixed.drive")


X = {"param": "drive"}


@pytest.mark.parametrize("doc, key", [
    ({"sweep": {}}, r"sweep\.x"),
    ({"sweep": {"x": {"param": "colour"}}}, r"sweep\.x\.param"),
    ({"sweep": {"x": X, "group_by": [{"param": "drive", "values": [1]}]}}, r"sweep\.group_by\[0\]\.param"),
    ({"sweep": {"x": X, "group_by": [{"param": "vth"}, {"param": "vth"}]}}, r"sweep\.group_by\[1\]\.param"),
    ({"sweep": {"x": X, "group_by": [{"param": p} for p in ("vth", "family", "layer", "end_load")]}},
     r"sweep\.group_by"),
    ({"sweep": {"x": {"param": "length_um", "from": 1.0}}}, r"sweep\.x"),
    ({"sweep": {"x": {"param": "length_um", "values": [1.0], "from": 1.0, "to": 2.0}}}, r"sweep\.x"),
    ({"sweep": {"x": {"param": "layer", "from": 1.0, "to": 2.0}}}, r"sweep\.x"),
    ({"sweep": {"x": {"param": "length_um", "from": 1.0, "to": 2.0, "count": 3}}}, r"sweep\.x\.count"),
    ({"sweep": {"x": X, "group_by": [{"param": "length_um", "from": 1.0, "to": 2.0, "count": 1}]}},
     r"sweep\.group_by\[0\]\.count"),
    ({"sweep": {"x": {"param": "drive", "values": ["big"]}}}, r"sweep\.x\.values"),
    ({"sweep": {"x": X, "max_points": 0}}, r"sweep\.max_points"),
    ({"sweep": {"x": X, "outputs": ["delay_worst_s", "polarity_fix"]}}, r"sweep\.outputs"),
    ({"sweep": {"x": X, "fixed": {"colour": "red"}}}, r"sweep\.fixed\.colour"),
    ({"sweep": {"x": X, "fixed": {"drive": "four"}}}, r"sweep\.fixed\.drive"),
    ({"sweep": {"x": X, "unknown": 1}}, r"sweep\.unknown"),
])
def test_bad_sweep_files_name_the_key(doc, key):
    with pytest.raises(PlanError, match=key):
        parse_sweep(doc)


def test_load_sweep_names_a_file_that_is_not_toml(tmp_path):
    bad = tmp_path / "s.toml"
    bad.write_text("[sweep\n")
    with pytest.raises(PlanError, match="s.toml"):
        load_sweep(bad)
```

- [ ] **Step 2: Run the tests to confirm they fail**

Run: `uv run pytest tests/test_sweep_spec.py -q`

Expected: FAIL on an ImportError.

- [ ] **Step 3: Implement** `sweep_spec.py` and `PlanError` to the interfaces
  above.

- [ ] **Step 4: Run the tests to confirm they pass**

Run: `uv run pytest tests/test_sweep_spec.py -q`

Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/longhaul/sweep_spec.py src/longhaul/errors.py tests/test_sweep_spec.py
git commit -m "Add the sweep file: parsing, validation and TOML output"
```

---

### Task 4: Planning a sweep

**Files:**
- Create: `src/longhaul/sweep.py`
- Test: `tests/test_sweep_plan.py` (new). It uses the `pdk` fixture and needs
  no tools.

**Interfaces:**
- Consumes:
  - `grid.*` and `model.tran_bounds_ns` (Task 2);
  - `SweepSpec`, `Axis` and `PARAMS` (Task 3);
  - `default_route`, `validate_route` and `resolve_over` (model).
- Produces:
  - `MAX_CURVES = 32`
  - `@dataclass(frozen=True) class Point`:
    - `max_tran_ns: float`;
    - `x: Any`, the plotted x coordinate;
    - `curve: tuple[tuple[str, Any], ...]`, the group-by (param, value)
      pairs, in group-by order.
  - `@dataclass(frozen=True) class PlannedRoute`:
    - `route: RouteInputs`;
    - `points: tuple[Point, ...]`, by ascending `max_tran_ns`, so the
      tightest limit is solved first.
  - `@dataclass(frozen=True) class SweepPlan`:
    - `spec: SweepSpec`;
    - `x_param: str`, and `x_values: tuple`, the x values in axis order;
    - `curves: tuple[tuple[tuple[str, Any], ...], ...]`, in legend order;
    - `routes: tuple[PlannedRoute, ...]`, in run order: curve by curve, x
      ascending within each;
    - `skipped: tuple[str, ...]`;
    - the property `point_count -> int`, the sum of the routes' point counts.
  - `curve_label(curve) -> str`: `"drive=4, layer=Metal4"`, or `"all points"`
    for the empty curve.
  - `plan_sweep(spec, cfg, catalog, stack, th) -> SweepPlan`, which raises
    `PlanError`.
- Rules (§4 and §5, plus decisions 2, 3, 8 and 9):
  - **Grids.**
    - `Range` parameters use anchor `min`, the config step, and the range
      `[min, max]`.
    - `length_um` uses anchor 0, step `cfg.length_step_um`, and the range
      `[step, inf)`.
    - `max_tran_ns` uses anchor 0, step `cfg.max_tran_step_ns`, and the range
      `[step, inf)`.
    - Fixed numeric values snap to the same grids.
  - **Axis defaults.** A `Range` parameter with no `from` or `to` covers its
    whole config range. `length_um` and `max_tran_ns` need `from` and `to`,
    and are refused without them. A `from` above `to` is refused.
  - **Full categorical lists.**
    - `vth`: `catalog.vths()`.
    - `family`: the sorted union of the families across vths.
    - `drive`: the sorted union of the drives.
    - `layer`: `stack.names()`.
    - `ground_plane`: `("FOX", *names)`.
    - `over_layer`: `(*names, "none")`.
    - `via_cuts`: `cfg.via_cut_choices`.
    - `end_load`: `(False, True)`.
    - A listed value outside its full list is refused, naming the value.
  - **Budget.**
    - `curves_budget` is the product of the group-by value counts, leaving
      out `max_tran_ns`.
    - A numeric x range gets
      `n_x = min(grid size, max_points // curves_budget)`, and its indices
      are `grid.spaced(i0, i1, n_x)`.
    - x = `max_tran_ns` takes every grid value in its range, for free.
    - An explicit x list, or a categorical x, is honoured in full, and is
      refused when `curves_budget * len(x) > max_points`.
    - Messages:
      - `f"{curves} curves exceed max_points = {max_points}: raise the budget or group by fewer values"`
      - `f"max_points = {max_points} leaves {n_x} x value(s) for each of {curves} curves; at least 2 are needed: raise the budget or group by fewer values"`
      - `f"{curves} curves x {len(x)} x values = {curves * len(x)} routes exceed max_points = {max_points}: raise the budget or group by fewer values"`
        (an explicit or categorical x)
    - Plotted curves (`max_tran_ns` included) above `MAX_CURVES` are
      refused, naming 32.
  - **Plane and over rules** apply when `layer` is x or a group-by. Sweeping
    `ground_plane` or `over_layer` at the same time is refused.
    - plane `one_below`: the layer just below, or `FOX` for the bottom layer.
    - plane `fox`: `FOX`.
    - plane `<layer>`: that layer where it lies below the route layer,
      otherwise `one_below`.
    - over `top`: `resolve_over(stack, layer, "top")`.
    - over `none`: `none`.
    - over `one_above`: the layer just above, or `none` for the top layer.
    - over `<layer>`: that layer where it lies above the route layer,
      otherwise `top`.
    - An unknown rule name is refused under `sweep.plane` or `sweep.over`.
  - **Via cuts.** `needed = stack.layer(layer).min_cuts(width_factor * min_width_um)`.
    When the fixed `via_cuts` is below it, use the smallest choice at or above
    `needed`. When there is none, skip the point. Apply this rule only when
    the layer is a known one; `validate_route` then reports an unknown layer.
  - **Skips.** Each skip reason is `f"{curve_label(curve)} | {x_param}={x}: {reason}"`.
    - A missing `(vth, family, drive)` gives `no such cell`.
    - Any other `RouteError` from `validate_route` gives its message.
    - A limit outside `tran_bounds_ns` of the route's cell is dropped from
      that route, with the reason
      `f"max_tran_ns={v:g} outside the {lo:g}..{hi:g} ns span of {cell.name}"`.
    - A route with no limits left is skipped.
    - When every point is skipped, the plan is refused as
      `f"no valid points: {first reason}"`.

- [ ] **Step 1: Write the failing tests**

```python
# tests/test_sweep_plan.py
from dataclasses import replace

import pytest

from longhaul.catalog import Catalog
from longhaul.errors import PlanError
from longhaul.grid import value_at
from longhaul.sweep import curve_label, plan_sweep
from longhaul.sweep_spec import parse_sweep


def plan(pdk, catalog=None, **sweep):
    return plan_sweep(parse_sweep({"sweep": sweep}), pdk.cfg, catalog or pdk.catalog,
                      pdk.stack, pdk.th)


LENGTH = {"param": "length_um", "from": 1000.0, "to": 20000.0}
SIX_CURVES = [{"param": "drive", "values": [1, 4, 16]},
              {"param": "layer", "values": ["Metal3", "TopMetal1"]}]


def test_the_budget_is_split_across_curves_with_endpoints_kept(pdk):
    p = plan(pdk, x=LENGTH, group_by=SIX_CURVES, max_points=200)
    assert len(p.x_values) == 33 and (p.x_values[0], p.x_values[-1]) == (1000.0, 20000.0)
    assert all(x % 100.0 == 0 for x in p.x_values)
    assert len(p.routes) == 198 and len(p.curves) == 6
    assert curve_label(p.routes[0].points[0].curve) == "drive=1, layer=Metal3"
    assert [r.route.length_um for r in p.routes[:33]] == list(p.x_values)


def test_a_short_grid_is_not_padded(pdk):
    p = plan(pdk, x={"param": "width_factor", "from": 1.0, "to": 2.0})
    assert p.x_values == (1.0, 1.5, 2.0)


def test_values_snap_to_the_grid_and_dedupe(pdk):
    p = plan(pdk, x={"param": "cap_multiplier", "values": [1.10, 1.12, 1.3]},
             fixed={"length_um": 1012.0})
    assert p.x_values == (1.1, 1.3)
    assert p.routes[0].route.length_um == 1000.0


def test_sweep_values_are_the_slider_grid(pdk):
    p = plan(pdk, x={"param": "cap_multiplier"})
    assert p.x_values == tuple(value_at(1.0, 0.05, k) for k in range(21))


@pytest.mark.parametrize("sweep, match", [
    ({"x": LENGTH, "group_by": [{"param": "drive"}, {"param": "layer"}], "max_points": 20},
     r"25 curves exceed max_points = 20"),
    ({"x": {"param": "length_um", "from": 1000.0, "to": 2000.0},
      "group_by": [{"param": "drive"}], "max_points": 9}, r"at least 2"),
    ({"x": {"param": "layer"}, "group_by": [{"param": "drive"}], "max_points": 20},
     r"max_points = 20"),
    ({"x": {"param": "layer"}, "group_by": [{"param": "ground_plane"}]}, r"ground_plane"),
    ({"x": {"param": "drive"}, "group_by": [{"param": "layer"}, {"param": "vth"},
      {"param": "max_tran_ns", "values": [0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8]}],
      "max_points": 10000}, r"32"),
    ({"x": {"param": "length_um"}}, r"sweep\.x.*from and to"),
    ({"x": {"param": "length_um", "from": 2000.0, "to": 1000.0}}, r"sweep\.x"),
    ({"x": {"param": "layer", "values": ["Metal9"]}}, r"Metal9"),
    ({"x": {"param": "layer"}, "plane": "Metal9"}, r"sweep\.plane"),
    ({"x": {"param": "drive"}, "fixed": {"layer": "Metal9"}}, r"no valid points.*Metal9"),
])
def test_refusals(pdk, sweep, match):
    with pytest.raises(PlanError, match=match):
        plan(pdk, **sweep)


def test_max_tran_costs_nothing(pdk):
    p = plan(pdk, x=LENGTH, max_points=10,
             group_by=[{"param": "max_tran_ns", "values": [1.0, 0.3, 0.5]}])
    assert len(p.routes) == 10 and p.point_count == 30 and len(p.curves) == 3
    assert [pt.max_tran_ns for pt in p.routes[0].points] == [0.3, 0.5, 1.0]


def test_max_tran_on_x_plots_every_grid_value(pdk):
    p = plan(pdk, x={"param": "max_tran_ns", "from": 0.1, "to": 1.0},
             group_by=[{"param": "drive", "values": [1, 4]}])
    assert len(p.routes) == 2 and len(p.x_values) == 19
    assert [pt.x for pt in p.routes[0].points] == list(p.x_values)


def test_limits_outside_a_cells_span_are_skipped_and_listed(pdk):
    p = plan(pdk, x={"param": "drive", "values": [1, 4]},
             group_by=[{"param": "max_tran_ns", "values": [0.5, 3.0]}])
    assert all([pt.max_tran_ns for pt in r.points] == [0.5] for r in p.routes)
    assert len(p.skipped) == 2 and all("3" in s and "2.5" in s for s in p.skipped)


def test_missing_cells_are_skipped_and_listed(pdk):
    cells = {k: v for k, v in pdk.catalog.cells.items() if k != ("std", "inv", 16)}
    p = plan(pdk, catalog=Catalog(cells), x={"param": "drive", "values": [4, 16]},
             group_by=[{"param": "family", "values": ["buf", "inv"]}])
    assert len(p.routes) == 3
    assert len(p.skipped) == 1 and "family=inv" in p.skipped[0] and "no such cell" in p.skipped[0]


def test_plane_and_over_rules_follow_the_layer(pdk):
    p = plan(pdk, x={"param": "layer"})
    assert [(r.route.layer, r.route.ground_plane, r.route.over_layer) for r in p.routes] == [
        ("Metal1", "FOX", "TopMetal1"), ("Metal2", "Metal1", "TopMetal1"),
        ("Metal3", "Metal2", "TopMetal1"), ("Metal4", "Metal3", "TopMetal1"),
        ("TopMetal1", "Metal4", "none")]
    p = plan(pdk, x={"param": "layer"}, plane="Metal2", over="one_above")
    assert [(r.route.ground_plane, r.route.over_layer) for r in p.routes] == [
        ("FOX", "Metal2"), ("Metal1", "Metal3"), ("Metal2", "Metal4"),
        ("Metal2", "TopMetal1"), ("Metal2", "none")]


def test_wide_wires_take_the_smallest_feasible_via_cut_count(pdk):
    p = plan(pdk, x={"param": "width_factor"}, fixed={"layer": "Metal4", "via_cuts": 1})
    by_width = {r.route.width_factor: r.route.via_cuts for r in p.routes}
    assert by_width[1.0] == 1 and by_width[10.0] == 2
```

- [ ] **Step 2: Run the tests to confirm they fail**

Run: `uv run pytest tests/test_sweep_plan.py -q`

Expected: FAIL on an ImportError.

- [ ] **Step 3: Implement** `plan_sweep` and its types in `sweep.py` to the
  rules above. The fixed values start from
  `default_route(cfg, catalog, stack)`, with `[sweep.fixed]` applied on top,
  and `max_tran_ns` from `cfg.default_max_tran_ns` when it is not given.

- [ ] **Step 4: Run the tests to confirm they pass**

Run: `uv run pytest tests/test_sweep_plan.py -q`

Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/longhaul/sweep.py tests/test_sweep_plan.py
git commit -m "Plan sweeps on the slider grids, within the point budget"
```

---

### Task 5: Running a sweep, the preview, and `sweep_id`

**Files:**
- Modify:
  - `src/longhaul/sweep.py`;
  - `src/longhaul/solve.py`: add a `sweep_id` parameter and field, and put
    it in the JSON.
- Test: `tests/test_sweep_run.py` (new), `tests/test_solve.py`,
  `tests/helpers.py`

**Interfaces:**
- Consumes: `SweepPlan`, `PlannedRoute` and `Point` (Task 4), `run_settings`
  (cache), and `solve`.
- Produces:
  - `solve(tech, route, max_tran_ns, cancel=None, progress=None, simulate_fn=simulate, sweep_id: str | None = None) -> SolveResult`.
    `SolveResult` gains `sweep_id: str | None = None`, and `to_json()` carries
    `"sweep_id"`.
  - `@dataclass(frozen=True) class PointResult`:
    - `route: RouteInputs`, `point: Point`;
    - `result: SolveResult | None`, which is None when solve raised;
    - `error: str | None = None`;
    - the property `status -> str`: `"failed"` when `result is None`,
      otherwise `result.status`.
  - `run_sweep(tech, plan, sweep_id: str, cancel: CancelToken | None = None, progress: Callable[[str], None] | None = None, solve_fn=solve) -> Iterator[PointResult]`.
    - It checks `cancel` before each solve.
    - A solve that raises `ConfigError`, `RouteError` or `SimulationFailed`
      yields a failed point, and the run goes on.
    - A result with status `cancelled` is yielded, and then the run stops.
  - `FALLBACK_SECONDS = 2.0`
  - `@dataclass(frozen=True) class PlanPreview`:
    - `x_count: int`, `curves: int`, `routes: int`, `points: int`;
    - `cached: int`, `seconds: float`;
    - `skipped: tuple[str, ...]`.
  - `preview(tech, plan) -> PlanPreview`.
    - It reads `tech.cache_dir / "solves.jsonl"` once, and applies decision 6
      for `cached`.
    - Each uncached route costs the median `seconds` of records with the
      same `family`, `drive` and `layer` and `simulated > 0`. Failing that, it
      costs the median over every such record, and failing that,
      `FALLBACK_SECONDS`.
  - `format_duration(seconds: float) -> str`:
    - `"45 s"` below 60 s;
    - `"6.6 min"` below 3600 s;
    - `"2.3 h"` from there up.
  - `describe(plan, pv: PlanPreview) -> list[str]`: the preview lines the CLI
    prints and the GUI shows.
    - First line: `f"x: {plan.x_param}, {pv.x_count} values · {pv.curves} curves · {pv.routes} routes ({pv.points} points) · {pv.cached} cached · about {format_duration(pv.seconds)}"`.
    - Second line: `"x values: "` and the values joined with `", "` (floats
      with `:g`). Above 12 values, show the first 5, then `…`, then the last 5.
    - Then one line per skipped point.
  - `tests/helpers.canned_result(route, max_tran_ns, status="met", n_stages=3, polarity_fix=None, sweep_id=None, seconds=1.0, simulated=1, probe_keys=()) -> SolveResult`.
    - A met result has a probe whose delays scale with `route.length_um`
      (`delay_rise_s = route.length_um * 1.4e-12`, and fall 1.2 times that)
      and `facts=None`.
    - A cannot_meet result has `best_n = 8`.
    - A failed result has `error = "boom"`.

- [ ] **Step 1: Write the failing tests**

```python
# tests/test_solve.py
def test_a_sweep_solve_records_its_sweep_id(pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)
    result = solve(tech, route(pdk), 0.5, simulate_fn=fake_sim, sweep_id="s1")
    assert result.sweep_id == "s1"
    last = json.loads((tmp_path / "solves.jsonl").read_text().splitlines()[-1])
    assert last["sweep_id"] == "s1"
    solve(tech, route(pdk), 0.5, simulate_fn=fake_sim)
    assert json.loads((tmp_path / "solves.jsonl").read_text().splitlines()[-1])["sweep_id"] is None


# tests/test_sweep_run.py
def small_plan(pdk):  # 2 curves x 3 lengths, two limits each
    return plan_sweep(parse_sweep({"sweep": {
        "x": {"param": "length_um", "from": 1000.0, "to": 3000.0}, "max_points": 6,
        "group_by": [{"param": "drive", "values": [1, 4]},
                     {"param": "max_tran_ns", "values": [0.5, 0.3]}]}}),
        pdk.cfg, pdk.catalog, pdk.stack, pdk.th)


def test_routes_run_in_plan_order_tightest_limit_first(pdk, tmp_path):
    plan, calls = small_plan(pdk), []
    def fake(tech, route, max_tran_ns, cancel=None, progress=None, sweep_id=None):
        calls.append((route, max_tran_ns, sweep_id))
        return canned_result(route, max_tran_ns, sweep_id=sweep_id)
    got = list(run_sweep(fake_tech(pdk, tmp_path), plan, "s1", solve_fn=fake))
    assert [(c[0], c[1]) for c in calls] == [
        (r.route, p.max_tran_ns) for r in plan.routes for p in r.points]
    assert calls[0][1] == 0.3 and calls[1][1] == 0.5
    assert {c[2] for c in calls} == {"s1"} and len(got) == plan.point_count == 12


def test_cancel_stops_before_the_next_solve(pdk, tmp_path):
    token, calls = CancelToken(), []
    def fake(tech, route, max_tran_ns, cancel=None, progress=None, sweep_id=None):
        calls.append(route)
        if len(calls) == 2:
            token.cancel()
        return canned_result(route, max_tran_ns)
    got = list(run_sweep(fake_tech(pdk, tmp_path), small_plan(pdk), "s", cancel=token,
                         solve_fn=fake))
    assert len(got) == 2 and len(calls) == 2


def test_a_cancelled_result_is_kept_and_ends_the_run(pdk, tmp_path):
    def fake(tech, route, max_tran_ns, cancel=None, progress=None, sweep_id=None):
        return canned_result(route, max_tran_ns, status="cancelled")
    got = list(run_sweep(fake_tech(pdk, tmp_path), small_plan(pdk), "s", solve_fn=fake))
    assert [g.status for g in got] == ["cancelled"]


def test_a_raising_solve_is_a_failed_point_and_the_run_goes_on(pdk, tmp_path):
    def fake(tech, route, max_tran_ns, cancel=None, progress=None, sweep_id=None):
        if route.drive == 1:
            raise RouteError("drive: nope")
        return canned_result(route, max_tran_ns)
    got = list(run_sweep(fake_tech(pdk, tmp_path), small_plan(pdk), "s", solve_fn=fake))
    assert [g.status for g in got] == ["failed"] * 6 + ["met"] * 6
    assert got[0].error == "drive: nope"
```

Preview tests (`tests/test_sweep_run.py`) on `fake_tech(pdk, tmp_path)`. Each
writes `solves.jsonl` records from `canned_result(...).to_json()` with
`settings` set to `run_settings(tech)`, and creates
`tmp_path / "probes" / <key>` directories as the test needs:

- `test_a_route_with_a_recorded_solve_and_its_probes_is_cached`: a record of
  plan route 0 at limit 0.3, whose `probe_keys` name an existing directory,
  gives `cached == 1`.
- `test_a_missing_probe_directory_is_not_cached`: gives `cached == 0`.
- `test_a_record_at_a_looser_limit_is_not_cached`: a record at 1.0 against a
  plan whose tightest limit is 0.3 gives `cached == 0`.
- `test_the_estimate_is_the_median_of_similar_solves`: two records for drive 1,
  `Metal4` and buf, with `seconds` 4.0 and 6.0 and `simulated = 1`. Assert
  `pv.seconds == 6 * 5.0`, because all six routes are uncached and the four
  drive-4 routes fall back to the overall median.
- `test_with_no_history_each_route_costs_two_seconds`: `seconds == 12.0`.
- `test_format_duration`: `(45, "45 s")`, `(396, "6.6 min")` and
  `(8280, "2.3 h")`.

- [ ] **Step 2: Run the tests to confirm they fail**

Run: `uv run pytest tests/test_sweep_run.py tests/test_solve.py -q`

Expected: FAIL on an ImportError, and on the unexpected `sweep_id` keyword.

- [ ] **Step 3: Implement** the interfaces above.

- [ ] **Step 4: Run the tests to confirm they pass**

Run: `uv run pytest tests/test_sweep_run.py tests/test_solve.py -q`

Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/longhaul/sweep.py src/longhaul/solve.py tests/test_sweep_run.py tests/test_solve.py tests/helpers.py
git commit -m "Run sweeps through solve, tag records with sweep_id, preview the cost"
```

---

### Task 6: The run directory, `sweep.toml` and `points.csv`

**Files:**
- Create: `src/longhaul/sweep_io.py`
- Test: `tests/test_sweep_io.py` (new)

**Interfaces:**
- Consumes:
  - `dump_sweep`, `Provenance` and `load_sweep` (Task 3);
  - `SweepPlan`, `PointResult` and `curve_label` (Tasks 4 and 5);
  - `run_settings`.
- Produces:
  - `safe_name(name: str) -> str`.
    - Each run of characters outside `[A-Za-z0-9._-]` becomes one `-`.
    - Leading and trailing `-` and `.` are stripped.
    - An empty result becomes `"sweep"`.
  - `new_sweep_dir(root: Path, name: str, now: datetime | None = None) -> Path`
    creates `root / f"{now:%Y%m%d-%H%M%S}-{safe_name(name)}"`. When that
    exists, it adds `-2`, `-3`, and so on. The run's `sweep_id` is
    `path.name`.
  - `settings_digests(settings: dict) -> dict[str, str]`: for every top-level
    key except `"config"`, the first 16 hex digits of the sha256 of
    `json.dumps(value, sort_keys=True)`.
  - `changed_settings(recorded, current) -> list[str]`: the sorted keys that
    differ, were added, or were removed.
  - `replay_changes(spec, tech) -> list[str]`:
    - `[]` when `spec.provenance` is None;
    - otherwise `changed_settings(spec.provenance.settings, settings_digests(run_settings(tech)))`.
  - `write_sweep_toml(directory, plan, tech, sweep_id) -> Path` writes
    `directory / "sweep.toml"`: `dump_sweep` of the spec, with
    `Provenance(config=str(Path(tech.cfg.path).resolve()), version=longhaul.__version__, sweep_id=..., settings=settings_digests(run_settings(tech)), x_values=plan.x_values, curves=tuple(map(curve_label, plan.curves)), skipped=plan.skipped)`.
  - `CSV_COLUMNS`, in this order:
    - `("sweep_id", "curve", "x")`;
    - the `RouteInputs` field names;
    - `("max_tran_ns", "status")`;
    - `outputs.names()`;
    - `("best_n", "best_worst_tran_s", "simulated", "cached", "seconds", "error", "probe_keys")`.
  - `class PointsCsv`, a context manager:
    - `PointsCsv(path)` writes the header;
    - `.write(point: PointResult, sweep_id: str)` writes one row and
      flushes, so partial results survive Ctrl-C;
    - None is written as `""`, bools as `true` and `false`, and
      `probe_keys` as the keys joined with `;`.

- [ ] **Step 1: Write the failing tests**

```python
# tests/test_sweep_io.py
@pytest.mark.parametrize("name, safe", [
    ("drive vs length/new", "drive-vs-length-new"), ("../../etc", "etc"), ("", "sweep"),
    ("ok_name-1.2", "ok_name-1.2"), ("  ..  ", "sweep"),
])
def test_safe_name(name, safe):
    assert safe_name(name) == safe


def test_new_sweep_dirs_never_collide(tmp_path):
    now = datetime(2026, 12, 5, 12, 0, 0)
    a = new_sweep_dir(tmp_path, "x y", now)
    b = new_sweep_dir(tmp_path, "x y", now)
    assert (a.name, b.name) == ("20261205-120000-x-y", "20261205-120000-x-y-2")
    assert a.is_dir() and b.is_dir() and a.parent == tmp_path


def test_points_csv_schema_and_rows(pdk, tmp_path):
    # Three points: met, cannot_meet, failed (result=None, error="boom").
    path = tmp_path / "points.csv"
    with PointsCsv(path) as out:
        for pr in three_points(pdk):
            out.write(pr, "s1")
    rows = list(csv.DictReader(path.open()))
    assert tuple(rows[0]) == CSV_COLUMNS
    assert [r["status"] for r in rows] == ["met", "cannot_meet", "failed"]
    assert rows[0]["delay_worst_s"] != "" and rows[1]["delay_worst_s"] == ""
    assert rows[1]["best_n"] == "8" and rows[2]["error"] == "boom"
    assert rows[0]["end_load"] in ("true", "false") and rows[0]["sweep_id"] == "s1"


def test_sweep_toml_records_provenance_and_round_trips(pdk, tmp_path):
    tech = fake_tech(pdk, tmp_path)
    plan = small_plan(pdk)  # as in test_sweep_run.py: move it to helpers.py
    path = write_sweep_toml(tmp_path, plan, tech, "s1")
    spec = load_sweep(path)
    assert spec.provenance.sweep_id == "s1" and spec.provenance.x_values == plan.x_values
    assert replay_changes(spec, tech) == []
    tech.ngspice_id = "ngspice-other"
    assert replay_changes(spec, tech) == ["ngspice_id"]


def test_changed_settings_names_added_and_removed_keys():
    assert changed_settings({"a": "1", "b": "2"}, {"a": "1", "b": "3", "c": "4"}) == ["b", "c"]
    assert changed_settings({"a": "1"}, {}) == ["a"]
```

Move `small_plan` from `test_sweep_run.py` into `tests/helpers.py` (as
`small_plan(pdk)`), and add `three_points(pdk)` there too, built from
`canned_result`.

- [ ] **Step 2: Run the tests to confirm they fail**

Run: `uv run pytest tests/test_sweep_io.py -q`

Expected: FAIL on an ImportError.

- [ ] **Step 3: Implement** `sweep_io.py` to the interfaces above.

- [ ] **Step 4: Run the tests to confirm they pass**

Run: `uv run pytest tests/test_sweep_io.py tests/test_sweep_run.py -q`

Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/longhaul/sweep_io.py tests/test_sweep_io.py tests/test_sweep_run.py tests/helpers.py
git commit -m "Write sweep runs: safe run directories, provenance, streamed points.csv"
```

---

### Task 7: Drawing the plots

**Files:**
- Create: `src/longhaul/sweep_plot.py`
- Modify:
  - `src/longhaul/outputs.py` (`si_prefix`);
  - `pyproject.toml` and `uv.lock`, through `uv add plotly`.
- Test: `tests/test_sweep_plot.py` (new), `tests/test_outputs.py`

**Interfaces:**
- Consumes: `SweepPlan`, `PointResult`, `curve_label` and `MAX_CURVES`, plus
  the registry (`outputs.by_name`).
- Produces:
  - `outputs.si_prefix(value: float, unit: str) -> tuple[float, str]`: the
    factor to multiply by, and the prefixed unit. It uses `format_si`'s
    prefix choice and its bump at 1000.
    - `(7.31e-9, "s")` gives `(1e9, "ns")`.
    - `(999.6e-12, "s")` gives `(1e9, "ns")`.
    - `(3e-12, "W/GHz")` gives `(1e12, "pW/GHz")`.
    - An unknown unit `"x"` gives `(1.0, "x")`.
    - A value of 0 gives `(1.0, unit)`.
    - The factor is `10.0 ** (-3 * index)`.
  - Palette, the reference palette from the dataviz skill, in this order:
    - `PALETTE_LIGHT = ("#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17", "#6a4ce2", "#ec4647")`
    - `PALETTE_DARK = ("#338ced", "#e76624", "#00a888", "#d28e05", "#e24d8b", "#0aac23", "#9887ef", "#eb6263")`
    - `DASHES = ("-", "--", ":", "-.")`
    - `FAILED_COLOR = "#dc3c3d"`
    - `SURFACE = {False: "#ffffff", True: "#191919"}`, `INK = {False: "#666666", True: "#9c9c9c"}`
    - `GRID = {False: "#e7e7e7", True: "#303030"}`
  - `curve_style(index: int, dark: bool = False) -> tuple[str, str]`:
    `(palette[index % 8], DASHES[index // 8])`.
  - `x_position(plan, x) -> float`:
    - a numeric x returns its value, divided by 1000 for `length_um`, so the
      axis is in mm;
    - a categorical x returns its index in `plan.x_values`.
  - `x_axis_label(param: str) -> str`:
    - `"Length (mm)"` for `length_um`;
    - `"Max transition (ns)"` for `max_tran_ns`;
    - `"Supply R (ohm)"` for `supply_pin_ohms`;
    - otherwise `param.replace("_", " ").capitalize()`, for example
      `"Width factor"`.
  - `draw(ax, plan, points: Sequence[PointResult], name: str, dark: bool = False) -> None`.
    - Artists carry `gid` values for the tests:
      - `"curve:{i}"`, the line;
      - `"met:{fix}"`, where fix is `none`, `even` or `restorer`;
      - `"cannot_meet"` and `"failed"`.
    - The line is 1.5 pt wide. Non-met points are NaN, so the line has a gap
      there. `n_stages` uses `drawstyle="steps-mid"`.
    - Met markers are filled, 6 pt, with a 1.5 pt ring in the surface colour.
      The marker shape is `"o"` for no fix, `"s"` for `even` and `"^"` for
      `restorer`.
    - Cannot-meet and failed points sit at y = 0 of the axes, through
      `matplotlib.transforms.blended_transform_factory(ax.transData, ax.transAxes)`,
      with `clip_on=False`.
      - Cannot meet is a hollow `"o"` in the curve colour.
      - Failed is an `"x"` in `FAILED_COLOR`.
    - Cancelled points are not drawn.
    - When there are no met values, it writes `"no data"` at the centre of
      the axes.
    - The y axis is scaled by `outputs.si_prefix` over the plot's largest
      absolute value, or by the entry's `display` tuple. The y label is the
      unit, the title is the output's label, and only y gridlines are drawn,
      in `GRID`.
    - A categorical x gets ticks at `range(len(plan.x_values))`, labelled
      with `str(v)`.
  - `legend_handles(plan, points, dark=False) -> tuple[list, list[str]]`.
    - One `Line2D` per curve, in plan order, labelled with `curve_label`.
    - Marker-only keys follow, only for kinds that occur: `"cannot meet"`,
      `"failed"`, `"even fix"` and `"restorer fix"`.
  - `write_pngs(directory, plan, points, names) -> list[Path]`.
    - Per name: `Figure(figsize=(6.4, 4.0), dpi=120, layout="constrained")`
      with a `FigureCanvasAgg`. Never use pyplot, so the global backend stays
      untouched.
    - `draw` the output, add
      `fig.legend(*legend_handles(...), loc="outside right upper")`, and save
      as `directory / f"{name}.png"`.
  - `write_html(path, plan, points, names) -> Path`.
    - `plotly.subplots.make_subplots(rows=ceil(n/3), cols=min(3, n), subplot_titles=labels)`.
    - Per curve and output, one `go.Scatter(mode="lines+markers", name=label, legendgroup=label, showlegend=<first output only>, connectgaps=False)`.
      The line dash maps `- -- : -.` to `solid dash dot dashdot`, and the
      hover text names each point's status.
    - Failed points: `go.Scatter(mode="markers", marker_symbol="x", marker_color=FAILED_COLOR)`,
      at the smallest met value in that plot (or 0), with the error in the
      hover text, in legend group `"failed"`.
    - Write with `fig.write_html(path, include_plotlyjs=True, full_html=True)`.
    - The HTML drops the hollow bottom markers and the polarity shapes (§7).

- [ ] **Step 1: Write the failing tests**

```python
# tests/test_sweep_plot.py
def fig_ax():
    fig = Figure()
    FigureCanvasAgg(fig)
    return fig, fig.add_subplot()


def by_gid(ax, gid):
    return [a for a in ax.get_children() if a.get_gid() == gid]


def test_cannot_meet_leaves_a_gap_and_a_hollow_marker(pdk):
    plan, points = line_plan(pdk, ["met", "cannot_meet", "met"])  # 1 curve, 3 lengths
    _, ax = fig_ax()
    draw(ax, plan, points, "delay_worst_s")
    ys = by_gid(ax, "curve:0")[0].get_ydata()
    assert math.isnan(ys[1]) and not math.isnan(ys[0]) and not math.isnan(ys[2])
    assert by_gid(ax, "cannot_meet")[0].get_markerfacecolor() == "none"


def test_failed_points_are_a_red_cross_and_cancelled_are_not_drawn(pdk):
    plan, points = line_plan(pdk, ["met", "failed", "cancelled"])
    _, ax = fig_ax()
    draw(ax, plan, points, "delay_worst_s")
    failed = by_gid(ax, "failed")[0]
    assert failed.get_marker() == "x" and failed.get_color() == FAILED_COLOR
    assert len(by_gid(ax, "cannot_meet")) == 0
    assert len(by_gid(ax, "curve:0")[0].get_xdata()) == 2  # the cancelled point is gone


def test_the_polarity_fix_sets_the_marker_shape(pdk):
    plan, points = line_plan(pdk, ["met", "met", "met"], fixes=[None, "even", "restorer"])
    _, ax = fig_ax()
    draw(ax, plan, points, "delay_worst_s")
    assert [by_gid(ax, f"met:{f}")[0].get_marker() for f in ("none", "even", "restorer")] == [
        "o", "s", "^"]


def test_stages_draw_as_steps(pdk):
    plan, points = line_plan(pdk, ["met"] * 3)
    _, ax = fig_ax()
    draw(ax, plan, points, "n_stages")
    assert by_gid(ax, "curve:0")[0].get_drawstyle() == "steps-mid"


@pytest.mark.parametrize("statuses", [["cannot_meet"] * 3, ["failed", "cancelled", "failed"]])
def test_an_output_with_no_values_says_no_data(pdk, statuses):
    plan, points = line_plan(pdk, statuses)
    _, ax = fig_ax()
    draw(ax, plan, points, "energy_cycle_j")
    assert any(t.get_text() == "no data" for t in ax.texts)


def test_legend_has_a_curve_entry_each_and_status_keys_only_when_present(pdk):
    plan, points = line_plan(pdk, ["met", "met", "met"])
    _, labels = legend_handles(plan, points)
    assert labels == ["all points"]
    plan, points = line_plan(pdk, ["met", "cannot_meet", "failed"])
    assert legend_handles(plan, points)[1] == ["all points", "cannot meet", "failed"]


def test_curve_styles_go_round_the_palette_then_change_the_dash():
    assert curve_style(0) == (PALETTE_LIGHT[0], "-")
    assert curve_style(8) == (PALETTE_LIGHT[0], "--")
    assert curve_style(9, dark=True) == (PALETTE_DARK[1], "--")


def test_lengths_plot_in_mm(pdk):
    plan, _ = line_plan(pdk, ["met"] * 3)
    assert x_position(plan, 5000.0) == 5.0 and x_axis_label("length_um") == "Length (mm)"


def test_write_pngs_writes_one_png_per_output(pdk, tmp_path):
    plan, points = line_plan(pdk, ["met", "cannot_meet", "failed"])
    paths = write_pngs(tmp_path, plan, points, ["delay_worst_s", "n_stages", "energy_cycle_j"])
    assert [p.name for p in paths] == ["delay_worst_s.png", "n_stages.png", "energy_cycle_j.png"]
    assert all(p.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n" for p in paths)


def test_write_html_has_every_plot_and_curve(pdk, tmp_path):
    plan, points = two_curve_plan(pdk)  # drive=1 and drive=4
    text = write_html(tmp_path / "index.html", plan, points, ["delay_worst_s", "n_stages"]).read_text()
    for label in ("Worst delay", "Stages", "drive=1", "drive=4", "legendgroup"):
        assert label in text


# tests/test_outputs.py
@pytest.mark.parametrize("value, unit, expected", [
    (7.31e-9, "s", (1e9, "ns")), (999.6e-12, "s", (1e9, "ns")),
    (3e-12, "W/GHz", (1e12, "pW/GHz")), (5.0, "x", (1.0, "x")), (0.0, "J", (1.0, "J")),
])
def test_si_prefix(value, unit, expected):
    assert si_prefix(value, unit) == expected
```

`line_plan(pdk, statuses, fixes=None)` and `two_curve_plan(pdk)` go into
`tests/helpers.py`:

- they plan `x = length_um` from 1000 to 3000, with `max_points = 3` (and one
  `drive` group-by for `two_curve_plan`);
- they build PointResults from `canned_result`, with `result=None` and
  `error="boom"` for `"failed"`.

- [ ] **Step 2: Run the tests to confirm they fail**

Run: `uv add plotly && uv run pytest tests/test_sweep_plot.py tests/test_outputs.py -q`

Expected: FAIL on an ImportError (`sweep_plot`, `si_prefix`).

- [ ] **Step 3: Implement** `si_prefix` and `sweep_plot.py` to the interfaces
  above.

- [ ] **Step 4: Run the tests to confirm they pass**

Run: `uv run pytest tests/test_sweep_plot.py tests/test_outputs.py -q`

Expected: PASS.

- [ ] **Step 5: Render the PNGs, look at them, and fix any overlap**

Write the PNGs for `two_curve_plan`, with all three statuses and both polarity
fixes, to the scratchpad. Open each with the Read tool. Check for label
collisions, a legend clipped at the edge, ticks that are not readable, and
markers hidden under lines.

- [ ] **Step 6: Commit**

```bash
git add src/longhaul/sweep_plot.py src/longhaul/outputs.py tests/test_sweep_plot.py tests/test_outputs.py tests/helpers.py pyproject.toml uv.lock
git commit -m "Draw sweep plots: one per output, status markers, PNG and HTML export"
```

---

### Task 8: `longhaul sweep`

**Files:**
- Modify: `src/longhaul/cli.py` and `README.md` (a new "Sweeps" section)
- Test: `tests/test_cli.py`

**Interfaces:**
- Consumes:
  - `load_sweep` and `PlanError` (Task 3);
  - `plan_sweep`, `preview`, `describe`, `run_sweep` and `PointResult`
    (Tasks 4 and 5);
  - `new_sweep_dir`, `write_sweep_toml`, `PointsCsv` and `replay_changes`
    (Task 6);
  - `write_pngs` and `write_html` (Task 7).
- Produces:
  - `longhaul sweep --config X.toml --sweep S.toml [--max-points N] [--out DIR] [--html] [--strict]`.
  - `_sweep(args) -> int`. Its order:
    1. `load_sweep`, before `load_tech`, so a bad sweep file needs no tools.
    2. `load_tech`.
    3. The replay check: print
       `warning: settings changed since this sweep was recorded: a, b` to
       stderr. With `--strict`, exit 2.
    4. `--max-points` overrides `spec.max_points`, then `plan_sweep`.
    5. Print `describe` and `skipped:` lines.
    6. Make the run directory:
       - with `--out`, the directory is created if missing, and refused with
         exit 2 when it already holds `points.csv`;
       - without it, `new_sweep_dir(tech.cache_dir / "sweeps", spec.name)`;
       - either way, `sweep_id = directory.name`.
    7. `write_sweep_toml`.
    8. Run `run_sweep` in a worker thread, as `_run_solve` does, with
       `solve_fn=solve` read from the module global at call time, so tests
       can monkeypatch `longhaul.cli.solve`. Each point is written to the CSV
       and printed as
       `f"[{k}/{M}] {curve_label} | {x_param}={x} | max_tran {v:g} ns: {outcome}"`.
       - `outcome` is `met, N=12, worst delay 7.31 ns`, plus ` (cached)` when
         `result.simulated == 0`;
       - or `cannot meet, best N=8`;
       - or `failed: <error>`;
       - or `cancelled`.
    9. Ctrl-C cancels the token and waits. Then, always, write the PNGs for
       `spec.outputs`, and `index.html` with `--html`.
    10. Print the summary:
        - `points: met A, cannot meet B, failed C, cancelled D`;
        - `cancelled after k of M points` when cancelled;
        - `wrote <dir>`.
  - Exit codes as in the global constraints. `PlanError`, `ConfigError` and
    `RouteError` give 2.

- [ ] **Step 1: Write the failing tests**

```python
# tests/test_cli.py
SWEEP = '''
[sweep]
name = "t"
max_points = 3
x = { param = "length_um", from = 1000.0, to = 3000.0 }
outputs = ["delay_worst_s", "n_stages"]
'''


@pytest.fixture
def fake_cli(pdk, tmp_path, monkeypatch):
    tech = fake_tech(pdk, tmp_path / "cache")
    monkeypatch.setattr("longhaul.cli.load_tech", lambda *a, **k: tech)
    calls = []

    def fake(tech, route, max_tran_ns, cancel=None, progress=None, sweep_id=None):
        calls.append(route)
        return canned_result(route, max_tran_ns, sweep_id=sweep_id)
    monkeypatch.setattr("longhaul.cli.solve", fake)
    sweep = tmp_path / "s.toml"
    sweep.write_text(SWEEP)
    return SimpleNamespace(tech=tech, calls=calls, sweep=sweep, out=tmp_path / "out")


def test_a_bad_sweep_file_exits_2_without_loading_the_tech(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr("longhaul.cli.load_tech", lambda *a, **k: pytest.fail("loaded"))
    bad = tmp_path / "s.toml"
    bad.write_text('[sweep]\nx = { param = "colour" }\n')
    assert main(["sweep", "--config", str(CONFIG), "--sweep", str(bad)]) == 2
    assert "sweep.x.param" in capsys.readouterr().err


def test_a_sweep_writes_its_files(fake_cli, capsys):
    assert main(["sweep", "--config", str(CONFIG), "--sweep", str(fake_cli.sweep),
                 "--out", str(fake_cli.out), "--html"]) == 0
    out = fake_cli.out
    assert load_sweep(out / "sweep.toml").provenance.sweep_id == "out"
    assert len(list(csv.DictReader((out / "points.csv").open()))) == 3
    assert (out / "delay_worst_s.png").exists() and (out / "n_stages.png").exists()
    assert (out / "index.html").exists()
    printed = capsys.readouterr().out
    assert "[3/3]" in printed and "points: met 3, cannot meet 0, failed 0, cancelled 0" in printed


def test_without_out_the_run_lands_in_the_cache_sweeps_dir(fake_cli):
    assert main(["sweep", "--config", str(CONFIG), "--sweep", str(fake_cli.sweep)]) == 0
    (run,) = (fake_cli.tech.cache_dir / "sweeps").iterdir()
    assert run.name.endswith("-t") and (run / "points.csv").exists()


def test_max_points_overrides_the_file(fake_cli):
    main(["sweep", "--config", str(CONFIG), "--sweep", str(fake_cli.sweep), "--max-points", "2",
          "--out", str(fake_cli.out)])
    assert [r.length_um for r in fake_cli.calls] == [1000.0, 3000.0]


def test_a_failed_point_exits_1(fake_cli, monkeypatch):
    def failing(tech, route, max_tran_ns, cancel=None, progress=None, sweep_id=None):
        return canned_result(route, max_tran_ns, status="failed")
    monkeypatch.setattr("longhaul.cli.solve", failing)
    assert main(["sweep", "--config", str(CONFIG), "--sweep", str(fake_cli.sweep),
                 "--out", str(fake_cli.out)]) == 1


def test_strict_refuses_a_replay_whose_settings_changed(fake_cli, capsys):
    main(["sweep", "--config", str(CONFIG), "--sweep", str(fake_cli.sweep), "--out", str(fake_cli.out)])
    fake_cli.tech.ngspice_id = "ngspice-other"
    replay = fake_cli.out / "sweep.toml"
    args = ["sweep", "--config", str(CONFIG), "--sweep", str(replay)]
    assert main([*args, "--strict", "--out", str(fake_cli.out.parent / "o2")]) == 2
    assert "ngspice_id" in capsys.readouterr().err
    assert main([*args, "--out", str(fake_cli.out.parent / "o3")]) == 0


def test_an_out_dir_that_holds_a_sweep_is_refused(fake_cli):
    fake_cli.out.mkdir()
    (fake_cli.out / "points.csv").write_text("x\n")
    assert main(["sweep", "--config", str(CONFIG), "--sweep", str(fake_cli.sweep),
                 "--out", str(fake_cli.out)]) == 2


def test_ctrl_c_cancels_and_keeps_the_partial_results(fake_cli, monkeypatch, capsys):
    seen = []

    def interrupting(tech, route, max_tran_ns, cancel=None, progress=None, sweep_id=None):
        seen.append(route)
        if len(seen) == 2:
            _thread.interrupt_main()
            deadline = time.monotonic() + 5
            while not cancel.cancelled and time.monotonic() < deadline:
                time.sleep(0.01)
            return canned_result(route, max_tran_ns, status="cancelled")
        return canned_result(route, max_tran_ns)
    monkeypatch.setattr("longhaul.cli.solve", interrupting)
    assert main(["sweep", "--config", str(CONFIG), "--sweep", str(fake_cli.sweep),
                 "--out", str(fake_cli.out)]) == 130
    rows = list(csv.DictReader((fake_cli.out / "points.csv").open()))
    assert [r["status"] for r in rows] == ["met", "cancelled"]
    assert (fake_cli.out / "delay_worst_s.png").exists()
    assert "cancelled after 1 of 3 points" in capsys.readouterr().out


@pytest.mark.slow
def test_cli_sweep_end_to_end(tmp_path):
    sweep = tmp_path / "s.toml"
    sweep.write_text('[sweep]\nname = "e2e"\nmax_points = 6\n'
                     'x = { param = "length_um", from = 1000.0, to = 2000.0 }\n'
                     'group_by = [{ param = "drive", values = [1, 4] }]\n'
                     '[sweep.fixed]\nmax_tran_ns = 0.5\n')
    out = tmp_path / "out"
    assert main(["sweep", "--config", str(CONFIG), "--sweep", str(sweep), "--out", str(out),
                 "--html"]) == 0
    rows = list(csv.DictReader((out / "points.csv").open()))
    assert len(rows) == 6 and {r["status"] for r in rows} == {"met"}
    for drive in ("1", "4"):
        delays = [float(r["delay_worst_s"]) for r in rows if r["drive"] == drive]
        assert delays == sorted(delays)
    assert {p.stem for p in out.glob("*.png")} == set(outputs.plottable_names())
    assert (out / "index.html").exists()
```

"Cancelled after 1 of 3 points" counts the finished, non-cancelled points
against the planned point count.

- [ ] **Step 2: Run the tests to confirm they fail**

Run: `uv run pytest tests/test_cli.py -q -m "not slow"`

Expected: the new tests FAIL, because argparse has no `sweep` command.

- [ ] **Step 3: Implement** `_sweep` and the parser entry.
  - Add a "Sweeps" section to the README:
    - the sweep file format (§10), annotated;
    - the plane and over rules;
    - the budget and how ranges are thinned, in one paragraph;
    - the CLI line and its exit codes;
    - the run directory's files;
    - replays, `--strict`, and the 32-curve limit.

- [ ] **Step 4: Run the tests to confirm they pass**

- Run `uv run pytest tests/test_cli.py -q -m "not slow"`. Expected: PASS.
- Run `uv run pytest tests/test_cli.py -q -m slow`. Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/longhaul/cli.py tests/test_cli.py README.md
git commit -m "Add longhaul sweep: plan preview, streamed points, plots, replay check"
```

---

### Task 9: The Sweep tab: building, planning, saving and loading a sweep

**Files:**
- Create: `src/longhaul/gui/sweep_tab.py`
- Modify: `src/longhaul/gui/main_window.py`
- Test: `tests/test_gui_sweep.py` (new)

**Interfaces:**
- Consumes:
  - `SweepSpec`, `Axis`, `parse_sweep`, `dump_sweep`, `load_sweep`,
    `value_from_text` and `PARAMS` (Task 3);
  - `plan_sweep`, `preview` and `describe` (Tasks 4 and 5).
- Produces:
  - `MainWindow(tech, solve_fn=solve, debounce_ms=300, sweep_solve_fn=None)`.
    - The new top-level `self.main_tabs` (a QTabWidget) holds tab 0, "Solve"
      (today's central widget), and tab 1, "Sweep" (`self.sweep_tab`).
    - The existing `self.tabs` (Results, Stage transitions, End-of-line
      waveform) is unchanged.
    - The sweep runs `sweep_solve_fn or solve_fn`.
  - `SweepTab(tech, main, solve_fn)`, a QWidget with these widgets:
    - `x_combo`, holding every name in `PARAMS`;
    - `x_from`, `x_to` and `x_values`:
      - `x_values` (comma-separated) is shown for every param;
      - `x_from` and `x_to` are shown only for numeric params;
      - a non-empty `x_values` is the value list, and `from` and `to` must
        then be empty;
      - when all three are empty, a categorical param takes its full list
        and a numeric one its config range;
    - `group_rows`, a list of 3 rows. Each has `.param` (a QComboBox whose
      first item is `"(none)"`), `.values`, `.start`, `.stop` and `.count`
      (a QSpinBox, default 5). Values, and from and to, follow the same rule
      as x;
    - `plane_combo` (`one_below`, `fox`, then the layers) and `over_combo`
      (`top`, `none`, `one_above`, then the layers). They sit in
      `rules_row`, which is visible only when `layer` is x or a group-by;
    - `max_points`, a QSpinBox from 1 to 1,000,000, default 200;
    - `outputs_list`, a checkable QListWidget of the plottable outputs. Each
      item's text is the label, its `Qt.UserRole` data is the name, and all
      are checked by default;
    - `fixed_table`, a two-column QTableWidget (parameter, value) with one
      row per name in `PARAMS`. Floats are shown with `repr`, so 1234567.0
      keeps every digit, and bools as `true` and `false`. Edits are read back
      through `value_from_text`;
    - the buttons `plan_button`, `run_button`, `cancel_button`,
      `save_button`, `load_button`, `export_button` and `copy_button`
      ("Copy from main tab");
    - `preview_label`.
  - Methods:
    - `spec() -> SweepSpec`, built from the controls. It raises `PlanError`
      naming the field.
    - `set_spec(spec)`.
    - `fixed_values() -> dict` and `set_fixed(values: dict)`.
    - `copy_from_main()`: the fixed values become `main.route()` as a dict,
      plus `max_tran_ns = main.max_tran_ns()`.
    - `make_plan() -> SweepPlan | None`. It shows the `describe` lines, or
      the `PlanError` text, in `preview_label`.
    - `save_to(path)` and `load_from(path)`. The file dialogs call these;
      tests call them directly.
  - The first time the Sweep tab becomes current, `MainWindow` calls
    `sweep_tab.copy_from_main()`.

- [ ] **Step 1: Write the failing tests**

```python
# tests/test_gui_sweep.py
@pytest.fixture
def win(qtbot, pdk, tmp_path):
    w = MainWindow(fake_tech(pdk, tmp_path), solve_fn=fake_solve, debounce_ms=0,
                   sweep_solve_fn=fake_sweep_solve)
    qtbot.addWidget(w)
    return w


def test_the_window_has_solve_and_sweep_tabs(win):
    assert [win.main_tabs.tabText(i) for i in range(2)] == ["Solve", "Sweep"]


def test_opening_the_sweep_tab_copies_the_main_controls(win):
    win.length_edit.setText("3000")
    win.main_tabs.setCurrentIndex(1)
    fixed = win.sweep_tab.fixed_values()
    assert fixed["length_um"] == 3000.0 and fixed["max_tran_ns"] == win.max_tran_ns()


def test_copy_from_main_tab_refreshes_the_fixed_values(win):
    win.main_tabs.setCurrentIndex(1)
    win.length_edit.setText("4000")
    win.sweep_tab.copy_button.click()
    assert win.sweep_tab.fixed_values()["length_um"] == 4000.0


def configure(tab, max_points=6):
    tab.x_combo.setCurrentText("length_um")
    tab.x_from.setText("1000")
    tab.x_to.setText("3000")
    tab.group_rows[0].param.setCurrentText("drive")
    tab.group_rows[0].values.setText("1, 4")
    tab.max_points.setValue(max_points)


def test_plan_shows_the_preview(win):
    win.main_tabs.setCurrentIndex(1)
    configure(win.sweep_tab)
    win.sweep_tab.plan_button.click()
    assert "6 routes" in win.sweep_tab.preview_label.text()


def test_a_bad_plan_shows_the_reason(win):
    win.main_tabs.setCurrentIndex(1)
    configure(win.sweep_tab, max_points=1)
    win.sweep_tab.plan_button.click()
    assert "curves" in win.sweep_tab.preview_label.text()


def test_a_bad_fixed_value_names_the_parameter(win):
    win.main_tabs.setCurrentIndex(1)
    configure(win.sweep_tab)
    tab = win.sweep_tab
    row = next(r for r in range(tab.fixed_table.rowCount())
               if tab.fixed_table.item(r, 0).text() == "supply_pin_ohms")
    tab.fixed_table.item(row, 1).setText("lots")
    tab.plan_button.click()
    assert "supply_pin_ohms" in tab.preview_label.text()


def test_layer_rules_show_only_when_layer_varies(win):
    win.main_tabs.setCurrentIndex(1)
    tab = win.sweep_tab
    tab.x_combo.setCurrentText("length_um")
    assert not tab.rules_row.isVisibleTo(tab)
    tab.group_rows[1].param.setCurrentText("layer")
    assert tab.rules_row.isVisibleTo(tab)


def test_save_and_load_round_trip(win, tmp_path):
    win.main_tabs.setCurrentIndex(1)
    tab = win.sweep_tab
    configure(tab)
    saved = tab.spec()
    tab.save_to(tmp_path / "s.toml")
    tab.max_points.setValue(99)
    tab.group_rows[0].param.setCurrentText("(none)")
    tab.load_from(tmp_path / "s.toml")
    assert tab.spec() == saved
```

`fake_sweep_solve` takes the sweep keyword arguments (`**kw`) and returns
`canned_result`.

- [ ] **Step 2: Run the tests to confirm they fail**

Run: `uv run pytest tests/test_gui_sweep.py -q`

Expected: FAIL. There is no `sweep_solve_fn` and no `main_tabs` yet.

- [ ] **Step 3: Implement** the layout and the methods.
  - The controls go in a fixed-width left column, about 380 px, inside a
    QScrollArea.
  - The right side (the legend and the plot grid, filled in Task 10) gets
    the stretch.

- [ ] **Step 4: Run the tests to confirm they pass**

- Run `uv run pytest tests/test_gui_sweep.py tests/test_gui.py -q`. Expected:
  PASS.
- The existing GUI tests still pass with the extra top-level tab.

- [ ] **Step 5: Commit**

```bash
git add src/longhaul/gui/sweep_tab.py src/longhaul/gui/main_window.py tests/test_gui_sweep.py tests/helpers.py
git commit -m "Add the Sweep tab: controls, fixed values, plan preview, save and load"
```

---

### Task 10: The Sweep tab: running, live plots, cancel, pausing the main tab, and export

**Files:**
- Modify:
  - `src/longhaul/gui/sweep_tab.py`;
  - `src/longhaul/gui/main_window.py`;
  - `README.md`: the GUI section gets the Sweep tab.
- Test: `tests/test_gui_sweep.py`

**Interfaces:**
- Consumes:
  - `run_sweep` and `PointResult` (Task 5);
  - `new_sweep_dir`, `write_sweep_toml` and `PointsCsv` (Task 6);
  - `draw`, `legend_handles`, `write_pngs` and `write_html` (Task 7).
- Produces:
  - `SweepWorker(QThread)`.
    - It has the signal `point = pyqtSignal(object)` and the attributes
      `token: CancelToken`, `error: str | None` and `directory: Path`.
    - `run()` writes `sweep.toml`, then streams `run_sweep` into a
      `PointsCsv` and emits each `PointResult`.
  - `SweepTab` adds:
    - `points: list[PointResult]`;
    - `plot_canvases: dict[str, FigureCanvasQTAgg]`, one per checked output,
      in a 3-column grid inside a QScrollArea;
    - `legend_canvas` and `status_label`;
    - the properties `running -> bool` and `worker`;
    - `run()`, `cancel()`, `enlarge(name) -> QDialog`, `export_to(directory)`
      and `shutdown()` (cancel, then wait).
  - Redraws are throttled with a single-shot 200 ms QTimer. Dark mode follows
    `self.palette().window().color().lightness() < 128`.
  - Status texts:
    - `f"running: {k} of {M} points"`;
    - `f"done: {M} points ({s} simulated, {c} cached)"`;
    - `f"cancelled after {k} of {M} points"`;
    - `f"error: {text}"`.
  - Clicking a plot canvas (`mpl_connect("button_press_event", ...)`) calls
    `enlarge(name)`, which opens a non-modal dialog showing that output with
    its legend at about 900 × 600 px.
  - `export_to(directory)` copies `points.csv` and `sweep.toml` from the run
    directory, then writes the PNGs and `index.html`.
  - `MainWindow.pause_auto_solve()`:
    - stops the timer;
    - cancels a running main solve and remembers that a solve is pending;
    - shows "sweep running" in the main status;
    - while paused, `_schedule` marks the result stale and sets the pending
      flag, without starting the timer.
  - `MainWindow.resume_auto_solve()` clears the pause and calls `_schedule()`
    once if a solve is pending.
  - `MainWindow.closeEvent` calls `sweep_tab.shutdown()` first.

- [ ] **Step 1: Write the failing tests**

```python
# tests/test_gui_sweep.py
def blocking_solve(release: threading.Event, after: int):
    seen = []
    def fake(tech, route, max_tran_ns, cancel=None, progress=None, sweep_id=None):
        seen.append(route)
        if len(seen) > after:
            release.wait(5)
            if cancel is not None and cancel.cancelled:
                return canned_result(route, max_tran_ns, status="cancelled")
        return canned_result(route, max_tran_ns)
    return fake, seen


def test_run_streams_points_into_the_plots(win, qtbot):
    tab = win.sweep_tab
    win.main_tabs.setCurrentIndex(1)
    configure(tab)
    tab.run_button.click()
    qtbot.waitUntil(lambda: not tab.running, timeout=5000)
    assert len(tab.points) == 6 and tab.status_label.text().startswith("done: 6 points")
    ax = tab.plot_canvases["delay_worst_s"].figure.axes[0]
    assert [a for a in ax.get_children() if a.get_gid() == "curve:1"]
    (run,) = (win.tech.cache_dir / "sweeps").iterdir()
    assert len((run / "points.csv").read_text().splitlines()) == 7


def test_cancel_keeps_the_finished_points(qtbot, pdk, tmp_path):
    release = threading.Event()
    fake, _ = blocking_solve(release, after=2)
    w = MainWindow(fake_tech(pdk, tmp_path), solve_fn=fake_solve, debounce_ms=0,
                   sweep_solve_fn=fake)
    qtbot.addWidget(w)
    w.main_tabs.setCurrentIndex(1)
    configure(w.sweep_tab)
    w.sweep_tab.run_button.click()
    qtbot.waitUntil(lambda: len(w.sweep_tab.points) == 2, timeout=5000)
    w.sweep_tab.cancel_button.click()
    release.set()
    qtbot.waitUntil(lambda: not w.sweep_tab.running, timeout=5000)
    assert [p.status for p in w.sweep_tab.points][:2] == ["met", "met"]
    assert w.sweep_tab.status_label.text() == "cancelled after 2 of 6 points"


def test_the_main_tab_pauses_during_a_sweep_and_solves_the_edits_after(qtbot, pdk, tmp_path):
    release, main_calls = threading.Event(), []
    fake, _ = blocking_solve(release, after=0)
    w = MainWindow(fake_tech(pdk, tmp_path), solve_fn=make_fake(main_calls), debounce_ms=0,
                   sweep_solve_fn=fake)
    qtbot.addWidget(w)
    qtbot.waitUntil(lambda: len(main_calls) == 1)
    w.main_tabs.setCurrentIndex(1)
    configure(w.sweep_tab)
    w.sweep_tab.run_button.click()
    assert "sweep running" in w.status_text()
    w.length_edit.setText("4321")
    qtbot.wait(100)
    assert len(main_calls) == 1
    release.set()
    qtbot.waitUntil(lambda: not w.sweep_tab.running, timeout=5000)
    qtbot.waitUntil(lambda: len(main_calls) == 2, timeout=5000)
    qtbot.wait(100)
    assert len(main_calls) == 2 and main_calls[-1].length_um == 4321.0


def test_closing_the_window_mid_sweep_cancels_it(qtbot, pdk, tmp_path):
    release = threading.Event()
    fake, _ = blocking_solve(release, after=0)
    w = MainWindow(fake_tech(pdk, tmp_path), solve_fn=fake_solve, debounce_ms=0,
                   sweep_solve_fn=fake)
    qtbot.addWidget(w)
    w.main_tabs.setCurrentIndex(1)
    configure(w.sweep_tab)
    w.sweep_tab.run_button.click()
    worker = w.sweep_tab.worker
    threading.Timer(0.2, release.set).start()
    w.close()
    assert worker.isFinished() and worker.token.cancelled


def test_clicking_a_plot_enlarges_it(win, qtbot):
    win.main_tabs.setCurrentIndex(1)
    configure(win.sweep_tab)
    win.sweep_tab.run_button.click()
    qtbot.waitUntil(lambda: not win.sweep_tab.running, timeout=5000)
    canvas = win.sweep_tab.plot_canvases["n_stages"]
    MouseEvent("button_press_event", canvas, 10, 10, button=1)._process()
    dialog = win.sweep_tab.findChild(QDialog)
    assert dialog is not None and dialog.isVisible()


def test_export_writes_pngs_csv_and_html(win, qtbot, tmp_path):
    win.main_tabs.setCurrentIndex(1)
    configure(win.sweep_tab)
    win.sweep_tab.run_button.click()
    qtbot.waitUntil(lambda: not win.sweep_tab.running, timeout=5000)
    win.sweep_tab.export_to(tmp_path / "exp")
    names = {p.name for p in (tmp_path / "exp").iterdir()}
    assert {"points.csv", "sweep.toml", "index.html", "delay_worst_s.png"} <= names
```

`make_fake` and `fake_solve` are `test_gui.py`'s helpers. Move them to
`tests/helpers.py`, or import them, whichever keeps one copy.

- [ ] **Step 2: Run the tests to confirm they fail**

Run: `uv run pytest tests/test_gui_sweep.py -q`

Expected: the new tests FAIL, because Run does nothing yet.

- [ ] **Step 3: Implement** the interfaces above. Add the Sweep tab to the
  README's GUI section:
  - fixed values and "Copy from main tab";
  - Plan, Run and Cancel;
  - the live plots and click-to-enlarge;
  - Save, Load and Export;
  - the main tab pausing while a sweep runs.

- [ ] **Step 4: Run the tests to confirm they pass**

- Run `uv run pytest tests/test_gui_sweep.py tests/test_gui.py -q`. Expected:
  PASS.
- Run `uv run pytest -m "not slow" -q`. Expected: PASS.

- [ ] **Step 5: Look at it running for real**

Open the GUI on the shipped config. Use the scratchpad screenshot script,
`$S/gui_shots.py`, or an equivalent that drives the Sweep tab.

1. Run a 6-point real sweep: length from 1000 to 3000, `drive` 1 and 4.
2. Take screenshots while it runs and after it finishes.
3. View them, and check that:
   - the plots fill as the points finish;
   - the legend is readable;
   - no label collides with another;
   - the main tab shows "sweep running" during the run.

- [ ] **Step 6: Commit**

```bash
git add src/longhaul/gui tests/test_gui_sweep.py tests/test_gui.py tests/helpers.py README.md
git commit -m "Run sweeps from the GUI: live plots, cancel, pause the main tab, export"
```

---

## Final verification (the whole-branch review checks these)

- `uv run pytest -q`, slow tests included: all pass. Record the count.
- The fast suite with ngspice, Magic and cargo hidden from PATH:
  `PATH=<dir without them> .venv/bin/python -m pytest -m "not slow" -q` passes.
- `ruff check src tests scripts`: no finding that the branch introduced,
  compared against `main`.
- No tab characters in any changed file.
- `longhaul sweep` replays its own `sweep.toml` with no settings warning.
- The ledger records every slow-test expectation that Task 1 moved, with the
  reason for each.
