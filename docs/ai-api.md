# AI Agent API & CLI Reference

This document is the single-page reference for AI coding agents consuming
`open-eda-file-tools`. It covers all six Python libraries (`liberty_tools`,
`lef_tools`, `def_tools`, `sdc_tools`, `pex_tools`, `spice_tools`) and all seven
command-line entry points (`liberty-tools`, `liberty-format`, `liberty-view`,
`lef-tools`, `def-tools`, `sdc-tools`, `pex-tools`, `spice-tools`).

Text-format readers detect gzip from the file contents. Commands that infer
the input format or backend still use the filename to select the parser.

---


Whole-file identities are available on `LibertyDocument.digest`,
`SpiceFile.digest`, `PexFile.digest`, and `LefLibrary.digests` (`dict[Path, str]`).
Each `blake3:<hex>` value hashes the bytes stored on disk, including gzip
framing. Parse filters and thread counts leave these values unchanged.

## 1. Quick Decision Table

| Task | Best Entry Point | Key Flag / Option | Output / Return |
| --- | --- | --- | --- |
| Parse Liberty `.lib` / `.lib.gz` | `liberty_tools.parse_file(path)` | `cells=["..."]` or `cell_regex=r"..."` skips unselected cells at byte level | `LibertyDocument` |
| Parse Liberty structure only (pins, `ff`/`latch`, arcs — no float tables) | `liberty_tools.parse_file(path, skip_tables=True)` | `skip_tables=True` skips table bodies | `LibertyDocument` (table lists empty) |
| Parse selected Liberty table kinds only | `liberty_tools.parse_file(path, skip_kinds=[...])` | Byte-skips family aliases or exact group names; unknown kind raises `ValueError` | `LibertyDocument` (skipped lists empty) |
| Lazy random-access cell lookup on huge `.lib` | `liberty_tools.LibraryIndex.open(path)` | `.cell(name)` parses one cell on demand | `LibraryIndex` |
| Extract timing or switching-energy tables to Polars | `doc.to_polars(kind="timing" \| "power", **filters)` | `when="..."` uses Boolean implication | `polars.DataFrame` |
| Read LVF per-arc sigma tables | `arc.sigma_tables()` / `arc.sigma_table(name, sigma_type=...)` | Separate from nominal tables; defaults to `early_and_late` | `list[lt.TimingTable]` / `lt.TimingTable` |
| Read LVF power sigma/moment tables | `power.sigma_tables()` / `power.sigma_table(name, sigma_type=...)` | Same separation and early/late disambiguation as timing | `list[lt.TimingTable]` / `lt.TimingTable` |
| Read memory, state table, modes, test cell, electromigration | `cell.memory()`, `cell.statetable()`, `cell.test_cell()`, `pin.electromigrations()` | `memory_read` / `memory_write` sit on pins, buses and bundles | `lt.Memory` / `lt.StateTable` / `lt.TestCell` / `list[lt.Electromigration]` |
| Read library wire/voltage groups and scaled cells | `doc.voltage_map(name)`, `doc.wire_load(name)`, `doc.scaled_cell(name, condition)` | Scaled cells stay out of `doc.cells()` and the table exports; filter by base name | `lt.WireLoad` / `lt.Cell` |
| Compare two Liberty libraries | `liberty_tools.compare(a, b, ...)` | Aligns grids by axis role, never guesses | `Comparison` |
| Format a Liberty file transparently | `liberty-tools format FILE` (or `liberty-format FILE`) | `--in-place`, `--check`, `-o PATH` | Formatted `.lib` |
| Parse cell LEF macros, pins, ports, rects | `lef_tools.parse_lef(paths, macros=...)` | Coordinates always in **LEF microns** | `LefLibrary` |
| Read the tech-LEF stack and vias | `lef_tools.parse_lef(paths, macros=[])` → `library.layers()`, `library.layer(name)`, `library.vias()` | Stack in declaration order, dimensions in microns | `LefLayer`, `LefVia` |
| Query routing-layer spacing and cut counts | `layer.min_spacing(width_um, parallel_run_um)`, `layer.min_cuts(width_um)` | Microns and integer cut counts | `float \| None`, `int` |
| Dump placed DEF instances + bboxes (CSV, Parquet, table) | `def-tools instances --lef ... --def ...` | `--format csv\|parquet\|table`, `--lib`, `--clock-data`, `--columns` | Coordinates in **microns** (`DBU / UNITS DISTANCE MICRONS`) |
| Dump hierarchical DEF instances | `def-tools instances --def top.def --block-def CPU=cpu.def` | Repeat `--block-def MACRO=PATH` for each definition | Placed blocks and descendants in top-level microns |
| Stream placed DEF instance bboxes in Python | `def_tools.instance_bboxes(lefs, def_path)` | Streaming Rust iterator | `InstanceBBoxIter` (coordinates in **DEF DBU**) |
| Query routed net shapes for one net + layer | `def-tools net-shapes --def ... --net VDD --layer met1` | `--cache-dir` for repeated queries | CSV in **DEF DBU** |
| Extract SDC clocks (`create_clock` / `create_generated_clock`) | `sdc_tools.clocks(sdc_path)` or `sdc-tools clocks` | Evaluates in safe `tclsh` >= 8.6 with stubs | `list[Clock]` / TSV / JSON |
| Positively identify clock-tree cells from SDC + DEF + Liberty | `sdc_tools.clock_cells(def_path, libs, sdc_path)` or `sdc-tools clock-cells` | Forward trace from clock roots; through ICGs, stops at `ff`/`latch`/memory, pruned to cells that reach a clock pin | `ClockCells` / instance list |
| Identify clock-tree cells from STA clock/data roles (OTD or plug-in backend) + DEF + Liberty | `def_tools.timing_instances.resolve_clock_instances(data, def_path, roles)` or `def-tools instances --clock-data [BACKEND:]PATH` | Net- and pin-based; exit 3 = backend missing, 4 = malformed | `ClockInstances` / `is_clock` column |
| Report object roles and domains from timing data | `timing_data.write_clock_roles_csv(timing_data.read_clock_data(spec), stream)` | CLI: `sta-tools --source [BACKEND:]PATH` | CSV with JSON domains column |
| Read / write OTD (open timing data) | `timing_data.otd.read_otd(path)` / `write_otd(path, ...)` | Spec: `docs/otd.md`; no vendor TWF reader ships | `OtdFile` |
| Summarize SPEF/DSPF parasitics or build capacitance histogram | `pex_tools.summaries(path)` / `pex_tools.histogram(path)` / `pex-tools` | `mode="auto"` (parallel Rayon) or `mode="stream"` (low-memory) | `list[PexSummary]` / `PexHistogram` |
| Limit CPU use of the native readers | `liberty_tools.set_threads(n)` / `def_tools.set_threads(n)` / `pex_tools.set_threads(n)` / `--threads N` on every parallel command | Default: all logical CPUs; `None` removes the limit; works after the first parallel call | `get_threads() -> int` |
| Parse full SPEF/DSPF conns, caps, resistors, and `$` extensions | `pex_tools.parse(path)` | Preserves `$layer=`, `$x=`, `$y=`, and DSPF `*C x y` | `PexFile` |
| Inspect SPICE netlist structure (title, subckts, instances) | `spice_tools.parse(path, dialect="auto")` / `spice-tools summary|subckts|instances FILE` | Structural placeholder only: no hierarchy, includes, expressions, or connectivity | `SpiceFile` / TSV |
| Format, lint, or run LSP on SPICE netlists | `spicefmt` / `spice-netlist-ls` (in `spice-netlist-ls/`) | Separate offline crate and binary/PyPI release; **not** in the `open-eda-file-tools` wheel | Formatted `.sp` / diagnostics / LSP stdio |
| Read nutmeg simulation output and measure series | `waveform_tools.parse(path)` / `waveform-tools summary|variables|measure FILE` | `series.event(threshold, direction="cross", start=, stop=)`; no event raises `NoEventError` (a `LookupError`), other failures `ValueError` | `NutmegFile` / key-value lines |

---

## 2. End-to-End Multi-Tool Recipe: Instance Table with `is_seq` and `is_clock`

To produce a Parquet or CSV instance table with bounding boxes (in microns),
`is_seq` (from Liberty `ff`/`latch`), and `is_clock` (positive forward trace
from SDC clock roots through DEF connectivity):

### CLI pipeline

```bash
# 1. Trace clock-tree distribution cells (buffers/inverters/clock gates) from SDC roots:
uv run sdc-tools clock-cells \
  --sdc design.sdc \
  --def design.def.gz \
  --lib stdcell.lib \
  --output clock_cells.txt

# 2. Dump placed instances with both is_seq and is_clock columns:
uv run def-tools instances \
  --lef "pdk/*.lef" \
  --def design.def.gz \
  --lib stdcell.lib \
  --clock-data names:clock_cells.txt \
  --format parquet \
  --output instances.parquet
```

### Python orchestrator

```python
from pathlib import Path
import sdc_tools
import def_tools
from def_tools.instances import default_instance_columns, sequential_macros

lefs = [Path("stdcell.lef")]
libs = [Path("stdcell.lib")]
def_path = Path("design.def.gz")
sdc_path = Path("design.sdc")

seq_macros = sorted(sequential_macros(libs))
clk_cells = list(sdc_tools.clock_cells(def_path, libs, sdc_path).cells)
columns = default_instance_columns(has_sequential=True, has_clock=True)

rows, row_groups = def_tools.write_instance_parquet(
    lefs,
    def_path,
    "instances.parquet",
    batch_size=131_072,
    columns=columns,
    sequential=seq_macros,
    clock=clk_cells,
)
```

### `is_clock` from STA clock/data roles instead of an SDC trace

```bash
# design.otd.gz: OTD (docs/otd.md), net-based or pin-based. --lib is required for net/pin sources.
uv run def-tools instances --lef "pdk/*.lef" --def design.def.gz \
  --lib stdcell.lib --clock-data design.otd.gz --output instances.csv
# External reader selected by name
OPEN_EDA_CLOCK_DATA_BACKENDS="site-reader=my_pkg.reader:read" \
  uv run def-tools instances ... --lib stdcell.lib --clock-data site-reader:design.timing
# Exit codes: 3 = backend not installed, 4 = source malformed, 1 = other error.
```

---

## 3. `liberty_tools` — Exact Python API

```python
import liberty_tools as lt

# Parse a .lib or .lib.gz file (parallelizes cell parsing above the size
# threshold on the shared native thread pool, honoring set_threads/get_threads).
# - cells=[...]: skip unselected cell bodies at parse time.
# - cell_regex: Rust regex search on cell names in the same pass (prefilter:
#   over-selects, never under-selects). Use ^ and $ to anchor. Look-around
#   assertions are stripped to a wider pattern with a UserWarning; invalid
#   remaining patterns and combinations with cells raise ValueError.
# - skip_tables=True: byte-skip floating-point table bodies, including CCS power and
#   LVF sigma tables, when only pins, directions, attributes, ff/latch, or
#   timing-arc scalars are needed.
# - skip_kinds=[...]: byte-skip selected table kinds/families while keeping
#   structure as with skip_tables. Aliases: ccsn, output_current, ccst, ccsp,
#   driver_waveform, internal_power, constraint, ocv_sigma, cell_delay,
#   transition, retaining, receiver_capacitance, electromigration,
#   dynamic_current; exact table/vector group names also accepted. Unknown
#   kinds raise ValueError before file I/O. skip_tables=True skips every kind.
# - max_memory_bytes: optional Linux process-RSS ceiling (positive int); large
#   allocations are preflighted and RSS is monitored, raising MemoryError instead
#   of letting the process OOM-abort.
lt.parse_file(
    path: str | Path,
    cells: Sequence[str] | None = None,
    *,
    cell_regex: str | None = None,
    skip_tables: bool = False,
    skip_kinds: Collection[str] | None = None,
    progress: Callable[[int, int], object] | None = None,
    max_memory_bytes: int | None = None,
    max_memory_growth_bytes: int | None = None,  # ceiling = RSS at the call + this
    memory: "fast" | "low" | "auto" = "fast",
    index_dir: str | Path | None = None,  # cell-range index cache (needs cells/cell_regex)
) -> lt.LibertyDocument
# memory="low": stream through one window (text/8, 1-64 MiB), keep header + library-level
#   items + selected cells only; identical document (spans, digest, writer); peak follows the
#   selection (4.5 GB gzip text, 13k cells: 5.39 GB -> 0.34 GB, 5.6 s -> 4.9 s).
#   Without cells/cell_regex it saves only the gzip compressed buffer.
# memory="auto": "low" when a ceiling is set and input_info().floor_bytes would not fit it.
# index_dir: first selective parse of a plain / single-member gzip file streams it once and stores
#   cell ranges + library-level text + gzip inflate checkpoints (every 4 MiB of text, 32 KiB window)
#   as <index_dir>/<blake3(canonical path)[:32]>.ltidx; later selective parses read only the
#   selected cells (4.5 GB gzip text, 1 cell: 5.2 s / 5.3 GB -> 0.18 s / 0.16 GB). Valid while the
#   (dev, inode, size, mtime) stamp matches, else while the BLAKE3 digest matches. Ignored without a
#   selection; BGZF, multi-member gzip and custom-opener inputs parse normally. Same documents.
# Pre-parse facts (reads header, trailer, <= 4 MiB; never parses):
lt.input_info(path) -> lt.InputInfo
#   .format: "plain" | "gzip" | "bgzf" | "custom"; .file_bytes: int
#   .text_bytes: int | None (decompressed; gzip ISIZE disambiguated past 4 GiB)
#   .text_bytes_exact: bool (False when the stream's ratio chose the 2^32 multiple)
#   .floor_bytes: int | None  -> held by ANY parse: text (+ compressed bytes for gzip)
#   .estimated_peak_bytes(skip_tables=False) -> floor + 2.5x text (1.0x with skip_tables), upper bound
# Batch parse under one memory budget; returns documents in path order:
lt.parse_files(paths, cells=None, *, cell_regex=None, skip_tables=False, skip_kinds=None,
               max_memory_growth_bytes=None, workers=None,
               progress: Callable[[Path, int, int], object] | None = None,
               memory="auto", index_dir=None) -> list[lt.LibertyDocument]
#   largest first; a parse starts while running estimated peaks fit the budget (one always runs);
#   all share one ceiling (RSS at call + budget); a file whose floor exceeds the budget streams
#   (memory="low") and runs alone, or raises MemoryError before any parse with memory="fast".
lt.set_threads(threads: int | None = None) -> None  # process-wide native CPU limit (None/0 = all CPUs)
lt.get_threads() -> int
lt.release_memory() -> bool  # glibc malloc_trim: hand freed heap back to the OS
# (parse_file of an input >= 4 MiB trims when it ends, success or failure, and
# dropping the last reference to such a document trims; call it for anything else).

# Lazy cell-indexed reader (parse each requested cell on demand):
index = lt.LibraryIndex.open(path: str | Path) -> lt.LibraryIndex
index.library_name -> str
index.cell_names() -> list[str]
index.num_cells() -> int
index.cell(name: str) -> lt.Cell
index.cell_source(name: str) -> str
index.templates() -> dict[str, list[str | None]]
index.attributes() -> list[tuple[str, str]]
index.bus_naming_style -> str
index.bus_types() -> list[str]
index.bus_type(name: str) -> lt.BusType
index.energy_unit_joules() -> float | None
index.voltage_maps() -> list[tuple[str, float]]
index.voltage_map(name: str) -> float | None
index.wire_loads() -> list[str]
index.wire_load(name: str) -> lt.WireLoad
index.wire_load_selections() -> list[str]
index.wire_load_selection(name: str) -> lt.WireLoadSelection
index.wire_load_tables() -> list[str]
index.wire_load_table(name: str) -> lt.WireLoadTable
index.input_voltages() -> list[str]
index.input_voltage(name: str) -> lt.VoltageGroup
index.output_voltages() -> list[str]
index.output_voltage(name: str) -> lt.VoltageGroup
index.power_supply() -> lt.PowerSupply | None

# Document properties & methods:
doc.library_name -> str
doc.voltage_unit -> str | None
doc.current_unit -> str | None
doc.time_unit -> str | None
doc.capacitive_load_unit -> str | None
doc.bus_naming_style -> str
doc.capacitive_load_multiplier -> float | None
doc.leakage_power_unit -> str | None
doc.default_max_transition -> float | None
doc.default_fanout_load -> float | None
doc.nom_voltage -> float | None
doc.nom_temperature -> float | None
doc.cells() -> list[str]
doc.cell(name: str) -> lt.Cell
doc.bus_types() -> list[str]
doc.bus_type(name: str) -> lt.BusType
doc.voltage_maps() -> list[tuple[str, float]]
doc.voltage_map(name: str) -> float | None
doc.wire_loads() -> list[str]
doc.wire_load(name: str) -> lt.WireLoad
doc.wire_load_selections() -> list[str]
doc.wire_load_selection(name: str) -> lt.WireLoadSelection
doc.wire_load_tables() -> list[str]
doc.wire_load_table(name: str) -> lt.WireLoadTable
doc.input_voltages() -> list[str]
doc.input_voltage(name: str) -> lt.VoltageGroup
doc.output_voltages() -> list[str]
doc.output_voltage(name: str) -> lt.VoltageGroup
doc.power_supply() -> lt.PowerSupply | None
doc.scaled_cells() -> list[tuple[str, str]]   # (operating_condition, cell_name)
doc.scaled_cell(name: str, operating_condition: str) -> lt.Cell
doc.templates() -> dict[str, list[str | None]]
doc.attributes() -> list[tuple[str, str]]
doc.get(key: str) -> str | None
doc.operating_conditions() -> list[tuple[str, list[tuple[str, str]]]]
doc.operating_condition(name: str) -> list[tuple[str, str]]
doc.energy_unit_joules() -> float | None
doc.driver_waveforms() -> list[lt.TimingTable]
doc.timing_tables(**filters) -> list[dict[str, object]]
doc.internal_power_tables(**filters) -> list[dict[str, object]]
# Native Arrow batches preserve the list APIs’ column order and null rules.
doc.to_polars(kind: Literal["timing", "power"] = "timing", **filters) -> polars.DataFrame
doc.to_string() -> str
doc.write(path: str | Path) -> None

# Cell properties & methods:
cell.name -> str
cell.area -> float | None
cell.pins() -> list[str]
cell.pin(name: str) -> lt.Pin
cell.buses() -> list[str]
cell.bus(name: str) -> lt.Bus
cell.bundles() -> list[str]
cell.bundle(name: str) -> lt.Bundle
cell.bus_types() -> list[str]
cell.bus_type(name: str) -> lt.BusType
cell.attributes() -> list[tuple[str, str]]
cell.get(key: str) -> str | None
cell.set_attribute(key: str, value: str | float | int) -> None
cell.set_area(value: float) -> None
cell.cell_leakage_power -> float | None
cell.cell_leakage_power_watts -> float | None
cell.cell_footprint -> str | None
cell.dont_touch -> str | None
cell.dont_use -> str | None
cell.dynamic_currents() -> list[lt.DynamicCurrent]
cell.ff() -> lt.Ff | None
cell.latch() -> lt.Latch | None
cell.ffs() -> list[lt.Ff]
cell.latches() -> list[lt.Latch]
cell.memory() -> lt.Memory | None
cell.statetable() -> lt.StateTable | None
cell.test_cell() -> lt.TestCell | None
cell.mode_definitions() -> list[lt.ModeDefinition]
cell.mode_definition(name: str) -> lt.ModeDefinition
cell.leakage_powers() -> list[lt.LeakagePower]
cell.pg_pins() -> list[lt.PgPin]

# Pin properties & methods:
pin.name -> str
pin.direction -> str | None
pin.function -> str | None
pin.three_state -> str | None
pin.power_down_function -> str | None
pin.attributes() -> list[tuple[str, str]]
pin.get(key: str) -> str | None
pin.set_attribute(key: str, value: str | float | int) -> None
pin.capacitance -> float | None
pin.capacitance_farads -> float | None
pin.rise_capacitance -> float | None
pin.rise_capacitance_farads -> float | None
pin.fall_capacitance -> float | None
pin.fall_capacitance_farads -> float | None
pin.max_capacitance -> float | None
pin.max_capacitance_farads -> float | None
pin.min_capacitance -> float | None
pin.min_capacitance_farads -> float | None
pin.max_transition -> float | None
pin.max_transition_seconds -> float | None
pin.min_pulse_width_high -> float | None
pin.min_pulse_width_high_seconds -> float | None
pin.min_pulse_width_low -> float | None
pin.min_pulse_width_low_seconds -> float | None
pin.min_pulse_width() -> lt.MinPulseWidth | None
pin.timing_arcs(related_pin=None, timing_type=None, when=None) -> list[lt.TimingArc]
pin.internal_power(related_pin=None, related_pg_pin=None, when=None) -> list[lt.InternalPower]
pin.ccsn_stages() -> list[lt.CcsnStage]
pin.receiver_capacitances() -> list[lt.TimingTable]
pin.memory_read() -> lt.MemoryPort | None
pin.memory_write() -> lt.MemoryPort | None
pin.electromigrations() -> list[lt.Electromigration]
pin.function_expr() -> lt.BooleanExpression | None
pin.three_state_expr() -> lt.BooleanExpression | None
pin.power_down_function_expr() -> lt.BooleanExpression | None

# Bus & Bundle properties & methods (same scalar set on both):
bus.name -> str
bus.direction -> str | None
bus.function -> str | None
bus.three_state -> str | None
bus.power_down_function -> str | None
bus.bus_type -> str | None
bus.bit_names() -> list[str]
bus.pins() -> list[str]
bus.pin(name: str) -> lt.Pin
bus.timing_arcs(related_pin=None, timing_type=None, when=None) -> list[lt.TimingArc]
bus.internal_power(related_pin=None, related_pg_pin=None, when=None) -> list[lt.InternalPower]
bus.attributes() -> list[tuple[str, str]]
bus.get(key: str) -> str | None
bus.set_attribute(key: str, value: str | float | int) -> None
bus.capacitance -> float | None
bus.capacitance_farads -> float | None
bus.rise_capacitance -> float | None
bus.rise_capacitance_farads -> float | None
bus.fall_capacitance -> float | None
bus.fall_capacitance_farads -> float | None
bus.max_transition -> float | None
bus.max_transition_seconds -> float | None
bus.max_capacitance -> float | None
bus.max_capacitance_farads -> float | None
bus.min_capacitance -> float | None
bus.min_capacitance_farads -> float | None
bus.function_expr() -> lt.BooleanExpression | None
bus.three_state_expr() -> lt.BooleanExpression | None
bus.power_down_function_expr() -> lt.BooleanExpression | None
bus.memory_read() -> lt.MemoryPort | None
bus.memory_write() -> lt.MemoryPort | None
bus.electromigrations() -> list[lt.Electromigration]

bundle.name -> str
bundle.direction -> str | None
bundle.function -> str | None
bundle.three_state -> str | None
bundle.power_down_function -> str | None
bundle.members -> list[str]
bundle.pins() -> list[str]
bundle.pin(name: str) -> lt.Pin
bundle.timing_arcs(related_pin=None, timing_type=None, when=None) -> list[lt.TimingArc]
bundle.internal_power(related_pin=None, related_pg_pin=None, when=None) -> list[lt.InternalPower]
bundle.attributes() -> list[tuple[str, str]]
bundle.get(key: str) -> str | None
bundle.set_attribute(key: str, value: str | float | int) -> None
bundle.capacitance -> float | None
bundle.capacitance_farads -> float | None
bundle.rise_capacitance -> float | None
bundle.rise_capacitance_farads -> float | None
bundle.fall_capacitance -> float | None
bundle.fall_capacitance_farads -> float | None
bundle.max_transition -> float | None
bundle.max_transition_seconds -> float | None
bundle.max_capacitance -> float | None
bundle.max_capacitance_farads -> float | None
bundle.min_capacitance -> float | None
bundle.min_capacitance_farads -> float | None
bundle.function_expr() -> lt.BooleanExpression | None
bundle.three_state_expr() -> lt.BooleanExpression | None
bundle.power_down_function_expr() -> lt.BooleanExpression | None
bundle.memory_read() -> lt.MemoryPort | None
bundle.memory_write() -> lt.MemoryPort | None
bundle.electromigrations() -> list[lt.Electromigration]

# BusType properties & methods:
bus_type.name -> str
bus_type.base_type -> str | None
bus_type.data_type -> str | None
bus_type.bit_width -> int | None
bus_type.bit_from -> int | None
bus_type.bit_to -> int | None
bus_type.downto -> bool | None
bus_type.bit_names(bus_name: str, bus_naming_style: str = "%s[%d]") -> list[str]
bus_type.attributes() -> dict[str, str]
bus_type.get(key: str) -> str | None

# TimingArc & TimingTable:
arc.related_pin -> str | None
arc.timing_type -> str | None
arc.when -> str | None
arc.sdf_cond -> str | None
arc.timing_sense -> str | None
arc.attributes() -> list[tuple[str, str]]
arc.get(key: str) -> str | None
arc.related_bus_pins -> str | None
arc.mode -> str | None
arc.equal_or_opposite_output -> str | None
arc.tables() -> list[str]                     # nominal tables only
arc.table(name: str) -> lt.TimingTable
arc.sigma_tables() -> list[lt.TimingTable]    # LVF ocv_sigma_* / moment groups
arc.sigma_table(name: str, sigma_type: str | None = None) -> lt.TimingTable
arc.when_expr() -> lt.BooleanExpression | None
arc.sdf_cond_expr() -> lt.BooleanExpression | None
arc.ccsn_stages() -> list[lt.CcsnStage]

# InternalPower properties & methods:
power.related_pin -> str | None
power.related_pg_pin -> str | None
power.when -> str | None
power.attributes() -> list[tuple[str, str]]
power.get(key: str) -> str | None
power.related_bus_pins -> str | None
power.mode -> str | None
power.equal_or_opposite_output -> str | None
power.tables() -> list[str]
power.table(name: str) -> lt.TimingTable
power.sigma_tables() -> list[lt.TimingTable]
power.sigma_table(name: str, sigma_type: str | None = None) -> lt.TimingTable
power.when_expr() -> lt.BooleanExpression | None

# Memory, StateTable, Mode, TestCell & Electromigration:
memory.memory_type -> str | None
memory.address_width -> int | None
memory.word_width -> int | None
memory.attributes() -> list[tuple[str, str]]
memory.get(key: str) -> str | None

memory_port.address -> str | None
memory_port.clocked_on -> str | None
memory_port.enable -> str | None
memory_port.attributes() -> list[tuple[str, str]]
memory_port.get(key: str) -> str | None

statetable.input_nodes -> list[str]
statetable.internal_nodes -> list[str]
statetable.table -> str | None
statetable.rows -> list[tuple[list[str], list[str], list[str]]]
statetable.attributes() -> list[tuple[str, str]]
statetable.get(key: str) -> str | None

mode_definition.name -> str
mode_definition.values() -> list[lt.ModeValue]
mode_definition.value(name: str) -> lt.ModeValue

mode_value.name -> str
mode_value.when -> str | None
mode_value.when_expr() -> lt.BooleanExpression | None
mode_value.sdf_cond -> str | None
mode_value.attributes() -> list[tuple[str, str]]
mode_value.get(key: str) -> str | None

test_cell.pins() -> list[str]
test_cell.pin(name: str) -> lt.Pin
test_cell.buses() -> list[str]
test_cell.bus(name: str) -> lt.Bus
test_cell.bundles() -> list[str]
test_cell.bundle(name: str) -> lt.Bundle
test_cell.ffs() -> list[lt.Ff]
test_cell.ff() -> lt.Ff | None
test_cell.latches() -> list[lt.Latch]
test_cell.latch() -> lt.Latch | None
test_cell.statetable() -> lt.StateTable | None

electromigration.related_pin -> str | None
electromigration.related_bus_pins -> str | None
electromigration.when -> str | None
electromigration.when_expr() -> lt.BooleanExpression | None
electromigration.tables() -> list[str]
electromigration.table(name: str) -> lt.TimingTable
electromigration.attributes() -> list[tuple[str, str]]
electromigration.get(key: str) -> str | None

# Library wire-load, voltage & power-supply groups:
wire_load.name -> str
wire_load.resistance -> float | None
wire_load.capacitance -> float | None
wire_load.area -> float | None
wire_load.slope -> float | None
wire_load.fanout_lengths -> list[tuple[float, float]]
wire_load.attributes() -> list[tuple[str, str]]
wire_load.get(key: str) -> str | None

wire_load_selection.name -> str
wire_load_selection.areas -> list[tuple[float, float, str]]
wire_load_selection.attributes() -> list[tuple[str, str]]
wire_load_selection.get(key: str) -> str | None

wire_load_table.name -> str
wire_load_table.attributes() -> list[tuple[str, str]]
wire_load_table.get(key: str) -> str | None

voltage_group.name -> str            # input_voltage / output_voltage groups
voltage_group.vil -> float | None
voltage_group.vih -> float | None
voltage_group.vimin -> float | None
voltage_group.vimax -> float | None
voltage_group.vol -> float | None
voltage_group.voh -> float | None
voltage_group.vomin -> float | None
voltage_group.vomax -> float | None
voltage_group.attributes() -> list[tuple[str, str]]
voltage_group.get(key: str) -> str | None

power_supply.default_power_rail -> str | None
power_supply.power_rails -> list[tuple[str, float]]
power_supply.attributes() -> list[tuple[str, str]]
power_supply.get(key: str) -> str | None

# Ff & Latch properties & methods:
ff.variable1 -> str | None
ff.variable2 -> str | None
ff.bank_width -> int | None
ff.next_state -> str | None
ff.clocked_on -> str | None
ff.clocked_on_also -> str | None
ff.clear -> str | None
ff.preset -> str | None
ff.clear_preset_var1 -> str | None
ff.clear_preset_var2 -> str | None
ff.power_down_function -> str | None
ff.attributes() -> list[tuple[str, str]]
ff.get(key: str) -> str | None
ff.next_state_expr() -> lt.BooleanExpression | None
ff.clocked_on_expr() -> lt.BooleanExpression | None
ff.clocked_on_also_expr() -> lt.BooleanExpression | None
ff.clear_expr() -> lt.BooleanExpression | None
ff.preset_expr() -> lt.BooleanExpression | None
ff.power_down_function_expr() -> lt.BooleanExpression | None

latch.variable1 -> str | None
latch.variable2 -> str | None
latch.bank_width -> int | None
latch.enable -> str | None
latch.enable_also -> str | None
latch.data_in -> str | None
latch.clear -> str | None
latch.preset -> str | None
latch.clear_preset_var1 -> str | None
latch.clear_preset_var2 -> str | None
latch.power_down_function -> str | None
latch.attributes() -> list[tuple[str, str]]
latch.get(key: str) -> str | None
latch.enable_expr() -> lt.BooleanExpression | None
latch.enable_also_expr() -> lt.BooleanExpression | None
latch.power_down_function_expr() -> lt.BooleanExpression | None
latch.data_in_expr() -> lt.BooleanExpression | None
latch.clear_expr() -> lt.BooleanExpression | None
latch.preset_expr() -> lt.BooleanExpression | None

table.name -> str
table.sigma_type -> str | None                # None for nominal tables
table.index_1 -> list[float]
table.index_2 -> list[float]
table.index_3 -> list[float]
table.values -> list[float]   # flat row-major: index_1 slowest, index_3 fastest
table.template -> str | None
table.axis_roles() -> list[str | None]
table.axis_role(axis: int) -> str | None   # 1-based: 1, 2, or 3
table.lookup(index_1=None, index_2=None, index_3=None, **roles) -> float | None
# extrapolate: "linear" | "clamp" | "error"
table.interpolate(index_1=None, index_2=None, index_3=None, *, extrapolate="linear", **roles) -> float
table.interpolate_ex(index_1=None, index_2=None, index_3=None, *, extrapolate="linear", **roles) -> tuple[float, bool]
table.interpolate_many(points: Sequence[Sequence[float]], *, extrapolate="linear") -> tuple[list[float], list[bool]]
table.value_at(row: int, col: int, depth: int | None = None) -> float
table.vectors() -> list[lt.TimingTable]
table.to_polars() -> polars.DataFrame

# Library Comparison:
diff = lt.compare(
    a, b, *, cells=None, cell=None, pin=None, table=None,
    interpolate=False, grid=None, tolerance=1e-9,
) -> lt.Comparison
diff.has_differences -> bool
diff.entries -> list[lt.CompareEntry]
diff.matched -> list[lt.CompareEntry]
diff.mismatched -> list[lt.CompareEntry]
diff.unmatched -> list[lt.CompareEntry]
diff.only_in_a -> list[lt.ArcKey]
diff.only_in_b -> list[lt.ArcKey]
diff.unit_mismatches -> list[lt.UnitMismatch]
diff.axis_role_mismatches -> list[lt.AxisRoleMismatch]
diff.malformed_tables -> list[lt.MalformedTable]
diff.waveform_mismatches -> list[lt.WaveformMismatch]
diff.summary() -> dict[str, object]
diff.to_polars() -> polars.DataFrame
```

### Critical Liberty Invariants

1. **Axis roles are per-table (`table.axis_roles()`)**: one library stores
   `index_1 = input_net_transition`, another stores `index_1 =
   total_output_net_capacitance`. Query by role (`table.lookup(load=...,
   transition=...)`) instead of assuming a fixed axis order.
   An omitted `index_N` inherits coordinates for that axis from its named
   template in full, filtered, and indexed reads.
2. **Flat table values are row-major**: `index_1` varies slowest, `index_3`
   fastest. Use `table.lookup()` (by coordinate value) or `table.value_at()`
   (by 0-based grid index). `interpolate()` blends 1D–3D grids in table units.
   `interpolate_ex()` flags any coordinate beyond its axis range, including
   clamped coordinates. `interpolate_many()` takes rows in index order and
   returns values and outside flags in input order. The grid must have
   strictly increasing finite axes and complete values. A singleton axis
   still requires a coordinate. A scalar uses an empty coordinate row.
3. **`when` filter is Boolean implication**: `when="A"` matches `"A & B"` and
   `"A & !B"`, but not `"A | B"` or arcs without a `when` attribute.
   Operator precedence is inversion, XOR, AND, then OR.
4. **`internal_power` is switching energy in joules**: multiply table values by
   `doc.energy_unit_joules()`.
5. Comparison includes scalar values and aligns CCS waveforms by operating
   point. `waveform_mismatches` includes unmatched or ambiguous points and
   unequal reference times. Formatting preserves literal line endings inside
   quoted values.

---

## 4. `lef_tools` — Exact Python API

```python
import lef_tools

library = lef_tools.parse_lef(
    paths: str | Path | Sequence[str | Path],
    *,
    macros: Sequence[str] | None = None,
) -> lef_tools.LefLibrary

library.macro_names() -> list[str]
library.macros() -> list[lef_tools.LefMacro]
library.macro(name: str) -> lef_tools.LefMacro          # raises KeyError if absent
library.duplicate_macro_names() -> list[str]            # last definition wins
library.layers() -> list[lef_tools.LefLayer]            # first definition wins
library.layer(name: str) -> lef_tools.LefLayer          # exact name, KeyError if absent
library.vias() -> list[lef_tools.LefVia]                # first-seen order, last definition wins

macro.name -> str
macro.has_size -> bool                                # False when SIZE is absent
macro.width_microns -> float                          # 0.0 when SIZE is absent
macro.height_microns -> float                         # 0.0 when SIZE is absent
macro.origin_x_microns -> float
macro.origin_y_microns -> float
macro.pin_names() -> list[str]
macro.pins() -> list[lef_tools.LefPin]
macro.pin(name: str) -> lef_tools.LefPin                # raises KeyError if absent

pin.name -> str
pin.direction -> str | None                             # lowercase: "input", "output", "inout"
pin.use -> str | None                                   # lowercase: "signal", "power", "ground", "clock"
pin.ports() -> list[lef_tools.LefPort]

port.rects() -> list[lef_tools.LefRect]
port.polygons() -> list[lef_tools.LefPolygon]
port.layers() -> list[str]                              # rect layers, then polygon layers, each once
port.has_unsupported_geometry -> bool                   # True when PATH/VIA/ITERATE encountered

rect.layer -> str
rect.x0_microns -> float                                # normalized so x0 <= x1, y0 <= y1
rect.y0_microns -> float
rect.x1_microns -> float
rect.y1_microns -> float

polygon.layer -> str
polygon.mask -> int | None
polygon.bbox -> tuple[float, float, float, float]       # x0, y0, x1, y1 in microns
polygon.points -> list[tuple[float, float]]             # vertices in microns, declaration order

layer.name -> str
layer.kind -> str                                      # ROUTING, CUT, MASTERSLICE, OVERLAP, IMPLANT, or raw TYPE
layer.lef58_type -> str | None                          # uppercase subtype
layer.stack_index -> int                                # zero-based across the stack
layer.routing_order -> int | None                       # zero-based among ROUTING layers
layer.cut_order -> int | None                           # zero-based among CUT layers
layer.direction -> str | None                          # HORIZONTAL, VERTICAL, DIAG45, DIAG135
layer.width_um, layer.min_width_um -> float | None
layer.pitch_x_um, layer.pitch_y_um -> float | None
layer.offset_x_um, layer.offset_y_um -> float | None
layer.spacing_um -> float | None                        # first unqualified SPACING, None for table-only spacing
layer.sheet_resistance -> float | None                  # ohms per square
layer.cut_resistance -> float | None                    # ohms per cut
layer.thickness_um -> float | None

layer.spacing_table -> lef_tools.LefSpacingTable | None   # PARALLELRUNLENGTH
layer.unsupported_spacing_tables -> list[str]            # e.g. INFLUENCE, TWOWIDTHS
layer.minimum_cut_rules -> list[lef_tools.LefMinimumCutRule]
layer.cut_classes -> list[lef_tools.LefCutClass]          # LEF58_CUTCLASS sizes, declaration order
layer.min_spacing(width_um: float, parallel_run_um: float) -> float | None
layer.min_cuts(width_um: float) -> int

table.widths_um, table.parallel_run_lengths_um -> list[float]
table.spacings_um -> list[list[float]]                    # width rows, run-length columns
rule.num_cuts -> int
rule.width_um -> float
rule.within_um, rule.length_um, rule.length_within_um -> float | None
rule.direction -> str | None                            # FROMABOVE or FROMBELOW
cutclass.name -> str
cutclass.width_um -> float                              # microns
cutclass.length_um -> float | None                      # microns, None when LENGTH is absent

via.name -> str
via.is_default -> bool
via.rule, via.pattern -> str | None
via.resistance -> float | None                          # ohms
via.layers -> list[lef_tools.LefViaLayer]                # declaration order
via.cut_array -> lef_tools.LefViaCutArray | None         # generated via cuts
via.bot_routing_layer, via.cut_layer, via.top_routing_layer -> str | None

via_layer.name -> str
via_layer.shapes -> list[lef_tools.LefViaGeometry]
shape.mask -> int | None
shape.bbox -> tuple[float, float, float, float]          # x0, y0, x1, y1 in microns
shape.points -> list[tuple[float, float]]               # vertices in microns, empty for rectangles

cut_array.cut_layer -> str
cut_array.rows, cut_array.cols -> int
cut_array.cut_w, cut_array.cut_h -> float               # microns
cut_array.pitch_x, cut_array.pitch_y -> float           # center-to-center microns
cut_array.first_center_x, cut_array.first_center_y -> float  # lower-left cut center in microns
```

Pass technology LEFs first to preserve their layer order. `macros=` filters
only macro bodies. Use `macros=[]` to read the technology without loading macros.
`spacing_um` is `None` for table-only spacing, including Metal1 through Metal4
in the IHP SG13CMOS5L tech LEF. `min_spacing` chooses the last row and column
whose thresholds are at or below the inputs, using the first entry below an
axis range. With no parallel run-length table it falls back to `spacing_um`.
`min_cuts` takes the maximum count across direct-wire rules with thresholds
strictly below the width, considering both directions and defaulting to 1.
`LENGTH` rules are available as raw metadata for attached thin wires.

---

## 5. `def_tools` — Exact Python API

Instance readers use `END COMPONENTS` to finish the section. The declared count
is advisory. The instance CLI and OTD windows exporter stage named outputs and
publish only complete results. OTD windows read the source once and reject output
aliases. Net geometry lookup uses exact case-sensitive spelling and rounds
explicit fractional widths to the nearest DBU. DEF caches select one complete
generation per query and can read the legacy flat v1 layout.

```python
import def_tools

# Streaming iterators (coordinates in DEF database units, integer DBU):
# Load a mapped DEF hierarchy once and traverse it repeatedly.
hierarchy = def_tools.read_def_hierarchy(lefs, top_def, [("CPU", cpu_def)])
hierarchy.dbu_per_micron  # int, common DBU per micron
for bbox in hierarchy.instances():  # same InstanceBBox type, full instance path
    print(bbox.instance, bbox.llx, bbox.lly)

for bbox in def_tools.instance_bboxes(lefs: Sequence[str | Path], def_path: str | Path):
    bbox.instance -> str
    bbox.macro_name -> str
    bbox.status -> str          # "PLACED" | "FIXED" | "COVER" (UNPLACED skipped)
    bbox.orient -> str          # "N" | "S" | "E" | "W" | "FN" | "FS" | "FE" | "FW"
    bbox.llx -> int             # DBU
    bbox.lly -> int             # DBU
    bbox.urx -> int             # DBU
    bbox.ury -> int             # DBU
    bbox.as_tuple() -> tuple[str, str, str, str, int, int, int, int]

for shape in def_tools.net_shapes(def_path: str | Path, net: str, layer: str):
    shape.net -> str
    shape.section -> str        # "NETS" | "SPECIALNETS"
    shape.route_status -> str   # net-level `+ RECT`: preceding bare status (`+ FIXED + RECT`), else "ROUTED"
    shape.shape_type -> str     # wires: special `+ SHAPE` value or ""; "RECT" for RECT patches
    shape.layer -> str
    shape.width -> int          # DBU; always 0 for regular-net wires (width lives in technology LEF)
    shape.x1 -> int             # DBU center-line endpoints (wire) or lower-left corner (RECT)
    shape.y1 -> int
    shape.x2 -> int             # DBU
    shape.y2 -> int
    shape.llx -> int            # DBU bbox, includes width and wire-extension padding
    shape.lly -> int            # DBU
    shape.urx -> int            # DBU
    shape.ury -> int            # DBU
# after iterating (or at any point), route pieces the parser skipped because it
# could not place them on a layer:
shapes.skipped -> dict[str, int]  # {"after_via": n, "polygon": n, "subnet": n}
# An error ends the iteration: the exception is raised once, then the iterator
# is exhausted (rows before the error are unaffected).

# Native writers (coordinates in MICRONS = DBU / UNITS DISTANCE MICRONS):
# columns: optional list of (source_name, output_name) pairs.
# Sources: "instance", "base_cell", "status", "orient", "is_seq", "is_clock", "llx", "lly", "urx", "ury".
# "is_seq" requires sequential=[macro_names...]; "is_clock" requires clock=[instance_names...].
def_tools.write_instance_bbox_csv(
    lefs, def_path, output: str | Path | None,
    columns=None, sequential=None, clock=None,
) -> int

def_tools.write_instance_table(
    lefs, def_path, output: str | Path | None,
    columns=None, sequential=None, clock=None,
) -> int

def_tools.write_instance_parquet(
    lefs, def_path, output: str | Path, batch_size: int,
    columns=None, sequential=None, clock=None,
) -> tuple[int, int]   # (rows_written, row_groups)

# One-call resolution of the is_seq / is_clock inputs (what the CLI does):
from def_tools.instances import instance_flag_inputs
sequential, clock, warnings = instance_flag_inputs(
    def_path, libs,                 # libs parsed once (skip_tables=True) for both columns
    clock_data=None,                # "[BACKEND:]PATH", e.g. "x.otd.gz" or "names:clock_cells.txt"
) -> tuple[list[str] | None, list[str] | None, list[str]]   # None = input not supplied

# Liberty clock roles (shared by sdc_tools.clock_cells and clock-data resolution):
from def_tools.clock_roles import cell_clock_roles, CellClockRole
roles = cell_clock_roles(libs) -> dict[str, CellClockRole]
role.inputs -> tuple[str, ...]      # clock-through inputs (ICG: clock pin only)
role.outputs -> tuple[str, ...]     # (ICG: clock_gate_out_pin if flagged)
role.endpoint -> bool               # ff / latch / memory / clock:true pin, and not an ICG
role.clock_pins -> tuple[str, ...]  # pins a clock is delivered to
role.clock_gate -> bool             # clock_gating_integrated_cell present
role.sequential -> bool             # ff or latch group (the is_seq definition; true for ICGs)

# Clock/data classification backends and reporting (timing_data)
from timing_data import (
    ClockData, DomainKey, read_clock_data, write_clock_roles_csv,
    register_backend, backends, parse_source,
    ClockDataError, ClockDataBackendError, ClockDataFormatError,
)
data = read_clock_data("design.otd.gz" | "otd:PATH" | "names:PATH" | "<plugin>:PATH") -> ClockData
data.backend -> str; data.source -> Path
data.nets -> Mapping[str, str]                    # net -> role ("c" | "d" | "u" | "z")
data.pins -> Mapping[tuple[str, str], str]        # (instance, pin) -> role; instance "-" = port
data.instances -> Mapping[str, str]               # instance -> role
data.domains -> Mapping[DomainKey, tuple[str, ...]]  # keys: ("net", name), ("pin", instance, pin), ("instance", name)
data.clock_nets() / data.clock_pins() / data.clock_instances()   # objects with role "c"
write_clock_roles_csv(data, stream) -> None  # text stream, JSON array or empty domain field

# Join timing roles to DEF and Liberty
from def_tools.timing_instances import ClockInstances, resolve_clock_instances
result = resolve_clock_instances(data, def_path, roles) -> ClockInstances
result.cells -> tuple[str, ...]                   # sorted DEF instance names
result.unmatched_nets / result.unmatched_pins     # clock objects absent from the DEF
result.unclassified -> tuple[str, ...]            # on a clock object, macro not in Liberty: NOT in cells
result.warnings() -> list[str]
# Errors: ClockDataBackendError (.exit_code 3, backend not installed),
#         ClockDataFormatError (.exit_code 4, malformed / empty source),
#         ClockDataError (.exit_code 1: no --lib for nets/pins, or no clock object exists in the DEF).
# Plug-in: reader(path: Path) -> ClockData, registered via register_backend(name, reader),
#   entry-point group "open_eda_file_tools.clock_data", or env OPEN_EDA_CLOCK_DATA_BACKENDS
#   ("name=pkg.module:reader,..."). Built-ins "otd" and "names" cannot be replaced.
backends() -> tuple[str, ...]  # backend names without importing reader modules
# Backend contract: one role per object; any clock record makes the object "c".

# OTD (timing_data.otd), formal spec in docs/otd.md:
from timing_data.otd import read_otd, write_otd, write_otd_windows_csv, OtdClock, OtdWindow
otd = read_otd(path) -> OtdFile     # ValueError "file:line: ..." when malformed
otd.design -> str; otd.clocks -> tuple[OtdClock, ...]   # OtdClock(name, period, rise_edge, fall_edge, attributes=())
otd.time_unit / otd.cap_unit / otd.res_unit -> float | None   # seconds / farads / ohms per unit
otd.slew_thresholds -> tuple[float, float] | None             # percent of swing
otd.attributes -> tuple[tuple[str, str], ...]                 # header text (corner, program, writer_options, export_scope, ...)
otd.windows -> int                                            # count of w lines
otd.nets -> dict[str, str]; otd.pins -> dict[tuple[str, str], str]   # object -> role
otd.net_drivers -> dict[str, tuple[str, str]]                 # net -> (driver instance, pin), when supplied
otd.domains -> dict[str | tuple[str, str], tuple[int, ...]]   # clock indices: clocks= attr, else window clocks
otd.domain_names(key) -> tuple[str, ...]
otd.object_attributes -> dict[key, dict[str, str]]            # load (cap_unit range), value (0|1 for z),
                                                              # drive_rise / drive_fall (res_unit range), free keys
# OtdWindow(clock: int | None, edge: "r" | "f" | "-", role, values: 8-tuple of float | None,
#           rise_res=None, rise_slack=None, fall_res=None, fall_slack=None,   # (min, max) ranges
#           attributes=())    # values = rise_early, rise_late, fall_early, fall_late, then 4 slews
#   Use None for an unspecified arrival bound or slew.
write_otd(path, *, design="", time_unit=None, cap_unit=None, res_unit=None, slew_thresholds=None,
          clocks=(), attributes=(), nets=None, pins=None, net_drivers=None, windows=None,
          domains=None, object_attributes=None, precision=6) -> None   # ".gz" suffix gzips
# Optional provenance example: attributes=(("writer_options", "precision=6"),)
# Text grammar (docs/otd.md): `n <net> <role>`; `i <instance>` then `p <pin> <role>` (instance `-` = ports);
#   `w <clock|-> <r|f|-> <role> <8 decimals or ->`; trailing key=value attrs; mandatory `end <nets> <pins> <windows>`.
#   A net may carry both driver_instance= and driver_pin=; instance "-" means a driving top-level port.
#   Body numbers are fixed-point decimals (no exponent); precision = max fractional digits written.
# Native reader parses group-aligned blocks in parallel (rayon) within the set_threads limit.
write_otd_windows_csv(path, output: str | None) -> int     # one CSV row per window

# Binary DEF cache for repeated net/clock queries:
def_tools.write_def_cache(def_path: str | Path, cache_dir: str | Path) -> None
def_tools.write_net_shapes_csv(def_path, net, layer, output) -> dict[str, int]   # {"after_via", "polygon", "subnet"}
def_tools.write_net_shapes_csv_from_cache(cache_dir, net, layer, output) -> dict[str, int]

# CPU limit for every native reader (DEF, OTD, SPEF/DSPF) and for Liberty
# parsing in cell_clock_roles; process-wide, also exported by pex_tools:
def_tools.set_threads(threads: int | None = None) -> None   # None or 0 = all logical CPUs (default)
def_tools.get_threads() -> int                              # the limit, else the CPU count
# RAYON_NUM_THREADS still sets the default, but only before the first parallel
# call; set_threads works at any time. A reader that overlaps its sequential
# scan with parallel parsing counts the scan thread inside the limit, and does
# not overlap at all when the limit is 1. Outputs do not depend on the limit.
```

---

## 6. `sdc_tools` — Exact Python API

Requires system `tclsh` >= 8.6 on `PATH` (or `TCLSH=/path/to/tclsh`). Evaluates
SDC in a Tcl safe interpreter (`interp create -safe`) with stubbed SDC commands.
`-master_clock` accepts a bare clock name or a one-clock `[get_clocks ...]`
collection and takes precedence over inference from `-source`. A DEF trace
expands `*` and `?` within the requested object kind. `clocks()` keeps the
symbolic name or pattern and does not need a DEF.

```python
import sdc_tools

# Extract created clocks in file order:
for clk in sdc_tools.clocks(sdc_path: str | Path):
    clk.name -> str
    clk.period -> float | None
    clk.waveform -> tuple[float, ...]
    clk.sources -> tuple[str, ...]          # symbolic: ("port:clk", "pin:div/Q", ...)
    clk.generated_from -> str | None
    clk.divide_by -> int | None
    clk.multiply_by -> int | None
    clk.edges -> tuple[float, ...]
    clk.invert -> bool

# Forward-trace clock-tree distribution cells from SDC roots through DEF connectivity:
# Uses Liberty (parsed concurrently with skip_tables=True) for pin directions and
# ff/latch/memory endpoints and clock gates. Traces through integrated clock gates
# (clock pin -> gated clock; never via the enable pin). Never uses macro-name patterns.
# prune=True (default) keeps paths to clock pins and sequential drivers on
# explicit clock roots. A divider's data-only fan-out is dropped.
result = sdc_tools.clock_cells(
    def_path: str | Path,
    libs: Sequence[Path | str],
    sdc_path: str | Path,
    *,
    prune: bool = True,
) -> sdc_tools.ClockCells
result.clocks -> tuple[sdc_tools.Clock, ...]
result.cells -> tuple[str, ...]             # sorted clock-tree instance names
```

---

## 7. `pex_tools` — Exact Python API

Reads SPEF and DSPF (`.spef`, `.spef.gz`, `.dspf`, `.dspf.gz`).
`mode="auto"` parses net blocks in parallel with Rayon. `mode="stream"` retains
one raw net block at a time, the header and name map, and only the requested
per-net results. `header()` stops at the first net header. `parse()` with
`keep_entries=False` returns equivalent metadata and totals in both modes.
A SPEF `min:typ:max` value contributes the typical value after all three
corners are validated. Malformed required values raise errors naming the net
and record. `pex_tools.set_threads(n)` and `get_threads()` use the same
process-wide CPU limit as `def_tools.set_threads`.

```python
import pex_tools

# Header only (fast, does not scan nets):
hdr = pex_tools.header(path: str | Path) -> pex_tools.PexHeader
hdr.standard -> str
hdr.design -> str
hdr.t_unit -> str
hdr.c_unit -> str
hdr.r_unit -> str
hdr.l_unit -> str
hdr.divider -> str
hdr.delimiter -> str
hdr.bus_delimiter -> str
hdr.ports -> list[tuple[str, str]]

# Per-net summaries (no element lists materialized):
for net in pex_tools.summaries(path: str | Path, mode: str = "auto"):
    net.name -> str
    net.total_cap -> float
    net.ground_cap -> float
    net.coupling_cap -> float
    net.cap_count -> int
    net.res_count -> int
    net.res_total -> float

# Capacitance histogram computed in Rust:
hist = pex_tools.histogram(path: str | Path, bins: int = 20, mode: str = "auto") -> pex_tools.PexHistogram
hist.min -> float
hist.max -> float
hist.bounds -> list[float]      # length = bins + 1
hist.counts -> list[int]        # length = bins

# Full parse (conns, caps, resistors, DSPF *C coordinates, and $ extensions):
pex = pex_tools.parse(path: str | Path, keep_entries: bool = True, mode: str = "auto") -> pex_tools.PexFile
pex.digest -> str             # blake3:<hex> of the file on disk
pex.header -> pex_tools.PexHeader
for net in pex.nets:
    net.name -> str
    net.total_cap -> float
    net.ground_cap -> float
    net.coupling_cap -> float
    net.ext -> str | None
    net.conns -> list[pex_tools.PexConn]    # .name, .direction, .attrs, .x, .y
    net.caps -> list[pex_tools.PexCap]      # .id, .node1, .node2 (None=ground), .value, .ext
    net.res -> list[pex_tools.PexRes]       # .id, .node1, .node2, .value, .ext
```

## 8. `spice_tools` — Exact Python API

Structural placeholder only: title, dialect, subcircuits/ports/default
params, top-level instances, and directives. No hierarchy, `.include`
following, expression evaluation, connectivity, linting, or formatting.
The grammar lives in `crates/spice-netlist-syntax`, the canonical path crate
maintained in this repository and shared with `spice-netlist-ls/` (the
federated formatter/linter/LSP crate, released separately via
`spice-netlist-ls-v*` tags and not bundled in the root wheel). SPICE builds
need no crates.io index; root crates come from `vendor/cargo` and LS crates
come from `spice-netlist-ls/vendor/cargo`.

```python
import spice_tools

netlist = spice_tools.parse(path: str | Path, dialect: str = "auto") -> spice_tools.SpiceFile
# dialect: "auto" (detect) | "hspice" | "ngspice" | "spectre" | "ltspice" (aliases hsp/ng/lt/specter; any case).
# Plain/gzip by content. UTF-8 with Latin-1 fallback.
# Unreadable -> OSError. Unknown dialect -> ValueError.
netlist.source -> str         # complete decoded text with original line endings
netlist.digest -> str         # blake3:<hex> of the file on disk
netlist.title -> str | None    # first content statement, unless its first line starts . * // + simulator lang subckt inline subckt parameters
netlist.dialect -> str
netlist.subckts() -> list[spice_tools.Subckt]   # file order, duplicates kept
sub = netlist.subckt(name: str) -> spice_tools.Subckt   # ASCII case-insensitive; last declaration wins; KeyError if absent
netlist.instances() -> list[spice_tools.Instance]       # top-level only
netlist.directives() -> list[spice_tools.Directive]     # top-level only
netlist.references() -> list[spice_tools.FileReference] # direct inputs/search dirs in line order (line, kind, path, section)
netlist.highlight_tokens() -> list[spice_tools.HighlightToken] # sorted, non-overlapping (start, end, kind) char spans over netlist.source
tokens = spice_tools.highlight_tokens(text: str, dialect: str = "auto") -> list[spice_tools.HighlightToken]
# kind: "variable" | "type" | "function" | "keyword" | "property" | "string" | "number" | "comment" | "operator"

# Simulator command parser & recursive input fingerprinting:
cmd = spice_tools.parse_command(argv: Sequence[str] | str, *, simulator: str | None = None) -> spice_tools.Command
# cmd.simulator, cmd.profile, cmd.argv, cmd.arguments (Argument(option, value, role)), cmd.netlists
# Raises UnknownFileOption for an unknown switch with a path-like operand.
key = spice_tools.fingerprint(path, **options) -> str   # blake3:<64 hex>
manifest = spice_tools.fingerprint_manifest(
    path: str | Path,
    *,
    dialect: str = "auto",
    mode: str = "checksum",          # "checksum" (BLAKE3 bytes) | "metadata" (size + mtime_ns)
    command: Command | str | Sequence[str] | None = None,
    search_paths: Sequence[str | Path] = (),
    env: Mapping[str, str] | None = None,
    env_vars: Sequence[str] = (),
    simulator_version: str | None = None,
    cwd: str | Path | None = None,
    cache: str | Path | None = None, # SQLite cache of unresolved scans
    path_aliases: Mapping[str | Path, str] | None = None, # prefix -> logical token (longest prefix first)
) -> dict[str, Any]
# Relative includes inside a symlinked file resolve beside the symlink's parent
# directory while content identity/dedup uses the resolved target path.
# ngspice `pre_osdi <path>...` inside `.control` ... `.endc`/bare `endc` emits `leaf` references.
# path_aliases rewrites paths/references/search_paths/working_directory/env/command tokens for portable cache keys.
# Missing/unresolvable inputs raise FingerprintError (subclass of ValueError).

sub.name -> str
sub.ports -> list[str]
sub.params -> list[spice_tools.Param]        # .subckt header defaults and Spectre parameters lines
sub.ends_name -> str | None                  # set only on mismatching ends <name>
sub.ends_line -> int | None                  # first physical line of ends card, or None if missing
sub.line -> int             # 1-based start line
sub.end_line -> int         # 1-based inclusive end line
sub.source -> str           # original decoded text for those lines
sub.instances() / sub.directives() / sub.statements()   # statements merges both by line

inst.name -> str
inst.kind -> str                             # uppercased first letter ("?" if not ASCII alphabetic)
inst.positional -> list[str]                 # full card before first name=value; prefer over nodes
inst.nodes -> list[str]                      # shared-parser heuristic (truncates 5-terminal MOS)
inst.model_or_value -> str | None
inst.params -> list[spice_tools.Param]       # spaced w = 1u forms merge; 5-terminal heuristic may prefix a valueless model-name param
inst.line -> int             # 1-based start line
inst.end_line -> int         # 1-based inclusive end line
inst.source -> str           # original decoded text for those lines

dir.name -> str                              # without the dot, lowercased
dir.args -> list[str]
dir.params -> list[spice_tools.Param]
dir.line -> int             # 1-based start line
dir.end_line -> int         # 1-based inclusive end line
dir.source -> str           # original decoded text for those lines

param.name -> str                            # raw, never evaluated
param.value -> str

# .subckt /.ends and Spectre [inline] subckt / ends are both parsed; paren
# port lists are cleaned and a Spectre `parameters ...` body line merges into
# sub.params. `\` line continuation and + continuations join, comments are
# stripped per physical line before joins, and simulator lang=spice/spectre
# switch dialect per section (mixed files work; --dialect is the pre-switch
# fallback).
# .control/.endc (or bare endc) and .protect/.unprotect interiors are skipped
# (boundary cards kept as directives; ngspice pre_osdi inside .control emits leaf refs);
# a top-level .end is kept and stops the file.
# An unterminated .control/.protect block or empty subckt name is a ValueError.
# // comment lines, orphan + continuations, and simulator lang= headers are not records.
# A nested subckt inside a body is a ValueError naming it and its line.
# CLI: spice-tools command -- SIMULATOR [ARGS...]
#      spice-tools references FILE [--dialect D]
#      spice-tools fingerprint FILE [--dialect D] [--mode checksum|metadata] [--cache DB]
#          [-I DIR] [--env NAME[=VAL]] [--cwd DIR] [--simulator-version V]
#          [--command CMD] [--path-alias PREFIX=TOKEN] [--manifest]
#      spice-tools summary FILE [--dialect D]
#      spice-tools subckts FILE [--dialect D] [--output PATH]
#      spice-tools instances FILE [--dialect D] [--subckt NAME] [--output PATH]
```

## 9. `waveform_tools` — Exact Python API

Nutmeg (ngspice raw) simulation output: plots of variables against a
sweep axis (time or frequency), ASCII or `Binary:` (little-endian
doubles), real or complex, every plot kept in file order. This is
simulation output data, not SPICE netlists; the packages are separate.

```python
import waveform_tools

waveform = waveform_tools.parse(path: str | Path) -> waveform_tools.NutmegFile
# Unreadable -> OSError; malformed -> ValueError naming plot and location.
waveform.title -> str | None        # first plot's Title:
waveform.date -> str | None         # first plot's Date:
waveform.plots() -> list[waveform_tools.NutmegPlot]   # file order, all kept
plot = waveform.plot(selector: int | str) -> waveform_tools.NutmegPlot
# int: 0 <= i < len else IndexError (no negatives, no bool -> TypeError).
# str: plot name, last match wins; KeyError if absent.

plot.name -> str                    # Plotname:
plot.complex -> bool                # Flags: complex
plot.points -> int
plot.variables() -> list[waveform_tools.NutmegVariable]   # duplicates kept
series = plot.variable(name: str) -> waveform_tools.NutmegSeries
# last exact match wins; KeyError if absent. plot.series(index) also exists.

variable.name -> str
variable.kind -> str                # type word as written (voltage, time, ...)

series.name / series.kind / series.axis_name -> str     # properties
series.values() -> list[float | complex]                # point order, as written
series.axis_values() -> list[float]                     # first variable (real parts if complex)
series.value_at(x: float) -> float | complex            # linear interpolation; outside axis -> ValueError
series.event(threshold, direction="cross", start=None, stop=None) -> float
# first crossing in [start, stop]; direction "rise"|"fall"|"cross" (slope dy/dx).
# No event -> waveform_tools.NoEventError (subclass of LookupError, not ValueError).
series.all_events(threshold, direction="cross", start=None, stop=None) -> list[float]
# every crossing in file point order; [] when none (never raises for no-event).
series.minimum() / series.maximum() -> float            # real series only
series.first() / series.last() -> float | complex       # as written
series.magnitude() -> NutmegSeries                      # complex series only

# Crossing = sign change of y-threshold; exact hits count once at that x;
# flat-on-threshold and tangent touches are not crossings.
# Axis must be finite and strictly monotonic; complex axis uses real parts
# and any nonzero imaginary part -> ValueError. Unknown direction -> ValueError.
#
# --- waveform_tools.measure: Signal layer (SPICE .MEAS vocabulary) ---
# Window(start=None, stop=None) inclusive; None = axis extent; Window.between(a, b).
# Crossing(x, threshold, direction) / Extremum(x, value) / Bandwidth(low, high, width, level_db).
# Report: record(name, value) / get / [] / as_dict / items (KeyError if absent).
# sig = get_signal(plot, name) -> Signal  # KeyError if absent; as_signal(series) also exists
# signals(plot, kind=None) -> list[Signal]  # file order; kind matches case-insensitively
# sig.name / sig.axis_name / sig.kind; sig.values() / sig.axis_values() / len(sig)
# sig[x] -> value_at(x); sig[window] -> slice(window)  # Signal; bad key -> TypeError
# sig + - * / other Signal|float (same axis range; refined axes resample exactly; real/complex mix -> ValueError)
# transforms -> Signal: abs() (virtual zero points), magnitude() (virtual closest-approach),
#   phase(degrees=True) per-point no unwrap, real(), imag(), db(power=False), derivative(), cumulative_integral()
# stats(window=None) real only: average/integral/rms/stdev trapezoid edge-interpolated (zero-width -> ValueError),
#   median (sample), minimum_in/maximum_in -> Extremum, peak_to_peak, peak() = maximum_in
# events real only: crossings(t, direction="cross", window=None) -> list[Crossing]; all_events = alias
#   event(t, ..., nth=1) -> Crossing (NoEventError if absent); event_after(t, x, ...) axis-value >= x filter
# timing: rise_time/fall_time(window, low=0.1, high=0.9), pulse_width(s)(t, direction="rise"),
#   period(s)(t, direction="rise"), duty_cycle(t, window); delay(src, dst, threshold, ...), delay_between(c1, c2)
# frequency: bandwidth(level_db=-3.0, window=None) -> Bandwidth (NoEventError if a side never falls), gain_db_at(x)
# crossing_between(a, b, ...) / crossings_between(a, b, ...) -> difference-zero crossings
# module functions mirror methods: average/integral/rms/deriv_at/bandwidth/gain_db_at/crossings/all_events/
#   event/rise_time/fall_time/pulse_width(s)/period(s)/duty_cycle(signal, ...)
# units: ns/us/ms/hz/khz/mhz/ghz(value) -> float (input scaling only; file units stay canonical)
# CLI: waveform-tools summary FILE
#      waveform-tools variables FILE [--plot INDEX_OR_NAME]
#      waveform-tools measure FILE VARIABLE [--plot S] (--at X | --event T [--direction D] [--from X] [--to Y] | --min | --max)
# Multi-plot files need --plot for variables/measure (integer tried before name).
```

## 10. Rust core (`open-eda-file-tools-core`) — plain Rust, no Python

The repo is a Cargo workspace: the root `Cargo.toml` is the Python extension
(`_native`), and `core/` is `open-eda-file-tools-core`, an **rlib** with no
pyo3, Arrow or Parquet in its dependency graph (flate2/zlib-rs, hashbrown, memchr,
rayon, quine-mc_cluskey, and the std-only local `crates/spice-netlist-syntax`
path crate only — builds fully offline from a vendored mirror plus the
in-tree SPICE crate, with no registry index and no C toolchain).
Downstream Rust tools depend on it directly:

```toml
[dependencies]
open-eda-file-tools-core = { git = "https://github.com/smprather/open-eda-file-tools", branch = "main" }
```

```rust
use open_eda_file_tools_core::{Error, def, lef, liberty, pex, sdc, spice, threads};

// Structural SPICE model (title, dialect, subckts, instances, directives).
let netlist = spice::parse_text(text, None)?;

// DEF COMPONENTS -> instance bboxes in integer DBU, LEF SIZE/ORIGIN and
// UNITS DISTANCE MICRONS honored. A failed row surfaces as the final
// item (an Err ends the scan); rows already returned are unaffected.
let rows = def::scan_instance_bboxes(def_path, &lef_paths)?;
for row in rows {
    let row = row?;   // row.instance, .macro_name, .status, .orient, .llx..ury
}
// Multi-DEF topology and coordinates in a common DBU scale.
let hierarchy = def::read_def_hierarchy(top_def, &lef_paths, &block_defs)?;
let common_dbu = hierarchy.dbu_per_micron();
for row in hierarchy.instances() {
    let row = row?;
}
let dbu_per_micron: i64 = def::dbu_per_micron(def_path)?;   // default 1000; reads up to COMPONENTS (whole file if none), works without it
let shapes = def::scan_net_shapes(def_path, "VDD", "met1")?;
let skipped = shapes.skipped();   // SkippedRoutes { after_via, polygon, subnet }

// LEF macro sizes in microns (last duplicate definition wins):
let sizes: HashMap<String, lef::MacroSize> = lef::macro_sizes(&lef_paths)?;

// Reuse parsed LEF data across DEF scans.
let library = lef::parse_cell_lef(&lef_paths)?;
if let Some(cell) = library.macro_by_name("BUF") {
    for pin in cell.pins() {
        println!("{} {:?} {:?}", pin.name, pin.direction, pin.use_kind);
    }
}
let rows = def::scan_instance_bboxes_with_library(def_path, &library)?;

// Read macro and site metadata, and the technology layer stack.
// Pass false to skip pin bodies. Both modes skip pin-port geometry.
let metadata = lef::parse_cell_lef_metadata(&lef_paths, true)?;
let site = metadata.site_by_name("CoreSite");
let stack: &[lef::LayerData] = metadata.layers();
let metal = metadata.layer("met1");

// Stream instance boxes and read just the regular nets in a HashSet<String>.
// LEF sizes take precedence over the four-site DEF ROW marker.
let scan = def::scan_clock_nets_and_instances(def_path, &lef_paths, &wanted_nets, |bbox| {
    println!("{}", bbox.instance);
    Ok(())
})?;
// scan.dbu_per_micron, scan.clock_nets

// Resolve explicit DEF clock nets and (instance, pin) pairs.
let roles = [def::MacroPinRole {
    macro_name: "BUF".into(),
    inputs: vec!["A".into()],
    outputs: vec!["Y".into()],
    endpoint: false,
    clock_pins: Vec::new(),
}];
let resolution = def::clock_object_instances(def_path, &clock_nets, &clock_pins, &roles)?;
// resolution.instances, .unmatched_nets, .unmatched_pins, .unclassified

// With no timing-window data, trace from SDC using system tclsh >= 8.6.
// The first library containing each requested macro supplies its role.
let roles: Vec<_> = liberty::cell_clock_roles_for_cells(&lib_paths, &wanted_cells)?
    .into_iter().map(def::MacroPinRole::from).collect();
let roots: Vec<_> = sdc::clocks(sdc_path)?
    .into_iter().flat_map(|clock| clock.sources).collect();
let clock_cells = def::clock_tree_cells(def_path, &roots, &roles, true)?;

// Liberty attribute-only scan: lazy per-cell parse with table bodies
// skipped; is_sequential = the cell has an ff or latch group.
for cell in liberty::cell_attributes(lib_path)? {
    let cell: liberty::CellAttributes = cell?;   // .name, .attributes, .is_sequential
}

// Indexed access: open once (plain or .gz), then fetch cells on demand.
let index = liberty::LibraryIndex::open(lib_path)?;
index.library_name();                 // &str
index.cell_names();                   // Vec<String>
index.num_cells();                    // usize
index.cell("AND2")?;                  // full parse: pins/arcs/tables/units
index.cell_attributes("AND2")?;       // direct attributes and sequential flag
index.cell_source("AND2")?;           // raw source slice of that cell
index.voltage_unit(); index.current_unit(); index.time_unit();
index.capacitive_load_unit(); index.energy_unit_joules();
index.templates();                    // HashMap<String, Vec<Option<String>>>
index.attributes();                   // Vec<(String, String)>

// SPEF/DSPF `pex_path: &Path` can be plain or .gz:
let header = pex::header(pex_path)?;
let summaries = pex::summaries(pex_path, pex::SummaryMode::Parallel)?;
for net in summaries {
    // net.name, .total_cap, .ground_cap, .coupling_cap, .res_count, .res_total
}
let parsed = pex::parse(pex_path, true)?;   // header and full connection/RC entries
let compact = pex::parse_streaming(pex_path)?; // header and per-net totals
let (header, summaries) = pex::summaries_with_header(pex_path, pex::SummaryMode::Stream)?;
let hist = pex::histogram(pex_path, 20, pex::SummaryMode::Stream)?;

// CPU limit for every parallel reader (same as def_tools.set_threads):
threads::set_threads(Some(4))?;   // Result<(), Error>; > 4096 is Error::Message
```

Pass the technology LEF before the cell LEFs to preserve bottom-to-top order.
The first declaration of each case-sensitive layer name supplies its metadata.
`stack_index` starts at zero across all layers. `routing_order` and `cut_order`
count only their respective layer kinds. Layer dimensions are in microns. A
single `PITCH` or `OFFSET` value applies to both axes. `spacing_um` contains the
first unqualified `SPACING` value when present. The `LayerData::min_spacing`
and `LayerData::min_cuts` methods use the same lookups as Python. The raw rules
are in `spacing_table`, `unsupported_spacing_tables`, and `minimum_cut_rules`.
`lef58_type: Option<String>` contains the uppercase subtype from a quoted
`LEF58_TYPE` property. A
passivation opening has `Some("PASSIVATION")` and retains `LayerKind::Cut`
and its normal `cut_order`. The subtype is read from the first `TYPE`
statement, so multi-statement quoted values and a missing space before `;`
still parse. `cut_classes: Vec<CutClassData>` holds each quoted
`LEF58_CUTCLASS` entry (`name`, `width_um`, and optional `length_um`) in
declaration order.

### Physical layout and power distribution

```rust
use open_eda_file_tools_core::{Orient, def, lef};

let tech = lef::parse_lef_with_options(&lef_paths, &lef::LefParseOptions {
    pin_geometry: lef::PinGeometryFilter::PowerGroundOnly,
    parse_obs: lef::ObsFilter::MacroBlockOnly,
    ..Default::default()
})?;
let fixed_or_generated = tech.via("V12");      // Option<&lef::ViaDef>, in microns
let generated_rule = tech.via_rule("V12_RULE"); // Option<&lef::ViaRule>
let obstructions = tech.macro_by_name("RAM").map(|m| m.obstructions());

let opts = def::PdnParseOptions {
    use_filter: Some(vec![def::NetUse::Power, def::NetUse::Ground]),
    include_followpins: false,
    include_pg_pins: true,
    include_blockages: true,
    ..Default::default()
};
let pdn = def::read_special_nets_pdn(def_path, Some(&tech), &opts)?;
let (instances, pdn) = def::read_def_instances_and_pdn(def_path, &tech, &opts)?;
let header = def::read_def_floorplan(def_path)?; // stops at COMPONENTS
for wire in pdn.wires.iter() {
    let layer = pdn.layer_name(wire.layer_id);
    let net = pdn.net(wire.net_id);
    let bounds = wire.bbox();
}
for via in &pdn.via_placements {
    let bounds = via.try_overall_bbox(&pdn.via_table);
    for cut in via.cuts(&pdn.via_table) {
        // cut.layer, cut.bbox, cut.mask
    }
}
// Raw LEF geometry converted to DBU, then transformed at the DEF placement.
let shape = Orient::FN.transform_rect(rect_dbu, placement, origin_dbu, size_dbu);
```

`LefParseOptions` enables layer and via collection by default. Pin metadata is
available with every geometry filter. Selected ports and obstructions expose
rectangles and polygons in microns. LEF vias retain layer geometry, routing
transitions, and compact cut arrays. DEF via definitions override matching LEF
masters and use DEF database units throughout the PDN.

Both PDN readers skip earlier regular `NETS` and stop at `END SPECIALNETS`.
Repeated special-net records share an ID and contribute geometry in source
order. The readers return compact wire bounds, status, shape, layer and net IDs,
and per-net metadata. Polygon vertices and
diagonal centerlines are available for rendering. Via placements retain array
dimensions and steps. The combined reader also resolves placed components in
the same stream. The header reader returns floorplan statements encountered
before `COMPONENTS`. The PDN readers can collect PG pins and blockages later in
the file. See [DEF physical layout](def.md#rust-physical-layout-api).

Rust applications can register a custom opener before starting any readers.
`input::set_stream_opener` accepts a boxed `input::StreamOpener`, a `Send + Sync`
callback that receives `&Path` and returns `io::Result<Option<Box<dyn Read + Send>>>`.
Return a fresh decoded stream for an application-owned format or a virtual path,
`Ok(None)` to use the built-in plain/gzip reader, or an I/O error to stop the open.
LEF, DEF, Liberty, SPEF/DSPF, and SDC use this callback for source inputs. It can
run concurrently. A second registration returns `io::ErrorKind::AlreadyExists`.

```rust
use open_eda_file_tools_core::input;
use std::io::{Cursor, Read};
use std::path::Path;

input::set_stream_opener(Box::new(|path| {
    if path == Path::new("virtual/chip.def") {
        let bytes = b"UNITS DISTANCE MICRONS 1000 ;\nEND DESIGN\n";
        let reader: Box<dyn Read + Send> = Box::new(Cursor::new(bytes.as_slice()));
        return Ok(Some(reader));
    }
    Ok(None)
}))?;
```

**Visibility tiers.** Only the items shown above (and the types they return or
expose: the Liberty data model under `CellData`, `UnitContext`, `CellAttributesIter`,
the Liberty error types) are the supported API: plain `pub`, shown by `cargo doc`.
Items marked `#[doc(hidden)]` exist for the Python bindings in this repository,
are not supported and may change in any release; everything else is
crate-private. Every public entry point that runs parallel work installs itself
inside the CPU limit (`set_threads`), and nested installs keep the outer budget.

DEF, LEF, PEX, SDC, targeted Liberty roles, and `set_threads` use `core::Error`:
`Error::Io(io::Error)` is any failure that surfaced as an `io::Error`, which
includes malformed input reported by the tokenizer (`InvalidData` for
"DEF missing COMPONENTS section", `UnexpectedEof` for an unterminated record) as
well as unreadable files, so branch on `e.kind()` (`NotFound`,
`PermissionDenied`) rather than on the variant alone; the message is
unchanged. `Error::Message(String)` carries the failures that were never an
`io::Error`; it has `From<String>` and `From<io::Error>`. The Liberty APIs use
`ParseLoadError` (`Io` / `Parse`), `CellLookupError`, `CellSourceError` and
`ParseError`. `Error` and these enums are `#[non_exhaustive]`: keep a `_` arm
when matching. Every error type implements `Debug`, `Display` and
`std::error::Error`; a wrapper whose `Display` is the inner error's text
(`Error::Io`, `ParseLoadError`, `CellLookupError::Parse`) is transparent, so
its `source()` is the inner error's own source (not the inner error again) and
`anyhow`'s `{:#}` does not print the text twice. `?` into
`Box<dyn std::error::Error>` works. `Display` is the text the
Python bindings raise (for example `unknown cell "X"`). Python-side behavior
is untouched: the extension wraps these same types.
