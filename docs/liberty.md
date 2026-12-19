# Liberty Tools (`liberty_tools` / `liberty-tools` / `liberty-view`)

The `liberty_tools` library parses Liberty `.lib` / `.lib.gz` files in Rust and
exposes cells, pins, timing arcs, tables, power and CCS/CCSN data to Python.
This guide covers the behavior behind the API; the typed signatures are in
[`ai-api.md`](ai-api.md) and the command-line options for `liberty-tools format`
and `liberty-view` are in [`cli.md`](cli.md).

## Basic Usage

```python
import liberty_tools as lt

doc = lt.parse_file("generic80_ss_125c_1p116v_0p84v.lib")

print(doc.library_name)
print(doc.cells()[:10])

cell = doc.cell("and2d102srdh")
print(cell.area)
print(cell.pins())

pin = cell.pin("y")
arcs = pin.timing_arcs(related_pin="a")

for arc in arcs:
    print(arc.related_pin, arc.timing_type, arc.when, arc.tables())
```

### Parallel Parsing and Thread Limits

`parse_file()` releases the Python GIL and, for files above the parallel size
threshold (64 KiB decompressed with at least two selected cells), parses cell
bodies in parallel on the shared native Rayon pool. It honors the process-wide
CPU limit set with `liberty_tools.set_threads(n)` (shared with `def_tools` and
`pex_tools`): `set_threads(1)` uses one native parser thread, and
`set_threads(None)` restores the default (all logical CPUs). Calling
`parse_file()` concurrently across multiple files from Python threads shares
the same bounded pool without N×M thread oversubscription.

Parsed Python libraries share identical table axes, grids, and metadata
throughout the document. Axes are matched by their exact floating-point bits,
and retain their original order.

CCS waveform groups use a shared slew/load grid when their vectors form a
complete rectangle in source order. When every load in a slew row has the
same reference time, the group stores it once for that row. Irregular groups
retain their explicit coordinates. Time and amplitude samples pack separately,
and short repeated voltage levels can share one array. Larger ordinary tables
also use lossless numeric packing when it saves space. Packed blocks support
direct point reads, so [`value_at`](#looking-up-a-value) and interpolation can
fetch samples individually. The Python list getters decode on demand.

## Timing Tables

Get one timing table from an arc:

```python
arc = doc.cell("and2d102srdh").pin("y").timing_arcs(related_pin="a")[0]
table = arc.table("cell_rise")

print(table.index_1)
print(table.index_2)
print(table.values)
```

### Flat Value Ordering

A table's `values` list is **flat**, in row-major order over the table's axes:
`index_1` is the **slowest** axis, `index_3` the **fastest**. For a 2-D table
with `len(index_1) = 2` and `len(index_2) = 3`:

```text
values[i * len(index_2) + j]   # i = position on index_1, j = position on index_2
```

For a 3-D table the same holds with `index_3` varying fastest:

```text
values[i * len(index_2) * len(index_3) + j * len(index_3) + k]
```

The long-form dataframes use the same convention: the `row` column indexes
`index_1`, `col` indexes `index_2` and `depth` indexes `index_3`.

### Looking Up A Value

Use `lookup()` instead of re-deriving the flat index. Give the coordinate on
each axis either by the axis's value or by the axis's physical variable:

```python
table.lookup(index_1=0.108, index_2=0.0966)   # -> float | None
table.lookup(load=0.108, transition=0.0966)    # by axis role
table.value_at(row=0, col=1)                   # by grid index
```

`lookup()` matches **axis values**, not grid positions: it returns `None`
when the coordinate given is not one of the table's axis values (it never
clamps and never raises for an off-grid point). Every axis of the table needs
a coordinate; a missing one raises `ValueError`. `value_at()` is the
by-grid-index accessor: it raises `IndexError` when the position is outside
the table, a negative position included.

### Interpolating Between Grid Points

`TimingTable.interpolate()` accepts the same index coordinates and axis role
names as `lookup()`. It blends linearly along each axis, giving bilinear and
trilinear interpolation for two- and three-axis tables. Returned values keep
the table's units. This works for delay, transition, and internal-power tables.
The `transition` shorthand also matches the `input_transition_time` axis common
in internal-power templates.

```python
delay = table.interpolate(load=0.25, transition=0.07)
value, outside = table.interpolate_ex(load=9.0, transition=0.07, extrapolate="clamp")
values, outside_mask = table.interpolate_many(
    [(0.07, 0.25), (0.07, 9.0)],  # index_1, index_2 for each point
    extrapolate="linear",
)
```

`extrapolate="linear"` (the default) extends the outermost segment on each
out-of-range axis. `"clamp"` holds the edge on that axis, and `"error"` raises
`ValueError`. The outside flag is true when any coordinate is beyond its axis
range, including when it was clamped.

A single-index axis contributes a constant. Its coordinate is still required
and counts as outside when it differs from the sole index. A scalar table
takes no coordinates and always returns its value. `interpolate_many()`
takes a sequence of coordinate rows in index order and returns two lists in
input order. Use an empty coordinate row for each scalar evaluation.

Missing, extra, duplicate, or non-finite coordinates raise `ValueError`.
The table must also have strictly increasing finite axes and exactly one
value per grid point. A valid query at a grid point returns that sample
exactly. `lookup()` gives exact index values priority over its tolerance.

### Axis Roles

Which axis is the load and which is the transition is a property of the
table's lookup template, and it differs between libraries. Ask the table:

```python
table.axis_roles()      # ["input_net_transition", "total_output_net_capacitance"]
table.axis_role(1)      # "input_net_transition"
table.index_1_variable  # "input_net_transition"
table.template          # "delay_template_7x7_x1"
```

The same information is on the document:

```python
doc.templates()["delay_template_7x7_x1"]
# ["input_net_transition", "total_output_net_capacitance", None]
```

Each table inherits omitted `index_N` coordinates from its named template,
including templates declared after the cell. A local `index_N` overrides
that axis independently. Full and indexed reads apply the same rules.

Do not assume a fixed axis order: one library stores `index_1 =
input_net_transition`, another stores `index_1 =
total_output_net_capacitance`. Using the wrong one does not raise — it
silently reads the wrong cell.

### Extracting Rows

Extract timing table rows across the document:

```python
rows = doc.timing_tables(
    cell="and2d102srdh",
    pin="y",
    related_pin="a",
    table="cell_rise",
)
```

Convert directly to Polars:

```python
df = doc.to_polars(cell="and2d102srdh", table="cell_rise")
print(df)
```

The document and single-table frame APIs build Arrow IPC record batches in
Rust and decode them with Polars’ native stream reader. Each frame preserves the
row API’s column order and null dtypes, including the empty `(0, 0)` result
when a filter matches no rows. The in-memory IPC buffer lives alongside the
decoded frame during conversion. For Python dictionaries, use
`timing_tables()` or `internal_power_tables()`.

The timing dataframe uses long-form rows with columns such as:

- `cell`
- `pin`
- `related_pin`
- `timing_type`
- `when`
- `table`
- `index_1`
- `index_2`
- `index_3`
- `row`
- `col`
- `depth`
- `value`

## LVF Sigma Tables

Liberty Variation Format (LVF) libraries put per-arc 1-sigma spread tables
inside `timing()` as `ocv_sigma_*` groups, and higher-moment tables as
`ocv_mean_shift_*`, `ocv_std_dev_*`, and `ocv_skewness_*`. They are exposed
separately from the nominal tables:

```python
arc.tables()        # nominal only: ["cell_rise", ...]
arc.sigma_tables()  # every ocv_sigma_* group, in file order
early = arc.sigma_table("ocv_sigma_cell_rise", sigma_type="early")

for table in arc.sigma_tables():
    print(table.name, table.sigma_type, table.values)
```

`table.sigma_type` is `"early"`, `"late"` or `"early_and_late"`; the last is
the default when the group omits `sigma_type`. Early and late groups share a
name, so `sigma_table(name)` without `sigma_type` raises `ValueError` rather
than returning an arbitrary one; an unknown name raises `KeyError`. Sigma
tables use the same axes, template resolution, flat row-major `values`,
`lookup()`, and interpolation as nominal tables. They are not included in
`tables()`, `timing_tables()`, or `to_polars()`.

The same moment groups inside `internal_power()` are exposed on the power
group with the same separation, `list[TimingTable]` listing, and
disambiguation rules as `TimingArc`.

```python
power.tables()        # nominal: ["rise_power", ...]
power.sigma_tables()  # list[TimingTable] (ocv_sigma_*, ocv_mean_shift_*, ...)
power.sigma_table("ocv_sigma_rise_power", sigma_type="early")
```

## Scalar Attributes And Units

The document, the cell, the pin, the bus and the bundle expose their simple
and complex attributes as `(name, value)` string pairs, and the same `get()`
accessor works on all of them:

```python
doc.get("default_max_transition")     # -> str | None
cell.get("cell_leakage_power")        # -> str | None
pin.get("capacitance")                # -> str | None
bus.get("capacitance")                # -> str | None
bundle.get("capacitance")             # -> str | None
```

The bus *type* is the one exception: `bus_type.attributes()` returns a
`dict[str, str]` rather than a list of pairs, and `bus_type.get(key)` looks
a key up in it. Timing arcs, internal-power groups and ff/latch groups
expose the same `attributes()` / `get(key)` pair for their own simple and
complex attributes; on a timing arc or power group the convenience
properties `related_bus_pins`, `mode` and `equal_or_opposite_output` read
the like-named attributes.

Typed accessors return numbers instead, in the unit the library declares:

```python
pin.capacitance            # float | None, in the library's capacitive_load_unit
pin.capacitance_farads     # float | None, in farads
pin.max_transition         # float | None, in the library's time_unit
pin.max_transition_seconds # float | None, in seconds
cell.cell_leakage_power    # float | None, in the library's power unit
cell.cell_leakage_power_watts
doc.nom_voltage            # float | None, in the library's voltage_unit
```

The plain name carries the library's unit; the suffixed name carries SI.
Which unit the library uses is on the document:

```python
doc.time_unit              # "1ns"
doc.capacitive_load_unit   # "ff"
doc.capacitive_load_multiplier  # 1.0
doc.voltage_unit           # "1V"
doc.current_unit           # "1mA"
doc.leakage_power_unit     # "1pW"
doc.energy_unit_joules()   # the SI scale of internal_power energy values
```

## Buses, Bundles, And Bus Types

A bus or bundle carries the same scalar accessors as a pin (`capacitance`,
`rise_capacitance`, `fall_capacitance`, `max_transition`, `max_capacitance`,
`min_capacitance`, each with its SI-suffixed form), plus `three_state` /
`power_down_function` and their `*_expr()` accessors. An `internal_power`
group declared on the bus or bundle itself is returned by
`bus.internal_power()` / `bundle.internal_power()` with the same filters as
`pin.internal_power()`, and its tables appear in
`internal_power_tables()` / `to_polars(kind="power")` under the bus or bundle
name in the `pin` column.

A child pin inherits `direction`, `three_state` and `power_down_function`
from its bus or bundle when it does not declare its own; an explicit value
on the pin always wins. Inheritance is applied after the whole container
body is read, so `direction` may follow `members(...)` or the pin groups.
`members` accepts comma-separated, space-separated, and one quoted
comma-separated string: `members ("A, B, C")` yields `["A", "B", "C"]` with
no trailing commas. A bus's `members(...)` also creates its member pins.

`bus.pin(name)` and `bundle.pin(name)` match an exact pin name first. When
a pin is declared as a slice, `D[7:0]`, a lookup for `D[3]` returns that
slice pin; an index outside every slice raises `KeyError`.

The shared-body list syntax is expanded at parse time: `pin (A, B, C) { ... }`
(in a cell, a bus, or a bundle) and `pg_pin (VDD1, VDD2) { ... }` parse the
body once and clone it under each name.

Bus types come from library-level `type (...)` groups (`doc.bus_types()` /
`doc.bus_type(name)`, and the same pair on `LibraryIndex`) and from
cell-local `type (...)` groups inside a cell (`cell.bus_types()` /
`cell.bus_type(name)`). A `BusType` exposes typed properties — `base_type`,
`data_type`, `bit_width`, `bit_from`, `bit_to`, `downto` — beside
`attributes()` and `get(key)`. `bus_type.bit_names(bus_name, style)` formats
the type's indices with a naming style: an explicit `bit_from`..`bit_to`
range wins, otherwise `bit_width` counts down from the top when `downto` is
true and up from zero otherwise.

`doc.bus_naming_style` is the library's `bus_naming_style` format string,
defaulting to `"%s[%d]"`. `bus.bit_names()` resolves the bus's `bus_type`
against the cell-local definitions first, then the library-level ones, and
formats with that style; it returns `[]` when the bus has no `bus_type` or
the type is undefined. Resolution happens at parse time, so it works the
same for a sequential parse, a parallel parse, and a cell fetched from a
`LibraryIndex`.

## Multi-Bit State, Pin CCSN, And More Templates

A multi-bit flop declares one `ff` group per bit (or one `ff_bank`), and
`cell.ffs()` returns every group in file order; `cell.ff()` still returns
the first, for existing callers. `ff_bank (IQ, IQN, 4)` reports
`bank_width == 4` (`None` on a plain `ff`). The same holds for
`cell.latches()` / `cell.latch()`, with `enable_also` and
`power_down_function` on latch groups and `clear_preset_var1` /
`clear_preset_var2` on both. Sequential detection (`is_seq`,
`sequential_flags`, cell attributes, clock roles) considers every group,
so a second-bit clock pin counts even when only the second `ff` names it.

CCSN stages may also sit directly on a pin: `pin.ccsn_stages()` returns
them with the same accessors as arc stages. A pin-level
`receiver_capacitance () { ... }` wrapper's tables are returned by
`pin.receiver_capacitances()`; the same wrapper inside `timing()` appends
its four `receiver_capacitance*` tables to the arc's nominal tables, so
`arc.tables()`, `timing_tables()` and `to_polars()` include them.

Beyond the classic three, `ocv_table_template`, `iv_table_template`,
`propagation_lut_template`, `em_lut_template` and `compact_lut_template`
groups register in `doc.templates()` exactly like `lu_table_template`,
including late declaration after the cells.

## Minimum Clock Pulse Width

Two conventions express the same quantity, and a file may use either:

```text
pin (CLK) {
  min_pulse_width_high : 0.09117187499999997;   # attribute form
  min_pulse_width_low  : 0.7999999999999999;
}
```

```text
pin (CLK) {
  timing () {
    related_pin : "CLK";
    timing_type : min_pulse_width;              # timing group form
    rise_constraint (...) ;
    fall_constraint (...) ;
  }
}
```

`min_pulse_width()` normalizes both:

```python
width = cell.pin("CLK").min_pulse_width()
if width is not None:
    print(width.high, width.low, width.source)   # source: "attribute" | "timing_group"
```

The attribute form wins when a file uses both. For the timing group form the
reported number is the largest value of the constraint table — the tightest
limit over the tabulated clock transitions. Note that the two forms measure
slightly different things: the attribute form is the minimum *high/low phase*
width, the timing group form the minimum width *per clock transition*. The
`source` field says which one you are looking at.

## Writing A Liberty File

A parsed document can be written back out. The write is *surgical*: the
original text is kept byte for byte and only the attributes you changed are
rewritten, so comments, spacing and groups this library does not model all
survive.

```python
doc = lt.parse_file("cell.lib")
doc.cell("mycell").set_attribute("area", "59.8752")
doc.cell("mycell").pin("A").set_attribute("capacitance", 0.0044)

doc.write("out.lib")       # a .gz path is written gzip-compressed
text = doc.to_string()     # the same text as a string
```

`set_attribute()` adds the attribute when it is not there yet. Setting
`area` also updates `cell.area`. Writing refuses to touch a file whose
source changed since it was parsed.

The writer rules:

- Only the **last edit of an attribute** counts: setting the same attribute
  twice writes the value of the second call.
- The writer patches **the cell, pin, bus or bundle the caller addressed**.
  A pin name that matches more than one group of the cell, and that carries
  no container information, makes the **write fail** (`ValueError`) instead
  of patching an arbitrary one; reach the pin through its bus or bundle
  (`doc.cell("c").bus("B").pin("P")`) to say which one you mean.
  `bus.set_attribute(...)` / `bundle.set_attribute(...)` patch directly
  inside the `bus (...)` / `bundle (...)` group, never in a nested pin
  group, and raise `RuntimeError` on a handle with no owning document. A
  pin created by a `pin (A, B) { ... }` list shares the first pin's source
  group: editing the first name patches that group, and editing a later
  name fails the write (`ValueError`) rather than guessing.
- An attribute value is written **unquoted only when it matches
  `^[A-Za-z0-9_+.\-]+$`**; every other value is written as a quoted string
  with `\` and `"` escaped, so that the file parses back to exactly the
  value that was set.
- `set_attribute()` on a **pin** updates the typed pin fields immediately:
  `direction`, `function`, `three_state` and `power_down_function` (and the
  `*_expr()` accessors built on them) see the new value without a re-parse.
  The same holds on a **bus** (`direction`, `function`, `three_state`,
  `power_down_function`, `bus_type`) and a **bundle** (the same minus
  `bus_type`, plus `members`).

## Comparing Two Libraries

`compare()` matches the timing arcs of two documents, aligns their grids by
axis role and reports the differences on the common points:

```python
a = lt.parse_file("ours.lib")
b = lt.parse_file("pdk.lib")

diff = lt.compare(a, b, cells=["mycell"])
for entry in diff.entries:
    print(entry.arc, entry.table, entry.index_1, entry.index_2,
          entry.value_a, entry.value_b, entry.delta)

print(diff.summary())
print(diff.only_in_a)   # arcs that only exist in the first document
print(diff.only_in_b)
```

The comparison API lives in the module `liberty_tools.comparison`; the package
re-exports it, so `lt.compare` is the *function* and
`liberty_tools.comparison.Comparison` is the class.

A table the comparison cannot compare *honestly* is reported, never diffed:

```python
diff.unit_mismatches       # tables whose unit dimension differs between the libraries
diff.axis_role_mismatches  # tables whose axis roles are known on both sides but differ
diff.malformed_tables      # tables whose values do not fill their grid
diff.duplicate_arcs        # arcs whose identity is not unique
diff.duplicate_cells       # cell names that occur more than once in a document
diff.waveform_mismatches   # CCS vector identity and reference-time differences
diff.unmatched             # points with a value on only one side
diff.has_differences       # True when the two libraries differ in any way
```

- A table whose **unit dimension differs** between the two libraries — a
  time, a capacitive load, a voltage or a current — is reported as a
  `UnitMismatch`, not diffed: its numbers would measure the same quantity in
  different units.
- A table whose **axis roles are known on both sides but do not
  correspond** is reported as an `AxisRoleMismatch`, not matched
  positionally: matching by position would compare different quantities and
  produce plausible, wrong deltas.
- A table whose **`values` length does not match its grid** is reported as a
  `MalformedTable`, not interpolated: its values cannot be lined up with the
  points they belong to.
- A document that holds **several cell groups with the same name** is
  malformed: only the first group of a name can be addressed, so that group
  is the one that is compared. The repetition is reported in
  `diff.duplicate_cells` instead of being swallowed. The scan covers the
  whole document, even when `cells=` or `cell=` narrows the comparison to
  other cells, so a targeted comparison can still report a duplicated cell
  name.

The package re-exports `UnitMismatch`, `AxisRoleMismatch`, `MalformedTable`
and `WaveformMismatch` from `liberty_tools.comparison`.

Arcs are matched by pin, related pin, timing type and timing sense; within
such a group the `when` conditions are matched by logical equivalence, so
`"A & B"` matches `"B & A"`. Tables are matched by name and their grids are
aligned by axis role, so the load axis of one library is compared against the
load axis of the other even when the two files store them in a different
order.

An axisless scalar contributes one value. CCS vectors match one-to-one by
the roles and coordinates of their operating point, such as slew and load.
The `waveform_mismatches` list reports missing, ambiguous or invalid
operating points and records changed `reference_time` values separately
from the current deltas. The summary counts these diagnostics.

Interpolation at an exact axis coordinate uses the samples at that
coordinate. Interior interpolation requires finite values at every
contributing corner.

Points that have a value on only one side — missing from the other grid,
non-finite there, or dropped because the other side's table is malformed —
are reported with the missing side left as `None` and listed in
`diff.unmatched`; a point that has no value on either side is no difference
and is not listed. The reason a table was not compared is reported next to
it, in `diff.malformed_tables`, `diff.unit_mismatches` and
`diff.axis_role_mismatches`. Tables whose grids have a different number of
axes cannot be intersected or interpolated; they are reported in
`diff.shape_mismatches`.
With `interpolate=True` the second document is interpolated onto the first
document's grid instead:

```python
diff = lt.compare(a, b, cell="mycell", interpolate=True)
```

## Boolean `when` Filtering

Liberty operators bind from strongest to weakest as inversion, XOR,
explicit or implicit AND, and OR. Parentheses override that order.

`when` filters are parsed as Boolean expressions, not string matches. A query
matches an arc when the arc condition implies the requested condition.

```python
pin.timing_arcs(when="A")
doc.to_polars(when="A", table="cell_rise")
```

For a cell with inputs `A`, `B`, and `C`, querying `when="A"` matches arcs whose
conditions require `A=1`, regardless of the other pins:

- `A & B` matches
- `A & !B` matches
- `!A` does not match
- `A | B` does not match, because it can be true when `A=0`

Supported operators include `!`, `~`, postfix `'`, `&`, `*`, `|`, `+`, `^`, and
parentheses.

## Selective & Structural Parsing

For large libraries, restrict materialization to selected cells or skip
floating-point lookup tables at the byte level:

```python
doc = lt.parse_file(
    "generic80_ss_125c_1p116v_0p84v.lib",
    cells=["and2d102srdh", "and2d12sr"],
)

buffers = lt.parse_file("library.lib.gz", cell_regex=r"^(BUF|INV)_X\d+$")

# Keep delay, transition, and LVF sigma tables, skipping CCSN, CCS current
# waveforms, driver waveforms, internal power, and constraints:
delay_only = lt.parse_file(
    "library.lib.gz",
    skip_kinds=["ccsn", "output_current", "driver_waveform", "internal_power", "constraint"],
)

# Skip timing, power, and CCSN table bodies when only pins,
# directions, attributes, or ff/latch groups are needed:
structural = lt.parse_file("generic80_ss_125c_1p116v_0p84v.lib", skip_tables=True)
```

`cell_regex` uses [Rust regex syntax](https://docs.rs/regex/latest/regex/#syntax)
and searches each cell name. Use `^` and `$` to match the entire name. The
parser tests names as it reads the file and skips unselected cell bodies. This
avoids a separate name-discovery pass and a second decompression for `.lib.gz`.
It is a **prefilter**: it may over-select, never under-select. Look-around
groups (`(?=...)`, `(?!...)`, `(?<=...)`, `(?<!...)`) are not supported by Rust
regex. When a pattern fails only because of look-around, those groups are
removed to form a wider regex, both the original and widened patterns are named
in a `UserWarning`, and every cell matching the wider pattern is returned;
re-filter the selected names when exact Python `re` behavior matters. An
invalid pattern or a combination of `cells` and `cell_regex` raises
`ValueError` before file I/O. A pattern that matches nothing produces a
document with no cells and preserves the library metadata.

`skip_kinds` skips selected table kinds at the byte level instead of dropping
every table. Family aliases are `"cell_delay"` (`cell_rise`/`cell_fall`),
`"transition"` (`rise_transition`/`fall_transition`), `"constraint"`
(`rise_constraint`/`fall_constraint`), `"output_current"`
(`output_current_rise`/`output_current_fall`), `"ccst"`, `"ccsp"`,
`"retaining"`, `"receiver_capacitance"`, `"internal_power"`, `"ocv_sigma"` (all
LVF sigma and moment groups), `"ccsn"` (all CCSN stage waves),
`"driver_waveform"` (`normalized_driver_waveform`), `"electromigration"`, and
`"dynamic_current"`. Any exact table or vector group name is also accepted,
such as `"cell_rise"`, `"rise_power"`, `"vector"`, `"ocv_sigma_cell_rise"`,
`"em_max_toggle_rate"`, `"ccsn_first_stage"`, or
`"receiver_capacitance2_fall"`. An unknown kind raises `ValueError` before file
I/O, even when `skip_tables=True`. A single string is accepted as one kind.
Containers and scalar metadata remain as with `skip_tables`: timing arcs,
`internal_power` groups, CCSN stage scalars, electromigration groups, and
`dynamic_current`/`switching_group`/`pg_current` groups stay present, while
the skipped table and vector lists are empty. `skip_tables=True` remains
equivalent to skipping every table kind.

For a hard ceiling instead of relying on a pool-size estimate, pass
`max_memory_bytes`:

```python
doc = lt.parse_file("library.lib.gz", max_memory_bytes=4 * 1024**3)
```

The value is a positive ceiling on total process resident memory on Linux
(`VmRSS`). Large input and decompression allocations are checked before they
are made and a monitor cancels the parse if RSS rises above the ceiling; the
call raises `MemoryError` instead of letting the process abort. The ceiling
includes pre-existing process memory and the input buffer. On non-Linux
platforms requesting a limit returns an error because RSS monitoring is
unavailable. `max_memory_bytes` composes with cell filters, `skip_tables`,
`skip_kinds`, `progress`, and both thread modes.

glibc keeps memory freed by a parse inside its heap, where it still counts
in `VmRSS`. Dropping a 1.4 GB document left 1.31 GB resident until a trim
brought it to 15 MB. `parse_file` of an input of 4 MiB or more therefore trims
the heap when it ends, whether it succeeds or fails at its ceiling. Dropping
the last reference to a document parsed from 4 MiB or more of source trims
too. Documents with live cell handles, and clones, leave the trim to the
last owner. `lt.release_memory()` trims on demand; it takes tens of
milliseconds after a GB-scale parse and is a no-op returning `False` off
glibc.

`.lib.gz` inputs preallocate their exact decompressed size from the gzip
`ISIZE` trailer, including text past 4 GiB, where the size wraps and the
ratio of the stream's start picks the multiple. The overlapped
gunzip→parse pipeline therefore runs at any size. Earlier releases sent text
over 1 GiB to a doubling buffer that peaked at 2.05x the text
(1.15 GB of text: 2.36 GB peak, now 1.36 GB, and 1.95 s, now 1.20 s).

`max_memory_growth_bytes` states the same ceiling relative to the RSS when
the call starts, which is what a caller can compute from available memory or
cgroup headroom (both leave the calling process out). With both arguments,
the lower ceiling wins.

### Knowing the cost before parsing

`lt.input_info(path)` reads only a file's header, trailer and at most 4 MiB
of its stream:

```python
info = lt.input_info("library.lib.gz")
info.format            # "plain", "gzip", "bgzf" or "custom"
info.text_bytes        # decompressed size; None when the input does not record it
info.text_bytes_exact  # False when gzip's size field wrapped (text >= 4 GiB) and
                       # the stream's compression ratio chose the multiple
info.floor_bytes       # held by every parse: the whole text, plus the compressed
                       # bytes for gzip, whatever cells are selected
info.estimated_peak_bytes(skip_tables=False)  # upper estimate of what a parse adds
```

The floor is measured, not modeled. A selective parse of 1.15 GB of gzip
text peaked 1.364 GB above baseline, against a floor of 1.362 GB; ASAP7 AO
peaked at 213 MB against 212 MB. The estimate adds 2.5x the text with tables
(measured 2.26-2.27x on replicated NLDM, 0.8x on ASAP7 CCS) or 1.0x with
`skip_tables` (0.83x and 0.08x). Cell selection and `skip_kinds` lower the
real peak toward the floor by an amount only the parse can know.

### Streaming: `memory="low"`

```python
doc = lt.parse_file("huge.lib.gz", cell_regex=r"^(INV|BUF)_", memory="low")
```

The default `memory="fast"` holds the whole decompressed text, plus the
compressed bytes for gzip, while cells parse in parallel. `memory="low"`
streams the input once through a window of an eighth of the text (1–64 MiB).
It keeps only the library header, the library-level items (templates, late
declarations, attributes) and the cells `cells` / `cell_regex` select; an
unselected cell leaves only its newlines, so error positions are the same.
The kept text then parses as usual, and cell spans, the source length, the
writer fingerprint and the digest are mapped back to the full input. The
document is therefore identical, and `write()` works unchanged.

| 1.0 GB text | fast | low |
| --- | ---: | ---: |
| `.gz`, 5 cells | 1,187 MB, 0.96 s | 91 MB, 1.06 s |
| `.gz`, 2,925 cells | 1,223 MB, 0.87 s | 108 MB, 1.07 s |
| plain, 5 cells | 1,003 MB, 0.13 s | 91 MB, 0.62 s |
| 4.5 GB `.gz`, 13,155 cells | 5,391 MB, 5.58 s | 338 MB, 4.85 s |

Gzip streaming costs little because inflation already bounds the fast
path; plain files lose the parallel whole-file read. Without a selection
everything is kept, so `"low"` saves only the compressed buffer.
`memory="auto"` picks `"low"` when a memory ceiling is set and the input's
`floor_bytes` would not fit under it, and `"fast"` otherwise.

### Reading a few cells again and again: `index_dir`

```python
doc = lt.parse_file("huge.lib.gz", cell_regex=r"^(INV|BUF)_", index_dir="~/.cache/liberty-index")
```

Callers that load a handful of cells from the same multi-GB library on
every run can keep a cell-range index. The first selective parse with
`index_dir` streams the file once, as `memory="low"` does, and records the
following:

- every library-level `cell` / `scaled_cell` group's byte range;
- the library-level text between the cell groups, verbatim;
- for gzip, an inflate checkpoint every 4 MiB of text: the compressed bit
  offset at a deflate block boundary and the 32 KiB window before it
  (zlib's `zran` technique).

The record is written to `index_dir` as `<hash of the canonical path>.ltidx`.
Later selective parses rebuild the same compacted text from the index:
selected cells are read by seeking (plain files) or by inflating from the
nearest checkpoint (gzip), and unselected cells become their newlines.
Documents, digests and the surgical writer are the same as for a full parse.

| 4.5 GB gzip text, default skip_kinds | wall | peak |
| --- | ---: | ---: |
| fast, 1 cell | 5.20 s | 5,333 MB |
| index build, 1 cell | 5.03 s | 221 MB |
| index hit, 1 cell | 0.18 s | 163 MB |
| index hit, 13,155 cells spread over the file | 2.60 s | 396 MB |

The index for that library is 14.6 MB. A 1.0 GB library gives similar
results: one cell takes 0.047 s from gzip and 0.032 s from plain text, and
its index is about 3 MB.

**Validity.** The index is checked against the file's (device, inode,
size, mtime) stamp. When the stamp differs but the size does not, the file
is hashed: an unchanged BLAKE3 digest refreshes the stamp, and a changed
one rebuilds the index.

**When it is skipped.** Without `cells` or `cell_regex` the index is
ignored. BGZF, multi-member gzip and custom-opener inputs parse normally.
An index that cannot be written is skipped. Checkpoints can be no finer
than the encoder's deflate blocks; gzip, pigz and zlib write blocks of tens
of KB.

### Parsing many files under one budget

```python
docs = lt.parse_files(paths, cell_regex=r"^(INV|BUF)_", skip_kinds=[...],
                      max_memory_growth_bytes=8 * 1024**3)
```

`parse_files` sizes the batch itself. The largest files start first, and a
parse starts only while the estimated peaks of the running parses fit the
budget; one parse always runs. Every parse shares one ceiling, the RSS at
the call plus the budget, so a wrong estimate ends as `MemoryError`, not an
OOM abort. A file whose floor alone exceeds the budget streams with
`memory="low"` and runs alone (the default `memory="auto"`); with
`memory="fast"` it is refused with `MemoryError` before any parse starts.

For pool sizing, a local table-heavy full parse with four threads peaked at
roughly 3.1–3.6× the decompressed input size (500 MiB synthetic plain: 1.6 GiB
peak; the same input gzipped: 1.73 GiB peak). These are local measurements, not
a guarantee: table density and cell count change the ratio. Use them as a
rough rule of thumb and enforce a real cap with `max_memory_bytes` or parse
cells on demand with `LibraryIndex`.

Structural parsing preserves CCS `dynamic_current`, `switching_group`, and
`pg_current` metadata, with empty power-vector lists. Selected-cell parsing
scans the whole input so templates declared after cells still resolve, and
so the writer can verify the original source bytes.

## Parse progress and cancellation

```python
doc = lt.parse_file("library.lib.gz", progress=lambda done, total: update_bar(done / total))
```

The callback receives two integers in parser-defined work units. `total` stays
fixed, and `done` increases from zero to `total` on a successful parse.
Intermediate updates are limited to one every 50 ms and require at least one
percentage point of new progress. The first and final calls are immediate.
The callback runs on the calling Python thread. Raise an exception from it to
cancel the parse and propagate that exception to the caller. Progress works
with cell filters, `skip_tables`, `skip_kinds`, and either thread mode.

## Current API

```python
lt.parse_file(path, cells=None, *, cell_regex=None, skip_tables=False, skip_kinds=None, progress=None, max_memory_bytes=None) -> LibertyDocument
lt.compare(a, b, *, cells=None, cell=None, interpolate=False) -> Comparison

lt.UnitMismatch        # a table not compared: the unit dimension differs
lt.AxisRoleMismatch    # a table not compared: the axis roles do not correspond
lt.MalformedTable      # a table not compared: its values do not fill its grid

diff.entries
diff.only_in_a
diff.only_in_b
diff.shape_mismatches
diff.unit_mismatches
diff.axis_role_mismatches
diff.malformed_tables
diff.duplicate_arcs
diff.duplicate_cells
diff.matched
diff.mismatched
diff.unmatched
diff.has_differences
diff.max_abs_delta()
diff.summary()
diff.to_polars()

doc.library_name
doc.cells()
doc.cell(name)
doc.timing_tables(...)
doc.internal_power_tables(...)
doc.to_polars(kind="timing", ...)   # or kind="power"
doc.get(key)                        # library attribute value
doc.templates()                     # template name -> axis variable names
doc.operating_conditions()
doc.default_max_transition
doc.default_fanout_load
doc.nom_voltage
doc.nom_temperature
doc.capacitive_load_unit
doc.capacitive_load_multiplier
doc.bus_naming_style
doc.leakage_power_unit
doc.energy_unit_joules()
doc.to_string()                     # the Liberty text, with edits applied
doc.write(path)                     # write it out

cell.name
cell.area
cell.pins()
cell.pin(name)
cell.buses()
cell.bus(name)
cell.bundles()
cell.bundle(name)
cell.bus_types()                      # this cell's own type definitions
cell.bus_type(name)
cell.get(key)
cell.set_attribute(key, value)
cell.set_area(value)
cell.cell_leakage_power
cell.cell_leakage_power_watts
cell.cell_footprint
cell.dont_touch
cell.dont_use
cell.ff()                             # first ff group (compat)
cell.latch()                          # first latch group (compat)
cell.ffs()                            # every ff/ff_bank group
cell.latches()                        # every latch/latch_bank group

ff.variable1
ff.bank_width                         # None for a plain ff
ff.next_state
ff.clocked_on
ff.clocked_on_also
ff.clear
ff.preset
ff.clear_preset_var1
ff.clear_preset_var2
ff.power_down_function
ff.attributes()
ff.get(key)

latch.variable1
latch.bank_width
latch.enable
latch.enable_also
latch.data_in
latch.clear
latch.preset
latch.clear_preset_var1
latch.clear_preset_var2
latch.power_down_function
latch.attributes()
latch.get(key)

bus.name
bus.direction
bus.function
bus.three_state
bus.power_down_function
bus.bus_type
bus.bit_names()                       # resolved from bus_type + naming style
bus.pins()
bus.pin(name)                         # slice lookup: D[3] finds D[7:0]
bus.timing_arcs(...)
bus.internal_power(related_pin=None, related_pg_pin=None, when=None)
bus.get(key)
bus.set_attribute(key, value)         # patches the bus group itself
bus.capacitance
bus.capacitance_farads
bus.rise_capacitance
bus.fall_capacitance
bus.max_transition
bus.max_transition_seconds
bus.max_capacitance
bus.min_capacitance

bundle.name
bundle.direction
bundle.function
bundle.three_state
bundle.power_down_function
bundle.members
bundle.pins()
bundle.pin(name)
bundle.timing_arcs(...)
bundle.internal_power(related_pin=None, related_pg_pin=None, when=None)
bundle.get(key)
bundle.set_attribute(key, value)      # patches the bundle group itself
bundle.capacitance
bundle.max_transition
bus.memory_read()                       # MemoryPort or None
bus.memory_write()
bus.electromigrations()                 # list[Electromigration]
bundle.memory_read()
bundle.memory_write()
bundle.electromigrations()

doc.bus_types()
doc.bus_type(name)
bus_type.name
bus_type.base_type
bus_type.data_type
bus_type.bit_width
bus_type.bit_from
bus_type.bit_to
bus_type.downto
bus_type.bit_names(bus_name, bus_naming_style="%s[%d]")
bus_type.attributes()                 # dict[str, str]
bus_type.get(key)

pin.name
pin.direction
pin.function
pin.timing_arcs(related_pin=None, timing_type=None, when=None)
pin.internal_power()
pin.ccsn_stages()                     # CCSN stages on the pin itself
pin.receiver_capacitances()           # pin-level receiver_capacitance tables
pin.get(key)
pin.set_attribute(key, value)
pin.capacitance
pin.capacitance_farads
pin.rise_capacitance
pin.fall_capacitance
pin.max_capacitance
pin.max_capacitance_farads
pin.min_capacitance
pin.min_capacitance_farads
pin.max_transition
pin.max_transition_seconds
pin.min_pulse_width_high
pin.min_pulse_width_low
pin.min_pulse_width()               # both forms of the minimum pulse width
pin.memory_read()                   # MemoryPort or None
pin.memory_write()
pin.electromigrations()             # list[Electromigration]

arc.related_pin
arc.timing_type
arc.when
arc.attributes()
arc.get(key)
arc.related_bus_pins
arc.mode
arc.equal_or_opposite_output
arc.tables()                        # nominal tables only
arc.table(name)
arc.sigma_tables()                  # LVF ocv_sigma_* tables
arc.sigma_table(name, sigma_type=None)
arc.ccsn_stages()                   # CCS-noise stage data (CCSN libs)

power.attributes()
power.get(key)
power.related_bus_pins
power.mode
power.equal_or_opposite_output
power.sigma_tables()                # LVF sigma/moment TimingTable list
power.sigma_table(name, sigma_type=None)

cell.memory()                       # Memory or None
cell.statetable()                   # StateTable or None
cell.test_cell()                    # TestCell or None
cell.mode_definitions()
cell.mode_definition(name)

memory.memory_type
memory.address_width
memory.word_width
memory.attributes()                 # list[(key, value)]
memory.get(key)

memory_port.address                 # memory_read / memory_write groups
memory_port.clocked_on
memory_port.enable
memory_port.attributes()
memory_port.get(key)

statetable.input_nodes
statetable.internal_nodes
statetable.table
statetable.rows                     # list[(inputs, present, next)]
statetable.attributes()
statetable.get(key)

mode_definition.name
mode_definition.values()
mode_definition.value(name)

mode_value.name
mode_value.when
mode_value.when_expr()
mode_value.sdf_cond
mode_value.attributes()
mode_value.get(key)

test_cell.pins()
test_cell.pin(name)
test_cell.buses()
test_cell.bus(name)
test_cell.bundles()
test_cell.bundle(name)
test_cell.ffs()
test_cell.ff()
test_cell.latches()
test_cell.latch()
test_cell.statetable()

electromigration.related_pin
electromigration.related_bus_pins
electromigration.when
electromigration.when_expr()
electromigration.tables()
electromigration.table(name)
electromigration.attributes()
electromigration.get(key)

doc.voltage_maps()                  # list[(rail, voltage)]
doc.voltage_map(name)               # float or None
doc.wire_loads()
doc.wire_load(name)
doc.wire_load_selections()
doc.wire_load_selection(name)
doc.wire_load_tables()
doc.wire_load_table(name)
doc.input_voltages()
doc.input_voltage(name)
doc.output_voltages()
doc.output_voltage(name)
doc.power_supply()                  # PowerSupply or None
doc.scaled_cells()                  # list[(operating_condition, cell)]
doc.scaled_cell(name, operating_condition)

wire_load.name
wire_load.resistance
wire_load.capacitance
wire_load.area
wire_load.slope
wire_load.fanout_lengths            # list[(fanout, length)]
wire_load.attributes()
wire_load.get(key)

wire_load_selection.name
wire_load_selection.areas           # list[(min_area, max_area, wire_load)]
wire_load_selection.attributes()
wire_load_selection.get(key)

wire_load_table.name
wire_load_table.attributes()
wire_load_table.get(key)

voltage_group.name                  # input_voltage / output_voltage groups
voltage_group.vil
voltage_group.vih
voltage_group.vimin
voltage_group.vimax
voltage_group.vol
voltage_group.voh
voltage_group.vomin
voltage_group.vomax
voltage_group.attributes()
voltage_group.get(key)

power_supply.default_power_rail
power_supply.power_rails            # list[(rail, voltage)]
power_supply.attributes()
power_supply.get(key)

table.name
table.sigma_type                    # None for nominal tables
table.index_1
table.index_2
table.index_3
table.values                        # flat, row-major, index_1 slowest
table.template
table.axis_roles()
table.axis_role(n)
table.index_1_variable
table.lookup(index_1=..., index_2=..., load=..., transition=...)
table.interpolate(load=..., transition=..., extrapolate="linear")
table.value_at(row, col, depth=None)
table.to_polars()
```

`doc.digest` is `blake3:<hex>` for the whole file as stored on disk. For gzip
input it covers the compressed bytes. Cell selection, table skipping, progress
callbacks, and thread limits leave the digest unchanged. The parser computes
it from the same file read.

The parser releases spare numeric table and waveform buffer capacity when it
finalizes the library. Table coordinates and samples preserve their parsed
`f64` values.

Immutable table and waveform storage stays bit-exact while sharing more data.
Table values pack into exact-decimal, raw, or sparse-exception blocks; small
tables pack whenever packing saves bytes, and blocks of at least 64 values may
choose a smaller decimal scale with raw exception values when that is smaller.
Duplicate packed table value payloads are hash-consed within the library.
CCS wave sets store one concatenated time/value stream pair per set; identical
stream pairs are hash-consed across the library, while repeated single-wave
values keep their shared representation. Wave streams use production-first
sparse rescue without replacing accepted decimal blocks. Table lookups and
wave reads remain O(1) per value; sparse blocks and shared streams trade a
small amount of parse/access time for lower memory.

On the 500 MB fixture from issue #36, a regex selected 10 of 24,549 cells.
Medians of nine fresh processes on a Ryzen 9 5900X, using the default thread
budget and a warm file cache, were 83 ms before and 76 ms with the digest on
plain input, and 471 ms before and 478 ms with the digest on gzip input.
The local benchmark measures digest overhead on a smaller generated library
and checks that same-read hashing recovers at least 25% of the cost of a
second read and BLAKE3 hash on the same machine. Run it in release mode.

```bash
cargo test --offline --locked --release -p open-eda-file-tools-core --lib selective_digest_performance -- --ignored --nocapture
```

Run the Liberty-only release benchmarks locally when changing table storage.
They cover numeric packing, random and bulk reads, dense grid recognition,
and dense and irregular waveform access. The Python storage workload also
reports full-parse wall time, peak RSS, and retained RSS on Linux. Each sample
runs in a fresh process. Use the same thread limit and input when comparing
builds.

```bash
RAYON_NUM_THREADS=4 cargo test --offline --locked --release -p open-eda-file-tools-core --lib 'liberty::' -- --ignored --nocapture --test-threads=1
.venv/bin/python scripts/liberty_bench.py storage library.lib.gz --threads 4
```

On a Ryzen 9 5900X with four parser threads and a warm file cache, medians
across five fresh processes before and after the immutable-storage sharing and
sparse-block changes were as follows. RSS excludes the process's pre-parse
resident memory and is measured before any allocator trimming.

| Library | Retained RSS | Peak RSS | Full parse |
| --- | ---: | ---: | ---: |
| SKY130 HD fast NLDM | 23.3 → 22.6 MiB | 34.4 → 33.0 MiB | 18.0 → 22.4 ms |
| SKY130 HD fast CCS noise | 46.6 → 44.3 MiB | 113.3 → 111.1 MiB | 49.3 → 69.4 ms |
| ASAP7 AO RVT FF CCS timing, gzip | 138.4 → 134.6 MiB | 338.9 → 334.5 MiB | 248.0 → 263.9 ms |
| Nangate45 typ | 17.7 → 17.0 MiB | 22.7 → 21.5 MiB | 15.0 → 17.6 ms |
| IHP SG13G2 typ | 6.1 → 6.0 MiB | 6.2 → 6.0 MiB | 4.7 → 5.0 ms |


### Tier 3 Groups: Memory, State Tables, Modes, Test Cells, Electromigration

`cell.memory()` returns the cell `memory` group (`type`, `address_width`,
`word_width`, plus every attribute). A cell with a `memory` group counts as a
memory in the clock roles used by `def_tools`. Pins, buses and bundles carry
their `memory_read` / `memory_write` ports (`address`, `clocked_on`, `enable`)
and any `electromigration` groups; electromigration tables resolve their
templates and axes exactly like timing tables, and `skip_tables=True` or
`skip_kinds=["electromigration"]` keeps the groups with empty table lists.

`cell.statetable()` splits the `table` string on commas into per-row segments
and parses each segment into `(inputs, present_state, next_state)`, split on
whitespace around the `:` separators. Trailing empty segments are ignored.

`cell.mode_definitions()` returns the `mode_definition` groups; each value
carries `when` (with `when_expr()`) and `sdf_cond`.

`cell.test_cell()` returns the `test_cell` group: the same pin, bus, bundle,
ff, latch and statetable parsers reused on the nested body, so test pins get
named forms (`direction`, capacitances) and test buses resolve their cell-local
types first, then the library types. Test-cell handles have no document, so
`set_attribute` on them raises `RuntimeError` like any unattached handle.

Library level, `voltage_map` keeps its pre-existing attribute rendering
(`doc.get("voltage_map")` is still `"VDD, 0.8"`) and additionally populates the
typed `doc.voltage_maps()` list. `wire_load`, `wire_load_selection`,
`wire_load_table`, `input_voltage`, `output_voltage` and `power_supply` are
typed groups, also exposed through `LibraryIndex`. `doc.scaled_cells()` lists
`(operating_condition, cell_name)` pairs for `scaled_cell` groups: scaled cells
are parsed with the full cell parser but live outside `doc.cells()` and the
table exports, so `timing_tables()` and `to_polars()` are unchanged. Both
`cells` and `cell_regex` select scaled cells by their base cell name. All three
parse paths (sequential, parallel, indexed header) expose the same library
groups.

## Viewer Notes

For 2D table views, the heatmap is always shown. The lower visualization
defaults to the 3D surface and can switch to 2D waves grouped by either table
axis. In 2D wave mode, each trace is one fixed axis value and the y-axis is the
table value. CCSN `dc_current` keeps its special dual-surface current/resistance
display in 3D mode; 2D mode plots only the original current table values.

Logic symbols are generated from Liberty Boolean expressions. Inversion bubbles
are intentionally small and prefer gate outputs: if an inverted subexpression is
itself a gate, the bubble is drawn on that source gate output rather than on the
receiving gate input. Equation labels are constrained to the symbol width and do
not determine the overall symbol size; the full equation is available as hover
text in the viewer.

