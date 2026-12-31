# Longhaul `config.toml` Authoring & PDK Bring-Up Guide

This guide is the complete, source-verified reference for writing, migrating, and validating a `longhaul` technology config (`config.toml`) for any PDK, cell library, simulator, wire-RC source, or LSF farm—written for both engineers and coding agents.

Start from a working reference in the repository:
- Full PDK example (ngspice + Magic + IHP SG13CMOS5L): [`configs/sg13cmos5l_slow.toml`](../configs/sg13cmos5l_slow.toml)
- Self-contained packaged demo (no external PDK, prebuilt LPE): [`src/longhaul/demo/demo.toml`](../src/longhaul/demo/demo.toml)
- Optimizer study template: [`configs/delay-example.optimize.toml`](../configs/delay-example.optimize.toml)

---

## 1. Agent Bring-Up Workflow (Copy -> Check -> Doctor)

1. **Always isolate test runs with `--root`** (or `LONGHAUL_ROOT`): every CLI command creates `<root>/runs/<YYYYMMDD-HHMMSS>-<pid>/` (logs, cache, assets, temp files). Using `--root /tmp/lh-test` avoids creating `./longhaul/` artifacts inside a repo or workspace. Those run directories are reusable probe caches: `longhaul gui --cache-from '<root>/runs/*'` attaches earlier runs read-only so their simulated probes are reused (new probes still go to the GUI's own run).
2. **Author `config.toml`** starting from [`configs/sg13cmos5l_slow.toml`](../configs/sg13cmos5l_slow.toml) or one of the templates in [Section 4](#4-minimal-starter-templates).
3. **Validate schema, file discovery, LEF/Liberty matching, and defaults** (fast, no ngspice/Spectre sims):
   ```sh
   uv run longhaul check --root /tmp/lh-check --config path/to/config.toml
   ```
   If migrating an older config that lacks recently added optional keys in the updater registry, preview or add them safely (writes a new numbered `.bak` backup first, never overwriting an existing one):
   ```sh
   uv run longhaul check --root /tmp/lh-check --config path/to/config.toml --update
   ```
4. **Run a local 1-stage sample probe and deck-staging check** (verifies simulator, models, OSDI/LPE/reducer, and companion files):
   ```sh
   uv run longhaul doctor --root /tmp/lh-doctor --local --config path/to/config.toml
   ```
5. **If `[execution.lsf] enabled = true`**, run the full doctor (adds farm submission, comparison within 0.1%, and `bkill` checks):
   ```sh
   uv run longhaul doctor --root /tmp/lh-doctor --config path/to/config.toml
   ```
   `doctor` exits `0` only when there are zero `FAIL` items.

---

## 2. Critical Rules & Common Traps (Read Before Writing)

### 2.1 Path Resolution & Special Characters
- Every path key expands `~` and `$ENV_VAR`, then resolves relative paths **against the directory containing `config.toml`** (not the shell's current working directory).
- Setting `LONGHAUL_REDUCER=/abs/path/to/spice-subckt-rc-reduce` overrides the bundled `spice-subckt-rc-reduce` binary without editing `config.toml`.
- Paths with spaces or quotes (`'`, `"`, `$`, braces) are symlink-aliased by `asset_alias` under `<run>/assets/<sha256(dir)[:16]>`, falling back to a host-local temp directory if `--root` itself contains spaces (`stage_inputs = false` farm jobs cannot read host-local fallbacks). **Caveat:** relative includes that walk *out* of an aliased directory (`../other_dir/...`) cannot traverse an alias, so avoid spaces/quotes in PDK directory names when possible.

### 2.2 `[liberty]`: `pvt_regex` vs `[[liberty.sources]]`
Two different regexes inspect two different strings:
Use `longhaul init my_pdk.toml` (with `--template ngspice` or `--template spectre`) to generate a fresh commented starter config, or read the schema below before editing an existing file.

1. `[[liberty.sources]]`: `regex` is `re.search()`ed against each `.lib` file's **full resolved path** (`search_paths` accepts files or directories, traversed recursively, sorted by path; **first** matching source wins its `vth`).
2. `[liberty] pvt_regex`: `re.search()`ed against `doc.library_name` — **the `library (<name>) { ... }` header inside the `.lib` file, NOT the filename!**
   - Must define three named capture groups: `corner`, `voltage`, `temperature`.
   - `voltage`: replaces `p` with `.` (e.g. `1p08` -> `1.08`).
   - `temperature`: leading `m` parses negative (e.g. `m40` -> `-40.0`).
   - `[liberty.corner_names]` must map the captured `corner` token to a canonical corner string (e.g. `slow = "SS"`).
   - Parsed voltage and temperature are cross-checked within `1e-4` against the `.lib` file's `nom_voltage` and `nom_temperature`.
   - Every matched Liberty file loaded by one config must agree on `(corner, voltage, temperature)`; only `vth` may vary across files.

**Multi-file memory & speed:**
- `workers = 0` auto-sizes the parallel Liberty parse pool from available RAM/cgroup headroom. A pin cannot raise the memory ceiling; a file whose decompressed text cannot fit under it streams instead, holding only the cells `cells.regex` selects (`longhaul doctor` lists each file's estimate and which files stream).
- `index_dir` keeps a cell-range index per library: the first parse records where every cell lies, later parses read only the selected cells. Empty (default) = the run's cache; point it at a shared directory (relative paths resolve against the config) to reuse indexes across runs. An index is checked against the file's identity and rebuilt when the file changes.
- `skip_kinds` skips unused table families at byte scan level. `cell_delay` and `transition` are always skipped: a configured list that omits either gets it added. `ocv_sigma` is read whenever the library has LVF tables unless it is listed in `skip_kinds`; listing it is allowed with `[variation] sigma = 0`, but any positive sigma (config, override or GUI slider) then errors naming `liberty.skip_kinds` and `longhaul check`. Set `skip_kinds = []` only if debugging Liberty ingestion (it skips nothing else); keep the default list for production. Longhaul reads only pin direction/function/capacitance and (unless explicitly skipped) `ocv_sigma` tables from Liberty; cell drive resistance is measured from a tiny deck in the configured simulator (on the study's executor, including the LSF farm), never from `cell_delay`.

### 2.3 `[cells]` & `[cells.rail_pins]`
- `cells.regex` is matched with `re.fullmatch()` against every cell name in loaded Liberty files.
  - Optional named groups: `(?P<family>...)` (falls back to Liberty `cell_footprint`), `(?P<drive>...)` (falls back to trailing digits `(\d+)$`), `(?P<vth>...)` (overrides `[[liberty.sources]]`'s `vth`).
- Catalog eligibility filters (non-matching cells emit a catalog warning and are dropped, not fatal):
  - Exactly **1 input pin** and **1 output pin**, output not `three_state`.
  - Boolean `function` classifies as non-inverting buffer or inverter of the single input pin.
- **LEF macro requirements (fatal if violated on a matched cell):**
  - Input and output LEF pin rectangles must lie on **one single routing layer** (all cells do not have to share the same pin layer, but one cell's in/out pins must).
  - Power and ground pins are read from LEF `USE POWER` and `USE GROUND` pins (IHP `.lib` files lack `pg_pin` groups, so LEF is authoritative):
    - If a cell has **1 `USE POWER` pin** and **1 `USE GROUND` pin**, leave `[cells.rail_pins]` empty or absent.
    - If a multi-rail / well-tap / back-gate cell has **more than one** `USE POWER` or `USE GROUND` pin in LEF (e.g. `VDD`, `VPW`, `VSS`, `VNW`), you **must** map every auxiliary pin in `[cells.rail_pins]` (`VPW = "ground"`, `VNW = "power"`), leaving **exactly one** unmapped primary power pin and **one** unmapped primary ground pin. Mapping a `USE POWER` pin as `"ground"` (or vice versa) is refused.
- **`[cells] boundary_regex`, `[end_load]`, and `[polarity]` checks:** `boundary_regex` selects the shared pool of cells allowed as both pre-drivers and end loads (empty falls back to `cells.regex`). At load time, `longhaul` checks that `end_load` (`family`, `drive`) exists in the boundary pool for **every** `vth`, that `solve.predriver` (when non-empty) matches a boundary cell, that `polarity` (`restore_family`, `restore_drive`) exists in the catalog for **every** `vth`, and that `restore_family` is an **inverting** cell. Pre-drivers and end loads are always enabled (there is no `end_load.enabled` key; `check --update` removes it if present).
- **SPICE `.subckt` requirement:** every matched cell must have a matching `.subckt <cell>` in `[spice] netlists` (case-insensitive) to establish schematic port count and order (`lpe_library` and Magic LPE reorder extracted views to match it).

### 2.4 `[lef]`: Layer Ordering & `ignore_layers`
- `[lef] files` must list the **tech LEF first** (defining routing and cut layers), followed by cell macro LEFs.
- Routing layers and cut layers must alternate strictly `ROUTING -> CUT -> ROUTING -> CUT ...` in tech-LEF order (`layer_stack`).
- If a non-signal layer (e.g. `AP`, `RDL`, a dummy/poly routing layer, or a metal with missing/extra cuts) breaks strict alternation, add it to `[lef] ignore_layers = ["AP"]`. You cannot ignore any layer used by the configured default `[wire]` route (`layer`, `below_layer`, `above_layer`, including resolved `one_below`/`one_above`).
- Every cut layer between metal layers must have a resistance source: either Magic `[rc.magic_vias]` (when `rc.backend = "magic"`) or LEF `RESISTANCE` (or overridden by a custom `WireRCBackend.via_cut_ohm`).

### 2.5 `[rc]`: Magic vs Custom `module:callable` Backend
- **`rc.backend = "magic"` (default when omitted):** requires `rc.magic_tech`, `rc.magicrc`, `rc.magic_style`, `rc.corner`, `rc.tc_reference_c`, `[rc.magic_layers]`, `[rc.magic_vias]`, and `[rc.tc1_ppm_per_k]`.
  - `[rc.magic_layers]` must map **every** routing layer kept in the LEF stack to its Magic extract layer name (plus optionally `FOX = "substrate"`).
  - `[rc.magic_vias]` must map **every** cut layer kept between routing layers in the LEF stack to its Magic contact name.
  - `[rc.tc1_ppm_per_k]` must supply TC1 (ppm/K) for **every** routing layer in the LEF stack.
- **`rc.backend = "my_pkg.wire_rc:make_backend"` (custom site factory):**
  - The callable receives `(cfg: Config)` and must return a `longhaul.wire_rc.WireRCBackend` subclass.
  - All 8 Magic-specific `[rc]` keys become **optional** (only `rc.magicrc` + `magic` on `PATH` remain required if GDS LPE extraction is still needed for any cell).
  - `[rc.options]` is stored raw and read-only as `cfg.rc_options` (included in the technology revision hash). Call `cfg.resolve_path(val)` inside your backend for any file paths inside `rc.options`!

### 2.6 `[spice]`: Simulator, Models, OSDI, & Cell LPE
- `spice.simulator`: `"ngspice"` (default) or `"spectre"`.
  - Under `"spectre"`, **`spice.osdi` MUST be `[]`** (`ngspice` `pre_osdi` modules are refused under Spectre).
- `spice.deck_timeout_min`: per-deck timeout in minutes (default `10`, `0` = no timeout), applied to ngspice, Spectre and the drive measurement (including farm workers). A timeout names the key in its error: `... timed out after X min (spice.deck_timeout_min; 0 = no limit)`. It does not enter the probe key or technology revision; run `longhaul calibrate` always forces it to `0` for its decks.
- `[[spice.models]]` entries emit `.lib <path> <section>` in declared order (deduplicating identical `(path, section)` pairs).
  - `{corner}` inside `section` expands to `pvt.corner.lower()` (e.g. `"SS"` -> `"ss"`).
  - Optional `corner` (string or non-empty list) filters by **mapped canonical corner** (`corner_names` output, exact case-sensitive, e.g. `"SS"`), NOT raw regex token (`"slow"`).
  - Optional `vth` (string or non-empty list) filters by cell Vth flavor (leave empty/omitted for common includes needed by all Vths; when any entry specifies `vth`, every catalog Vth must have coverage at the active corner).
- **Cell LPE view lookup order (per cell):**
  1. `[spice.lpe] prebuilt`: directory list searched for `<dir>/<cell>.spice` (exact cell-named file).
  2. `[spice.lpe] prebuilt_libraries`: multi-cell extracted SPICE/DSPF files (`read_library` splits into per-cell views + transitive helpers + carried `.include`/`.lib`/`.param`/`.global`/`.model` cards). Only one library may define a given cell.
  3. `[spice.lpe] gds`: Magic LPE extraction from GDS (requires `rc.magicrc` and `magic` on `PATH`). Omit `gds` (or ensure every catalog cell is in `prebuilt` / `prebuilt_libraries`) to run completely without Magic LPE!
- `[spice.lpe.reduce]`: `"ideal-cell"` (default in shipped configs), `"lump"`, `"ticer"`, `"merge"`, or `"none"`. `"ideal-cell"` shorts extracted wiring, combines linear capacitances in parallel or series, and combines compatible MOSFETs with `m`, including four-terminal wrappers. It rejects a resistor path that would short distinct external nodes. `"lump"` fits compact resistive paths between endpoints. Every algorithm other than `"none"` runs the bundled `spice-subckt-rc-reduce` binary (override it with `$LONGHAUL_REDUCER`). Accurate solve (`longhaul solve --accurate`, the Solve tab button) overrides this to `"none"` and its mesh to at least 10 pieces per stage for its comparison only; the config is not changed.

---

## 3. Complete `config.toml` Schema Reference

All keys parsed by [`src/longhaul/config.py`](../src/longhaul/config.py) are listed below. `"Required?"` states whether omitting the key raises `ConfigError` at load time (`*` = conditionally required when `rc.backend = "magic"`). `"Update?"` marks the 18 keys tracked and inserted by `longhaul check --update` (`src/longhaul/config_update.py`).

### `[liberty]` and `[[liberty.sources]]`

| Key | Req? | Type | Default / Constraint | Notes | Update? |
|---|---|---|---|---|---|
| `liberty.search_paths` | Yes | `list[str]` | paths expanded relative to config | Files or directories scanned recursively for `.lib` / `.lib.gz` | — |
| `liberty.pvt_regex` | Yes | `str` | regex w/ `(?P<corner>)`, `(?P<voltage>)`, `(?P<temperature>)` | Matched against `.lib` `library (<name>)` header | — |
| `liberty.corner_names` | Yes | `table[str -> str]` | e.g. `slow = "SS"` | Maps `pvt_regex` `corner` group to canonical corner | — |
| `liberty.sources` | Yes | `list[table]` | non-empty `[[liberty.sources]]` | Each entry has required `regex: str` (path match) and `vth: str` | — |
| `liberty.workers` | No | `int` | `0` (`>= 0`) | `0` = auto memory-sized pool; `>0` = pinned worker count (may exceed the memory fit, with a warning; never raises the per-process memory ceiling) | Yes |
| `liberty.skip_kinds` | No | `list[str]` | 13 table families (includes `cell_delay` and `transition`) | `cell_delay` and `transition` are always skipped (added if omitted); `ocv_sigma` is read by default unless explicitly listed (positive `variation.sigma` then errors); an empty `[]` skips nothing else; validated against `liberty_tools` | Yes |
| `liberty.index_dir` | No | `str` | `""` (the run's cache) | Cell-range index directory; relative to the config; shared across runs when set | Yes |

### `[cells]` and `[cells.rail_pins]`

| Key | Req? | Type | Default / Constraint | Notes | Update? |
|---|---|---|---|---|---|
| `cells.regex` | Yes | `str` | `fullmatch` regex | Optional named groups: `family`, `drive`, `vth` | — |
| `cells.boundary_regex` | No | `str` | `fullmatch` regex (default `""` falls back to `cells.regex`) | Shared pool for pre-driver and end-load cells; optional named groups: `family`, `drive`, `vth` | Yes |
| `cells.vth_order` | No | `list[str]` | `[]` | Vth strength ordering from weakest to strongest (e.g. `["hvt", "svt", "lvt", "ulvt"]`); empty auto-orders from NLDM delay at min-slew/max-load on the best shared cell (falling back to `[[liberty.sources]]` order, then alphabetical), and a non-empty order that disagrees with NLDM warns on startup | Yes |
| `cells.default_family` | Yes | `str` | non-empty | Default buffer/inverter family in CLI & GUI | — |
| `cells.default_drive` | Yes | `int` | `>= 1` | Default drive integer (falls back to nearest drive in Vth) | — |
| `cells.rail_pins` | No | `table[str -> str]` | `{}` (`"power"` or `"ground"`) | Maps auxiliary LEF supply pins so 1 primary power + 1 primary ground remain | — |

### `[path]`

| Key | Req? | Type | Default / Constraint | Notes | Update? |
|---|---|---|---|---|---|
| `path.default_length_um` | Yes | `float` | finite `> 0` | Default route length (um) | — |
| `path.length_step_um` | Yes | `float` | finite `> 0` | Snap grid for sweep lengths (um) | — |
| `path.mesh` | No | `str` or `float` | `"auto"` (default) or finite `> 0` (um) | Wire mesh. `"auto"`: `L_max = sqrt(path.mesh_rc_fraction * t_worst / (r_ohm_per_um * c_f_per_um))` um from the coarse measured worst stage transition at N (or nearest coarse N, ties to the larger N); `pieces/stage = max(2, ceil(stage_um / L_max))`; fallback without a coarse measurement is 8 pieces/stage. A number is a maximum piece length in um with `max(2, ceil(stage_um / number))` pieces/stage. Neighbor/side routes share victim breakpoints; accurate solve keeps at least 10 pieces/stage. | Yes |
| `path.mesh_rc_fraction` | No | `float` or table | `0.01` (finite, strictly between 0 and 1) | Auto mesh RC fraction: each piece's RC is at most this fraction of `t_worst` (0.01 calibrated: 100 um Metal1 pieces are 1.1% -> <=0.08% error). Scalar applies to all layers; a `[path.mesh_rc_fraction]` table has `default` plus optional per-layer overrides by stack layer name, resolved by `route.layer`. Unknown layer names are refused by `check`. | Yes |

### `[wire]` and `[side_routes]`

Every Range table requires `default`, `min`, `max`, `step` (`float`, `step > 0`, `min < max`, `min <= default <= max`, `(max - min)` and `(default - min)` multiples of `step`).

| Key | Req? | Type | Default / Constraint | Notes | Update? |
|---|---|---|---|---|---|
| `wire.layer` | Yes | `str` | must exist in `[lef]` stack | Default victim/route routing layer | — |
| `wire.below_layer` | Yes | `str` | `"one_below"`, `"FOX"`, or metal layer below | Replaced removed `ground_plane` | — |
| `wire.above_layer` | Yes | `str` | `"one_above"`, `"none"`, or metal layer above | Replaced removed `over_layer` | — |
| `wire.below_density` | No | Range | `default=0.3, min=0.1, max=1.0, step=0.1` (`0 < min < max <= 1`) | Plane track occupancy below | — |
| `wire.above_density` | No | Range | `default=0.3, min=0.1, max=1.0, step=0.1` (`0 < min < max <= 1`) | Plane track occupancy above | — |
| `wire.below_scale` | No | Range | `default=1.0, min=0.0, max=2.0, step=0.05` | Effective Miller factor on cap to below layer | — |
| `wire.above_scale` | No | Range | `default=1.0, min=0.0, max=2.0, step=0.05` | Effective Miller factor on cap to above layer | — |
| `wire.via_cuts.choices` | Yes | `list[int]` | non-empty positive ints, e.g. `[1, 2, 4]` | Valid radio choices | — |
| `wire.via_cuts.default` | Yes | `int` | must be in `choices` | Default via cut count | — |
| `wire.width_factor` | Yes | Range | `min > 0`, `default > 0` | Multiple of layer `min_width` | — |
| `wire.spacing_factor` | Yes | Range | standard Range | One spacing knob for signal and shield neighbors: requested edge-to-edge space is `spacing_factor * min_spacing(W_victim)` (or the wider wire's rule for unequal widths); also the default search grid for Optimize `spacing_factor = "all"` | — |
| `side_routes.shield_tap_um` | No | `float` | `50.0` (finite `> 0`) | Ground-tie period along shielded neighbors (`route.shielded = true`, both sides, 1x min width) (um) | — |

### `[sides]` in Solve, Sweep and Optimize study files

The main config has no `[sides]` table; Solve, Sweep and Optimize files do. It
holds one symmetric neighbor setting applied to both sides:

| Key | Req? | Type | Default / Constraint | Notes |
|---|---|---|---|---|
| `period_ns` | No | `float` | `20.0` (finite `> 0`) | Switching period of victim and neighbors; half must exceed the input ramp |
| `timing` | No | `str` | `"launched"` (`launched` or `aligned`) | Aligned re-triggers neighbor repeaters from the victim at each stage; needs phase/stagger 0 on same/opposite neighbors |
| `mode` | No | `str` | `"opposite"` (`same`, `opposite`, `static0`) | Switching polarity of both neighbors |
| `phase_deg` | No | `float` | `0.0` (0..180) | Edge lag inside the period |
| `stagger` | No | `float` | `0.0` (0..0.5) | Repeater shift toward B as a fraction of a stage |

`shielded = true` is a scalar `RouteInputs` field on the route (`[solve]`,
`[sweep.fixed]`, Sweep axis/group, Optimize `[lock]`/`[free]`), not a `[sides]`
key: it replaces both neighbors with 1x minimum-width grounded shields tied
down every `side_routes.shield_tap_um`, and ignores the switching fields. Old
`left`/`right` tables: identical sides load as the one setting with one warning;
both `mode = "shield"` load as `shielded = true` with one warning; different
sides or a one-sided shield are PlanError/ConfigError naming the difference and
the new symmetric form. GUI resume states with old sides follow the same rules.

### `[rc]` and `[rc.options]`

| Key | Req? | Type | Default / Constraint | Notes | Update? |
|---|---|---|---|---|---|
| `rc.backend` | No | `str` | `"magic"` (`"magic"` or `"module:callable"`) | Site RC backend factory path | Yes |
| `rc.magic_tech` | `*` | `str` | path | Required if `rc.backend = "magic"` | — |
| `rc.magicrc` | `*` | `str` | path | Required if `rc.backend = "magic"` **or** GDS LPE runs | — |
| `rc.magic_style` | `*` | `str` | e.g. `"ngspice"` | Magic extraction style `<style>(<corner>)` | — |
| `rc.corner` | `*` | `str` | e.g. `"hrhc"`, `""` | Magic extraction corner inside `extract style` | — |
| `rc.tc_reference_c` | `*` | `float` | finite, e.g. `26.85` | Metal R reference temperature (deg C) | — |
| `rc.magic_layers` | `*` | `table[str -> str]` | all stack routing layers (`FOX` optional) | LEF routing layer -> Magic extract layer | — |
| `rc.magic_vias` | `*` | `table[str -> str]` | all stack cut layers | LEF cut layer -> Magic contact name | — |
| `rc.tc1_ppm_per_k` | `*` | `table[str -> float]` | all stack routing layers | Linear temperature coeff (ppm/K) | — |
| `rc.options` | No | `table` | `{}` | Arbitrary table passed raw to custom `rc.backend` via `cfg.rc_options` | — |

### `[supply]`

| Key | Req? | Type | Default / Constraint | Notes | Update? |
|---|---|---|---|---|---|
| `supply.pin_ohms` | Yes | Range | `min >= 0` allowed | Series resistance on VDD & VSS pins per cell (`Rvp`, `Rvg`) | — |
| `supply.vdd_boost_pct` | No | Range | `default=0.0, min=-10.0, max=20.0, step=1.0` (`min > -100`) | Supply voltage percentage offset relative to Liberty voltage | — |

### `[decap]`

Optional section configuring decoupling-capacitor cells placed on every repeater stage driver's instance-side VDD/VSS rails (victim, neighbor, and outer stage drivers; no pre-driver or end-load).

| Key | Req? | Type | Default / Constraint | Notes | Update? |
|---|---|---|---|---|---|
| `decap.regex` | No | `str` | `""` | Regex matching decap cell names in `[lef] files` / netlists (for example `^sg13cmos5l_decap_\d+$`) | — |
| `decap.default_cell` | No | `str` | `"auto"` | `"auto"` / `"no_preference"` selects the first matched decap cell (naturally sorted); or an explicit matched cell name (requires `decap.regex`) | — |
| `decap.count.default` | No | `int` | `0` (`0 <= default <= max`) | Default decaps per stage (`0` disables decaps); required if `[decap.count]` is present | — |
| `decap.count.min` | No | `int` | `0` (`must be 0`) | Minimum decaps per stage (`0` = no decaps) | — |
| `decap.count.max` | No | `int` | `8` when `decap.regex` is set, else `0` | Maximum decaps per stage allowed in the GUI; required if `[decap.count]` is present (`> 0` requires `decap.regex`) | — |
| `decap.pin_ohms` | No | Range | `default=0.0, min=0.0, max=500.0, step=50.0` (`min >= 0`) | VDD and VSS resistance between driver and each decap cell instance | — |

### `[solve]`, `[measure]`, `[end_load]`, `[polarity]`, `[variation]`

| Key | Req? | Type | Default / Constraint | Notes | Update? |
|---|---|---|---|---|---|
| `solve.default_max_tran_ns` | Yes | `float` | finite `> 0` | Default max-transition limit (ns) | — |
| `solve.max_tran_step_ns` | Yes | `float` | finite `> 0` | Slider/check snap step (ns) | — |
| `solve.max_tran_range_ns` | No | `list[float]` | `[0.01, 2.0]` (two finite `> 0`, low `<` high) | Max-transition slider/check range in ns, snapped to `solve.max_tran_step_ns` (low up, high down); GUI/check only, not in the probe key | Yes |
| `solve.stimulus_ramp_ns` | No | `float` | `0.03` (finite `> 0`) | Full-swing ideal ramp into the pre-driver cell on the no-limit deck path and in the drive measurement (ns); enters those decks/probe keys | Yes |
| `solve.predriver` | No | `str` | `""` (configured end-load cell) | Pre-driver cell name selected from `cells.boundary_regex`; fixed/non-searchable in Optimize (supported in Sweep `[fixed]` and `[[axes]]`) | Yes |
| `solve.max_stages` | Yes | `int` | `>= 1` | Upper limit on stage-count search | — |
| `solve.probe_window` | No | `int` | `2` (`>= 1`) | Minimum width of a stage-count search round; the solve's slot budget (`max(probe_window, allocated slots)`) widens it. In the GUI, open Tools → Configure config.toml → Stage Search. | Yes |
| `solve.tran_step` | Yes | `str` or `float` | `"auto"` or finite `> 0` (ps) | `"auto"`: `min(t_worst, t_in) / tran_step_divisor` ps, where `t_worst` is the coarse measured worst transition at N (or nearest coarse N, ties to the larger N) and `t_in` is the stage-1 input transition between the slew thresholds: for a limit probe `max_tran_ns * slew_derate` (the 20-80% crossing the ideal ramp into the pre-driver takes), for a no-limit deck the pre-driver stimulus estimate `solve.stimulus_ramp_ns`. Capping at `t_in` keeps the step fine enough to resolve the forced input edge; an uncapped step on a slow deck can exceed the input ramp and abort the transient. There is no floor. Fallback without a coarse measurement: `clamp(estimate / divisor, 1, 10) ps`. A number is a fixed step in ps. | — |
| `solve.tran_step_divisor` | No | `float` or table | `20.0` (finite, `> 1`) | Divisor for both auto step rules (`min(t_worst, t_in) / divisor`, or the fallback estimate / divisor). Scalar applies to all layers; a `[solve.tran_step_divisor]` table has `default` plus optional per-layer overrides by stack layer name, resolved by `route.layer`. Unknown layer names are refused by `check`. | Yes |
| `solve.tran_step_scale` | No | `float` | `1.0` (finite `> 0`) | Multiplies the auto transient step (measured and fallback rules); fixed steps ignore it | Yes |
| `measure.delay_target_swing_pct` | Yes | `float` | `0 < val < 100` (e.g. `50.0`) | Target node crossing % for delay measurement | — |
| `measure.ir_drop.window_start_pct` | No | `float` | `10.0` (`0 <= start < end <= 100`) | Input crossing % starting IR self-drop window | Yes |
| `measure.ir_drop.window_end_pct` | No | `float` | `75.0` (`0 <= start < end <= 100`) | Output crossing % ending IR self-drop window | Yes |
| `end_load.family` | Yes | `str` | must exist in boundary pool for every Vth | Loading cell family (end load is always enabled) | — |
| `end_load.drive` | Yes | `int` | must exist in boundary pool for every Vth | Loading cell drive | — |
| `polarity.policy` | Yes | `str` | `"auto"`, `"even"`, `"restorer"` | How odd-stage inverter inversion is resolved | — |
| `polarity.restore_family` | Yes | `str` | must exist & be **inverting** for every Vth | Restorer cell family | — |
| `polarity.restore_drive` | Yes | `int` | `>= 1`, must exist for every Vth | Restorer cell drive | — |
| `polarity.restore_fanout` | Yes | `int` | `>= 1` | Restorer `m=` fanout load count | — |
| `variation.sigma` | No | `float` | `3.0` (`>= 0`, `0` disables) | Sigma multiplier for early/late bounds (reporting only; not in probe key); positive with `ocv_sigma` in `liberty.skip_kinds` is an error naming `skip_kinds` and `check` | — |
| `variation.sigma_max` | No | `float` | `6.0` (`> 0`, `>= sigma`) | GUI N-sigma slider maximum; omitted defaults to `max(6.0, sigma)` | — |

### `[lef]`, `[spice]`, `[spice.lpe]`, `[spice.lpe.reduce]`, `[[spice.models]]`

| Key | Req? | Type | Default / Constraint | Notes | Update? |
|---|---|---|---|---|---|
| `lef.files` | Yes | `list[str]` | non-empty paths | **Tech LEF first**, then macro LEFs | — |
| `lef.ignore_layers` | No | `list[str]` | `[]` | Tech-LEF layer names to exclude from stack | — |
| `spice.simulator` | No | `str` | `"ngspice"` (`"ngspice"` or `"spectre"`) | Transient simulator backend | Yes |
| `spice.simulator_args` | No | `list[str]` | `[]` (no empty strings) | Extra simulator CLI flags (e.g. `["+aps", "+mt=4"]`) | Yes |
| `spice.deck_lines` | No | `list[str]` | `[]` | Extra SPICE/Spectre lines injected before `.tran`/analysis | Yes |
| `spice.deck_timeout_min` | No | `float` | `10.0` (finite, `>= 0`; 0 = no timeout) | Per-deck simulator timeout in minutes for ngspice, Spectre and the drive measurement. Not in the probe key. In the GUI, open Tools → Configure config.toml → Execution. A timeout message names this key. | Yes |
| `spice.netlists` | Yes | `list[str]` | path list | Schematic cell `.subckt` files defining port order (SPICE `.subckt` or Spectre `subckt` / `inline subckt` syntax) | — |
| `spice.osdi` | Yes | `list[str]` | `[]` when unused; **must be `[]` under Spectre** | Compiled Verilog-A modules (`pre_osdi` in ngspice) | — |
| `spice.models` | Yes | `list[table]` | `[[spice.models]]` | Allowed keys ONLY: `path`, `section`, `corner` (opt), `vth` (opt) | — |
| `spice.lpe.gds` | No | `str` | `None` (required if any cell lacks prebuilt view) | Standard-cell GDS for Magic extraction | — |
| `spice.lpe.prebuilt` | No | `list[str]` | `[]` | Directories checked for `<cell>.spice` first | — |
| `spice.lpe.prebuilt_libraries` | No | `list[str]` | `[]` | Multi-cell extracted SPICE/DSPF libraries | — |
| `spice.lpe.reduce.algorithm` | Yes | `str` | `"none"`, `"ticer"`, `"merge"`, `"lump"`, `"ideal-cell"` | RC reduction mode per cell netlist | — |
| `spice.lpe.reduce.tau` | Yes | `float` | finite `> 0` (e.g. `1e-14`) | Time-constant cutoff for `"ticer"` | — |
| `spice.lpe.reduce.max_fill` | Yes | `int` | `>= 0` (e.g. `6`) | Max node fill degree for `"ticer"` | — |
| `spice.lpe.reduce.r_threshold` | Yes | `float` | `>= 0.0` | Series merge resistance threshold (ohm) for `"merge"` | — |
| `spice.lpe.reduce.short_body_to_rail` | Yes | `bool` | `true` / `false` | Tie supported MOS bodies to their detected rails over eligible resistor paths | — |
| `spice.lpe.reduce.merge_devices` | No | `bool` | on for `lump` and `ideal-cell` | Enable or disable parallel MOSFET merging | — |
| `spice.lpe.reduce.merge_key_params` | No | `list[str]` | `[]` | Parameters that must match. An empty list requires the default exact match. | — |
| `spice.lpe.reduce.merge_bucket` | No | `int` | `0` (`>= 0`) | Limit the number of fingers per merge group. Zero leaves groups uncapped. | — |
| `spice.lpe.reduce.merge_sort_param` | No | `str` | `""` | Optional sort parameter for bucketing. Requires a positive bucket size. | — |

The GUI exposes these controls under **Tools → Configure config.toml → LPE
Reducer**. Specifying merge keys allows the reducer to average other numeric
parameters by multiplicity. Choose keys that retain the cell characteristics
you need to preserve. Run records carry the effective merge settings.

### `[execution]` and `[execution.lsf]`

| Key | Req? | Type | Default / Constraint | Notes | Update? |
|---|---|---|---|---|---|
| `execution.abort_on_failure` | No | `bool` | `false` | Stop sweep/optimize on first failed point/candidate | Yes |
| `execution.local_max_jobs` | No | `int` | `0` (`>= 0`) | A positive number caps simultaneous local simulator launches, including interactive Solve and coarse-stage solves. `0` uses automatic scheduling. | — |
| `execution.lsf` | No | `table` | `None` | If present, **validated even when `enabled = false`** | — |
| `execution.lsf.enabled` | if table | `bool` | — | Enables LSF farm dispatch for Solve, Sweep, Optimize and calibrate | — |
| `execution.lsf.queue` | if table | `str` | non-empty | `-q` LSF queue | — |
| `execution.lsf.max_jobs` | if table | `int` | `>= 1` | Farm job slots: maximum pilot jobs (the pool sizes to demand up to this after the initial warm fill) or pending+running jobs when pilots are off | — |
| `execution.lsf.memory_mb` | if table | `int` | `>= 1` | `-R rusage[mem=...]` reservation (MB) | — |
| `execution.lsf.timeout_s` | if table | `float` | finite `> 0` | Per-job timeout including queue wait. Rounded up to whole minutes for `-W`. | — |
| `execution.lsf.project` | No | `str` | `None` | Optional `-P` LSF project | — |
| `execution.lsf.slots` | No | `int` | `2` (`>= 1`) | Edge slots (`-n`, `-R span[hosts=1]`) | — |
| `execution.lsf.memory_limit_mb` | No | `int` | `None` (`>= 1`) | Optional `-M` hard memory limit (MB) | — |
| `execution.lsf.poll_interval_s` | No | `float` | `5.0` (`> 0`) | `bjobs` poll interval | — |
| `execution.lsf.grace_s` | No | `float` | `60.0` (`>= 0`) | Wait after `DONE` for shared-FS log/wave visibility | — |
| `execution.lsf.env` | No | `list[str]` | `[]` | Env **var names** only (`[A-Za-z_][A-Za-z0-9_]*`), never values | — |
| `execution.lsf.select` | No | `str` | `None` | Bare LSF select expr (`"type==X86_64"`, **no** `select[...]`) | — |
| `execution.lsf.stage_inputs` | No | `bool` | `true` | One-job path (`pilot_idle_min = 0`): `true` stages inputs under `farm/`; `false` reads in place. Pilots always send run-root files over TCP (external collateral stays in place) | — |
| `execution.lsf.pilot_idle_min` | No | `float` | `10.0` (`>= 0`) | Minutes a connected pilot waits for its next simulation before exiting; `0` disables pilots (one job per simulation, the pre-pilot path). Pending excess is released after 30 s unneeded | — |
| `execution.lsf.pilot_host` | No | `str` | Submit host FQDN, with hostname fallback for a localhost alias | Advertised pilot TCP host (non-empty). Hostnames use a wildcard listener. IP literals and localhost aliases keep address-specific binds. | — |
| `execution.lsf.pilot_port` | No | `int` | `0` (`0..65535`) | Pilot TCP port; `0` lets the OS choose one (written to `<pool>/endpoint.json`), a fixed port helps firewalls | — |
| `execution.lsf.pilot_pending_limit_min` | No | `float` | `0.0` (`>= 0`) | `bsub -ptl` pending time limit for pilots in minutes; `0` = off. Applied only when this LSF supports `-ptl` (doctor reports support) | — |

In the GUI, open **Tools → Configure config.toml → Execution** to set the local
cap, edit `spice.deck_timeout_min` (per-deck simulator timeout, `0` = no limit)
and configure LSF, including `pilot_idle_min`, `pilot_host`, `pilot_port` and
`pilot_pending_limit_min` (all always shown). LSF applies to
Solve, Sweep, Optimize and calibrate, including the drive-resistance
measurement; coarse stage solves and other local preparation (extraction,
netlist reduction, deck building) still run locally. The LSF cap counts
pending and running jobs (or pilot slots) together across the window's
studies. A positive local cap also lets independent local Sweep points run
concurrently. The Stage Search setting
`solve.probe_window` is the minimum width of a stage-count search round; the
slots handed to the solve widen the round window. A single solve gets all
local slots (or its run's shared farm slots); Sweep and Optimize waves split
their slots across points in flight (`batch = max(1, slots // points in
flight)`), so concurrent simulations never exceed the local or farm cap or the
GUI's shared compute budget.

With `pilot_idle_min > 0` (the default) the farm warm-fills up to `max_jobs`
pilot jobs in one burst, one per slot, submitted in the background when a GUI
session loads the config or a CLI `solve`/`sweep`/`optimize` starts. After
that the pool sizes to demand: target = `min(max_jobs, queued + running
requests)` (TCP and file-fallback both; a cancelled request leaves demand at
once), submitting missing pilots in one burst while alive pilots (connected
plus submitted-not-connected) are below target. The initial warm-fill pending
pilots are exempt from release until the first request arrives. The session
advertises `pilot_host:pilot_port` (port 0 lets the OS choose). A normal
hostname uses a dual-stack wildcard listener where supported, with IPv4
fallback. This lets a farm host connect using its DNS result even if the
submit host resolves its own name to loopback. An IP literal or localhost
alias limits the listener to the configured address. The session writes
`<pool>/endpoint.json` `{host, port, nonce}` and `<pool>/secret` (32 random
bytes, mode `0600`) for the file-queue fallback, and authenticates each pilot
with a challenge-response HMAC-SHA256 handshake over the secret (never sent on
the wire). TCP pilot submissions pass an inline command to the scheduler
shell, which starts `<python> -m longhaul.farm_pilot --tcp HOST:PORT --nonce N
--idle-min M --pool-dir ...` with an allowlisted environment. The secret
travels only in
the environment of the bsub process (`LONGHAUL_PILOT_SECRET`, hex), never in
argv and never in a file the TCP pilot must read. Every message is a
length-prefixed JSON header plus binary blobs with an
HMAC over its bytes, a pool nonce and per-direction sequence numbers; bad MACs,
wrong nonces, replayed/out-of-order messages and unauthenticated peers are
refused with a WARNING. The pilot sends a `hello` (pilot id, LSF job id, host,
cpus) and the session pushes work whenever a request is queued, so dispatch
latency is one network round trip rather than a queue poll. Both sides
heartbeat every 5 s on the socket; losing the connection or 60 s without a
heartbeat makes the pilot kill its simulation and exit at once, and makes the
session requeue a running request once (then fail it as before).

Each request carries its `request.json`, deck text and every file under the run
root the decks reference (reduced cell netlists, wire/RC subckts) in the work
message. The pilot stages them under its local `$TMPDIR` (LSF's per-job tmp,
else `/tmp`), rewrites the include paths, runs the simulation locally and
returns the measures plus the small simulator log; full artifacts (failed
decks, logs, raw output) come back over the socket only for failures, capped at
50 MB with a truncation note. Paths outside the run root (PDK models,
`.lib`/`.include` collateral) are never copied into the payload: they must be
readable at the same absolute path on the execution host, and each pilot checks
them and reports unreadable paths (the session logs a WARNING naming the path;
doctor reports it as a failure). **The run root can therefore live on local
disk for TCP pilots** (the probe cache still goes where `--root` /
`$LONGHAUL_ROOT` says); only the PDK/collateral outside the run root must be
shared with the execution hosts. The inline bootstrap reads no file under the
run root. `-oo` still points under `<pool>/jobs/<name>/scheduler.log`, which
LSF creates on the execution host: with a local submit-side run root that log
is not visible here, and a pilot that exits before connecting is reported by
the pool with its job id, exit status and that path. The file-queue fallback
needs `<pool>` (`endpoint.json`, `secret`, `queue/`, `claimed/`, `cancel/` and
the heartbeat files) at the same absolute path on the execution hosts, so it
is not available with a local run root. A pilot that cannot connect or
authenticate within 30 s (3 tries) automatically falls back to the file queue:
its heartbeat is a counter in `<pool>/claimed/<pilot>/heartbeat` and the
session's in `<pool>/session.heartbeat`, and staleness is that counter
unchanged for
60 s of the reader's own monotonic clock (never file times or cross-host clock
comparison). File-mode pilots re-open the queue directory every poll and order
requests by the session's sequence number. The session serves TCP and
file-mode pilots at once and logs one WARNING per pilot that fell back, with
the reason.

A pilot's scheduler wall limit is `max(timeout_s, 12 h)` (the `12 h` lifetime
cap is a fixed constant, long enough to outlive the idle window and any
configured job timeout). It exits after `pilot_idle_min` with no work, on a
`stop` message/file, or when the session dies. Connected idle pilots are left
alone; when pending (submitted-not-connected) pilots exceed
`max(0, target - connected)` for 30 s, the newest-submitted excess is released
with one batched `bkill` (`cancel_many`, 200 ids per call; a scheduler without
it gets one `cancel` per id), recorded as ended (reason `released`) and never
re-counted; a released pilot that still connects is sent `stop` and exits.
Each burst and release logs one INFO line:
`LSF pilots: submitted N for D queued simulations (A alive)` and
`LSF pilots: released N pending pilots (demand D, C connected)`.
A rejected `bsub` logs one WARNING per distinct scheduler reason with the
generated pilot job name removed from the comparison; repeats at DEBUG. A
rejected submission ends that burst, so the next attempt is the next
supervisor tick rather than a tight retry loop. After 3 consecutive
failures with no connected or pending pilot, the pool stops submitting and
fails every waiting request at once with `LSF rejected the pilot job 3 times:
<bsub reason>; check [execution.lsf] queue/project/resources (longhaul
doctor)`. A new request clears that state and tries one submission again; a
success resets the counter.
If a pilot connects before `bsub` returns, the pool matches it by job ID.
If three consecutive pilots disconnect before `bsub` returns, produce no
results and leave no other pilot available or pending, the pool stops
submitting and fails waiting requests. A new request restarts submission.
Cancelling a queued request removes it from the queue; cancel reaches a
running pilot as a message (or
`<pool>/cancel/<request id>` in file mode) so it kills its own simulator
process group and answers cancelled. Closing the GUI session or exiting the
CLI sends `stop` and `bkill`s every pilot still pending or running.

`bjobs` is called only for the rare case "a submitted pilot vanished before
connecting" (killed by an admin, `-ptl` expiry, a `bsub` that never queued):
one batched `bjobs -a -o "JOBID STAT JOB_NAME EXIT_CODE" id1 id2 ...` (chunks
of 200) while some submitted pilot is unconnected, at most once per 5 minutes
per session plus once 30 s after each submission burst, and never while every
pilot is connected; connected and file-fallback pilots cost zero scheduler
calls. The first check after a burst waits 30 s; when every unconnected pilot
has ended and no pilot is connected, waiting requests fail at once with `LSF
pilot <id> exited <status> before connecting; ... scheduler log <path>` (an
exit 127 adds the not-found-on-the-execution-host hint; a pilot killed by its
pending time limit reports the `bjobs -l` kill reason (`TERM_PEND_TIME_LIMIT: ...`
on LSF) instead of a fabricated exit code). The
pending count needs no `bjobs`: pending = submitted − connected − known ended
(a pilot that connected and later disconnected is ended). When
`pilot_pending_limit_min > 0` and the LSF supports `-ptl`, pilot submissions
add `-ptl <minutes>` (doctor reports support). The GUI status bar shows
`LSF pilots <running>/<max_jobs> running · <pending> pending`, appending
`· <n> via files` when any pilot fell back, and CLI logs record pool changes at
INFO. Every pilot job uses the same `bsub` line as a simulation job (queue,
project, memory, slots, select, environment allowlist) with its wall limit
`max(timeout_s, 12 h)`.
`pilot_idle_min = 0` keeps the one-job-per-simulation path exactly as before;
that path batches all its active jobs' status into one `bjobs` per poll
interval and keeps `stage_inputs` semantics unchanged.

The farm needs `bsub`, `bjobs` and `bkill` on the submit host and the same
Python environment and simulator on the execution hosts. Farm jobs and the
pilot pool always live under the run's own farm directory,
`<root>/runs/<run-id>/farm` under the launch umbrella
(`--root`/`$LONGHAUL_ROOT`, default `<launch-dir>/longhaul`; pilots use its
`pool/` subdirectory). With pilots (`pilot_idle_min > 0`) the run root can be
local disk as described above: the inline bootstrap needs no file under it;
the scheduler `-oo` log lands on the execution host's local path and the
submit host cannot read it, while the pool reports a pilot that exits before
connecting with its job id, exit status and that path. The file-queue fallback
needs the pool directory at the same absolute path on the execution hosts, and
the one-job path
still requires the farm directory to be on a filesystem mounted at the same
absolute path on the submit and execution hosts. For `pilot_idle_min = 0`,
staging copies every file a deck references into the job directory, or with
`stage_inputs = false` nothing is copied and decks point at the originals by
absolute path. `select` adds a
host requirement as the first term of the `-R` resource string, e.g.
`type==X86_64` for hosts of one architecture. Each job/request directory lives
in a private (`0700`) tree there; failed directories are kept for their
scheduler logs and pruned after seven days, and successful ones are removed as
soon as the result is back. When a simulator fails on the farm, the worker
keeps that edge's deck and logs in `<edge>.failed.sp`, `<edge>.failed.log`
and, for Spectre, `<edge>.failed.spectre.log`; they are copied back into the
probe's quarantine under `probes/failed/`, and the error lists the logs after
the scheduler log.

The LSF launcher supports queue (`-q`), project (`-P`), slots (`-n`), resource
selection and memory reservation (`-R`), hard memory limit (`-M`), wall
time (`-W`), and for pilots the optional pending time limit (`-ptl`). Longhaul
generates the job name (`-J`) and scheduler log path (`-oo`). `longhaul
check` prints the `lsf pilots:`, `lsf pilot tcp:` (`pilot_host`,
`pilot_port`) and `lsf pilot pending limit:` (`pilot_pending_limit_min`)
lines, and every scheduler call is logged at DEBUG with its command and id
count. `doctor` reports whether this LSF supports `-ptl` and prints the
scheduler calls made during its sample.

### `[gui]` (desktop theme, display units, and Optimize results-table columns)

| Key | Req? | Type | Default / Constraint | Notes | Update? |
|---|---|---|---|---|---|
| `gui.theme` | No | `str` | `"longhaul"` | Desktop color theme: `"longhaul"` (default) or `"racing"` (dark navy and yellow with a red tab stripe). Unknown names are ignored with one warning naming the valid themes and the default is used. `gui --theme NAME` overrides it for one session; **View → Theme** saves it. View-only: never enters the probe key, run settings or technology revision. | No |
| `gui.time_unit` | No | `str` | `"auto"` | Display and input time unit for the GUI and HTML Solve Report: `"auto"` (default: `ps` below `1 ns`, `ns` at or above; inputs in `ns`), `"ps"`, or `"ns"`. Applies to delays, slews, windows, `Delay / length` (`ps/mm` vs `ns/mm`), waveforms, schematic stage delays, `Max transition`, and `Period`. Unknown values warn and fall back to `"auto"`. **View → Units → Time** saves it and refreshes live. View-only; TOML/JSON/CSV files remain canonical. | No |
| `gui.length_unit` | No | `str` | `"um"` | Display and input route-length unit for the GUI and HTML Solve Report: `"um"` (default), `"mm"`, or `"auto"` (`mm` at or above `1000 µm`, inputs in `µm`). Applies to route length, stage length, and stagger offset; wire width/spacing/pitch and cell area stay in `µm` / `µm²`. Unknown values warn and fall back to `"um"`. **View → Units → Length** saves it and refreshes live. View-only; TOML/JSON/CSV files remain canonical. | No |
| `gui.optimize_column_order` | No | `list[str]` | `[]` (default order) | Stable Optimize table column ids, first to last. Unknown ids are ignored with one warning; `check --update` removes them. Ids missing from the list go right after their nearest preceding default-order column. | No |
| `gui.optimize_hidden_columns` | No | `list[str]` | `[]` (all shown) | Stable Optimize table column ids hidden from the table. Unknown ids are ignored with one warning; `check --update` removes them. At least one non-Rank column stays shown. | No |

`[gui]` is optional; absent keys mean the default `longhaul` theme, `auto` time
units, `um` route-length units, default column order and all columns shown.
These are view-only settings: they never enter `run_settings`, the technology
revision or the probe key, so changing them never causes a cache miss.

Stable column ids, in default order (`Rank` is the frozen overlay column and
is not in the list):

```
family, drive, layer, width_factor,
n_stages, delay_late_s, ir_drop_pct, energy_cycle_j, area_um2, objective,
window_s, delay_base_s, delay_per_um_s, sigma_early_s, sigma_late_s,
max_tran_ns, vth
```

In the GUI, **Tools → Configure config.toml → Optimize Table** (also opened by
the Optimize tab's **Columns…** button) edits the same two lists with a
checkable, drag-to-reorder column list and the dialog's Reset / Apply / Save to
config.toml buttons. Dragging a results-table header or using the header
right-click column menu updates the in-memory layout the same way; Save to
config.toml persists it.

### Removed Keys (Hard Errors If Present)
- `[config] prompt_before_overwrite` (removed in `0.10.0`)
- `[experimental] pull_ohms` (removed in `0.10.0`)
- `[wire] ground_plane` -> use `wire.below_layer`; `[wire] over_layer` -> use `wire.above_layer`
- `[wire] cap_multiplier` (removed in `0.10.0` -> use `wire.below_scale` / `wire.above_scale`)
- `[path] max_pi_segment_um` -> use `path.mesh`
- `[path] pi_per_span` (removed) -> still loads ignored and `check` reports it as no longer used; `check --update` migrates it to `path.mesh = "auto"` (or drops it when `path.mesh` is already set)
- `[solve] tran_step_ps` -> use `solve.tran_step`
- `[spice] netlist_source` (removed in `0.4.0` -> configure `[spice.lpe]` + `[spice.lpe.reduce]`)
- `[spice.lpe.reduce] binary` (removed -> uses the bundled vendored reducer, or `$LONGHAUL_REDUCER`)
- `[execution.lsf] work_dir` (removed -> jobs always stage under `<run>/farm/`)

---

## 4. Minimal Starter Templates

### Template A: ngspice + Magic (Standard PDK)
Copy [`configs/sg13cmos5l_slow.toml`](../configs/sg13cmos5l_slow.toml) and update:
1. `[liberty]` `search_paths`, `pvt_regex`, `[liberty.corner_names]`, and `[[liberty.sources]]`.
2. `[cells]` `regex`, `default_family`, `default_drive`, plus `[cells.rail_pins]` if multi-rail cells exist.
3. `[lef] files` (tech LEF first!), plus `ignore_layers` if non-signal layers break metal/cut alternation.
4. `[wire]` layer names (`layer`, `below_layer`, `above_layer`, `via_cuts`).
5. `[rc]` (`magic_tech`, `magicrc`, `magic_style`, `corner`, `tc_reference_c`, `[rc.magic_layers]`, `[rc.magic_vias]`, `[rc.tc1_ppm_per_k]`).
6. `[end_load]` and `[polarity]` (`restore_family` must invert).
7. `[spice]` (`netlists`, `osdi`, `[spice.lpe]` + `reduce.binary`, `[[spice.models]]`).

### Template B: Spectre + Custom Site RC + Prebuilt LPE + Multi-Vth + Multi-Rail + LSF
Notice what you **omit** here: Magic paths and `[rc.magic_*]` tables are unnecessary when `rc.backend` is a site Python factory and `[spice.lpe]` supplies prebuilt views (`prebuilt` or `prebuilt_libraries`).

```toml
[liberty]
workers = 0
search_paths = ["/pdk/tech/lib"]
pvt_regex = '_(?P<corner>ssg|tt|ffg)_(?P<voltage>\d+p\d+)v_(?P<temperature>m?\d+)c$'

[liberty.corner_names]
ssg = "SS"
tt  = "TT"
ffg = "FF"

[[liberty.sources]]
regex = '/stdcells_hvt_.*\.lib(\.gz)?$'
vth = "hvt"

[[liberty.sources]]
regex = '/stdcells_svt_.*\.lib(\.gz)?$'
vth = "svt"

[cells]
regex = '^(?P<family>BUFF|INV)D(?P<drive>\d+)(?:LVT|SVT|HVT)$'
default_family = "BUFF"
default_drive = 4

# Only if LEF macros define extra USE POWER / USE GROUND pins besides primary VDD/VSS:
[cells.rail_pins]
VNW = "power"
VPW = "ground"

[path]
default_length_um = 3000.0
length_step_um = 100.0
mesh = "auto"
mesh_rc_fraction = 0.01

[wire]
layer = "M4"
below_layer = "one_below"
above_layer = "one_above"

[wire.via_cuts]
choices = [1, 2, 4]
default = 2

[wire.width_factor]
default = 1.0
min = 1.0
max = 8.0
step = 0.5

[wire.spacing_factor]
default = 1.0
min = 1.0
max = 8.0
step = 0.5

[rc]
backend = "site_longhaul.rc:build_rc_backend"

[rc.options]
rc_table = "./site_wire_rc.json"   # resolved inside backend via cfg.resolve_path(...)
corner = "cmax"

[supply.pin_ohms]
default = 50.0
min = 0.0
max = 200.0
step = 10.0

[decap]
regex = '^DECAP_X\d+$'
default_cell = "auto"
neighbors = false

[decap.count]
default = 0
min = 0
max = 8

[decap.pin_ohms]
default = 0.0
min = 0.0
max = 500.0
step = 50.0

[solve]
default_max_tran_ns = 0.3
max_tran_step_ns = 0.05
max_tran_range_ns = [0.01, 2.0]
stimulus_ramp_ns = 0.03
max_stages = 64
tran_step = "auto"
tran_step_divisor = 20.0

[variation]
sigma = 3.0
sigma_max = 6.0

[measure]
delay_target_swing_pct = 50.0

[end_load]
family = "BUFF"
drive = 4

[polarity]
policy = "auto"
restore_family = "INV"
restore_drive = 2
restore_fanout = 3

[lef]
files = ["/pdk/tech/lef/tech.lef", "/pdk/tech/lef/stdcells.lef"]
ignore_layers = ["AP", "MTOP"]   # drop RDL/non-signal layers if needed

[spice]
simulator = "spectre"
simulator_args = ["+aps", "+mt=4"]
deck_lines = []
deck_timeout_min = 10.0
netlists = ["/pdk/tech/spice/stdcells.spi"]
osdi = []   # MUST be [] under Spectre

[spice.lpe]
prebuilt_libraries = ["/pdk/tech/dspf/stdcells_cmax.dspf"]

[spice.lpe.reduce]
algorithm = "none"   # or "ideal-cell" (runs the bundled spice-subckt-rc-reduce)
tau = 1e-14
max_fill = 6
r_threshold = 0.0
short_body_to_rail = true

[[spice.models]]
path = "/pdk/tech/spectre/models.scs"
section = "top_{corner}"

[[spice.models]]
path = "/pdk/tech/spectre/hvt.scs"
section = "hvt_{corner}"
corner = "SS"
vth = "hvt"

[execution]
abort_on_failure = false

[execution.lsf]
enabled = true
queue = "normal"
max_jobs = 32
memory_mb = 2048
timeout_s = 600.0
slots = 2
select = "type==LINUX64"
env = ["CDS_LIC_FILE", "SPECTRE_DEFAULTS"]
stage_inputs = true
pilot_idle_min = 10.0
pilot_host = "submit-host.example.com"  # TCP endpoint pilots connect to
pilot_port = 0                          # 0 = OS-chosen; fixed port for firewalls
pilot_pending_limit_min = 0.0           # bsub -ptl minutes when supported; 0 = off
```

---

## 5. Custom Site `WireRCBackend` Recipe

When `[rc] backend = "my_mod:make_backend"` is set, `my_mod:make_backend(cfg)` returns a subclass of [`WireRCBackend`](../src/longhaul/wire_rc.py#L47):

```python
from pathlib import Path
from longhaul.wire_rc import RCPerUm, WireRCBackend

class SiteWireRC(WireRCBackend):
    requires_tools = False  # True only if calling an external binary in rc_per_um

    def __init__(self, table_path: Path, digest: str) -> None:
        self._table_path = table_path
        self._digest = digest

    @property
    def name(self) -> str:
        return "site-rc"

    @property
    def identity(self) -> str:
        return self._digest   # MUST change whenever RC data/options change!

    def supports_over_under_planes(self) -> bool:
        return True

    def input_files(self):
        return ((self._table_path, "rc.options.rc_table"),)

    def rc_per_um(self, cfg, pvt, layer, width_um, spacing_um,
                  below_layer, above_layer, below_density=1.0,
                  above_density=1.0, rules=None, stack=None, cancel=None,
                  neighbor_width_um=None) -> RCPerUm:
        ...  # Return RCPerUm(r_ohm_per_um, c_f_per_um, c_ground_f_per_um, c_couple_f_per_um)

    # Optional overrides:
    # - supports_layer_density() -> bool (default False)
    # - below_layer_choices(stack, layer) / above_layer_choices(stack, layer)
    # - supports_plane_pair(stack, layer, below_layer, above_layer) -> bool
    # - via_cut_ohm(cfg, pvt, cut_layer, stack, rules=None) -> float (defaults to tech LEF RESISTANCE)
    # - summary(cfg) -> str | None

def make_backend(cfg):
    table = cfg.resolve_path(cfg.rc_options["rc_table"])
    return SiteWireRC(table, digest=...)
```

`c_f_per_um` must equal `c_ground_f_per_um + c_couple_f_per_um`, where `c_couple_f_per_um` is the total capacitance to **both** same-layer neighbors combined. Signal neighbors have the victim's width. A grounded shield uses the layer's minimum width (`route.shielded = true`). Magic draws the neighbors at `neighbor_width_um`. A backend that ignores that argument cannot account for narrower shields in its coupling.

For unequal widths, return `RCPerUm.neighbor_r_ohm_per_um` to specify the series resistance of each shield between ground taps. If omitted, Longhaul calls `rc_per_um` again with the victim and neighbor widths exchanged and uses the second call's `r_ohm_per_um` for the shields. The two resistances share one cache entry.

---

## 6. Fast Troubleshooting Index

| Error from `check` / `doctor` | Root Cause & Fix |
|---|---|
| `library name '...' does not match pvt_regex` | `pvt_regex` matches the `library (<name>)` token inside the `.lib`, not the file basename. Adjust `pvt_regex` or check the `.lib` header. |
| `expected one cut layer between X and Y, found [...]` | A non-signal routing/RDL/poly layer sits in the tech LEF stack. Add it to `[lef] ignore_layers = [...]`. |
| `LEF has several unmapped power/ground pins` | Multi-rail cell macros have >1 `USE POWER` or `USE GROUND` pin. Map the non-primary rail pins in `[cells.rail_pins]`. |
| `spice.osdi must be empty under Spectre` | Remove OSDI entries (`osdi = []`) when `spice.simulator = "spectre"`. |
| `no [[spice.models]] entry for Vth X at corner Y` | A `[[spice.models]]` entry filters on `vth`, leaving Vth `X` uncovered at `Y`. Add a matching model entry or omit `vth` on shared models. |
| `... does not invert; the restorer must be an inverting cell` | `[polarity] restore_family` points to a buffer (`buf`) instead of an inverter (`inv`). |
| `the tech LEF ... gives cut layer X no RESISTANCE, and wire RC backend ... supplies none` | Supply `via_cut_ohm()` on your site `WireRCBackend` or add `RESISTANCE` in the tech LEF. |
| `config key execution.lsf.select takes the bare expression` | Strip `select[...]` wrapper (`select = "type==LINUX64"`). |
