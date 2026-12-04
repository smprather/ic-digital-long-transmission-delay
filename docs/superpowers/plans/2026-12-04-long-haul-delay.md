# Long-haul Route Delay Tool Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build `longhaul`, a Python engine, CLI and PyQt6 GUI. It finds
the smallest repeater count that meets a max-transition limit on a long
route, and the route's delay. It does this by simulating standard cells
and Magic-extracted wire RC in ngspice.

**Architecture:**

- **Tech, loaded once from the TOML config.** It holds the Liberty-derived
  cell catalog and PVT, the tech-LEF layer stack, and Magic's resistance
  rules. Wire capacitance comes from runtime Magic extraction.
- **`simulate(N)`** builds two decks (rising and falling input), runs them
  as parallel ngspice subprocesses, validates every measurement and caches
  the raw results atomically.
- **`solve()`** scans N upward in parallel batches. The CLI and GUI are thin
  callers of `solve()`.

**Tech Stack:** Python 3.14, uv, `open-eda-file-tools` (`liberty_tools`,
`lef_tools`), ngspice 46 (subprocess), Magic 8.3 (subprocess), PyQt6,
matplotlib, pytest and pytest-qt.

**Spec:** `docs/superpowers/specs/2026-12-04-long-haul-delay-design.md`
(read it first). The config it is written against is
`configs/sg13cmos5l_slow.toml`.

## Global Constraints

- **Indentation.** Spaces only, never tabs: 4 spaces in Python and TOML
  arrays, 2 in Markdown and YAML.
- **Python ≥ 3.14** (`.python-version` = `3.14`). Package `longhaul` in
  `src/longhaul/`, CLI entry point `longhaul = "longhaul.cli:main"`.
- **`open-eda-file-tools`** comes from the sibling checkout:
  `[tool.uv.sources] open-eda-file-tools = { path = "../open-eda-file-tools", editable = true }`.
- **Read-only inputs.** Never modify `~/pdk/IHP-Open-PDK` or
  `~/SG13CMOS5L-custom-cells`.
- **ngspice** is invoked as `ngspice -b deck.sp` in the deck's own
  directory. Decks load OSDI with `pre_osdi` inside `.control`, never
  through `.spiceinit`.
- **Magic** is invoked as `magic -dnull -noconsole -rcfile <cfg.rc.magicrc> script.tcl`.
- **Units inside the engine are SI** (seconds, ohms, farads, volts). Configs
  and the GUI use um, ns, ohms and aF/um as labelled.
- **A probe is accepted only when** the rise delay, the fall delay and all
  2N stage-end transition times are present and finite. ngspice's exit
  status is never taken as success.
- **The max-transition limit is never part of a probe's cache key.**
- **Cache root:** `$XDG_CACHE_HOME/longhaul/` (default `~/.cache/longhaul/`).
  It holds `probes/<key>/`, `probes/failed/`, `magic/<key>.json`,
  `probes.jsonl` and `solves.jsonl`.
- **Tests that need ngspice, Magic or the PDK** are marked
  `@pytest.mark.slow`. `uv run pytest -m "not slow"` must pass without
  ngspice and Magic.
- **Commits** end with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.
  Work on the branch `design/long-haul-delay`.

## Review Focus

1. **Libraries that disagree on thresholds or units.** A Liberty set that
   agrees on PVT but disagrees on slew thresholds, delay thresholds,
   derate or `time_unit` must stop at load with a `ConfigError` naming both
   files, not use the first file's values. Task 2.
2. **Impossible route values from the CLI or the GUI.**
   - A length ≤ 0, or a factor below its config `min`, gets a `RouteError`
     with a readable message.
   - A plane at or above the routing layer, or an over layer at or below
     it, gets a `RouteError`.
   - A max-transition limit below the cell's smallest table slew still
     solves, and returns `cannot_meet`.

   Tasks 7 and 12.
3. **A bad max entry in the GUI.** A max box edited to text, to a value
   ≤ the slider's min, or to a value below the current value must revert or
   clamp. The slider must never hold an out-of-range value. Task 14.
4. **Missing tools or files.** A missing `ngspice` or `magic` on the PATH,
   or a missing configured file, fails `load_tech` with a `ConfigError`
   that names it, not a traceback from deep inside a run. Task 9.
5. **Interrupted runs.** Cancelling mid-solve, or two processes computing
   the same probe, must never leave a partial directory under `probes/`
   that is later served as a cache hit. Tasks 10 and 11.

---

## File Structure

```
pyproject.toml, .python-version            project, deps, pytest markers, script
src/longhaul/__init__.py                    version
src/longhaul/errors.py                      ConfigError, RouteError, SimulationFailed
src/longhaul/config.py                      TOML → Config (frozen dataclasses), path expansion
src/longhaul/liberty.py                     find/load Liberty, PVT + threshold agreement
src/longhaul/catalog.py                     Cell, Catalog, read_subckts, build_catalog
src/longhaul/techlef.py                     interim tech-LEF reader: RoutingLayer, LayerStack
src/longhaul/magic_rules.py                 Magic extract-tech resist/contact per variant
src/longhaul/magic_cap.py                   runtime Magic extraction → CapPerUm (cached)
src/longhaul/cache.py                       file closure + hashes, keys, atomic publish, jsonl
src/longhaul/ngspice.py                     run decks, parse/validate meas, retry, identity, CancelToken
src/longhaul/tech.py                        Tech + load_tech()
src/longhaul/model.py                       RouteInputs, default_route, validate_route, WireModel
src/longhaul/deck.py                        Deck, ramp_seconds, build_deck
src/longhaul/probe.py                       ProbeResult, simulate()
src/longhaul/solve.py                       SolveResult, solve()
src/longhaul/cli.py                         longhaul check | solve | gui
src/longhaul/gui/widgets.py                 FloatSlider (with max box), ChoiceSlider
src/longhaul/gui/main_window.py             MainWindow, SolveWorker
tests/conftest.py                           CONFIG path, `tech` session fixture (slow)
tests/test_*.py                             one per module
README.md                                   setup, commands, cache location
```

---

### Task 1: Project scaffold and config loading

**Files:**
- Create: `pyproject.toml`, `.python-version`, `src/longhaul/__init__.py`, `src/longhaul/errors.py`, `src/longhaul/config.py`, `tests/conftest.py`, `tests/test_config.py`

**Interfaces:**
- Produces:
  - `errors.py`: `class ConfigError(Exception)`, `class RouteError(Exception)`, `class SimulationFailed(Exception)` (attribute `log_paths: list[Path]`)
  - `config.py`:
    - `@dataclass(frozen=True) class Range: default: float; min: float; max: float`
    - `@dataclass(frozen=True) class LibertySource: regex: str; vth: str`
    - `@dataclass(frozen=True) class ModelLib: path: Path; section: str`. `section` keeps the `{corner}` template.
    - `@dataclass(frozen=True) class Config`, with fields:
      - `path: Path`
      - `liberty_search_paths: tuple[Path, ...]`, `liberty_sources: tuple[LibertySource, ...]`, `pvt_regex: str`, `corner_names: dict[str, str]`
      - `cell_regex: str`, `default_family: str`, `default_drive: int`
      - `default_length_um: float`, `max_pi_segment_um: float`
      - `layer: str`, `ground_plane: str`, `over_layer: str`, `via_cut_choices: tuple[int, ...]`, `via_cuts_default: int`
      - `width_factor: Range`, `spacing_factor: Range`, `cap_multiplier: Range`, `pull_ohms: float`
      - `magic_tech: Path`, `magicrc: Path`, `magic_style: str`, `rc_corner: str`, `tc_reference_c: float`
      - `magic_layers: dict[str, str]`, `magic_vias: dict[str, str]`, `tc1_ppm_per_k: dict[str, float]`
      - `supply_pin_ohms: Range`
      - `default_max_tran_ns: float`, `max_stages: int`, `tran_step_ps: float`
      - `delay_target_swing_pct: float`
      - `end_load_enabled: bool`, `end_load_family: str`, `end_load_drive: int`
      - `lef_files: tuple[Path, ...]`, `netlists: tuple[Path, ...]`, `osdi: tuple[Path, ...]`, `models: tuple[ModelLib, ...]`
    - `def load_config(path: Path) -> Config`. It expands `~` and `$VARS` in every path. A missing key or a wrong type raises `ConfigError` naming the dotted key.
  - `tests/conftest.py`: `CONFIG = Path(__file__).parents[1] / "configs/sg13cmos5l_slow.toml"`.

- [ ] **Step 1: Scaffold the project.** Write `pyproject.toml`:
  - Build backend: hatchling. `requires-python = ">=3.14"`.
  - Dependencies: `open-eda-file-tools`, `PyQt6>=6.12,<7`, `matplotlib>=3.10`.
  - Dev group: `pytest`, `pytest-qt`.
  - `[project.scripts] longhaul = "longhaul.cli:main"`.
  - The uv path source from Global Constraints.
  - `[tool.pytest.ini_options] markers = ["slow: needs ngspice, Magic and the PDK"]`, `testpaths = ["tests"]`.

  Write `.python-version` = `3.14`.

  Run: `uv sync`
  Expected: it resolves and builds `open-eda-file-tools` from `../open-eda-file-tools`, and `uv run python -c "import liberty_tools, lef_tools, PyQt6"` exits 0.

- [ ] **Step 2: Write the failing tests** in `tests/test_config.py`:

```python
def test_loads_reference_config():
    cfg = load_config(CONFIG)
    assert cfg.default_length_um == 5000.0
    assert cfg.max_pi_segment_um == 50.0
    assert cfg.via_cut_choices == (1, 2) and cfg.via_cuts_default == 1
    assert cfg.cap_multiplier == Range(1.1, 1.0, 2.0)
    assert cfg.rc_corner == "hrhc" and cfg.magic_style == "ngspice"
    assert cfg.max_stages == 64 and cfg.tran_step_ps == 10.0
    assert cfg.default_family == "buf" and cfg.default_drive == 4
    assert cfg.tc1_ppm_per_k["Metal4"] == 3500
    assert cfg.magic_layers["TopMetal1"] == "metal5"
    assert cfg.models[0].section == "mos_{corner}"
    assert all(p.is_absolute() for p in cfg.netlists + cfg.osdi + cfg.lef_files)
    assert "~" not in str(cfg.magicrc)

def test_missing_key_names_it(tmp_path):
    text = CONFIG.read_text().replace("max_stages = 64\n", "")
    bad = tmp_path / "bad.toml"; bad.write_text(text)
    with pytest.raises(ConfigError, match=r"solve\.max_stages"):
        load_config(bad)
```

- [ ] **Step 3: Run them to make sure they fail**

Run: `uv run pytest tests/test_config.py -v`
Expected: FAIL (`ImportError`).

- [ ] **Step 4: Implement `errors.py` and `config.py`** to the interfaces above. Read the TOML with `tomllib`. The `[wire]` defaults `layer`, `ground_plane` and `over_layer` are stored verbatim; "top" is resolved in Task 7.

- [ ] **Step 5: Run the tests to make sure they pass**

Run: `uv run pytest tests/test_config.py -v`
Expected: PASS.

- [ ] **Step 6: Commit** `pyproject.toml .python-version uv.lock src tests` with the message "Scaffold longhaul and load the TOML config".

---

### Task 2: Liberty sources, PVT and threshold agreement

**Files:**
- Create: `src/longhaul/liberty.py`, `tests/test_liberty.py`

**Interfaces:**
- Consumes: `Config`, `ConfigError`
- Produces:
  - `@dataclass(frozen=True) class Pvt: corner: str; voltage: float; temperature: float`
  - `@dataclass(frozen=True) class Thresholds`, all percent except `slew_derate` and `time_unit_s`. Fields:
    - `slew_lower_rise: float`, `slew_upper_rise: float`, `slew_lower_fall: float`, `slew_upper_fall: float`
    - `slew_derate: float`
    - `input_rise: float`, `input_fall: float`, `output_rise: float`, `output_fall: float`
    - `time_unit_s: float`
  - `@dataclass(eq=False) class LoadedLibrary: path: Path; vth: str; doc: liberty_tools.LibertyDocument`
  - `def find_libraries(cfg: Config) -> list[tuple[Path, str]]`: walks `liberty_search_paths` and keeps each file whose full path matches a source regex (first source wins, giving the vth). The result is sorted.
  - `def load_libraries(cfg: Config) -> tuple[list[LoadedLibrary], Pvt, Thresholds]`

Rules:

- **Matching.** No match raises `ConfigError`.
- **Name and nominal values.** `pvt_regex` must `search` the
  `library_name`. Voltage `1p08` becomes 1.08 and temperature `m40` becomes
  -40. Both must equal `nom_voltage` and `nom_temperature` within 1e-9,
  otherwise `ConfigError` naming the file.
- **Agreement.** Every library's `(corner, voltage, temperature)` must agree,
  and every `Thresholds` must agree, otherwise `ConfigError` listing each
  file with its values.
- **Units.** `time_unit` `"1ns"` becomes 1e-9 and `"1ps"` becomes 1e-12.
  `slew_derate_from_library` defaults to 1.0 when it is absent.

- [ ] **Step 1: Write the failing tests**

```python
def test_reference_config_finds_one_ss_library():
    libs, pvt, th = load_libraries(load_config(CONFIG))
    assert [l.path.name for l in libs] == ["sg13cmos5l_stdcell_slow_1p08V_125C.lib"]
    assert pvt == Pvt("SS", 1.08, 125.0)
    assert (th.slew_lower_rise, th.slew_upper_rise, th.slew_derate) == (20.0, 80.0, 1.0)
    assert (th.input_rise, th.output_fall, th.time_unit_s) == (50.0, 50.0, 1e-9)

def test_mixed_voltage_rejected_naming_both(tmp_path):
    cfg = config_with_source_regex(tmp_path, r"_slow_.*\.lib$")   # helper: rewrite [[liberty.sources]] regex
    with pytest.raises(ConfigError) as e:
        load_libraries(cfg)
    assert "slow_1p08V_125C" in str(e.value) and "slow_1p35V_125C" in str(e.value)

def test_threshold_disagreement_rejected(tmp_path):
    # two copies of a minimal synthetic library with identical PVT, one with
    # slew_upper_threshold_pct_rise : 90; both names match pvt_regex
    ...
    with pytest.raises(ConfigError, match="slew_upper_rise"):
        load_libraries(cfg)

def test_name_vs_nom_mismatch_rejected(tmp_path):
    # synthetic library named *_slow_1p08V_125C with nom_voltage : 1.2
    with pytest.raises(ConfigError, match="nom_voltage"):
        load_libraries(cfg)
```

The synthetic libraries are inline strings written to `tmp_path`: a
`library(...)` group with the header attributes, `time_unit` and one
trivial cell. Write a `tests/helpers.py` with `config_with_source_regex()`
and `write_synthetic_lib()`.

- [ ] **Step 2: Run them to make sure they fail**

Run: `uv run pytest tests/test_liberty.py -v`
Expected: FAIL.

- [ ] **Step 3: Implement `liberty.py`** to the interfaces. Parse with `liberty_tools.parse_file(path)` and read header attributes with `doc.get(key)`.

- [ ] **Step 4: Run the tests to make sure they pass**

Run: `uv run pytest tests/test_liberty.py -v`
Expected: PASS.

- [ ] **Step 5: Commit** with the message "Load Liberty sources and check PVT and threshold agreement".

---

### Task 3: Cell catalog

**Files:**
- Create: `src/longhaul/catalog.py`, `tests/test_catalog.py`

**Interfaces:**
- Consumes: `Config`, `LoadedLibrary`, `lef_tools.parse_lef`, `ConfigError`
- Produces:
  - `@dataclass(frozen=True) class Cell`, with fields:
    - `name: str`, `vth: str`, `family: str`, `drive: int`, `inverting: bool`
    - `input_pin: str`, `output_pin: str`, `power_pin: str`, `ground_pin: str`
    - `subckt_ports: tuple[str, ...]`, `pin_layer: str`
    - `min_slew_rise_in: float`, `min_slew_fall_in: float`, `max_slew: float` (Liberty time units)
    - `width_um: float`, `height_um: float`
  - `@dataclass class Catalog: cells: dict[tuple[str, str, int], Cell]; warnings: list[str]`, with methods:
    - `vths() -> list[str]`, `families(vth) -> list[str]`, `drives(vth, family) -> list[int]` (sorted)
    - `get(vth, family, drive) -> Cell` (raises `ConfigError`)
    - `nearest_drive(vth, family, drive) -> int`: the nearest existing drive; ties go to the larger.
  - `def read_subckts(paths: Sequence[Path]) -> dict[str, tuple[str, ...]]`: the key is the lower-cased subckt name, the value is its ports in order.
  - `def build_catalog(cfg: Config, libraries: list[LoadedLibrary]) -> Catalog`

Rules (spec 7.3):

- **Pins.** Exactly one `direction == "input"` pin and one `"output"` pin,
  and no `three_state` on the output.
- **Function.** The output `function` is the input, or `!X`, `!(X)` or `X'`
  of it. Whitespace is ignored. This sets `inverting`.
- **Dropped cells.** A cell that fails either rule above is dropped and a
  warning naming it is appended.
- **Attributes.** `family`, `drive` and `vth` come from the named regex
  groups when present. Otherwise `family` comes from `cell_footprint`,
  `drive` from the trailing integer of the name, and `vth` from the
  source.
- **Supply and pin layer.** The LEF macro needs exactly one `power` and one
  `ground` pin (by `use`). `pin_layer` is the single layer of the input and
  output port rects (they must agree).
- **Startup errors.** A missing LEF macro, a missing `.subckt` or a
  duplicate key raises `ConfigError` naming the cell.
- **Slews.** `min_slew_rise_in` is the minimum of the
  `input_net_transition` axis of the table that a rising input produces:
  `cell_rise` for a buffer, `cell_fall` for an inverter. `min_slew_fall_in`
  is the mirror. Find the axis with `table.axis_roles()`. `max_slew` is the
  maximum of that axis over both tables.

- [ ] **Step 1: Write the failing tests**

```python
@pytest.fixture(scope="module")
def catalog():
    cfg = load_config(CONFIG); libs, _, _ = load_libraries(cfg)
    return build_catalog(cfg, libs)

def test_ten_cells(catalog):
    assert len(catalog.cells) == 10 and catalog.warnings == []
    assert catalog.vths() == ["std"]
    assert catalog.drives("std", "buf") == [1, 2, 4, 8, 16]
    assert catalog.drives("std", "inv") == [1, 2, 4, 8, 16]

def test_buf4_and_inv4(catalog):
    b = catalog.get("std", "buf", 4)
    assert (b.name, b.input_pin, b.output_pin, b.inverting) == ("sg13cmos5l_buf_4", "A", "X", False)
    assert (b.power_pin, b.ground_pin, b.pin_layer) == ("VDD", "VSS", "Metal1")
    assert b.subckt_ports == ("X", "A", "VDD", "VSS")
    assert (b.min_slew_rise_in, b.min_slew_fall_in, b.max_slew) == (0.0186, 0.0186, 2.5074)
    assert b.width_um == pytest.approx(3.84)
    i = catalog.get("std", "inv", 4)
    assert (i.output_pin, i.inverting, i.width_um) == ("Y", True, pytest.approx(2.88))

def test_nearest_drive(catalog):
    assert catalog.nearest_drive("std", "inv", 3) == 4
    assert catalog.nearest_drive("std", "buf", 32) == 16

def test_tristate_dropped_with_warning(tmp_path):
    cfg = config_with_cell_regex(tmp_path, r"^sg13cmos5l_(?P<family>ebufn|buf|inv)_(?P<drive>\d+)$")
    cat = build_catalog(cfg, load_libraries(cfg)[0])
    assert len(cat.cells) == 10
    assert sorted(w.split()[0] for w in cat.warnings) == ["sg13cmos5l_ebufn_2", "sg13cmos5l_ebufn_4", "sg13cmos5l_ebufn_8"]

def test_missing_subckt_is_error(tmp_path):
    # copy the stdcell netlist without the sg13cmos5l_inv_8 subckt; point cfg.netlists at it
    with pytest.raises(ConfigError, match="sg13cmos5l_inv_8"):
        build_catalog(cfg, libs)
```

Add `config_with_cell_regex()` and `config_with_netlists()` to
`tests/helpers.py`. Each warning string starts with the cell name.

- [ ] **Step 2: Run them to make sure they fail**

Run: `uv run pytest tests/test_catalog.py -v`
Expected: FAIL.

- [ ] **Step 3: Implement `catalog.py`.** LEF comes from `lef_tools.parse_lef(cfg.lef_files)`. Ports and rects come from `pin.ports()` and `port.rects()`, using `rect.layer`.

- [ ] **Step 4: Run the tests to make sure they pass**

Run: `uv run pytest tests/test_catalog.py -v`
Expected: PASS.

- [ ] **Step 5: Commit** with the message "Build the cell catalog from Liberty, LEF and netlists".

---

### Task 4: Interim tech-LEF layer reader

This reader stands in until open-eda-file-tools issues #25 and #27 land.
Keep every LEF-text detail inside this module.

**Files:**
- Create: `src/longhaul/techlef.py`, `tests/test_techlef.py`

**Interfaces:**
- Produces:
  - `@dataclass(frozen=True) class SpacingTable: run_lengths: tuple[float, ...]; widths: tuple[float, ...]; spacings: tuple[tuple[float, ...], ...]`
  - `@dataclass(frozen=True) class RoutingLayer`, with fields `name: str`, `min_width_um: float`, `spacing_um: float | None`, `spacing_table: SpacingTable | None` and `min_cut_rules: tuple[tuple[int, float], ...]` (pairs of cuts and width). Methods:
    - `def min_spacing(self, width_um: float, parallel_run_um: float = math.inf) -> float`: from the table, take the last row whose width is ≤ `width_um` and the last column whose run length is ≤ `parallel_run_um`; with no table, use `spacing_um`.
    - `def min_cuts(self, width_um: float) -> int`: the largest `cuts` among rules with `width_um >= w`, else 1.
  - `@dataclass(frozen=True) class LayerStack: routing: tuple[RoutingLayer, ...]; cuts: tuple[str, ...]`. `cuts[i]` joins `routing[i]` and `routing[i+1]`. Methods:
    - `layer(name) -> RoutingLayer`, `index(name) -> int` (both raise `KeyError`)
    - `names() -> tuple[str, ...]`, `top() -> str`
    - `vias_between(a: str, b: str) -> tuple[str, ...]`: the cut layers from the lower to the upper of the two.
  - `def read_tech_lef(path: Path) -> LayerStack`: reads `LAYER … TYPE ROUTING` and `TYPE CUT` blocks in file order (cut layers that come before the first routing layer, such as `Cont`, are skipped). Within a routing layer it reads `WIDTH` (the first one, outside `SPACINGTABLE`), `SPACING` (the plain form), `SPACINGTABLE PARALLELRUNLENGTH` and `MINIMUMCUT n WIDTH w`.

- [ ] **Step 1: Write the failing tests**

```python
STACK = read_tech_lef(Path("~/pdk/IHP-Open-PDK/ihp-sg13cmos5l/libs.ref/sg13cmos5l_stdcell/lef/sg13cmos5l_tech.lef").expanduser())

def test_order_and_cuts():
    assert STACK.names() == ("Metal1", "Metal2", "Metal3", "Metal4", "TopMetal1")
    assert STACK.cuts == ("Via1", "Via2", "Via3", "TopVia1")
    assert STACK.top() == "TopMetal1"
    assert STACK.vias_between("Metal1", "Metal4") == ("Via1", "Via2", "Via3")
    assert STACK.vias_between("Metal4", "Metal1") == ("Via1", "Via2", "Via3")
    assert STACK.vias_between("Metal1", "TopMetal1") == ("Via1", "Via2", "Via3", "TopVia1")
    assert STACK.vias_between("Metal1", "Metal1") == ()

@pytest.mark.parametrize("layer,w,s", [("Metal4", 0.20, 0.21), ("Metal4", 0.39, 0.24),
    ("Metal4", 10.0, 0.60), ("Metal1", 0.16, 0.18), ("Metal1", 0.30, 0.22), ("TopMetal1", 1.64, 1.64)])
def test_min_spacing_long_run(layer, w, s):
    assert STACK.layer(layer).min_spacing(w) == pytest.approx(s)

def test_widths_and_min_cuts():
    assert STACK.layer("Metal4").min_width_um == pytest.approx(0.20)
    assert STACK.layer("TopMetal1").min_width_um == pytest.approx(1.64)
    assert STACK.layer("Metal4").min_cuts(1.39) == 1
    assert STACK.layer("Metal4").min_cuts(1.40) == 2
    assert STACK.layer("TopMetal1").min_cuts(5.0) == 1
```

- [ ] **Step 2: Run them to make sure they fail**

Run: `uv run pytest tests/test_techlef.py -v`
Expected: FAIL.

- [ ] **Step 3: Implement `techlef.py`.** Tokenize on whitespace, with `;` as its own token, and skip `#` comments.

- [ ] **Step 4: Run the tests to make sure they pass**

Run: `uv run pytest tests/test_techlef.py -v`
Expected: PASS.

- [ ] **Step 5: Commit** with the message "Read routing layers, spacing tables and minimum cuts from the tech LEF".

---

### Task 5: Magic resistance rules

**Files:**
- Create: `src/longhaul/magic_rules.py`, `tests/test_magic_rules.py`

**Interfaces:**
- Produces:
  - `@dataclass(frozen=True) class MagicRules`, with fields `sheet_mohm: dict[tuple[str, str], float]` and `contact_mohm: dict[tuple[str, str], float]`. Methods:
    - `def sheet(self, variant: str, magic_layer: str) -> float` (mOhm/sq)
    - `def contact(self, variant: str, magic_via: str) -> float` (mOhm per cut)
    - Both raise `ConfigError` for an unknown pair.
  - `def read_magic_rules(path: Path, style: str) -> MagicRules`

Parsing:

- Read only from the `style <style> variants (...)` line to the next
  `style` line or `end`.
- Track the current variant set. `variants (a),(b)` gives `{"a", "b"}`,
  `()` gives the typical variant `""`, and `*` gives every variant listed
  on the style line.
- `resist (types)/<layer> <value>` records under `<layer>`. `contact
  <name> <value>` records under `<name>`. Each is recorded for every
  variant in the current set.

- [ ] **Step 1: Write the failing tests**

```python
R = read_magic_rules(Path("~/pdk/IHP-Open-PDK/ihp-sg13cmos5l/libs.tech/magic/ihp-sg13cmos5l-extract.tech").expanduser(), "ngspice")

@pytest.mark.parametrize("variant,layer,value", [("", "metal3", 88), ("hrhc", "metal3", 103),
    ("hrlc", "metal4", 103), ("lrhc", "metal3", 73), ("lrlc", "metal1", 85), ("hrhc", "metal5", 21)])
def test_sheet(variant, layer, value):
    assert R.sheet(variant, layer) == value

@pytest.mark.parametrize("variant,via,value", [("", "via1", 9000), ("hrhc", "via1", 20000),
    ("lrhc", "via3", 5000), ("hrhc", "via4", 4000), ("lrlc", "via4", 1000)])
def test_contact(variant, via, value):
    assert R.contact(variant, via) == value
```

- [ ] **Step 2: Run them to make sure they fail**

Run: `uv run pytest tests/test_magic_rules.py -v`
Expected: FAIL.

- [ ] **Step 3: Implement `magic_rules.py`.**

- [ ] **Step 4: Run the tests to make sure they pass**

Run: `uv run pytest tests/test_magic_rules.py -v`
Expected: PASS.

- [ ] **Step 5: Commit** with the message "Parse Magic sheet and via resistance by RC variant".

---

### Task 6: Runtime Magic capacitance extraction

**Files:**
- Create: `src/longhaul/magic_cap.py`, `tests/test_magic_cap.py`

**Interfaces:**
- Produces:
  - `@dataclass(frozen=True) class CapGeometry`, with fields:
    - `layer: str` (Magic name, such as `metal4`)
    - `width_um: float`, `spacing_um: float`
    - `below: str | None` (a Magic layer, or `None` for FOX/substrate) and `above: str | None` (`None` for none)
    - `variant: str`
  - `@dataclass(frozen=True) class CapPerUm`, with fields `couple_af: float` (both neighbors), `down_af: float`, `up_af: float` and `sub_af: float`, all in aF/um. Property `total_af -> float`.
  - `def extract_cap_per_um(geom: CapGeometry, magicrc: Path, style: str, cache_dir: Path, magic_id: str) -> CapPerUm`
  - `def magic_identity() -> str`: `magic --version` output plus the sha256 of the `magic` executable.

**Algorithm.** The structure was proven during planning, in
`/tmp/claude-1000/s/249140189354/scratchpad/magic/ext.tcl`.

1. Round `width_um` and `spacing_um` to 0.001 um before keying and drawing.
2. Write a Tcl script that runs `drc off` and `load capt -silent`, then
   paints, with `box <x0>um <y0>um <x1>um <y1>um; paint <layer>`:
   - `sig` at x 0 to W;
   - `nl` at x −S−W to −S;
   - `nr` at x W+S to 2W+S;
   - all three for y 0 to L.
3. If `below` is set, paint a sheet of it with
   x from −20−S−W to 20+2W+S and y from −20 to L+20. Do the same for
   `above`.
4. Label the shapes `sig`, `nl`, `nr`, `gp` (below) and `op` (above) with
   `label <name> c <layer>`.
5. Run `extract style <style>(<variant>)`, `extract all`,
   `ext2spice cthresh 0`, `ext2spice rthresh 0`, `ext2spice`, then `quit -noprompt`.
6. Run this for L = 100 and L = 200, in a temporary directory.
7. Parse `capt.spice` lines `C<n> <a> <b> <value>f` where one end is
   `sig`. The other end gives the bucket: `nl`/`nr` go to couple, `gp` to
   down, `op` to up, and anything else to sub.
8. Each bucket is `(C200 − C100) / 100 um`, converted from fF/um to aF/um.
9. Cache the result as JSON at `cache_dir/magic/<sha256(geom, style, magic_id, sha256 of magicrc's directory tech files)>.json`.
10. A non-zero exit, or a missing `capt.spice`, raises `ConfigError` with
    the Magic log path.

- [ ] **Step 1: Write the failing tests** (all `@pytest.mark.slow`, using `tmp_path` as the cache):

```python
def test_metal4_over_metal3_min_spacing(tmp_path):
    c = extract(tmp_path, CapGeometry("metal4", 0.2, 0.21, "metal3", None, "hrhc"))
    assert c.couple_af == pytest.approx(2 * 253.93, rel=5e-3)
    assert c.down_af == pytest.approx(35.70, rel=5e-3)
    assert c.up_af == 0 and abs(c.sub_af) < 0.1

def test_coupling_follows_magic_sidewall_rule(tmp_path):
    c = extract(tmp_path, CapGeometry("metal4", 0.2, 2.1, "metal3", None, "hrhc"))
    assert c.couple_af / 2 == pytest.approx(68.814 / (2.1 + 0.061), rel=5e-3)
    assert c.down_af == pytest.approx(102.23, rel=5e-3)

def test_fox_with_topmetal_above(tmp_path):
    c = extract(tmp_path, CapGeometry("metal4", 0.2, 0.21, None, "metal5", "hrhc"))
    assert c.up_af == pytest.approx(19.00, rel=1e-2)
    assert c.sub_af == pytest.approx(3.54, rel=2e-2) and c.down_af == 0

def test_second_call_is_cached(tmp_path, monkeypatch):
    g = CapGeometry("metal4", 0.2, 0.21, "metal3", None, "hrhc")
    first = extract(tmp_path, g)
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("Magic re-run"))
    assert extract(tmp_path, g) == first
```

`extract(tmp, g)` is a test helper that calls `extract_cap_per_um` with the
config's `magicrc` and style and with `magic_identity()`.

- [ ] **Step 2: Run them to make sure they fail**

Run: `uv run pytest tests/test_magic_cap.py -v -m slow`
Expected: FAIL.

- [ ] **Step 3: Implement `magic_cap.py`.**

- [ ] **Step 4: Run the tests to make sure they pass**

Run: `uv run pytest tests/test_magic_cap.py -v -m slow`
Expected: PASS.

- [ ] **Step 5: Commit** with the message "Extract wire capacitance per um with Magic at runtime".

---

### Task 7: Route inputs and the wire model

**Files:**
- Create: `src/longhaul/model.py`, `tests/test_model.py`

**Interfaces:**
- Consumes: `Config`, `Catalog`, `Cell`, `LayerStack`, `MagicRules`, `CapGeometry`, `CapPerUm`, `extract_cap_per_um`, `Pvt`, `RouteError`
- Produces:
  - `@dataclass(frozen=True) class RouteInputs`: exactly the fields in spec 7.8 (no `max_tran_ns`), in that order.
  - `def resolve_over(stack: LayerStack, layer: str, value: str) -> str`: `"top"` becomes `stack.top()`, or `"none"` when `layer` is the top layer.
  - `def default_route(cfg, catalog, stack) -> RouteInputs`: config defaults, with vth as `catalog.vths()[0]` and drive as `catalog.nearest_drive(...)`.
  - `def validate_route(cfg, catalog, stack, route) -> None`: raises `RouteError` naming the field when:
    - the cell is unknown;
    - `length_um <= 0`;
    - a factor or `supply_pin_ohms` is below its `Range.min` (the max is user-editable and not checked);
    - `via_cuts` is not one of the choices;
    - `ground_plane` is neither `"FOX"` nor a layer strictly below `layer`;
    - `over_layer` is neither `"none"` nor a layer strictly above `layer`.
  - `@dataclass(frozen=True) class WireModel`, with fields:
    - `width_um: float`, `spacing_um: float`, `cuts: int`
    - `r_ohm_per_um: float`, `c_f_per_um: float` (after `cap_multiplier`)
    - `cap: CapPerUm`
    - `via_up_ohm: float` (route cell's pin layer → routing layer)
    - `via_down_ohm: float` (routing layer → a repeater's input pin layer)
    - `via_down_end_ohm: float` (routing layer → the end-load cell's input pin layer)
  - `def wire_model(cfg, pvt, catalog, stack, rules, route: RouteInputs, cap_fn: Callable[[CapGeometry], CapPerUm]) -> WireModel`. The cell is `catalog.get(route.vth, route.family, route.drive)`, and the end-load cell is `catalog.get(route.vth, cfg.end_load_family, cfg.end_load_drive)`.

Formulas (spec 7.4):

- `W = width_factor × layer.min_width_um`
- `S = spacing_factor × layer.min_spacing(W)`
- `cuts = max(via_cuts, layer.min_cuts(W))`
- `r = sheet(rc_corner, magic_layers[layer]) / 1000 × (1 + tc1[layer] × 1e-6 × (pvt.temperature − tc_reference_c)) / W`
- `c = cap.total_af × 1e-18 × cap_multiplier`
- Each via stack is `Σ contact(rc_corner, magic_vias[v]) / 1000 / cuts` over `stack.vias_between(cell.pin_layer, layer)`.
- The geometry maps `FOX` to `below=None` and `"none"` to `above=None`.

- [ ] **Step 1: Write the failing tests.** `setup` is the tuple `(cfg, pvt, catalog, stack, rules)` from the real config. Use a fake `cap_fn` that returns `CapPerUm(500.0, 40.0, 0.0, 0.0)`:

```python
def test_metal4_min_width_at_ss(setup):
    w = wire_model(*setup, route(layer="Metal4"), cap_fn=fake_cap)
    assert w.width_um == pytest.approx(0.20) and w.spacing_um == pytest.approx(0.21)
    assert w.r_ohm_per_um == pytest.approx(0.103 / 0.2 * (1 + 3500e-6 * (125 - 26.85)))   # 0.691915
    assert w.c_f_per_um == pytest.approx(540e-18 * 1.1)
    assert (w.cuts, w.via_up_ohm, w.via_down_ohm) == (1, pytest.approx(60.0), pytest.approx(60.0))

def test_two_cuts_and_wide_wire(setup):
    assert wire_model(*setup, route(via_cuts=2), cap_fn=fake_cap).via_up_ohm == pytest.approx(30.0)
    w = wire_model(*setup, route(width_factor=7.0, via_cuts=1), cap_fn=fake_cap)   # W = 1.4 um
    assert (w.cuts, w.via_up_ohm) == (2, pytest.approx(30.0))
    assert wire_model(*setup, route(width_factor=2.0), cap_fn=fake_cap).spacing_um == pytest.approx(0.24)

def test_topmetal_and_metal1_vias(setup):
    assert wire_model(*setup, route(layer="TopMetal1", ground_plane="Metal4", over_layer="none"), cap_fn=fake_cap).via_up_ohm == pytest.approx(64.0)
    assert wire_model(*setup, route(layer="Metal1", ground_plane="FOX", over_layer="TopMetal1"), cap_fn=fake_cap).via_up_ohm == 0.0

def test_resolve_over_and_default_route(setup):
    cfg, catalog, stack = ...
    assert resolve_over(stack, "Metal4", "top") == "TopMetal1"
    assert resolve_over(stack, "TopMetal1", "top") == "none"
    r = default_route(cfg, catalog, stack)
    assert (r.family, r.drive, r.layer, r.over_layer, r.length_um, r.end_load) == ("buf", 4, "Metal4", "TopMetal1", 5000.0, True)

@pytest.mark.parametrize("change,field", [({"length_um": 0}, "length_um"), ({"width_factor": 0.5}, "width_factor"),
    ({"ground_plane": "Metal4"}, "ground_plane"), ({"over_layer": "Metal3"}, "over_layer"), ({"via_cuts": 3}, "via_cuts"),
    ({"drive": 3}, "drive")])
def test_validate_route_rejects(setup, change, field):
    with pytest.raises(RouteError, match=field):
        validate_route(cfg, catalog, stack, replace(default_route(cfg, catalog, stack), **change))
```

- [ ] **Step 2: Run them to make sure they fail**

Run: `uv run pytest tests/test_model.py -v`
Expected: FAIL.

- [ ] **Step 3: Implement `model.py`.**

- [ ] **Step 4: Run the tests to make sure they pass**

Run: `uv run pytest tests/test_model.py -v`
Expected: PASS.

- [ ] **Step 5: Commit** with the message "Resolve route inputs into a wire and via electrical model".

---

### Task 8: Deck builder

**Files:**
- Create: `src/longhaul/deck.py`, `tests/test_deck.py`

**Interfaces:**
- Consumes: `Config`, `Pvt`, `Thresholds`, `Cell`, `Catalog`, `RouteInputs`, `WireModel`
- Produces:
  - `@dataclass(frozen=True) class Deck`, with fields:
    - `text: str`, `edge: str` (the input edge, `"rise"` or `"fall"`), `n_stages: int`, `tstop_s: float`
    - `names: tuple[str, ...]`: `("delay", "tr_1", …, "tr_N")`
    - `derate: float`
  - `def ramp_seconds(cell: Cell, th: Thresholds, edge: str) -> float`: `min_slew_<edge>_in × time_unit_s × slew_derate / ((upper − lower) / 100)`, with that edge's thresholds.
  - `def stage_edges(cell: Cell, n_stages: int, edge: str) -> tuple[str, ...]`: the edge arriving at the end of each stage.
  - `def initial_tstop(wire: WireModel, route: RouteInputs, n_stages: int, ramp_s: float) -> float`: `200e-12 + ramp_s + 3 × n_stages × (0.5 × R_stage × C_stage + 200e-12)`, where `R_stage = r × L/N + via_up + via_down` and `C_stage = c × L/N`.
  - `def build_deck(cfg, pvt, th, catalog, route, wire, n_stages: int, edge: str, tstop_s: float | None = None) -> Deck`

**Deck contents** (spec 7.5 and 7.6, in this order):

1. A title line.
2. `.control` with one `pre_osdi <path>` per OSDI file, then `.endc`.
3. `.option TEMP=<T>`, then each `.lib <path> <section.format(corner=pvt.corner.lower())>` and each `.include <netlist>`.
4. `VDD vdd 0 <V>`.
5. Input `VIN in 0 PWL(0 <v0> 100p <v0> <100p+ramp> <v1>)`. A rising edge goes 0→V and a falling edge V→0.
6. **Cells.** Stage k (1…N) uses the route's cell. Its input is `in` for k=1, else `p{k-1}`; its output is `o{k}`.
   - When `supply_pin_ohms > 0`: `Rvp{k} vdd vp{k} R` and `Rvg{k} vg{k} 0 R`, and the cell's supply pins connect to `vp{k}` and `vg{k}`. When it is 0, they connect to `vdd` and `0`.
   - Ports are written in `subckt_ports` order, mapped by name.
7. **Wire of stage k.**
   - `Rup{k} o{k} w{k}_0 <via_up>`, or the node is named `w{k}_0` directly when the value is 0.
   - Then m = ceil(L/N / max_pi_segment_um) pi sections from `w{k}_{i}` to `w{k}_{i+1}`: `Ca{k}_{i}` and `Cb{k}_{i}` of `c·Lseg/2` each, and `R{k}_{i}` of `r·Lseg`.
   - Then `Rdn{k} w{k}_m p{k} <via_down>` into the next cell's input pin `p{k}`. The last stage uses `via_down_end`.
   - The last stage gets `Rdn` into the end-load pin when `end_load` is on. Otherwise its end is `w{N}_m` and has no `Rdn`.
8. **End load.** The end-load cell is `catalog.get(route.vth, cfg.end_load_family, cfg.end_load_drive)`, with its own supply resistors. Its output goes to node `eo`, left open.
9. **Experimental pull.** When `cfg.pull_ohms > 0`, every wire capacitor of stage k goes to `g{k}` instead of `0`, and `Rpull{k} g{k} 0 <pull_ohms>` is added.
10. `.control`, then `tran <tstep> <tstop> 0 <tmax>` with `tstep = tmax = tran_step_ps`, both written as `f"{tran_step_ps:g}p"` (`10p`), then the meas lines, then `.endc` and `.end`.

**Measurements.**

- `tr_k` at the end node of stage k (`p{k}`, or `w{N}_m`), for the edge in `stage_edges()`:
  - rise: `meas tran tr_k trig v(n) val=<lo·V> rise=1 targ v(n) val=<hi·V> rise=1`
  - fall: `trig val=<hi·V> fall=1 targ val=<lo·V> fall=1`
- `delay`: `trig v(in) val=<V·input_pct/100>` on the input edge, `targ` on the target (the last stage's end node) at its arriving edge, with `val = X%·V` for a rise or `(100−X)%·V` for a fall, where X = `delay_target_swing_pct`.

- [ ] **Step 1: Write the failing tests** (pure text checks, no ngspice):

```python
def test_ramp_is_31ps(ctx):
    assert ramp_seconds(ctx.buf4, ctx.th, "rise") == pytest.approx(0.0186e-9 / 0.6)

def test_stage_edges():
    assert stage_edges(inv4, 3, "rise") == ("fall", "rise", "fall")
    assert stage_edges(buf4, 3, "fall") == ("fall", "fall", "fall")

def test_two_stage_buf_structure(ctx):
    d = build_deck(..., route(length_um=5000), wire, n_stages=2, edge="rise")
    t = d.text
    assert d.names == ("delay", "tr_1", "tr_2")
    assert len(re.findall(r"^R1_\d+ ", t, re.M)) == 50 and len(re.findall(r"^R2_\d+ ", t, re.M)) == 50
    assert sum_values(t, r"^R1_\d+ ") == pytest.approx(wire.r_ohm_per_um * 2500)
    assert sum_values(t, r"^C[ab]1_\d+ ") == pytest.approx(wire.c_f_per_um * 2500)
    assert re.search(r"^Rup1 o1 w1_0 60", t, re.M) and re.search(r"^Rdn2 w2_50 p2 60", t, re.M)
    assert len(re.findall(r"^Rv[pg]\d+ ", t, re.M)) == 2 * 2 and re.search(r"^Rv[pg]L ", t, re.M)   # end load too
    assert "pre_osdi" in t and "mos_ss" in t and "tran 10p" in t and re.search(r"tran 10p \S+ 0 10p", t)

def test_zero_supply_ohms_connects_directly(ctx):
    assert not re.search(r"^Rv[pg]", build_deck(..., route(supply_pin_ohms=0.0), ...).text, re.M)

def test_delay_target_swing(ctx):
    # inv, N=3, rising input → falling arrival; X=90 → target 10% of 1.08 V
    assert "targ v(p3) val=0.108 fall=1" in build_deck(..., cfg_with_swing(90), inv_route, n_stages=3, edge="rise").text

def test_no_end_load_ends_open(ctx):
    d = build_deck(..., route(end_load=False), wire, n_stages=1, edge="rise")
    assert "Rdn1" not in d.text and "v(w1_100)" in d.text

def test_pull_ohms_adds_stage_nodes(ctx):
    t = build_deck(cfg_with_pull(500.0), ..., n_stages=2, edge="rise").text
    assert re.search(r"^Rpull1 g1 0 500", t, re.M) and re.search(r"^Rpull2 g2 0 500", t, re.M)
```

`ctx` is a module fixture holding the real cfg, pvt, th and catalog, plus
the `WireModel` for Metal4 at minimum width. It is built through
`wire_model` with the fake `cap_fn`, so no Magic is needed.
`sum_values(text, pattern)` sums the last numeric field of the matching
lines, parsing SPICE suffixes (f, p, n, u, m, k).

- [ ] **Step 2: Run them to make sure they fail**

Run: `uv run pytest tests/test_deck.py -v`
Expected: FAIL.

- [ ] **Step 3: Implement `deck.py`.** Write numbers with `repr`-level precision (`{:.6e}` for C, `{:.6g}` for R and V). Name the end load's supply resistors `RvpL` and `RvgL`.

- [ ] **Step 4: Run the tests to make sure they pass**

Run: `uv run pytest tests/test_deck.py -v`
Expected: PASS.

- [ ] **Step 5: Commit** with the message "Build rise and fall SPICE decks for N repeated stages".

---

### Task 9: ngspice runner, measurement check and tech loading

**Files:**
- Create: `src/longhaul/ngspice.py`, `src/longhaul/tech.py`, `tests/test_ngspice.py`, `tests/test_tech.py`

**Interfaces:**
- Consumes: `Deck`, everything in Tasks 1–7, `SimulationFailed`, `ConfigError`
- Produces:
  - `ngspice.py`:
    - `class CancelToken`, with `cancel() -> None`, `property cancelled -> bool`, and `track(proc: subprocess.Popen) -> None`. A tracked process is killed on `cancel()`.
    - `def parse_measurements(stdout: str, names: Sequence[str]) -> dict[str, float]`: matches `^\s*(\w+)\s*=\s*(\S+)` case-insensitively and returns only the names asked for. Any name missing or non-finite raises `SimulationFailed` listing the missing names.
    - `@dataclass(frozen=True) class RunOutput: values: dict[str, float]; stdout: str; seconds: float`
    - `def run_deck(deck: Deck, workdir: Path, cancel: CancelToken | None) -> RunOutput`: writes `workdir/<edge>.sp` and runs `ngspice -b <edge>.sp` with `cwd=workdir`. It writes `<edge>.log` and parses the output. Cancellation raises `SimulationFailed("cancelled")`.
    - `def run_with_retry(make_deck: Callable[[float | None], Deck], workdir: Path, cancel, retries: int = 3) -> tuple[Deck, RunOutput]`: on `SimulationFailed` (not cancelled) it rebuilds with `tstop × 2`, up to `retries` times, then re-raises.
    - `def ngspice_identity() -> str`: the `ngspice --version` text, the sha256 of the PATH `ngspice` file, and, if that file starts with `#!`, the sha256 of `ngspice.bin` beside it when present.
  - `tech.py`:
    - `@dataclass(eq=False) class Tech`, with fields:
      - `cfg: Config`, `pvt: Pvt`, `th: Thresholds`, `catalog: Catalog`, `stack: LayerStack`, `rules: MagicRules`
      - `file_hashes: dict[str, str]`, `ngspice_id: str`, `magic_id: str`
      - `cache_dir: Path`, `workers: int`
    - `Tech` methods:
      - `def cap(self, geom: CapGeometry) -> CapPerUm`, which calls `extract_cap_per_um` with its cache.
      - `def wire(self, route: RouteInputs) -> WireModel`
    - `def load_tech(config_path: Path, cache_dir: Path | None = None, workers: int | None = None) -> Tech`. Each failure is a `ConfigError` naming it. It checks that:
      - `ngspice` and `magic` are on the PATH (`shutil.which`);
      - every configured file exists;
      - every routing layer has an entry in `magic_layers` and `tc1_ppm_per_k`, `FOX` is in `magic_layers`, and every cut layer is in `magic_vias`;
      - the config's default `layer`, `ground_plane` and `over_layer` are valid for the stack (`"top"` allowed);
      - the end-load cell (`end_load_family`, `end_load_drive`) exists for every catalog Vth.

      `workers` defaults to `os.cpu_count()`, and `file_hashes` comes from Task 10's `input_file_hashes`.

    Build Task 10's `cache.py` first, then come back to `load_tech`.
    Alternatively, give `load_tech` an injected hash function and do
    Task 10 next. Either way, commit only when both tests pass.

- [ ] **Step 1: Write the failing tests**

```python
OK = "delay               =  3.37198e-10 targ=  4.4e-10 trig=  1.0e-10\ntr_1 = 2.1e-10 targ= 1 trig= 1\n"
def test_parse_ok():
    assert parse_measurements(OK, ["delay", "tr_1"]) == {"delay": 3.37198e-10, "tr_1": 2.1e-10}
def test_missing_meas_raises_even_on_clean_exit():
    with pytest.raises(SimulationFailed, match="tr_2"):
        parse_measurements(OK + "Error: measure  tr_2  (TRIG) : out of interval\n", ["delay", "tr_1", "tr_2"])
def test_nonfinite_rejected():
    with pytest.raises(SimulationFailed):
        parse_measurements("delay = nan\n", ["delay"])
def test_retry_doubles_tstop(tmp_path, monkeypatch):   # fake run_deck: fails until tstop >= 4 ns
    ...
    deck, _ = run_with_retry(lambda t: make(t or 1e-9), tmp_path, None)
    assert deck.tstop_s == pytest.approx(4e-9)

# tests/test_tech.py
def test_missing_ngspice_named(monkeypatch):
    monkeypatch.setenv("PATH", "/nonexistent")
    with pytest.raises(ConfigError, match="ngspice"):
        load_tech(CONFIG)
def test_missing_file_named(tmp_path):
    with pytest.raises(ConfigError, match="no_such.osdi"):
        load_tech(config_with_osdi(tmp_path, "/tmp/no_such.osdi"))
def test_unmapped_layer_named(tmp_path):
    with pytest.raises(ConfigError, match="Metal3"):
        load_tech(config_without_magic_layer(tmp_path, "Metal3"))
def test_missing_end_load_cell_named(tmp_path):
    with pytest.raises(ConfigError, match="end_load"):
        load_tech(config_with_end_load_drive(tmp_path, 3))

@pytest.mark.slow
def test_one_stage_deck_runs(tech, tmp_path):
    route = default_route(tech.cfg, tech.catalog, tech.stack)
    deck, out = run_with_retry(lambda t: build_deck(..., replace(route, length_um=1000), tech.wire(...), 1, "rise", t), tmp_path, None)
    assert set(out.values) == {"delay", "tr_1"} and all(0 < v < 5e-9 for v in out.values.values())
```

Add a session `tech` fixture in `conftest.py`:
`load_tech(CONFIG, cache_dir=tmp_path_factory.mktemp("cache"))`, marked slow.

- [ ] **Step 2: Run them to make sure they fail**

Run: `uv run pytest tests/test_ngspice.py tests/test_tech.py -v`
Expected: FAIL.

- [ ] **Step 3: Implement `ngspice.py` and `tech.py`.**

- [ ] **Step 4: Run the tests to make sure they pass**

Run: `uv run pytest tests/test_ngspice.py tests/test_tech.py -v -m "slow or not slow"`
Expected: PASS.

- [ ] **Step 5: Commit** with the message "Run ngspice with measurement checks and stop-time retry; load Tech".

---

### Task 10: Cache keys, file closure, atomic publish and stores

**Files:**
- Create: `src/longhaul/cache.py`, `tests/test_cache.py`

**Interfaces:**
- Produces:
  - `def file_closure(paths: Iterable[Path]) -> list[Path]`: the given files plus every file they pull in, recursively and sorted.
    - `.include "<f>"`, `.inc` and `.lib "<f>" <section>` (two arguments) are includes. Quotes are optional and paths resolve against the including file's directory.
    - `.lib <name>` with one argument is a section header, not an include.
    - SPICE keywords are case-insensitive.
  - `def input_file_hashes(cfg: Config) -> dict[str, str]`: sha256 of every Liberty file found, every LEF, the closure of the netlists and model libraries, every OSDI file and the Magic tech file. The key is the absolute path.
  - `def probe_key(tech: Tech, route: RouteInputs, n_stages: int) -> str`: sha256 of canonical JSON (`sort_keys=True`) holding:
    - `dataclasses.asdict(route)` and `n_stages`;
    - `pull_ohms`, `delay_target_swing_pct`, `max_pi_segment_um`, `tran_step_ps`, `rc_corner`, `magic_style`;
    - `tech.pvt`, `tech.file_hashes`, `tech.ngspice_id`, `tech.magic_id`;
    - `longhaul.__version__`.
  - `def publish_atomic(staging: Path, final: Path) -> bool`: `os.rename(staging, final)`. When `final` already exists, it removes `staging` and returns False. `staging` must be a sibling of `final`.
  - `def append_jsonl(path: Path, record: dict) -> None`: opens in append mode, takes `fcntl.flock(LOCK_EX)`, writes one line, flushes and fsyncs.

- [ ] **Step 1: Write the failing tests**

```python
def test_closure_follows_model_includes():
    lib = Path("~/pdk/IHP-Open-PDK/ihp-sg13cmos5l/libs.tech/ngspice/models/cornerMOSlv.lib").expanduser()
    names = {p.name for p in file_closure([lib])}
    assert {"cornerMOSlv.lib", "sg13g2_moslv_mod.lib", "sg13g2_moslv_parm.lib"} <= names

def test_included_file_change_changes_hash(tmp_path):
    (tmp_path / "top.lib").write_text('.LIB tt\n.include "inner.lib"\n.ENDL tt\n')
    (tmp_path / "inner.lib").write_text("* a\n")
    a = hashes_of(file_closure([tmp_path / "top.lib"]))
    (tmp_path / "inner.lib").write_text("* b\n")
    assert hashes_of(file_closure([tmp_path / "top.lib"])) != a

def test_probe_key_ignores_limit_and_tracks_inputs(fake_tech):
    r = route()
    assert probe_key(fake_tech, r, 3) == probe_key(fake_tech, r, 3)
    assert probe_key(fake_tech, r, 3) != probe_key(fake_tech, r, 4)
    assert probe_key(fake_tech, r, 3) != probe_key(fake_tech, replace(r, spacing_factor=2.0), 3)
    assert "max_tran" not in json.dumps(dataclasses.asdict(r))

def test_concurrent_publish_leaves_one_complete_dir(tmp_path):
    def worker(i):
        s = tmp_path / f".staging-{i}"; s.mkdir(); (s / "result.json").write_text(json.dumps({"i": i}))
        return publish_atomic(s, tmp_path / "KEY")
    with ThreadPoolExecutor(8) as ex:
        results = list(ex.map(worker, range(8)))
    assert results.count(True) == 1
    assert json.loads((tmp_path / "KEY/result.json").read_text())["i"] in range(8)
    assert not list(tmp_path.glob(".staging-*"))

def test_append_jsonl_lines_intact(tmp_path):
    with ThreadPoolExecutor(8) as ex:
        list(ex.map(lambda i: append_jsonl(tmp_path / "s.jsonl", {"i": i, "pad": "x" * 5000}), range(64)))
    assert sorted(json.loads(l)["i"] for l in (tmp_path / "s.jsonl").read_text().splitlines()) == list(range(64))
```

`fake_tech` is a `types.SimpleNamespace` with the attributes `probe_key`
reads.

- [ ] **Step 2: Run them to make sure they fail**

Run: `uv run pytest tests/test_cache.py -v`
Expected: FAIL.

- [ ] **Step 3: Implement `cache.py`.**

- [ ] **Step 4: Run the tests to make sure they pass**

Run: `uv run pytest tests/test_cache.py -v`
Expected: PASS.

- [ ] **Step 5: Commit** with the message "Hash simulation inputs, publish probes atomically, append locked JSONL".

---

### Task 11: simulate(): one probe, both edges in parallel, cached

**Files:**
- Create: `src/longhaul/probe.py`, `tests/test_probe.py`

**Interfaces:**
- Consumes: `Tech`, `RouteInputs`, `build_deck`, `initial_tstop`, `ramp_seconds`, `run_with_retry`, `CancelToken`, `probe_key`, `publish_atomic`, `append_jsonl`, `SimulationFailed`
- Produces:
  - `@dataclass(frozen=True) class ProbeResult`, with fields:
    - `key: str`, `n_stages: int`, `stage_length_um: float`
    - `delay_rise_s: float`, `delay_fall_s: float`
    - `tran_rise_s: tuple[float, ...]` and `tran_fall_s: tuple[float, ...]`: N each, in seconds, in Liberty table units (measured ÷ derate)
    - `run_dir: Path`, `seconds: float`, `ngspice_runs: int`, `cached: bool`

    Methods: `def worst_tran_s(self) -> float`, `def to_json(self) -> dict`, and `@classmethod from_json(cls, d, run_dir, cached=True)`.
  - `def simulate(tech: Tech, route: RouteInputs, n_stages: int, cancel: CancelToken | None = None) -> ProbeResult`

**Behavior.**

1. Compute the key. A hit is `probes/<key>/result.json`: return it with
   `cached=True` and run nothing.
2. On a miss, make the staging directory
   `probes/.staging-<key>-<uuid>`. Submit the rise and fall
   `run_with_retry` calls to a 2-thread executor at the same time.
3. When both succeed, write `result.json` and `publish_atomic`. Append the
   probe to `probes.jsonl` only when it actually published.
4. On `SimulationFailed`, move the staging directory to
   `probes/failed/<key>-<uuid>` (unless cancelled, in which case remove
   it) and re-raise with `log_paths` filled in.

- [ ] **Step 1: Write the failing tests**

```python
@pytest.mark.slow
def test_probe_runs_both_edges_and_caches(tech):
    r = replace(default_route(tech.cfg, tech.catalog, tech.stack), length_um=2000.0)
    p = simulate(tech, r, 2)
    assert not p.cached and p.ngspice_runs >= 2 and len(p.tran_rise_s) == len(p.tran_fall_s) == 2
    assert 0 < p.delay_rise_s < 5e-9 and 0 < p.delay_fall_s < 5e-9
    assert (p.run_dir / "rise.sp").exists() and (p.run_dir / "fall.sp").exists()
    again = simulate(tech, r, 2)
    assert again.cached and again.delay_rise_s == p.delay_rise_s

def test_failed_probe_not_published(fake_tech_with_failing_runner):
    with pytest.raises(SimulationFailed):
        simulate(fake_tech_with_failing_runner, route(), 1)
    assert not [d for d in (cache / "probes").iterdir() if d.name not in ("failed",)]
    assert list((cache / "probes/failed").iterdir())

def test_cancel_removes_staging(fake_tech_with_blocking_runner):
    token = CancelToken(); threading.Timer(0.1, token.cancel).start()
    with pytest.raises(SimulationFailed, match="cancelled"):
        simulate(fake_tech_with_blocking_runner, route(), 1, token)
    assert not list((cache / "probes").glob(".staging-*"))
```

For the fake-runner tests, monkeypatch `longhaul.probe.run_with_retry`.

- [ ] **Step 2: Run them to make sure they fail**

Run: `uv run pytest tests/test_probe.py -v -m "slow or not slow"`
Expected: FAIL.

- [ ] **Step 3: Implement `probe.py`.**

- [ ] **Step 4: Run the tests to make sure they pass**

Run: `uv run pytest tests/test_probe.py -v -m "slow or not slow"`
Expected: PASS.

- [ ] **Step 5: Commit** with the message "Simulate a probe as two parallel ngspice runs with an atomic cache".

---

### Task 12: solve(): smallest passing N by batched upward scan

**Files:**
- Create: `src/longhaul/solve.py`, `tests/test_solve.py`

**Interfaces:**
- Consumes: `Tech`, `RouteInputs`, `simulate`, `ProbeResult`, `CancelToken`, `validate_route`, `append_jsonl`, `SimulationFailed`
- Produces:
  - `@dataclass(frozen=True) class SolveResult`, with fields:
    - `route: RouteInputs`, `max_tran_s: float`
    - `status: str`: one of `"met"`, `"cannot_meet"`, `"failed"`, `"cancelled"`
    - `n_stages: int | None`, `probe: ProbeResult | None`
    - `best_n: int | None`, `best_worst_tran_s: float | None`
    - `probe_keys: tuple[str, ...]`, `simulated: int`, `cached: int`, `ngspice_runs: int`
    - `seconds: float`
    - `cell_count: int | None`, `cell_area_um2: float | None`
    - `error: str | None`

    Method: `def to_json(self) -> dict`.
  - `def solve(tech, route, max_tran_ns: float, cancel=None, progress: Callable[[str], None] | None = None, simulate_fn=simulate) -> SolveResult`

**Algorithm** (spec 7.7):

1. Run `validate_route`.
2. Set `B = max(1, tech.workers // 2)`.
3. Take N = 1…B, then B+1…2B, and so on, capped at `max_stages`. Run each
   batch's probes concurrently in a `B`-thread executor, and wait for the
   whole batch.
4. If any probe in the batch passes (`worst_tran_s() <= max_tran_s`),
   return the smallest passing N with status `met`.
5. If none passes through `max_stages`, return `cannot_meet` with the best
   (lowest) worst transition and its N.
6. A `SimulationFailed` gives `failed` with the message. Cancellation
   (checked before each batch, and passed to probes) gives `cancelled`.
7. `cell_count = n_stages`, and `cell_area_um2 = n × width_um × height_um`
   of the cell.
8. Every return appends `to_json()` to `solves.jsonl`, including cancelled
   and fully cached solves.

- [ ] **Step 1: Write the failing tests** (fake `simulate_fn`, no ngspice). Write `fake(curve)` to return `ProbeResult`s whose `worst_tran_s()` equals `curve[N]` in ps × 1e-12, and to record the N values it was called with.

```python
def test_non_monotonic_returns_smallest_pass(tmp_tech):     # tmp_tech.workers = 4 → B = 2
    curve = {1: 50, 2: 30, 3: 18, 4: 22, 5: 19, 6: 17, 7: 16, 8: 15}
    r = solve(tmp_tech, route(), 0.020, simulate_fn=fake(curve))
    assert (r.status, r.n_stages) == ("met", 3)

def test_pass_hidden_behind_later_fail(tmp_tech):
    curve = {1: 50, 2: 40, 3: 30, 4: 25, 5: 19, 6: 21, 7: 18, 8: 17}
    assert solve(tmp_tech, route(), 0.020, simulate_fn=fake(curve)).n_stages == 5

def test_whole_batch_evaluated(tmp_tech):
    seen = []
    solve(tmp_tech, route(), 0.020, simulate_fn=fake({1: 10, 2: 30}, seen))
    assert sorted(seen) == [1, 2]                         # both of batch 1, nothing more

def test_cannot_meet_after_all_counts(tmp_tech):           # max_stages = 8
    curve = {n: 30 - n for n in range(1, 9)}
    r = solve(tmp_tech, route(), 0.010, simulate_fn=fake(curve))
    assert (r.status, r.best_n, r.best_worst_tran_s) == ("cannot_meet", 8, pytest.approx(22e-12))
    assert len(r.probe_keys) == 8

def test_records_every_solve(tmp_tech):
    solve(tmp_tech, route(), 0.020, simulate_fn=fake({1: 10}))
    rec = json.loads((tmp_tech.cache_dir / "solves.jsonl").read_text().splitlines()[-1])
    assert rec["status"] == "met" and rec["n_stages"] == 1 and rec["probe_keys"]

def test_invalid_route_raises(tmp_tech):
    with pytest.raises(RouteError):
        solve(tmp_tech, replace(route(), length_um=-1.0), 0.5, simulate_fn=fake({}))

def test_cancel(tmp_tech):
    tok = CancelToken(); tok.cancel()
    assert solve(tmp_tech, route(), 0.5, cancel=tok, simulate_fn=fake({1: 10})).status == "cancelled"

@pytest.mark.slow
def test_real_solve_meets_limit(tech):
    r = solve(tech, replace(default_route(tech.cfg, tech.catalog, tech.stack), length_um=3000.0), 0.5)
    assert r.status == "met" and r.probe.worst_tran_s() <= 0.5e-9
    if r.n_stages > 1:
        smaller = simulate(tech, r.route, r.n_stages - 1)      # cached
        assert smaller.worst_tran_s() > 0.5e-9
```

`tmp_tech` is a `SimpleNamespace` Tech stand-in with the real catalog and
stack, `cfg.max_stages = 8`, `workers = 4` and a `tmp_path` cache, so that
`validate_route` and cell sizes work.

- [ ] **Step 2: Run them to make sure they fail**

Run: `uv run pytest tests/test_solve.py -v -m "slow or not slow"`
Expected: FAIL.

- [ ] **Step 3: Implement `solve.py`.**

- [ ] **Step 4: Run the tests to make sure they pass**

Run: `uv run pytest tests/test_solve.py -v -m "slow or not slow"`
Expected: PASS.

- [ ] **Step 5: Commit** with the message "Solve the smallest passing stage count by batched upward scan".

---

### Task 13: Command line

**Files:**
- Create: `src/longhaul/cli.py`, `tests/test_cli.py`

**Interfaces:**
- Consumes: `load_tech`, `default_route`, `solve`, `SolveResult`, `ConfigError`, `RouteError`
- Produces: `def main(argv: list[str] | None = None) -> int`. It uses argparse with three subcommands, each taking `--config PATH` (required):
  - `check` prints:
    - the `PVT: SS 1.08 V 125.0 C` line;
    - the libraries;
    - each catalog cell as `vth family drive name`;
    - the warnings;
    - the routing layers with min width and spacing.

    It exits 0.
  - `solve [--set key=value ...] [--max-tran-ns X] [--json]` starts from `default_route` and `cfg.default_max_tran_ns`. `--set` keys are `RouteInputs` field names, converted to the field's type (`true`/`false` for bool). It prints a summary (status, N, stage length, rise and fall delay in ns, worst transition), or `SolveResult.to_json()` with `--json`.
  - `gui` opens the GUI (Task 14).

  `ConfigError` and `RouteError` print `error: <message>` to stderr and exit 2. An unknown `--set` key exits 2 with the valid names listed.

- [ ] **Step 1: Write the failing tests**

```python
def test_check_lists_catalog(capsys):
    assert main(["check", "--config", str(CONFIG)]) == 0
    out = capsys.readouterr().out
    assert "PVT: SS 1.08 V 125.0 C" in out and "std buf 4 sg13cmos5l_buf_4" in out and "TopMetal1" in out

def test_unknown_set_key(capsys):
    assert main(["solve", "--config", str(CONFIG), "--set", "bogus=1"]) == 2
    assert "length_um" in capsys.readouterr().err

def test_bad_route_value_exits_2(capsys):
    assert main(["solve", "--config", str(CONFIG), "--set", "length_um=-5"]) == 2

@pytest.mark.slow
def test_solve_json(capsys):
    assert main(["solve", "--config", str(CONFIG), "--set", "length_um=2000", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "met"
```

`check` needs ngspice and Magic on the PATH only through `load_tech`. Mark
the check test slow if `load_tech` fails without them in CI. Locally, all
four run.

- [ ] **Step 2: Run them to make sure they fail**

Run: `uv run pytest tests/test_cli.py -v -m "slow or not slow"`
Expected: FAIL.

- [ ] **Step 3: Implement `cli.py`.**

- [ ] **Step 4: Run the tests to make sure they pass**

Run: `uv run pytest tests/test_cli.py -v -m "slow or not slow"`
Expected: PASS.

- [ ] **Step 5: Commit** with the message "Add longhaul check and solve commands".

---

### Task 14: PyQt6 GUI

**Files:**
- Create: `src/longhaul/gui/__init__.py`, `src/longhaul/gui/widgets.py`, `src/longhaul/gui/main_window.py`, `tests/test_gui.py`
- Modify: `src/longhaul/cli.py` (the `gui` subcommand builds a `QApplication` and shows `MainWindow(load_tech(...))`)

**Interfaces:**
- Consumes: `Tech`, `RouteInputs`, `default_route`, `resolve_over`, `solve`, `SolveResult`, `CancelToken`, `RouteError`
- Produces:
  - `widgets.FloatSlider(QWidget)`. Its constructor is `(label: str, unit: str, rng: Range, decimals: int, log: bool = False)`. It has:
    - signal `valueChanged(float)`;
    - `value() -> float`, `setValue(float)`, `setBounds(min, max)`, `maximum() -> float`;
    - a child `QLineEdit` named `"max"`.

    The slider runs in 1000 integer steps. On `editingFinished`, the max
    box parses a float. If it isn't numeric, or isn't greater than the
    min, the box reverts to the current max. Otherwise the new max is set
    and the value is clamped into range.
  - `widgets.ChoiceSlider(QWidget)`. Its constructor is `(label: str, choices: Sequence[str])`. It has signal `changed(str)`, `value() -> str`, `setValue(str)` and `setChoices(Sequence[str], keep: str | None)`. It's a discrete slider with a label showing the current choice.
  - `main_window.MainWindow(QMainWindow)`. Its constructor is `(tech: Tech, solve_fn=solve, debounce_ms: int = 300)`. It has:
    - `route() -> RouteInputs`, `max_tran_ns() -> float`;
    - `result_text() -> str`, `status_text() -> str`;
    - `last_result: SolveResult | None`.

**Layout** (spec 7.10 sketch):

- **Window title:** `Long-haul delay · <first library name prefix> · <corner> <V> V <T> C`.
- **Cell:** a Vth combo box, family radio buttons and a drive `ChoiceSlider`.
- **Length:** a `QLineEdit` with a `QDoubleValidator` (> 0).
- **Sliders:**
  - Max transition, in ns, ranging from the selected cell's `min(min_slew_rise_in, min_slew_fall_in)` to its `max_slew`.
  - Layer, as a `ChoiceSlider` of `stack.names()`.
  - Plane and Over combo boxes.
  - Width, Spacing, Cap multiplier and Supply R, as `FloatSlider`s from the config ranges.
- **Via cuts:** radio buttons from `via_cut_choices`. Values below `layer.min_cuts(W)` are disabled, and the selection moves up.
- **End load:** a checkbox.
- **Results:** a label, a matplotlib `FigureCanvasQTAgg` bar chart of the worst transition per stage with a horizontal limit line, and a status label.

**Behavior.**

- **Family or Vth change:** the drive choices become `catalog.drives()`,
  keeping `nearest_drive`.
- **Layer change:**
  - Plane choices become the layers strictly below it plus `FOX`. If the
    current plane is no longer allowed, it moves to the highest allowed
    layer below.
  - Over choices become the layers strictly above it plus `none`. The
    current value is kept if allowed, otherwise it becomes `resolve_over(…, "top")`.
- **Any change** restarts a single-shot `QTimer(debounce_ms)`. On timeout,
  the running worker's token is cancelled and a new `SolveWorker(QThread)`
  starts, calling `solve_fn(tech, route, max_tran_ns, cancel=token, progress=...)`.
  - The `progress` signal updates the status line.
  - While solving, the results label gets a "(stale)" suffix.
  - On finish, if the token wasn't cancelled, the window stores
    `last_result`, refreshes the label as `"<N> stages · <len> um each ·
    delay rise <x> ns / fall <y> ns · worst transition <z> ns"` and redraws
    the chart.
  - `cannot_meet` and `failed` show their message in the status line.
  - A `RouteError` from `route()` validation shows in the status line and
    starts no solve.
- **Closing the window** cancels and waits for the worker.

- [ ] **Step 1: Write the failing tests** (pytest-qt, `QT_QPA_PLATFORM=offscreen` set in `conftest.py`). Use a fake `solve_fn` that returns a canned `SolveResult` and records the routes it received:

```python
def test_builds_with_defaults(qtbot, gui_tech):
    w = MainWindow(gui_tech, solve_fn=fake_solve, debounce_ms=0); qtbot.addWidget(w)
    r = w.route()
    assert (r.family, r.drive, r.layer, r.ground_plane, r.over_layer) == ("buf", 4, "Metal4", "Metal3", "TopMetal1")

def test_layer_change_moves_plane_and_over(qtbot, gui_tech):
    w = ...; w.layer_slider.setValue("Metal2")
    assert w.route().ground_plane == "Metal1" and w.route().over_layer == "TopMetal1"
    w.layer_slider.setValue("TopMetal1")
    assert w.route().over_layer == "none"

def test_max_box_reverts_and_clamps(qtbot):
    s = FloatSlider("Width", "x min", Range(1.0, 1.0, 10.0), 2); qtbot.addWidget(s)
    s.setValue(8.0); box = s.findChild(QLineEdit, "max")
    box.setText("abc"); box.editingFinished.emit(); assert s.maximum() == 10.0
    box.setText("0.5"); box.editingFinished.emit(); assert s.maximum() == 10.0
    box.setText("4"); box.editingFinished.emit(); assert (s.maximum(), s.value()) == (4.0, 4.0)

def test_change_triggers_solve_and_shows_result(qtbot, gui_tech):
    calls = []; w = MainWindow(gui_tech, solve_fn=fake_solve(calls), debounce_ms=0); qtbot.addWidget(w)
    w.length_edit.setText("3000"); w.length_edit.editingFinished.emit()
    qtbot.waitUntil(lambda: w.last_result is not None, timeout=3000)
    assert calls[-1].length_um == 3000.0 and "stages" in w.result_text()

def test_wide_wire_disables_one_cut(qtbot, gui_tech):
    w = ...; w.width_slider.setValue(7.0)
    assert not w.cut_buttons[1].isEnabled() and w.route().via_cuts == 2
```

`gui_tech` is a `SimpleNamespace` with the real cfg, catalog, stack, pvt
and th, so no ngspice or Magic is needed. Widgets that tests touch are
public attributes: `layer_slider`, `width_slider`, `length_edit` and
`cut_buttons` (a dict from cuts to `QRadioButton`).

- [ ] **Step 2: Run them to make sure they fail**

Run: `uv run pytest tests/test_gui.py -v`
Expected: FAIL.

- [ ] **Step 3: Implement `widgets.py`, `main_window.py` and the `gui` subcommand.**

- [ ] **Step 4: Run the tests to make sure they pass**

Run: `uv run pytest tests/test_gui.py -v`
Expected: PASS.

- [ ] **Step 5: Launch it by hand and see it work**

Run: `uv run longhaul gui --config configs/sg13cmos5l_slow.toml`
Expected: the window opens and a solve completes within a few seconds,
showing N, the delays and the chart. Moving the length cancels the solve
and starts another one.

- [ ] **Step 6: Commit** with the message "Add the PyQt6 GUI with debounced, cancellable solves".

---

### Task 15: Convergence tests and README

**Files:**
- Create: `tests/test_convergence.py`, `README.md` (replacing the placeholder)

**Interfaces:**
- Consumes: `load_tech`, `simulate`, `solve`, `default_route`

- [ ] **Step 1: Write the slow tests.** Use the production config, with Magic RC, on `Metal4`, a 3000 um route and `buf_4`.
  - Find N* with `solve` at `max_tran_ns=0.5`.
  - Using a `Tech` whose cfg is copied with `max_pi_segment_um=25.0`, then separately one with `tran_step_ps=5.0`, re-simulate N* and N*−1.
  - Assert the following, each with `rel=5e-3`:
    - the worst transition at N* matches the baseline;
    - `delay_rise_s` and `delay_fall_s` at N* match the baseline;
    - the chosen N stays N*, whenever the baseline's worst transitions at N* and N*−1 are each more than 0.5% away from 0.5 ns. Assert that this precondition holds, and pick another limit if it doesn't.
  - Add a test that `[experimental] pull_ohms = 500` runs and returns finite delays (the experiment hook works).

- [ ] **Step 2: Run them**

Run: `uv run pytest tests/test_convergence.py -v -m slow`
Expected: PASS. If one fails, report the numbers and do not loosen the
tolerance silently.

- [ ] **Step 3: Write the README.** Cover:
  - what the tool is;
  - prerequisites: uv, the sibling `open-eda-file-tools`, ngspice 46, Magic 8.3, the IHP PDK at `~/pdk`, and the OSDI files in `~/SG13CMOS5L-custom-cells/tech/osdi`;
  - `uv sync`;
  - `longhaul check|solve|gui` examples;
  - the cache location and the `probes.jsonl` and `solves.jsonl` files;
  - `uv run pytest -m "not slow"` and `uv run pytest`.

- [ ] **Step 4: Run the full suite**

Run: `uv run pytest -v`
Expected: all PASS.

- [ ] **Step 5: Commit** with the message "Add convergence tests and the README".
