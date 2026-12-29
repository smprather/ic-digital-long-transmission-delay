# Command Line Reference

`open-eda-file-tools` installs these command-line tools from a single
package and version:

| Command | Purpose |
| --- | --- |
| `liberty-tools format` (`liberty-format`) | Reformat a Liberty (`.lib` / `.lib.gz`) file by brace depth, provably without changing its token stream. |
| `liberty-view` | Serve the local browser viewer (and HTTP JSON API) for a Liberty library. |
| `lef-tools` | Query cell LEF macro dimensions, pins, ports, rectangles, and polygons (in microns). |
| `def-tools` | Dump placed instance bboxes (CSV/Parquet/table in microns), query routed net shapes, build binary DEF caches, and benchmark storage IO. |
| `sta-tools` | Report timing-data roles and domains or export OTD windows. |
| `sdc-tools` | Extract SDC clocks via a sandboxed Tcl >= 8.6 interpreter and trace clock-tree cells through DEF connectivity. |
| `pex-tools` | Summarize SPEF/DSPF parasitics, compute capacitance histograms, and rank nets by capacitance. |
| `spice-tools` | Print structural SPICE netlist summaries: subcircuits, ports, params, and instances (placeholder scope). |
| `spicefmt` / `spice-netlist-ls` | Format, lint, and serve LSP for SPICE netlists. Separate offline crate and binary/PyPI release in `spice-netlist-ls/`; **not** installed by the `open-eda-file-tools` wheel. |
| `waveform-tools` | Summarize nutmeg simulation output, list its variables, and measure series (value at a position, threshold crossings, extrema). |

Every command supports `-h` / `--help` and `--version`.

---

## `liberty-tools format` (and `liberty-format`)

```text
Usage: liberty-tools format [OPTIONS] FILE
       liberty-format [OPTIONS] FILE
```

| Option | Default | Meaning |
| --- | --- | --- |
| `-o, --output PATH` | stdout | Write formatted output to `PATH`. |
| `-i, --in-place` | off | Rewrite a plain-text `FILE` in place. |
| `--check` | off | Exit 0 if already formatted, 1 if it would reformat. |
| `--indent INTEGER` | `2` | Spaces per `{ }` nesting level. |


Both entry points stream the input into temporary files, reindent by line,
and verify the two token streams incrementally before writing any output.
The formatter detects gzip by its signature and compares tokens with the
decompressed input. It preserves literal line endings inside quoted values.
An output path receives plain UTF-8 text even if it ends in `.gz`.

---

## `liberty-view`

```text
Usage: liberty-view [OPTIONS] [LIBERTY_FILE]
```

| Option | Default | Meaning |
| --- | --- | --- |
| `-p, --port INTEGER` | `8000` | First TCP port to try; scans forward if busy. |
| `--host TEXT` | `127.0.0.1` | Bind address. |
| `--open-browser / --no-open-browser` | `--open-browser` | Open a browser tab when ready. |
| `--exit-on-close / --no-exit-on-close` | `--exit-on-close` | Exit shortly after the browser tab closes. |

The viewer opens one index per process and reuses the most recently parsed
cell across tree and table requests. Use **Load more cells** to continue past
the first page of a filtered or unfiltered list. Plots show native Liberty
values with the declared unit multiplier in the axis label.

Its HTTP endpoints include the following.

- `GET /api/ready` warms the index and returns an empty HTTP 204 response.
- `GET /api/meta` returns library metadata, templates, and driver waveforms.
- `GET /api/cells?filter=<substr>&offset=0&limit=200` returns a filtered cell page.
- `GET /api/cells/{cell}` returns pins, buses, bundles, arcs, and table metadata.
- `GET /api/cells/{cell}/source` returns cell source up to one million characters,
  with the original character count.
- `GET /api/table?cell=...&pin=...&group=...&arc_index=...&table=...` returns full table
  values. Nonfinite samples are represented as JSON `null` and plotted as gaps.
  Include `container=bus:<name>` or `container=bundle:<name>` for members.


---

## `lef-tools`

```bash
lef-tools macros --lef cells.lef [--macro NAME ...]
lef-tools show --lef cells.lef --macro sky130_fd_sc_hd__buf_8
```

- `macros` emits TSV: `macro  width_um  height_um  origin_x_um  origin_y_um`.
- `show` prints one macro's dimensions, pins, ports, and layer rectangles and
  polygons in microns.

---

## `def-tools`

### `def-tools instances`

```bash
def-tools instances \
  --lef "pdk/*.lef" \
  --def design.def.gz \
  [--block-def MACRO=PATH ...] \
  [--lib stdcell.lib ...] \
  [--clock-data [BACKEND:]PATH] \
  [--format csv|parquet|table] \
  [--columns SPEC] \
  [--batch-size 131072] \
  [--max-memory 1GiB] \
  [--threads N] \
  [--output PATH]
```

- `--lef` accepts multiple files or glob patterns after a single `--lef` flag or repeated `--lef` flags.
- `--block-def MACRO=PATH` expands a placed macro using a child DEF. Repeat to link nested blocks. The dump includes block rows and descendant paths with top-level coordinates. See the [hierarchical DEF example](def.md#hierarchical-def-instances).
- Coordinates (`llx, lly, urx, ury`) are in **microns** (`DBU / UNITS DISTANCE MICRONS`).
- `COMPONENTS` counts are advisory. Named outputs replace the destination after parsing, writing, and the memory check succeed.
- Default columns are `instance,base_cell,llx,lly,urx,ury`, plus `is_seq` when `--lib` is given and `is_clock` when `--clock-data` is given.
- `--columns` selects and renames columns (`instance=inst_name,base_cell=cell,status,orient,is_seq,is_clock,llx=llx_um`). Requesting `is_seq` without `--lib` or `is_clock` without a clock input is an error.
- `--clock-data [BACKEND:]PATH` accepts OTD, `names:PATH` for an instance list, or `BACKEND:PATH` for a [plug-in reader](timing-data.md). Clock nets and pins need `--lib`.
- `--threads N` caps CPU use at N; the default is all logical CPUs. It covers every step of the command, Liberty parsing and clock-data resolution included. The same option exists on every `def-tools`, `sdc-tools clock-cells` and `pex-tools` command that runs in parallel; output never depends on it.
- Exit codes: `3` the requested backend is not installed, `4` the source is malformed, `1` any other error. An `is_clock` column is never written when its source could not be read. Unmatched or unclassifiable clock objects are warned about on stderr.

### `def-tools timing-instances`

```bash
def-tools timing-instances --source [BACKEND:]PATH --def design.def.gz \
  [--lib stdcell.lib ...] [--threads N] [--output PATH]
```

Prints one resolved clock-tree instance name per line. Clock nets and pins
need `--lib`. The list uses the same format as `sdc-tools clock-cells`.

### `def-tools net-shapes`, `cache create`, `clock-instances`, `configure-io`

```bash
def-tools clock-instances --sdc design.sdc --def design.def.gz -o clock_instances.csv [--threads N]   # legacy, see below
def-tools net-shapes --def design.def.gz --net VDD --layer met1 -o vdd_met1.csv [--threads N]
def-tools cache create --def design.def.gz -o design.ldefcache [--threads N]
def-tools net-shapes --cache-dir design.ldefcache --net VDD --layer met1 -o vdd_met1.csv
def-tools configure-io --target /scratch/$USER -o def-tools-io-config.toml
```

- `clock-instances` is the older report: it follows nets from the SDC clock roots through cells whose **macro name** contains `--clock-cell-pattern` (default `clk`). It needs `tclsh` (roots come from `sdc_tools`). For `is_clock`, prefer `sdc-tools clock-cells` or `--clock-data`, which use connectivity and Liberty, not names.
- `net-shapes` writes one CSV row per routed shape of `--net` on `--layer`:
  `net,section,route_status,shape_type,layer,width,x1,y1,x2,y2,llx,lly,urx,ury`.
  Net names are case-sensitive in both direct and cache-backed queries.
  Coordinates are DEF database units (integer DBU). Wire segments carry their
  center-line endpoints in `x1,y1,x2,y2` and a bbox that includes width and
  wire-extension padding; `shape_type` is the special-wire `+ SHAPE` value
  (empty without one). `RECT` patches (both the
  in-path `RECT ( dx1 dy1 dx2 dy2 )` form and the net-level `+ RECT layer pt
  pt` form) carry their normalized lower-left/upper-right corners in
  `x1,y1,x2,y2`, `shape_type` = `RECT`, `width` = 0. The net-level form takes
  its `route_status` from a bare status right before it (DEF 5.8:
  `+ FIXED + RECT ...`, also `+ COVER`, `+ ROUTED`, `+ SHIELD net`), and is
  `ROUTED` otherwise. DEF nondefault and taper rules can supply regular-net
  widths. Regular-net terminals use half the known width by default.
  Special-net terminals are flush by default and orthogonal bends get
  half-width extensions. Explicit point extensions override these defaults.
- Route pieces the reader cannot place on a layer are skipped and counted:
  segments after a via (the via's other layer needs via definitions, which
  net-shapes does not read) as `after_via`, `+ POLYGON` patches on the queried
  layer as `polygon`, and each `+ SUBNET` that carries wiring as `subnet`. When any count is
  non-zero the CLI prints one warning line to stderr:
  `warning: net-shapes skipped route pieces: after_via=N polygon=N subnet=N`.
  The Python writers return the same counts as `{"after_via", "polygon",
  "subnet"}`, and the `def_tools.net_shapes` iterator exposes them via
  `.skipped`. Cache queries return identical rows and counts to direct scans.

---

## `sta-tools`

```bash
sta-tools --source [BACKEND:]PATH [--report roles|windows] [--threads N] [--output PATH]
```

- `roles` is the default. It writes `kind,instance,name,role,domains` for every net, pin, and instance. The domains field contains a JSON array of clock names or is blank when the source supplies none.
- `windows` streams individual OTD timing windows. The `object_attrs` column includes the net driver pair when supplied. The exporter validates the source before publishing a named output and requires the output to be a different file.
- Exit codes are 1 for file errors, 2 for command usage errors such as requesting windows from an external reader, 3 for unavailable readers or unrecognized suffixes, and 4 for malformed data.

## `sdc-tools`

Requires `tclsh` >= 8.6 on `PATH` (or `TCLSH=/path/to/tclsh`).

```bash
sdc-tools clocks --sdc design.sdc [--format tsv|json] [--output PATH]
sdc-tools clock-cells --sdc design.sdc --def design.def.gz --lib stdcell.lib [--no-prune] [--format lines|json] [--threads N] [--output PATH]
```

- `clocks` lists created and generated clocks (`clock  period  waveform  sources  generated_from  divide_by  multiply_by`).
- `clock-cells` traces forward from clock roots through DEF connectivity using Liberty pin directions, `ff`/`latch` groups, `clock : true` pins and `clock_gating_integrated_cell`, emitting the clock-tree distribution cells for `def-tools instances --clock-data names:PATH`. Integrated clock gates are traced through clock pin -> gated clock. By default only cells from which a clock pin is reachable are reported; `--no-prune` reports every cell the trace touches.

---

## `pex-tools`

```bash
pex-tools summary --spef design.spef [--mode auto|stream] [--threads N]
pex-tools histogram --spef design.spef [--bins 20] [--mode auto|stream] [--threads N] [--output PATH]
pex-tools nets --spef design.spef [--top 20] [--mode auto|stream] [--threads N] [--output PATH]
```

- `--mode auto` parses `*D_NET` and `*R_NET` blocks in parallel with Rayon. `--mode stream` buffers one net block at a time. The summary reads the header and totals in one pass in either mode.
- SPEF `min:typ:max` triplets contribute their typical value. Malformed or missing required RC values report the net and record.

---

## `spice-tools`

```bash
spice-tools command -- SIMULATOR [ARGS...]
spice-tools references FILE [--dialect D]
spice-tools fingerprint FILE [--dialect D] [--mode checksum|metadata] [--cache DB] \
  [-I DIR] [--env NAME[=VALUE]] [--cwd DIR] [--simulator-version VER] \
  [--command CMD] [--path-alias PREFIX=TOKEN] [--manifest]
spice-tools summary FILE [--dialect auto|hspice|hsp|ngspice|ng|spectre|specter|ltspice|lt]
spice-tools subckts FILE [--dialect D] [--output PATH]
spice-tools instances FILE [--dialect D] [--subckt NAME] [--output PATH]
```

Structural SPICE reader, simulator command parser, direct reference scanner,
and recursive input fingerprinter (title, dialect, subcircuits, instances,
directives; `.subckt`/`.ends`, native Spectre netlists and `[inline] subckt`/`ends`
plus `parameters` lines, backslash/+ continuations, and mixed `simulator lang=`
sections; no simulation, hierarchy, expression evaluation, or connectivity).
See [`docs/spice.md`](spice.md).

- `command` prints parsed simulator argv metadata (`simulator`, `profile`, `argv`, `arguments`) as JSON.
- `references` prints direct file references and search directories (`line`, `kind`, `path`, `section`) as JSON, including ngspice `pre_osdi` loads inside `.control` blocks.
- `fingerprint` prints a `blake3:` run key (or the full JSON graph with `--manifest`) covering resolved includes, libraries, Verilog-A includes, and data leaves. Symlinked files resolve relative includes beside the symlink's parent directory; repeatable `--path-alias PREFIX=TOKEN` maps directory/file prefixes to logical tokens before hashing for portable cross-run cache keys.
- `summary` prints `file`, `dialect`, `title`, `subckts`, `instances`, and `directives` (top-level counts).
- `subckts` prints TSV `name`, `ports`, `params`, `instances`, `directives`, `line`; lists within a column are comma-joined.
- `instances` prints TSV `subckt`, `name`, `type`, `nodes`, `model_or_value`, `params`, `line` for top-level instances, or one subcircuit's body with `--subckt NAME` (case-insensitive).
- Default dialect is `auto` (detected). The first content statement is the title unless its first line starts with `.`, `*`, `//`, `+`, `simulator lang`, `subckt`, `inline subckt`, or `parameters`; `.control`/`.endc` (or bare `endc`) and `.protect`/`.unprotect` interiors are skipped (unterminated block is an error); a top-level `.end` stops the file; `simulator lang=spice`/`spectre` switch dialect per section. Parse errors, a missing `--subckt`, and unwritable `--output` paths exit 1 with a one-line `Error:` message, no traceback.

### `spicefmt` / `spice-netlist-ls` (separate release in `spice-netlist-ls/`)

The opinionated SPICE formatter/linter (`spicefmt`) and language server
(`spice-netlist-ls`) live in the federated standalone crate at
`spice-netlist-ls/` and share `crates/spice-netlist-syntax` by path. They are
released separately via `spice-netlist-ls-v*` tags (GitHub Releases tarballs
and the `spice-netlist-ls` PyPI wrapper) and are **not** bundled in the
`open-eda-file-tools` wheel. Build from source offline/semi-online with
`cd spice-netlist-ls && cargo build --release --offline --locked`. See
[`spice-netlist-ls/README.md`](https://github.com/smprather/open-eda-file-tools/blob/main/spice-netlist-ls/README.md).

---

## `waveform-tools`

```bash
waveform-tools summary FILE
waveform-tools variables FILE [--plot INDEX_OR_NAME]
waveform-tools measure FILE VARIABLE [--plot S] [--at X | --event T [--direction rise|fall|cross] [--from X] [--to Y] | --min | --max]
```

Nutmeg (ngspice raw) simulation output. See [`docs/waveform.md`](waveform.md).

- `summary` prints `file`, `title`, `plots`, and one `plot[i]:` line per plot with name, `flags=`, `variables=`, and `points=`.
- `variables` prints TSV `index`, `name`, `type` for the selected plot.
- `measure` requires exactly one of `--at`, `--event`, `--min`, or `--max`. `--event` searches the `[--from, --to]` window (axis ends by default) for the first crossing in `--direction` (default `cross`, either slope) and prints `crossing: <axis value>`.
- `--plot` accepts an integer index (tried first) or a plot name. Multi-plot files require it for `variables` and `measure`; a single-plot file needs none.
- An `--event` with no event in the window, an unknown plot or variable, an out-of-range `--at`, and malformed files exit 1 with a one-line `Error:` message, no traceback. No-event is a failure, never a printed guess.
