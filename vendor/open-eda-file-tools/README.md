<p align="center">
  <img src="docs/assets/logo.svg" width="128" alt="open-eda-file-tools logo">
</p>

# open-eda-file-tools

Fast, Rust-backed readers for the files a digital chip design flow produces —
Liberty, LEF, DEF, SDC, SPEF/DSPF and SPICE netlists — with a Python API and a
command-line tool for each. One package, one version, one install.

| Format | Python package | Commands | Guide |
| --- | --- | --- | --- |
| Liberty `.lib` | `liberty_tools` | `liberty-tools format`, `liberty-format`, `liberty-view` | [docs/liberty.md](docs/liberty.md) |
| Cell and technology LEF `.lef` | `lef_tools` | `lef-tools` | [docs/lef.md](docs/lef.md) |
| DEF `.def` | `def_tools` | `def-tools` | [docs/def.md](docs/def.md) |
| SDC `.sdc`, `.sdc.gz` | `sdc_tools` | `sdc-tools` | [docs/sdc.md](docs/sdc.md) |
| OTD `.otd` and plug-in timing formats | `timing_data`, `timing_data.otd` | `sta-tools` | [Timing-data API](docs/timing-data.md) · [OTD specification](docs/otd.md) |
| SPEF / DSPF `.spef`, `.dspf` | `pex_tools` | `pex-tools` | [docs/pex.md](docs/pex.md) |
| SPICE and Spectre netlists `.sp`, `.cdl`, `.net`, `.cir`, `.scs` | `spice_tools` | `spice-tools` | [docs/spice.md](docs/spice.md) |
| Nutmeg simulation output `.raw` | `waveform_tools` | `waveform-tools` | [docs/waveform.md](docs/waveform.md) |

The text-format readers accept plain or gzip-compressed input and detect
compression from the file contents. Use conventional extensions where a
command selects the input format from the filename.

Rust applications can use `open-eda-file-tools-core` from the `core/`
workspace member: the Liberty, LEF, DEF, SDC, SPEF/DSPF, SPICE, and nutmeg
readers plus clock-tree tracing, without a Python runtime.
[Rust API guide](docs/ai-api.md#10-rust-core-open-eda-file-tools-core--plain-rust-no-python)

**Using this from an AI coding agent?** Read [docs/ai-api.md](docs/ai-api.md)
first. It is a single page with a task-to-entry-point table, every typed
signature, and the invariants that are easy to get wrong.

## Install

```bash
# as a library
python -m pip install "git+https://github.com/smprather/open-eda-file-tools.git"
uv add "open-eda-file-tools @ git+https://github.com/smprather/open-eda-file-tools.git"

# as command-line tools
uv tool install "open-eda-file-tools @ git+https://github.com/smprather/open-eda-file-tools.git"
```

GitHub releases carry a prebuilt wheel for CPython 3.15
(`manylinux_2_28`, compatible with RHEL 8.10's glibc 2.28; the target still
needs a modern Python such as the Loadout portable build — RHEL 8.10's stock
Python is too old). Installing from git instead builds the Rust extension
from source. You need:

- Python 3.14 or newer
- a Rust toolchain (`cargo`) and a C compiler
- `tclsh` 8.6 or newer, only for `sdc-tools` (set `TCLSH` to point at a specific one)

More detail is in [docs/installation.md](docs/installation.md).

## A quick tour

### Liberty

```python
import liberty_tools as lt

doc = lt.parse_file("cells.lib.gz")
arc = doc.cell("and2_x1").pin("y").timing_arcs(related_pin="a")[0]
table = arc.table("cell_rise")

table.lookup(load=0.108, transition=0.0966)   # one value, addressed by axis role
doc.to_polars(cell="and2_x1", table="cell_rise")   # long-form frame via Arrow IPC
```

Beyond timing tables, the library reads switching energy (`internal_power`),
CCS current waveforms and CCS-noise stages, LVF per-arc sigma tables
(`arc.sigma_tables()`), filters arcs by Boolean `when` condition, writes edited
attributes back without disturbing the rest of the file, and compares two
libraries arc by arc. For large files:

```python
lt.parse_file(path, cells=["and2_x1"])    # skip every other cell while parsing
lt.parse_file(path, cell_regex=r"^(BUF|INV)_X\d+$")  # prefilter by name in one pass
lt.parse_file(path, skip_tables=True)     # structure only, no table bodies
lt.parse_file(path, skip_kinds=["ccsn", "internal_power"])  # byte-skip selected kinds
lt.parse_file(path, max_memory_bytes=4 * 1024**3)  # Linux RSS ceiling -> MemoryError
lt.LibraryIndex.open(path).cell("and2_x1")  # index once, parse cells on demand
```

Two commands work on Liberty files directly:

```bash
liberty-view cells.lib          # browse cells, tables, waveforms and logic symbols in a browser
liberty-tools format cells.lib  # re-indent by brace depth without changing a token
```

### LEF

```python
from lef_tools import parse_lef

macro = parse_lef(["cells.lef"]).macro("sky130_fd_sc_hd__buf_1")
print(macro.width_microns, macro.height_microns)
for pin in macro.pins():
    print(pin.name, pin.direction, pin.use)
```

```bash
lef-tools macros --lef cells.lef
lef-tools show --lef cells.lef --macro sky130_fd_sc_hd__buf_1
```

### DEF

```bash
# every placed instance with its bounding box, in microns
def-tools instances --lef "pdk/*.lef" --def design.def.gz --format parquet --output instances.parquet

# expand a child DEF at every placement of its mapped macro
def-tools instances --lef "pdk/*.lef" --def top.def --block-def CPU=cpu.def.gz

# routed shapes of one net on one layer
def-tools net-shapes --def design.def.gz --net VDD --layer met1 -o vdd_met1.csv

# build a binary cache once, then query it repeatedly
def-tools cache create --def design.def.gz -o design.ldefcache
def-tools net-shapes --cache-dir design.ldefcache --net VDD --layer met1 -o vdd_met1.csv
```

```python
from def_tools import instance_bboxes

for bbox in instance_bboxes(["cells.lef"], "design.def.gz"):
    print(bbox.instance, bbox.llx, bbox.lly, bbox.urx, bbox.ury)   # database units
```

### SDC

```bash
sdc-tools clocks --sdc design.sdc
```

```text
clock	period	waveform	sources	generated_from	divide_by	multiply_by
clk	10	0 5	port:clk
```

The SDC is evaluated in a sandboxed Tcl interpreter with the SDC commands
stubbed out, so variables, loops and flow-generated Tcl behave as written.
Commands the tool does not model are recorded and ignored rather than failing.

### SPEF / DSPF

```bash
pex-tools summary --spef design.spef            # units and total / ground / coupling capacitance
pex-tools histogram --spef design.spef --bins 20
pex-tools nets --spef design.spef --top 20      # largest nets by capacitance
```

Net blocks are parsed in parallel. Add `--mode stream` to hold one net block in
memory at a time when the file is larger than you want to load.

### SPICE netlists

```bash
spice-tools command -- spectre top.scs +mt=8 -raw run.raw
spice-tools fingerprint top.scs                 # one BLAKE3 run key
spice-tools fingerprint top.scs --mode metadata --cache deck.sqlite
spice-tools references top.scs                  # direct file references as JSON
spice-tools summary cells.cdl                     # dialect, title, counts
spice-tools subckts cells.cdl                     # name, ports, params, counts, line
spice-tools instances cells.cdl --subckt inv      # one subcircuit's instances
```

The structural reader supports SPICE dot-cards and native Spectre devices,
controls, analyses, subcircuits and mixed `simulator lang=` sections.
It lists direct file inputs, library corners and search paths. Simulator
command profiles interpret ngspice, HSPICE and Spectre arguments offline.
The grammar is the canonical
`spice-netlist-syntax` crate maintained in tree at
`crates/spice-netlist-syntax` and shared by path with both `core` and the
in-tree `spice-netlist-ls/` formatter/linter/LSP (`spicefmt`,
`spice-netlist-ls`, released separately and not bundled in the Python wheel),
so SPICE builds need no crates.io index.

### Waveform (nutmeg) files

```bash
waveform-tools summary sim.raw                    # title, plots, variables, points
waveform-tools variables sim.raw                  # TSV of variables in the plot
waveform-tools measure sim.raw v(out) --event 0.9 --direction rise --from 1e-6
```

Nutmeg is ngspice simulation output: variable values against time or
frequency, in ASCII or binary plots, real or complex. Measurements
answer value-at-position and threshold-crossing questions directly
from the series (`series.value_at(x)`, `series.event(threshold,
direction=..., start=..., stop=...)`).

### Putting them together

The tools are built to chain. This produces a table of every placed instance
with its bounding box, whether it is sequential, and whether it sits on a clock
tree:

```bash
# clock-tree cells, traced forward from the SDC clock roots through DEF connectivity
sdc-tools clock-cells --sdc design.sdc --def design.def.gz --lib cells.lib --output clock_cells.txt

# instances, with is_seq from Liberty and is_clock from the trace above
def-tools instances --lef "pdk/*.lef" --def design.def.gz \
    --lib cells.lib --clock-data names:clock_cells.txt \
    --format parquet --output instances.parquet
```

Clock membership comes from connectivity, never from cell-name patterns. When
an STA run has already classified nets or pins as clock or data, skip the trace
and pass that instead: `--clock-data design.otd.gz` reads
[OTD](docs/otd-overview.md), an open interchange format for timing data.
An OTD net record can optionally name its driving instance and pin.
External readers register as named backends. Run
`sta-tools --source design.otd.gz` to report clock roles and domains from
the timing file. [Timing-data readers and reports](docs/timing-data.md).

## Things worth knowing before you trust a number

- **Liberty axis order is per table.** One library puts input transition on
  `index_1`, another puts output load there. Assuming an order does not raise;
  it reads the wrong cell. Ask `table.axis_roles()`, or use
  `table.lookup(load=..., transition=...)`.
- **`internal_power` values are energy.** Multiply by
  `doc.energy_unit_joules()` to get joules.
- **`when="A"` is an implication test, not a string match.** It matches arcs
  conditioned on `A & B` and `A & !B`, and does not match `A | B`.
- **Units differ by entry point.** LEF geometry is always microns. The DEF
  Python iterators return integer database units; `def-tools instances` and the
  instance writers convert to microns.
- **Optional columns are never faked.** `is_seq` needs `--lib` and `is_clock`
  needs a clock source supplied with `--clock-data`. Asking for
  either without its input is an error, and a clock source that cannot be read
  is a non-zero exit, never a column of `false`.
- **The Liberty writer only touches what you changed.** Everything else in the
  file, comments and unmodelled groups included, is kept byte for byte.
- **Comparison reports what it cannot compare.** Tables with mismatched units,
  axis roles or shapes are listed separately instead of being diffed.

## Performance

Numbers move with hardware and inputs, so the benchmarks are the docs:
`scripts/liberty_bench.py` measures Liberty parse/storage workloads (see the
storage table in [docs/liberty.md](docs/liberty.md)),
and [docs/def-performance.md](docs/def-performance.md) covers DEF scans.
Liberty parsing releases the GIL, so several libraries can be parsed at once
from Python threads. DEF, SPEF and DSPF work is batched and parallelized in
Rust, on all logical CPUs by default; `--threads N` or `set_threads(N)`
limits it.

## Documentation

| Document | Contents |
| --- | --- |
| [docs/ai-api.md](docs/ai-api.md) | Single-page reference for agents: decision table, typed signatures, invariants, recipes |
| [docs/cli.md](docs/cli.md) | Every command and option |
| [docs/liberty.md](docs/liberty.md) | Liberty tables, units, writer, comparison, `when` filtering, viewer |
| [docs/lef.md](docs/lef.md), [docs/def.md](docs/def.md), [docs/sdc.md](docs/sdc.md), [docs/pex.md](docs/pex.md), [docs/spice.md](docs/spice.md) | Per-tool guides |
| [OTD overview](docs/otd-overview.md) · [Specification](docs/otd.md) · [Implementation notes](docs/otd-tools.md) | Open Timing Data exchange format, community review guide and project tools |
| [docs/installation.md](docs/installation.md) | Prerequisites and install options |
| [docs/tools.md](docs/tools.md) | How the project is organized and how to add a tool |
| [BUILD.md](BUILD.md) | Offline builds; RHEL 8.10 (`manylinux_2_28`) wheel builds |
| [VERSIONING_PLAN.md](VERSIONING_PLAN.md) | Calendar versioning and release tags |

Every package ships `py.typed`; `liberty_tools` also ships `.pyi` stubs.

## Development

```bash
git clone https://github.com/smprather/open-eda-file-tools.git
cd open-eda-file-tools
uv sync --dev
uv run maturin develop --release   # repeat after any Rust change
```

```bash
uv run pytest -q
cargo test --workspace
cargo fmt --all --check
scripts/build-wheel-el8.sh   # release wheels, always via AlmaLinux 8.10 (manylinux_2_28)
uv run ruff check .
uv run ty check
```

The Liberty, LEF, DEF, and SPEF/DSPF parsers — and the SPICE structural model
over the local `crates/spice-netlist-syntax` crate — live in `core/`. The Python
packages at the repository root use the PyO3 extension in `src/`. The
tests generate their LEF, DEF, and SDC inputs with `tests/gen/design_gen.py`. The large-file Liberty smoke tests run only when
`generic80_ss_125c_1p116v_0p84v.lib` is present in the repository root.

Documentation is part of the change. A new flag, column, function or behavior
updates `docs/ai-api.md`, `docs/cli.md`, the relevant guide and the `.pyi`
stubs in the same commit.

## Versioning and license

Releases use calendar versions (`YYYY.M.D`, or `YYYY.M.D.N` for a second
release on the same day), and every tool is released together under that one
version. This project's original software is distributed under the
[MIT License](LICENSE).

### Format interoperability and third-party rights

The project supports Liberty, Synopsys Design Constraints (SDC), and Standard
Parasitic Exchange Format (SPEF) as widely used interchange formats. Format and
product names identify compatibility. This project is independently maintained.
Third-party trademarks belong to their respective owners.

Third-party specifications, reference implementations, cell libraries, PDKs,
and design data are subject to their respective license and access terms. Users
are responsible for obtaining any permissions required to access, use, or
redistribute those materials.

Synopsys provides the Liberty and SDC reference materials through TAP-in.
SPEF is specified in IEEE 1481. [Synopsys TAP-in](https://www.synopsys.com/community/interoperability-programs/tap-in.html) · [IEEE 1481](https://standards.ieee.org/ieee/1481/3339/)
