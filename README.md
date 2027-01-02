# longhaul

[![release](https://img.shields.io/github/v/release/smprather/ic-digital-long-transmission-delay)](https://github.com/smprather/ic-digital-long-transmission-delay/releases)
[![license: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![python 3.14+](https://img.shields.io/badge/python-3.14%2B-blue.svg)](pyproject.toml)

<p align="center">
  <img src="docs/images/longhaul-logo.svg" alt="Longhaul logo with a speeding eighteen-wheeler and a logic inverter" width="560">
</p>

**How many repeaters does a long on-chip route need — and how fast is it?**

longhaul builds an ngspice deck of an ASIC route on the IHP SG13CMOS5L
standard cells, simulates it, and searches for the smallest number of buffer
stages whose worst stage transition meets a limit you set. It reports delay,
every stage's transition and delay, energy, cell area and the end-of-line
waveform. Wire R and C come from Magic extraction (or a configured wire-RC
backend) of the real stack. Probes are cached within a run and reused by a GUI
session, `longhaul gui --resume`, or `longhaul gui --cache-from` (reading other
runs' caches read-only); separate CLI invocations get fresh isolated run
directories and do not share probes unless attached.

```
A ──▶ [buf 1] ──wire L/N── [buf 2] ──wire L/N── … ── [buf N] ──wire L/N── B ──▶ [load]
```

The stage count `N`, the cell, the metal layer, the wire width and spacing, the
via cuts and the load are all inputs. The tool returns the design, or the
reason it cannot meet the limit.

It ships as a **GUI**, a scriptable **CLI**, a **sweep** tool that solves a grid
of routes and plots the results, and an **optimizer** that simulates candidate
designs in batches to find the best layer, width and driver for a route.

![The Solve tab: a met result for a 5 mm route](docs/images/solve-results.png)

## Contents

- [What it answers](#what-it-answers)
- [Quick start](#quick-start)
- [Config authoring guide](docs/config-guide.md)
- [How it works](#how-it-works)
- [Commands](#commands)
- [Sweeps](#sweeps)
- [Optimizing a route](#optimizing-a-route)
- [Results and JSON](#results-and-json)
- [Cache and run directories](#cache-and-run-directories)
- [Tests](#tests)
- [Project layout](#project-layout)
- [Known limitations](#known-limitations)
- [License](#license)

## What it answers

- **Repeater count.** The smallest `N` whose worst stage transition is within
  `max_tran_ns`, on a route of a given length, layer, width, spacing and
  driver.
- **Timing.** Base delay, early and late variation bounds, the arrival window,
  rise and fall delay, per-stage delays and transitions, the worst stage, and
  the Elmore estimate for comparison.
- **Cost.** Energy / cycle, energy vs. the ideal `C·V²`, leakage, cell area,
  area per mm.
- **Trends.** A sweep of any route parameter against any output, as CSV, PNG
  and an interactive HTML page.
- **Fixes.** An inverter at an odd stage count arrives inverted; the tool
  chooses an even count or a restorer at point B, whichever is faster.

## Quick start

### Prerequisites

- Python 3.14 or newer (3.14 and 3.15 are supported) and
  [uv](https://docs.astral.sh/uv/)
- A Linux with glibc 2.28 or newer (Red Hat Enterprise Linux 8.10+, Rocky/Alma
  8.10+). PyQt6 is capped below 6.10 because Qt 6.10 needs glibc 2.34; every
  other dependency already runs on 2.28.
- Nothing extra for
  [`open-eda-file-tools`](https://github.com/smprather/open-eda-file-tools) or
  [`lsf-emulator`](https://github.com/smprather/lsf-emulator): pre-built wheels
  (`2026.12.30` EL8 `manylinux_2_28` for Python 3.14 and 3.15, and `0.4.0` pure
  Python) live in `vendor/wheels/` and are wired into `[tool.uv] find-links` in
  `pyproject.toml`, so neither development syncs nor airgapped builds need
  GitHub access or Rust/cargo at install time. The file-tools source those
  wheels were built from is vendored at `vendor/open-eda-file-tools/`.
- ngspice 46 and Magic 8.3
- The IHP Open PDK at `~/pdk` (not needed for the packaged demo, which vendors
  the subset it reads)
- The OSDI files in `~/SG13CMOS5L-custom-cells/tech/osdi` (the demo vendors its
  own)
- Rust and cargo only if you need to rebuild the vendored RC reducer (a prebuilt
  reducer binary ships)

**GUI on RHEL 8.10.** Qt's X11 plugin needs `libxcb-cursor.so.0`, which RHEL 8
ships only in EPEL (`xcb-util-cursor`). Longhaul carries the EPEL 8 build of that
one library in the wheel and loads it when the GUI starts, so no EPEL, wrapper
script or `LD_LIBRARY_PATH` is needed; a system copy, when installed, is used
instead. The rest of what Qt needs is in the base repos (BaseOS and AppStream),
and a desktop install already has it; on a minimal one:

```sh
sudo dnf install mesa-libGL mesa-libEGL fontconfig freetype dbus-libs glib2 \
    libxkbcommon-x11 libX11-xcb libXrender xcb-util-image xcb-util-keysyms \
    xcb-util-renderutil xcb-util-wm
```

The GUI never uses OpenGL (it runs on VMs with no graphics card), but Qt links
libGL and libEGL, so Mesa's software libraries must be present. Where the
bundled library came from, and how to re-fetch and check it, is in
`vendor/PINNED.md` (`scripts/fetch_xcb_cursor.sh`).

The GUI does not talk to the desktop session. Before Qt starts, it gives Qt a
session D-Bus address that libdbus refuses, and it tells Qt to ignore the
desktop's theme. Qt then does no portal or settings traffic, no accessibility
(AT-SPI) traffic, and does not load GTK. A slow or missing session bus on a VM
costs nothing, and the window looks the same on every desktop: the fixed dark
theme at 9 pt in the bundled Noto Sans (with Noto Sans Mono for the route
diagram's labels and netlist viewer, and DejaVu Sans as glyph fallback for symbols
Noto lacks). No `google-noto-sans-fonts` RPM or `fc-cache` step is required on
RHEL 8; see `vendor/PINNED.md` for the bundled font files and license.
Screen readers cannot see the window. `dbus-libs` stays on the list above because
Qt links it.

That is enough for a desktop session (X11 or XWayland). Headless CI should set
`QT_QPA_PLATFORM=offscreen`, which never loads the xcb plugin and therefore does
not need the library. If a window fails to start with a plugin error, unset any
inherited `QT_QPA_PLATFORM_PLUGIN_PATH` first: it can point Qt at another
install's plugins. `scripts/smoke_install.sh` checks both modes and asserts that
Qt really selected `xcb` under `xvfb-run`.

The checkout pins Python 3.15 in `.python-version`. To check the 3.14 floor,
override it per command:

```sh
uv run --python 3.14 pytest
```

### Install for development

```sh
uv sync
```

`uv sync` resolves `open-eda-file-tools` and `lsf-emulator` directly from
`vendor/wheels/` and installs the dev group, so the GUI and plotting stack are
present and the whole test suite runs. For the bare CLI without Qt or plotting
packages:

```sh
uv sync --no-dev
```

For an airgapped host with a pre-staged PyPI wheel mirror directory
`/path/to/wheelhouse` (or a warm `uv` cache), install completely offline without
consulting any index or Git remote:

```sh
uv sync --offline --no-index --find-links /path/to/wheelhouse
```

When installing a built `longhaul-*.whl` standalone outside the checkout, point
`--find-links` at `vendor/wheels/` (or a directory holding the downloaded
`open-eda-file-tools` release wheel plus any offline mirror):

```sh
uv pip install --offline --no-index --find-links vendor/wheels --find-links /path/to/wheelhouse "$(echo longhaul-*.whl)[gui,plots]"
```

The RC reducer every LPE cell netlist uses ships prebuilt inside `longhaul`
at `src/longhaul/demo/bin/spice-subckt-rc-reduce` (glibc 2.28, so it runs on
EL8 and newer). Its source is a pristine copy of the upstream reducer in
`vendor/`. `$LONGHAUL_REDUCER` overrides the bundled binary; the config has no
reducer path. Rebuild it with:

```sh
cargo build --release --manifest-path vendor/spice-subckt-rc-reduce/Cargo.toml
```

The wheel is tagged `py3-none-linux_x86_64` for the bundled reducer and demo
OSDI modules. To run from source on a different architecture, build
`open-eda-file-tools==2026.12.30` from the vendored source in
`vendor/open-eda-file-tools/` (`maturin`; see its `BUILD.md`), build the reducer locally, set `$LONGHAUL_REDUCER` to its
path, and use a config that names native OSDI modules for your host. Then run
`PYTHONPATH=src python -m longhaul.cli solve --config X` from the source tree.

The command-line core, `check` and `solve` never import Qt, matplotlib, plotly
or pyqtgraph. Install the optional extras when you need the rest:

| Install | Adds |
|---|---|
| `longhaul` | `check`, `solve`, the optimizer search, and JSON/text output |
| `longhaul[plots]` | Sweep plots, the optional optimizer `pareto.png`, and `--html` exports |
| `longhaul[gui]` | the PyQt6 desktop interface |
| `longhaul[all]` | every optional package |

For a checkout used only through the GUI and exports, `uv sync --extra gui
--extra plots` adds both extras; `uv sync` already includes them through the dev
group. The wheel carries the packaged demo. For other sample configs and the
reducer source, use the checkout or the sdist (`uv build --sdist`).

### Clean install smoke check

`scripts/smoke_install.sh` builds a wheel and sdist, installs the wheel into a
fresh virtual environment (resolving `open-eda-file-tools` from
`vendor/wheels/`), then runs the bare CLI `check`, `solve`, and
`optimize --json` from outside the checkout before installing the `gui` and
`plots` extras. Set `OFFLINE=1` (and `WHEELHOUSE=/path/to/pypi-wheels` when the
`uv` cache is cold) to run the entire build and install check with
`--offline --no-index`. It also verifies that a plain CLI import loads no Qt or
plotting module, that the sdist carries the sample config, and that the reducer
is runnable. It probes the committed reducer with `-h`; if that fails it rebuilds
the vendored reducer and validates the fallback the same way, then exports the
absolute path as `LONGHAUL_REDUCER` before any config is loaded. Override
`PYTHON` or `SMOKE_DIR` if the interpreter or scratch location differs. The
script also runs the installed `demo --gui` entry point and checks its dark
palette and completed solve under offscreen Qt and, when available, X11. The
artifacts are kept for inspection.

### Check the setup

```sh
uv run longhaul check --config configs/sg13cmos5l_slow.toml
```

It prints the PVT corner, the `Wire RC` backend summary, the Liberty
libraries, every catalog cell, catalog warnings and the routing layers, plus
`simulator args` / `deck lines` when those are set, an LSF `bsub command:`
preview and `lsf pilots:` / `lsf pilot tcp:` / `lsf pilot pending limit:` lines
when `[execution.lsf]` is enabled, and a
`log:` path. The shipped
config simulates the slow corner (SS, 1.08 V, 125 °C). See the
[Config authoring guide](docs/config-guide.md) for the complete `config.toml`
and PDK bring-up reference, including for coding agents. Only cells matching `[cells] regex` are parsed from each library, in
one pass, so a cell the regex misses is absent from the catalog, not just
unused. The libraries parse in parallel up to a memory-sized pool — the
largest estimated peaks (2.2x each file's decompressed size with the default
`skip_kinds` that skip `cell_delay` too, 3.6x without; the size of a `.gz`
comes from its trailer) that fit in 80% of the memory available to the
process — under a whole-process
ceiling of the memory the process already holds plus 90% of what is
available, so a large library set cannot OOM the host. `[liberty] workers`
pins the pool size instead (0 = automatic); a pin can run more parses than
fit (a warning says so) but never raises the ceiling. A parse normally holds
the file's whole decompressed text (plus the compressed bytes for `.gz`)
whatever `cells.regex` selects; a file whose text cannot fit beside what the
process holds streams through a window instead, keeping only the selected
cells. A parse that still crosses the ceiling stops with an error that names
the remedy (fewer workers only when files parsed in parallel). Each library's
first parse also records where every cell lies in a cell-range index
(`[liberty] index_dir`; by default the run's cache, so a GUI session that
changes `cells.regex` reloads only the cells it selects; a shared directory
keeps it across runs). `longhaul doctor` reports the pool size, the ceiling,
and each file's estimated peak and whole-file floor, warning when an estimate
exceeds the ceiling and noting the files that will stream.
`[liberty] skip_kinds` names the table kinds the parser skips at the byte
level in the first place — by default everything longhaul never reads
(`ccsn`, `output_current`, `driver_waveform`, `internal_power`,
`constraint`, `ccst`, `ccsp`, `retaining`, `receiver_capacitance`,
`electromigration`, `dynamic_current`, `cell_delay`, `transition`; it keeps
`ocv_sigma` when the library carries it and the pin capacitances). `cell_delay`
and `transition` tables are always skipped: a configured list that omits
either gets it added. `ocv_sigma` is read whenever the library has LVF tables
unless the user lists `ocv_sigma` in `skip_kinds`; that skip is allowed with
`[variation] sigma = 0`, but any positive sigma (config, solve-file/override or
GUI slider) is then an error naming `liberty.skip_kinds` and `longhaul check`,
never a silent zero sigma. An empty list skips nothing else. `longhaul doctor`
prints the active list.

While the technology loads, every CLI command run on a terminal shows a
progress bar on stderr, except `doctor` (whose `load_tech` call does not pass a
progress bar): the Liberty read fills as each file parses, naming the files in
flight, then the catalog, tech LEF, tool and input-hash steps each show a
spinner, and one summary line stays, e.g. `loaded in 45.2 s: Liberty 8 files,
4.5 GB in 42.1 s (2 reused)`. Redirected stderr gets nothing, so scripted
output is unchanged. The GUI opens at once with the same progress in
a loading window, replaced by the main window when the load is done; its
Cancel button, or closing it, stops the load even mid-file and exits with code
130. File > Reload config shows the same panel over the window.

### Solve a route

```sh
uv run longhaul solve --config configs/sg13cmos5l_slow.toml --set length_um=3000
```

```text
log: /path/to/longhaul/runs/<run-id>/logs/solve.log
status: met
geometry:
  Requested space: 0.18 um
  Actual space: 0.26 um
  Track pitch: 0.4 um
timing:
  Worst nominal delay: 4.86 ns
  Rise delay: 4.86 ns
  Fall delay: 4.05 ns
  Base delay / length: 1620 ps/mm
  Worst transition: 441 ps
  Elmore estimate (unrepeated): 4.18 ns
  Worst transition stage: 7
  Worst transition edge: rise
variation:
  Early variation delay: 4.71 ns
  Base delay: 4.86 ns
  Late variation delay: 5.01 ns
  Critical edge: rise
  Early sigma: 25 ps
  Late sigma: 25 ps
  Arrival window: 300 ps
structure:
  Stages: 8
  Stage length: 375 um
  Cells: 8
  Total cell area: 116 um2
  Cell area / mm: 38.7 um2/mm
  Route area / mm: 480 um2/mm
energy:
  E(0->1), incl. leakage: 2.32 pJ
  E(1->0), incl. leakage: 167 fJ
  Energy / cycle, incl. leakage: 2.49 pJ
  Power / frequency: 2.49 mW/GHz
  Energy / mm: 830 fJ/mm
  Energy vs ideal: 1.13x ideal
  Leakage power: 13.2 nW
supply:
  Supply VDD: 1.08 V
  Minimum dynamic VDD-VSS: 1.073 V
  IR drop (worst): 0.65 % of VDD
  IR drop (worst): 7.0 mV
  IR drop, output rise: 0.65 %
  IR drop, output fall: 0.42 %
rc:
  Raw C, route: 2.53 pF
  Effective C, route: 2.52 pF
  ...
simulated: 0, cached: 12, seconds: 0.03431
```

The `log:` line is printed before the solve starts. While it runs, progress
lines go to stderr (preparing, the stage counts being simulated, and each
one's worst transition), so stdout holds only the log line and the result.

(The numbers above are illustrative; labels and group order match the current
text summary.) Within one run, probes are cached and reused; separate CLI
invocations create isolated run directories. Change any scalar `RouteInputs`
field with `--set` (repeatable), set the limit with `--max-tran-ns`, and ask
for the full result with `--json`:

```sh
uv run longhaul solve --config configs/sg13cmos5l_slow.toml \
  --set length_um=5000 --set layer=TopMetal1 --set drive=8 \
  --max-tran-ns 0.4 --json
```

### Open the GUI

```sh
uv run longhaul gui --config configs/sg13cmos5l_slow.toml
```

The desktop entry point needs the `gui` extra (`uv sync` has it through the dev
group). Vth and Family controls, grid-snapping sliders, a results panel, a route
schematic, per-stage measurements, the end-of-line waveform, a Sweep tab that
runs the same sweeps as the CLI with live plots, and an Optimize tab that runs
the same search as `longhaul optimize`. The three tabs can run at once on one shared compute
budget: Solve gets priority and skips the queue, while Sweep and Optimize
equal-share what is left. Each edit cancels the running solve and starts a
new one after a short debounce, so dragging a slider never queues
simulations. The footer lists every running job, and its button acts on the tab
in front: **Cancel solve** / **Cancel accurate** for Solve and accurate solve
(which keep nothing), **Stop sweep** / **Stop optimization** for the studies,
which keep their finished points/candidates.

**File > Reload config** (Ctrl+R) does what a restart does — it re-reads the
config TOML and each tab's current study file (the `--solve`/`--sweep`/`--opt`
file given at launch, or the file loaded or saved as in that tab), and rebuilds
the window from them — without re-parsing the Liberty files that have
not changed: the GUI keeps the parsed libraries in memory for the session
(about four times their size on disk) and re-parses only files whose size or
modification time moved. Inputs typed into the old window are not carried over
(the point is to see the re-read config's values), but window geometry and the
current tab are kept. While a job runs, reloading asks first and stops the
jobs only on confirmation. If the re-read fails, an error box shows the
problem and the old window stays exactly as it was, still usable.

## How it works

### The deck

Each probe writes one cycle deck for `N` stages: the victim wire and its
two neighbor wires switch through two cycles (a quiet window, then the
measured second cycle), and the rise and fall delays are read from the
two windows. A stage is one standard-cell instance driving one wire run of
`length_um / N`, modelled as `path.mesh` mesh pieces (more where neighbor
repeaters or shield taps land). `path.mesh = "auto"` (default) sizes each
stage's pieces from the coarse pass's worst measured transition at this N
(or the nearest coarse N, ties to the larger): each piece's RC is at most
`path.mesh_rc_fraction` (default `0.01`) of `t_worst`, giving
`L_max = sqrt(fraction * t_worst / (r_ohm_per_um * c_f_per_um))` in um and
`pieces = max(2, ceil(stage_um / L_max))`. The 0.01 default is calibrated:
100 um pieces on Metal1 are 1.1% of the transition and keep error at or
below 0.08%. Without a coarse measurement the fallback is 8 pieces per
stage. An explicit number is a maximum piece length in um with the same
`max(2, ceil(stage_um / number))` rule. Accurate solve keeps at least 10
pieces per stage. The deck also carries via
resistance, the supply-pin resistance, the neighbor repeaters and outer
routes, and the end structure: an open wire end, a load cell, or a
restorer. There is no lumped deck and no off switch for the neighbors:
same-layer coupling is always simulated between explicit neighbor wires,
never scaled.

Every cell output is biased with a `.nodeset` at its settled pre-edge level
(0 V for a node about to rise, VDD for one about to fall). That helps the
operating point converge without biasing the transient; the decks do not use
`.ic` or `uic`.

Every active deck drives stage 1 input (`in`) through a pre-driver cell (`XP`),
selected from `[cells] boundary_regex` (default: the configured `[end_load]`
cell) via `[solve] predriver`, the GUI pre-driver dropdown, or
`--set predriver=CELL`. With a transition limit (`max_tran_ns`), the ideal
square-wave ramp feeding the pre-driver is sized so that its derated threshold
crossing equals the limit; the limit is therefore part of the deck text and the
probe key, and each limit has its own probes. Without a limit (the optional
no-limit deck/probe API path), the ideal ramp into the pre-driver uses
`[solve] stimulus_ramp_ns` (default 0.03 ns). When an inverting pre-driver is
selected, the PWL stimulus feeding it is inverted so stage 1 input (`in`) still
rises in the rise window; launched side routes use the same pre-driver cell
(`lP`/`rP`) with their PWL polarity adjusted for both the pre-driver and
neighbor mode (`same`/`opposite`). All delay measurements start at `in` (the
pre-driver output), and `max_tran_ns` constrains repeater stage outputs only,
not the pre-driver output slew at `in`. The pre-driver is not a stage: it is
not counted in N, cell area or route supply energy, and draws on the ideal rail
outside `VSENSE` (`vdd` for `XP`, `vddn` for `lP`/`rP`). Far-end loads are
always enabled, terminating the victim route and active/static0 neighbor far
ends (`XlL`/`XrL`) with the same end-load cell (or polarity restorer on
odd-inverter chains).

### Simulators, wire RC and vias

`[spice] simulator` selects the transient backend: `ngspice` (the default)
or `spectre`. Both read the same SPICE deck cards — `.option`, `.lib`,
`.include`, the elements, `.nodeset` and `.tran` — and ngspice additionally
gets its control block (`run`, `meas`, `wrdata`). A Spectre deck instead
adds `.option probe` and a `.probe tran` line and one Spectre-language
`options` line, and its measurements are computed in Python from the PSF
waveforms Spectre writes (`psfascii` output, read by longhaul itself). The
Spectre path is written from the Spectre 19.1 documentation and is **not
yet run against a real Spectre**; `docs/spectre-bringup.md` is the
first-run checklist for a site that has one. A transient backend measures
natively by declaring a `meas_dialect`: `NGSPICE` today, and the shipped
`HSPICE` dialect is ready for a Spectre or HSPICE backend. Without one,
longhaul evaluates the same measurement specs in Python, as the Spectre
backend does.

Only the tool a configuration actually uses is required: ngspice only when
the transient backend is ngspice, and `spectre` only when it is Spectre;
a missing one is refused by name (`"<tool> is not on the PATH"`).
`spice.osdi` must be empty under Spectre, because OSDI modules load only
through ngspice; a non-empty list is refused, naming the key.

Two optional `[spice]` lists let you fine-tune simulator settings directly
from the config (and both participate in the probe cache key, technology
revision, and LSF farm jobs):

- `spice.simulator_args = []` — extra command-line tokens passed verbatim
  to the simulator executable before the deck filename (for example
  `["+aps", "+mt=4", "+preset=cx"]` for Spectre, or `["-D", "foo=1"]` for
  ngspice). Longhaul still owns `-b` (ngspice), `-format`/`-raw`/`+log`
  (Spectre), and the deck filename.
- `spice.deck_lines = []` — extra lines inserted verbatim into every
  simulated SPICE deck right after `.tran` (before ngspice's `.control`
  run block, or after Spectre's `lhopts` block and before `.end`). Use
  this for `.option` cards, `.param` overrides, or Spectre
  `simulator lang=spectre` option blocks (if your lines leave Spectre in
  non-SPICE language mode, Longhaul switches back to `simulator lang=spice`
  before `.end`).
- `spice.deck_timeout_min = 10.0` — per-deck timeout in minutes for
  ngspice, Spectre and the drive measurement (`0` disables the timeout;
  calibration always runs every deck with no timeout). It does not enter
  the probe key. A timeout error names the key: `... timed out after X min
  (spice.deck_timeout_min; 0 = no limit)`.

```toml
[spice]
simulator = "spectre"
simulator_args = ["+aps", "+mt=2"]
deck_lines = [
  ".option reltol=1e-4 abstol=1e-12",
  "simulator lang=spectre",
  "useropts options errpreset=conservative",
  "simulator lang=spice",
]
deck_timeout_min = 10.0
```

`[rc] backend` selects where wire RC and via resistance come from:
`"magic"` (the default; Magic extraction, as in the demo config) or
`"<module>:<callable>"`, a site factory on `PYTHONPATH` that takes the
`Config` and returns an instance of a `longhaul.wire_rc.WireRCBackend`
subclass (anything else is refused, naming `rc.backend`) with:

- `rc_per_um(...)` returning per-micron resistance (ohm/um) and
  capacitances (F/um: total, to ground, and coupling) in SI units. The
  coupling is the total to both same-layer neighbors, at the edge-to-edge
  space it is given, and is never scaled. `rc_per_um` takes no
  `cap_multiplier`: that parameter was removed in 0.10.0, longhaul scales
  the plane caps itself, and a backend whose `rc_per_um` still declares a
  parameter literally named `cap_multiplier` is refused at load
  (`**kwargs` alone passes). The ground cap may be split into three
  `RCPerUm` fields: `c_below_f_per_um`, `c_above_f_per_um` and
  `c_sub_f_per_um` (under, over and substrate). Either all three are
  `None` — then no plane scale can be applied, so a route with
  `below_scale` or `above_scale` other than 1 is refused (skipped with
  that reason in sweeps and the optimizer) — or all three are set and sum
  to `c_ground_f_per_um` within 1e-6 relative; a partial or inconsistent
  split is refused with
  `wire RC backend <name>: under + over + substrate cap must equal the ground cap`;
- `via_cut_ohm(...)`, optional, defaulting to the tech LEF's per-cut
  `RESISTANCE` for the cut layer;
- a `name`, used in every refusal message;
- an `identity` string that changes whenever the backend's data does;
- `supports_over_under_planes()`: True when `rc_per_um` honours the below
  and above layers it is given; when False, routes, sweeps and the optimizer
  are kept to `FOX` below and `none` above;
- `below_layer_choices(stack, layer)` and `above_layer_choices(stack, layer)`:
  optional, returning `None` for the adjacent choices (`FOX` or the layer
  below; the layer above or `none`), or the planes this layer really has, for
  tables whose upper metals have no `FOX` stack or that tabulate non-adjacent
  planes. The tuple is put in stack order, and one naming anything but
  `FOX`/`none` or a metal on the right side of the layer is refused at load,
  naming the backend. A plane a layer does not offer is unusable on that layer
  everywhere: the Solve tab falls back to the nearest offered plane, sweeps
  and the optimizer skip that layer with the reason, and a fixed route is
  refused with the offered choices. A backend whose offered planes are not
  freely combinable also overrides `supports_plane_pair(stack, layer,
  below_layer, above_layer)`: it receives the resolved planes (`FOX` or a
  metal below; `none` or a metal above) and returns whether that pair is
  modelled (the default is True). A choice that pairs with nothing is refused
  at load; a missing pair is skipped with the reason by sweeps and the
  optimizer, and the Solve tab offers only the planes that pair;
- `supports_layer_density()`: optional, defaulting to False; True when
  `rc_per_um` models normalized metal density (`below_density`, `above_density`)
  on adjacent routing layers. When False, density controls are disabled in the
  GUI and density cannot be swept;
- `requires_tools = False` (the inherited default), because it runs no
  external tool;
- `input_files()`: optional, default `()`; `(path, config_key)` pairs the
  backend reads. They are checked at load (a missing file is refused
  naming its key), hashed raw into the technology revision and the input
  hashes, and deduplicated against the config's own files by resolved
  path, the first role winning;
- `refresh(cancel=None)`: optional, default no-op; called at every
  `begin_run` to re-identify external tools and drop stale caches when
  the backend's files or tools may have changed;
- `summary(cfg)`: optional, default `None`; a one-line description
  printed by `longhaul check` and `doctor` as
  `Wire RC: <name> — <summary>` (just the name when it returns `None`).
  The Magic backend summarises its style and magicrc path.

A site backend's own settings live in an optional `[rc.options]` table
(any TOML values), read through `Config.rc_options` (a read-only mapping,
empty when the table is absent) and recorded in the technology revision.
A backend that stores paths in `rc.options` calls `Config.resolve_path(value)`
explicitly (`~` and `$VARS` expanded, relative paths resolved against the
config file's directory), so the backend module needs no knowledge of where it
was launched from. An `[rc]` table holding only `options` still means the
`magic` backend.

`[lef] ignore_layers = [...]` drops named layers from the tech LEF before
the routing/cut order is built — for auxiliary backside, pad or bump
`TYPE ROUTING` layers that have no single inter-metal cut connecting them
to the signal stack (the `expected one cut layer between …` error hints
at this). A name that is not in the LEF, or a layer the default route
uses (`wire.layer`/`wire.below_layer`/`wire.above_layer`, resolved rules
included), is refused naming both. No layer is ever dropped automatically
by its LEF58 type.

Backends that tabulate via resistance by cut size can read the sizes from
`LayerStack.cut_size(cut)`: the smallest `LEF58_CUTCLASS` cut
`(width_um, length_um)` on the cut layer (a class without `LENGTH` is
square), else a square `(width_um, width_um)` from the layer's `WIDTH`,
else `None` — from the already-parsed tech LEF, never a re-parse. The
analytical backend models no metal planes and reports its whole ground
cap as `c_sub_f_per_um` (with `c_below_f_per_um` and `c_above_f_per_um`
0), since there is no under or over cap to scale.

The caps to the layers below and above each carry a scale.
`[wire.below_scale]` and `[wire.above_scale]` are optional `Range` tables
— `default = 1.0`, `min = 0.0`, `max = 2.0`, `step = 0.05` when a table is
absent. Each stands for switching of unknown amount on the signal routes
(not the power grid) in that layer, as an effective Miller factor on the
cap to that layer's stripes: above 1 they switch against the route, below
1 with it, and 1 is quiet. The cap to the substrate never switches and is
never scaled, and same-layer coupling is never scaled either: active side
routes simulate those neighbors. With the neighbors always extracted at
the route's space, the plane caps are a small part of the total at tight
spacing (about 5% on the demo's Metal4 at 1× spacing, 13% at 2×), so the
scales matter most on widely spaced routes. A route's `below_scale` reads 1.0 whenever its
layer below is `FOX`, and its `above_scale` reads 1.0 whenever there is
no layer above, whatever was asked for. A scale other than 1 needs the
backend's below/above/substrate split above. A config that still has
`[wire.cap_multiplier]` is refused with
`wire.cap_multiplier was removed in 0.10.0: same-layer coupling is never scaled (the side routes are real neighbor routes); [wire.below_scale] and [wire.above_scale] scale the caps to the layers below and above. Delete [wire.cap_multiplier].`

Every value a backend returns is checked before it can reach a deck:
`r_ohm_per_um` and `c_f_per_um` must be positive and finite, the ground and
coupling capacitances non-negative and finite, and every via cut resistance
positive and finite. Via resistances are checked over the LEF cut layers at
load. A cut layer with no LEF `RESISTANCE` under a backend that supplies no
`via_cut_ohm` is likewise refused at load, naming the cut layer, the LEF
file and the backend. A refusal names the backend and, for RC, the geometry
(layer, width, spacing, below and above layers).

Sweeps and optimizer runs never stop on a wire-RC error from a tool-free
backend (a site lookup, or the analytical one). Every wire geometry the plan
can reach is evaluated while it is planned, so the GUI's plan view already
shows the refusals, and the answers are kept for the run. A geometry the
backend refuses, by raising or with an unusable value, becomes a skipped
point or candidate with the reason, e.g. `wire RC: planes: KeyError: Metal4
has no table entry for 0.8 um`, and the run goes on with the rest. A run
checks any geometry its plan did not before it simulates. Magic is not
checked ahead, since each check would be an extraction; a single Solve
refuses an unusable RC when it meets it.

The `spacing_factor` input sets the requested edge-to-edge space to
each same-layer neighbor (`S = spacing_factor * min_spacing(W_victim)`, using
the wider wire's width-dependent LEF rule when the shield is the wider wire):
signal neighbors keep the victim's width, and a grounded shield is always 1x
the layer's minimum width (`route.shielded = true`; both sides are shielded).
The victim sits centered on a routing track, and each neighbor sits on the
nearest tech-LEF track on its side (pitch `P` across the layer's preferred
direction) whose space meets the rule with unequal widths:
`k * P - (W_victim + W_neighbor) / 2 >= S`; equal widths reduce to today's
`k * P - W >= S`. The actual space is the snapped track space, which may be
larger; an exact fit counts as meeting it. Extraction uses the actual snapped
space and draws each neighbor at its own width (`neighbor_width_um`);
a custom wire-RC backend receives `neighbor_width_um` and a backend that
ignores it gets the equal-width (victim-width neighbor) coupling.
Between ground taps the deck uses the shield's own series resistance.
For unequal widths a backend can supply `RCPerUm.neighbor_r_ohm_per_um`
directly. Otherwise Longhaul queries it again at the shield width.

The output `um_per_bit` ("Signal pitch", `um/bit`) is the routing width one
bit consumes: unshielded `k * P`; shielded `2 * k_shield * P` (sig | shield |
sig | shield, each shield shared by two bits), and `tracks_per_bit` ("Tracks /
bit") is the corresponding track count (`k` unshielded, `2 * k_shield`
shielded). Wider spacing/width raises `k`;
an upper layer's larger LEF pitch raises `P`; shielding doubles both. Via cuts do
not change `um_per_bit` or `tracks_per_bit`. A layer with no preferred direction, or no positive
pitch across its routes, is refused naming the layer.

Every other `[rc]` key — `magicrc`, `magic_tech`, `magic_style`, `corner`,
`tc_reference_c`, `magic_layers`, `magic_vias` and `tc1_ppm_per_k` — is
Magic's, and is needed only when Magic runs: the magic wire backend, or
GDS extraction from `[spice.lpe] gds`, which additionally needs
`rc.magicrc` and the `magic` executable on PATH. A site-backend config with
prebuilt cell views needs none of them, and a key a run does need is refused
by name when it is missing.

Farm workers run either simulator: the request's backend prefix
(`ngspice:` or `spectre:`) selects the runner on the worker, and the
response carries the worker's own simulator identity, which the submitter
compares exactly. A worker running a different simulator build — for
Spectre, one whose `spectre_DEFAULTS` or `SPECTRE_DEFAULTS` environment differs
— is refused rather than mixed in.

### Device model sections

Each `[[spice.models]]` entry names a model file and one section in it. An
entry can also carry optional `corner` and `vth` keys (each a string or a
list of strings) selecting the run corner and the cell Vth flavor it applies
to. An entry without them is a common include at every corner and Vth. For a
library that separates corner parameters from device definitions:

```toml
[[spice.models]]
path = "models.lib"
section = "Corner_SS"
corner = "SS"

[[spice.models]]
path = "models.lib"
section = "Corner_TT"
corner = "TT"

[[spice.models]]
path = "devices.lib"
section = "LVT_Devices"
vth = "lvt"

[[spice.models]]
path = "devices.lib"
section = "SVT_Devices"
vth = "svt"
```

Each deck includes, in config order, the sections for the run corner and the
Vths of the cells it instantiates (route cells plus the receiver or
restorer); a section chosen twice appears once, at its first place. Section
names are kept exactly as written, and corner and Vth matching is exact and
case-sensitive. The one substitution is the `{corner}` template, lowered as
before, so a corner-only configuration such as the demo's `mos_{corner}` is
unchanged. Every Vth in the catalog must resolve at startup; a missing
corner or Vth mapping is refused then, not at the first probe. One run keeps
one PVT.

### The stage-count search

The solver probes stage counts in rounds and stops at the first `N` whose
worst stage-end transition is within the limit. It stops at the first passing
count, not the fastest one; a longer route needs more stages, and a shorter one
needs fewer.

There is no starting estimate from Liberty tables. Every default solve — Solve,
Sweep, Optimize, the GUI and `longhaul demo` — first runs a coarse pass at the
simulator's `very_low` accuracy. The coarse pass is a W-ary search over
`[1, max_stages]`, where W is the solve's slot budget (`max(solve.probe_window,
allocated slots)`: `probe_window` is the minimum window width). Its first round
probes W counts spread geometrically across the range (including 1 and
`max_stages` when W >= 2), and each later round probes W counts spread evenly
inside the open bracket until a count passes and the count just below it fails
(or 1 passes). Once that bracket closes — or `max_stages` fails, deciding
`cannot_meet` — every still-running and queued coarse probe is cancelled, so a
slow high-N deck does not hold up the configured solve. The bracket's high end
is the configured search's starting count `start_n`. Coarse solves keep
neighbor timing, phase, and physical stagger; they use exactly two mesh
pieces per stage, retain mesh nodes at shifted repeater positions, use
ideal-wire cell views with merged MOSFETs and caps, omit decaps, and run at
the backend's `very_low` preset. They use the study's executor and reuse
cached results (`cache/seed-probes/`), including from `gui --cache-from`.
A backend that cannot run `very_low` runs the same W-ary search at configured
accuracy first with one INFO log line naming why.

A very tight limit is checked before any of that. When the limit is below ten
times the cell's own `ln 9 · R_drive · C_in`, one stage with `length_um /
max_stages` of wire is simulated: the fastest stage any count can have. If it
already takes more than twice the limit, the result is `cannot_meet` at once,
with a warning naming that stage's transition. Nothing else is simulated, so
there is no best count.

A solve reports what it is doing while it runs (the CLI on stderr, the GUI in
its status bar): the counts being simulated and each one's worst transition,
with the coarse pass's lines marked `coarse search:`.

While no probed count is feasible, the infeasible counts are holes rather than
bounds: the coarse pass refines the largest gaps (W counts per round) until a
feasible count appears or every gap is at most 4 counts. If still no count is
feasible, it verifies `max_stages` and the coarse count with the smallest
partial worst transition (or `max_stages` alone) at configured accuracy. If the
coarse pass found feasible counts but none passing, it verifies the feasible
count with the smallest worst transition and `max_stages`. Both verified counts
failing decides `cannot_meet`; a verified count that is feasible (the
all-infeasible case) or passes (the feasible-but-none-passing case) falls back
to the full configured search. The solve record carries
`fast_seed.decision` (`coarse_start`, `coarse_cannot_meet`, `below_one_stage`,
or `configured_search`) and the verified counts (`fast_seed.verified_counts`).

The coarse pass also hands the configured solver the worst stage transition
it measured at every N it probed (`fast_seed.tran_worst_s`). A configured
probe at N uses that N's value, or the nearest coarse N's value (ties to the
larger N), to size its automatic transient step and automatic wire mesh;
saved solve records keep the mapping so the GUI can rebuild the same decks.
`longhaul calibrate` measures the coarse deck's worst transition explicitly
at each case's N (reusing the solve's coarse measurement when it already
probed that N), so its reference and candidate decks use the measured auto
rules rather than the estimate fallback. Simulations outside a solve that
have no coarse measurement (the doctor sample and the accurate solve's extra
current-N re-simulation) use the documented fallbacks: the estimate step rule
with its 1-10 ps clamps and 8 mesh pieces per stage.

The configured solver starts at the coarse bracket's high end and uses the
configured cells, accuracy, wire mesh and decaps. Its first round probes the
small window `{hi-1, hi}`, plus `hi+1` and the restorer probe at `hi` for an
odd inverting estimate, all in one slot-bounded round; extra slots widen the
window to `[hi-2, hi+2]`, submitted in outward priority order (`hi`, `hi+1`,
`hi-1`, `hi+2`, ...). The moment a pass at `hi` and a failure at `hi-1` (or a
pass at 1) is known, every other probe still running or queued is cancelled
and the result is reported; a stage-count `cannot_meet` is likewise decided as
soon as `max_stages` fails. A first configured window that misses (every count
fails, or every count passes with `hi-1 > 1`) extends in the failing direction
with all W slots, spreading W counts evenly inside an open bracket or over the
plausible range so one round closes it when W covers the gap. `solve.probe_window`
stays the minimum window width; the actual width follows the slots the solve
was given. The optimizer and sweep hand down only their shared slot allocation
(`batch = max(1, slots // candidates or points in flight)`), and every solve
caps concurrent probes at its allocation, so no surface oversubscribes the
local or farm cap.

That rests on the worst transition never rising as `N` rises. The solve record
carries the configured search's starting count as `start_n` (the coarse
bracket's high end, the smallest verified count after a coarse cannot-meet, or
1 when no coarse pass started the configured search).

`solve.max_stages` caps the search; when nothing passes, the result is
`cannot_meet` with the best `N` found (none when the limit was below one stage).
[Transient backend accuracy guide](docs/transient-backend-guide.md)

### Cell variation

When the Liberty library carries LVF early/late sigma tables
(`ocv_sigma_cell_rise`, `ocv_sigma_cell_fall`), each simulated stage is looked
up at the operating point it actually ran at: the previous stage's measured
transition (the limit, or the pre-driver output's measured 20-80% transition
when no limit is set, for stage 1), and the stage's load. The
load is the wire segment's extracted capacitance (raw ground plus
coupling, before any plane scale) plus the next cell's input
capacitance; the plane scales model switching on the signal routes
above and below and are not part of what the cell's tables describe. The restorer
stage is included, and the edge at each stage follows the cell's polarity
(a buffer keeps its edge, an inverter alternates).

The 1σ spread of the whole route, A to B, is the root sum of squares of the
per-stage sigmas. The reported five numbers describe the **late-critical
edge** (the one with the largest late variation delay):

- base delay — that edge's nominal measured delay;
- early variation delay — base − N·σ_early;
- late variation delay — base + N·σ_late;
- early sigma — the edge's RSS σ_early;
- late sigma — the edge's RSS σ_late.

The arrival window is late − early = N·(σ_early + σ_late). The JSON also names
the critical edge and carries each edge's base, sigmas and bounds; the existing
`delay_worst_s` remains the larger nominal edge even when the late-critical edge
is the other one. `[variation] sigma` sets the default N (default 3; `0`
reports zero sigma unless overridden); the Solve, Sweep and Optimize tabs each
have their own control, so N can be tinkered per run. It is never an optimizer
search knob. The LVF tables are read whenever the library has them unless
`ocv_sigma` is listed in `[liberty] skip_kinds`; with an explicit skip, any
positive N sigma is an error rather than silent zeros. With `N = 0`, or a
library without LVF data, the bounds collapse onto the base delay and the
window is zero. Per-edge values and the per-stage sigma arrays are in the JSON.

The synthetic development library at
`src/longhaul/demo/ihp-sg13cmos5l/liberty-variation/` adds 2 % early and 3 %
late sigma tables at every NLDM point, so the whole path can be exercised
offline; it is illustrative data, not silicon data. Use
`src/longhaul/demo/demo-variation.toml` to solve against it. Transition
variation and the moments-based (skewness/kurtosis/mean-shift) LVF groups are
not modelled.

### Polarity

An inverting cell flips the edge once per stage, so an odd stage count arrives
inverted at point B. When the smallest passing `N` is odd, `[polarity] policy`
chooses a fix:

- `auto` evaluates both fixes and keeps the lower late variation delay (at the active
  N-sigma; equal to nominal delay when `N = 0` or the library has no LVF data);
- `even` uses the smallest passing even count above the odd one;
- `restorer` places a restorer cell at point B (it replaces the end load and
  drives `restore_fanout` copies of itself).

The restorer's own output transition must also meet the limit; when it does
not, that fix is discarded and a warning naming `[polarity]` is reported. The
restorer probe is an extra probe at the odd `N` and never drives the `N`
search. When no fix is available the result stays `met` with
`polarity_fix = "none"` and a warning.

### One netlist source per cell

Every cell's netlist comes from the first source that has it, in this order:
the `[spice.lpe] prebuilt` directories (one `<cell>.spice` per cell), then
the `[spice.lpe] prebuilt_libraries` multi-cell files, then runtime Magic
extraction from `[spice.lpe] gds`. Extracted netlists have their `.subckt`
ports reordered to the schematic order and are cached under `lpe/`.
`[spice] netlists` only supplies the catalog's cells and their port order;
decks never include it. The old `[spice] netlist_source` key was removed in
0.4.0 and is refused.

A prebuilt library is one DSPF or SPICE file holding many `.subckt`
definitions. Longhaul splits a per-cell view from it: the library's top-level
`.include`/`.inc`, `.lib <file> <section>`, `.param`, `.global` and `.model`
cards (file paths made absolute against the library), the cell (header joined
onto one line, reordered to the catalog's port order when needed), and every
helper subcircuit from the same library the cell instantiates, directly or
transitively. `X` instances of subcircuits the library does not define, such
as PDK device subcircuits, pass through untouched. Names match
case-insensitively, and port names match the same way: a reordered header
keeps the netlist's own spelling of each port, while a catalog port spelled
two ways in one header is refused as ambiguous. A closing `.end` ends the
library, and `;` or `$` starts an inline comment only at the start of a line
or after whitespace, so an
extracted node such as `n$1` keeps its name. Other top-level cards (`.option`, `.temp`, analysis
cards, a `.lib <name>` section header), top-level elements, nested
`.subckt`s and a `.subckt` without `.ends` are refused, as are a missing
cell, a needed cell or helper defined twice, a cell defined in two
libraries, and a missing catalog port:

```toml
[spice.lpe]
prebuilt_libraries = ["cells.dspf"]
```

Views are cached under `lpe_views/`, keyed by their content, and re-split
whenever a library or anything it includes changes: libraries and their
includes are part of the technology revision.

`[spice.lpe.reduce] algorithm` then reduces each extracted netlist before the
deck includes it:

- `none` uses the extraction untouched and never needs the binary;
- `ticer` (`tau`, `max_fill`) and `merge` (`r_threshold`) are the classical
  reductions. On a standard cell neither changes the netlist at the shipped
  settings: every node of a cell extraction is a port or a device terminal,
  which TICER keeps, and merge is off at `r_threshold = 0`;
- `lump` fits compact RC networks between cell pins and device terminals.
- `ideal-cell` (the shipped default) shorts extracted cell wiring, combines
  linear series and parallel capacitances, and merges compatible MOSFETs into
  instances with `m`, including MOSFET subcircuit wrappers. On the extracted
  IHP `sg13cmos5l_inv_16` and `sg13cmos5l_buf_16` it leaves zero resistors and
  two and four MOSFET instances, respectively.

The [netlist sensitivity study](docs/superpowers/reports/2026-12-05-netlist-sensitivity.md)
measured the ideal-wire reduction within about 1.5% of the unreduced
extraction on delay, with the same stage count and about 1.8× speedup.

### Auxiliary rail pins

A cell can carry extra well-tap or body pins beside its input, output and
primary power and ground pins. `[cells.rail_pins]` maps each such pin name
to the primary rail it ties to:

```toml
[cells.rail_pins]
VNW = "power"
VPW = "ground"
```

A mapped pin connects to the cell's own primary rail node, after
`supply.pin_ohms`, wherever the cell is instantiated: the repeaters, the end
load, the restorer and its fanout. Only `"power"` and `"ground"` exist; there
is no bias rail and no separate supply, and a pin the table does not map is
refused rather than guessed. The primary power and ground pins stay out of
the table: mapping every LEF power (or ground) pin leaves no primary rail
and is refused. Pin names match exactly (case-sensitive), as the catalog
already matches Liberty, LEF and `.subckt` names.

Leaving the table out changes nothing. Adding it changes only the decks of
cells that have mapped ports, so only those probes re-simulate.

### Energy

The cycle deck carries ideal supplies with 0 V sense sources: a **route**
rail for the drive cell and repeaters (and the restorer), a **load** rail
for the end-load cell (or the restorer's fanout), and a neighbor rail for
the side-route repeaters. Route energy integrates the route rail only, so
the load cell's own supply is never counted:

```
E_rise = VDD * q_rise
E_fall = VDD * q_fall
```

`q_rise` and `q_fall` are the charges the route rail delivers over the
rise and fall half-cycle windows of the measured cycle; leakage during
those windows is included. `i_init` is the mean route-rail current over
the quiet window before the first cycle, recorded as both edges' initial
current. `ideal_ratio` compares the cycle energy to `c_sw · VDD²`,
where `c_sw` is the switched capacitance: the total wire capacitance plus the
driven cell input capacitances,
`c_total + (n_stages - 1) * cell.input_cap_f + end_input_cap`. On this hardware a 1–10 mm
route measures about 1.03–1.2× ideal and a very short one 3–4×, because the
driver cell's own switching charge dominates when the wire is negligible.

### IR drop

Each route cell — the drive cell, every repeater, and the polarity restorer —
reports its own supply collapse while it switches: the self-drop through
`supply.pin_ohms`, on both the power pin and the ground pin. For a cell whose
local power and ground nodes sit behind those resistors, the deck averages
`V(vp)` and `V(vg)` over a window that opens when the cell's input crosses
`window_start_pct` of VDD and closes when its own output crosses
`window_end_pct`; `drop = VDD − (avg V(vp) − avg V(vg))`. The defaults are 10 %
and 75 %, from pg-grid-netlist-gen, set in `[measure.ir_drop]`; a falling edge
mirrors both percentages. This is not a grid analysis: no shared rail, no
neighbouring current, no decap. With `supply.pin_ohms = 0` there is no resistor
and the drop is exactly 0.

The results panel, the CLI summary and `--json` report the worst value with its
stage and output edge; the IR row's tooltip lists every stage
(`stage 3: rise 3.10 %, fall 3.42 %`), and `stage_ir_out_rise_v` /
`stage_ir_out_fall_v` carry the per-stage volts. A backend measures these
natively when it declares a `meas_dialect` (ngspice does); one without a
dialect, such as Spectre today, has longhaul evaluate the same specs in Python
from the saved waveforms.

### Supply voltage (`vdd_boost_pct`)

The applied supply is the Liberty library voltage raised by a percentage of
itself:

```
applied = liberty_voltage * (1 + vdd_boost_pct / 100)
```

`vdd_boost_pct` is a route setting, everywhere the other supply settings
live: the Solve tab and `longhaul solve --set vdd_boost_pct=6` (or a Solve
file), a Sweep axis or a Sweep file's `fixed` table, and an Optimize
`[lock]` entry (it is part of the problem statement there, never a search
knob). Its slider range is `[supply.vdd_boost_pct]` in the config
(default 0, from −10 % to +20 %; a negative value is a droop below the
library voltage). The default, 0, reproduces the library-voltage decks
exactly.

All three deck rails follow the applied supply — the route rail, the load
rail and the neighbor rail — as do the input stimulus, the neighbor square
waves, the nodeset levels and every percentage threshold (crossings, slew
band, delay target, IR windows): slow-corner Liberty is characterized with an
ideal supply at the library voltage (representing the post-IR-drop signoff
rail), so boosting the source before `supply_pin_ohms` compensates for the
series IR drop, every cell shares the same supply-pin drop, and the
aligned-neighbor copies need the neighbor rail to track the victim's. Energy
(`VDD * q`) and the IR drops are likewise reckoned at the applied supply.

The Liberty pin capacitances and (unless `ocv_sigma` is explicitly skipped)
LVF sigma tables are read directly at the library voltage — no voltage
extrapolation is performed, because the cell's local rail after IR drop is
intended to sit near the library voltage. Liberty timing tables (`cell_delay`,
`transition`) are never read. Cell drive resistance is measured once per cell
on the study's executor — the local simulation slot pool, or the LSF farm /
pilots when `[execution.lsf]` is enabled — by one tiny deck in the configured
simulator (ngspice or Spectre): a pre-driver copy drives two copies of the cell
loaded with `C1 = 4*Cin` and `C2 = 16*Cin`, the 50%-50% rise and fall delays
give `(d2 - d1) / (C2 - C1)`, and the larger edge's slope is the drive
resistance. The job counts against the slot budget and shows in the active
simulation count like any other simulation. The deck uses the same models,
corner, temperature and rails as probes; the result is cached at
`cache/drive/<key>.json` (canonicalised and readable through `--cache-from`,
keyed on the transient backend identity) and feeds the auto transient-step
estimate and the Elmore figure. A drive cache hit launches no job. The drive
deck's pre-driver uses `solve.stimulus_ramp_ns`, independent of the route's
`max_tran_ns`.

Two supply outputs report the result: `vdd_v` ("Supply VDD") is the applied
supply behind the series resistance, and `cell_vdd_min_v` ("Minimum dynamic
VDD-VSS") subtracts the worst measured self-drop from it — the lowest
supply any cell pin actually saw. With `supply_pin_ohms = 0` the two are
the same number.

### What each deck measures

Besides `delay` (the input threshold crossing to the last node's delay-target
level), each deck measures the transition `tr_k` at every stage end and the
per-stage delay `d_k`: `d_1` runs from the input to stage end 1, and `d_k` from
stage end `k-1` to stage end `k`, each read at the `delay_target_swing_pct`
level for its own arrival edge. They are not derated, and `sum(d_k) = delay` up
to ngspice's six printed digits. A restorer end adds `tr` and `d` for its
output. `result.json` and `probes.jsonl` carry the per-stage delays as
`stage_delay_rise_s` and `stage_delay_fall_s`.

### End-of-line waveform

The single cycle deck writes the full end-of-line waveform (`wrdata` with the
input, the delay target, and the neighbor/outer-route source and far-end
signals — 8 signals in all), and a probe keeps the first and last sample of at
most 2000 rows, writing `cycle_wave.dat` and deleting `cycle_wave_full.dat`. A
published probe directory holds `cycle.sp`, `cycle.log`, the decimated
`cycle_wave.dat`, `result.json`, and `key.json`; it never holds a
`*_wave_full.dat`. A missing or unparsable waveform leaves the decimated file
absent; it does not fail the probe, and the GUI's waveform tab says "no
waveform recorded".

### Transient step and wire mesh

`[solve] tran_step` is either `"auto"` or a fixed step in ps. `"auto"` uses
the coarse pass's worst measured stage transition `t_worst` at this N (or at
the nearest coarse N, ties to the larger N), capped by the stage-1 input's
transition between the slew thresholds `t_in`:
`step = min(t_worst, t_in) / solve.tran_step_divisor` ps. There is no floor.
With a transition limit, `t_in = max_tran_ns * slew_derate` ns — the time the
ideal ramp feeding the pre-driver takes across the slew thresholds. Without a
limit, the deck's transition estimate for `t_in` is `solve.stimulus_ramp_ns`. The cap keeps the maximum step fine enough to
resolve the forced input edge; a slow deck whose `t_worst` exceeds `t_in`
would otherwise step coarser than the input ramp and can abort the transient
(`Timestep too small`) instead of reporting infeasible.
`solve.tran_step_divisor` defaults to `20` and must be finite and above 1.
`solve.tran_step_scale` multiplies both automatic rules; only the convergence
tests change it. When no coarse measurement exists, the fallback is
`clamp(fastest_stage_estimate / divisor, 1 ps, 10 ps)`. A fixed number is
used unchanged. The step reaches the probe key through the deck text.

Both `solve.tran_step_divisor` and `path.mesh_rc_fraction` accept either a
scalar for all layers or a per-layer table by stack layer name, resolved by
`route.layer` (unknown layer names are refused at load by `check`):

```toml
[solve.tran_step_divisor]
default = 20
Metal1 = 40

[path.mesh_rc_fraction]
default = 0.01
TopMetal1 = 0.02
```

`path.mesh` is either `"auto"` or an explicit maximum piece length in um
(see [The deck](#the-deck)). Its automatic formula uses the route layer's
`path.mesh_rc_fraction`, the coarse transition at N, and the victim's total
per-um capacitance as the deck header prints it. Neighbour and outer routes
share the victim's mesh breakpoints, and the resulting piece count and
maximum piece length reach the probe key through the deck text.

## Commands

All commands accept `--config` (required except `demo`, which defaults to the
packaged config, and `gui`, where it is optional with `--resume` when the saved
snapshot carries `config_path`), and `--root PATH` for the workspace umbrella
(default `$LONGHAUL_ROOT`, else `<launch-dir>/longhaul`). The shipped config is
`configs/sg13cmos5l_slow.toml`. The
[Config authoring guide](docs/config-guide.md) is the complete `config.toml` and
PDK bring-up reference.

### Config paths

See the [Config authoring guide](docs/config-guide.md) for the complete
`config.toml` and PDK bring-up reference (including Liberty naming rules,
cell/rail mappings, backend interfaces, and starter templates).

Every path a config names — Liberty search paths, LEF files, SPICE netlists,
OSDI files, model libraries, the Magic tech file and `.magicrc`, the LPE GDS
and the reducer binary — is normalized when the config is loaded:

- `~` and `$VARS` are expanded;
- a **relative** path resolves against the directory of the config file itself,
  never against the directory the command was started from;
- the result is absolute, so a run started from anywhere reads the same files.

An error about a missing file still names the config key that asked for it
(`spice.osdi`, `rc.magicrc`, `spice.lpe.gds`, …).

**Migrating a config written against the launch directory.** Before this rule,
a relative path was resolved against the current working directory, so a config
that was run from the project root had to be launched from there. To migrate
one, either make the path absolute or rewrite it relative to the config file:

```toml
# ran from the project root before; now resolves against configs/ wherever you start
[lef]
files = ["../pdk/lef/sg13cmos5l_tech.lef"]   # was "pdk/lef/sg13cmos5l_tech.lef"
```

Paths may contain spaces. They are quoted for the language that receives them:
ngspice quotes `.include`, and `.lib`, `pre_osdi` and Magic's own argument
parsing — which split on whitespace and keep quote characters — are reached
through a space-free alias directory of symlinks under the run's assets tree,
`<run>/assets/<sha256(dir)[:16]>` (falling back to a private per-process temp
directory only when the umbrella path itself contains unsafe characters). The
deck text therefore embeds the current run's alias path, but `dealias_text`
canonicalizes those aliases back to source paths when computing the probe key,
so keys stay stable across runs. A relative include that leaves an asset's own
directory cannot resolve through such an alias.

### Config validation

See the [Config authoring guide](docs/config-guide.md) for the complete schema
and verification workflow. A config is validated as a whole before anything
runs: a key that must be a
table has to be a table (`spice = 3` is refused naming `spice`), a value has to
have its declared type, and every number that a solve divides by, counts with
or measures against is range-checked and named in the error
(`solve.max_stages`, `path.mesh`, `path.mesh_rc_fraction`,
`solve.tran_step_divisor`, `path.default_length_um`,
`cells.default_drive`, `wire.via_cuts.default`,
`side_routes.shield_tap_um`, `rc.tc_reference_c`,
`measure.delay_target_swing_pct`, `solve.stimulus_ramp_ns`,
`solve.max_tran_range_ns`). Per-layer setting names are checked against the
loaded stack and an unknown name names the key and suggests `check`. A config
still holding
`[experimental] pull_ohms` is refused with
`experimental.pull_ohms was removed in 0.10.0: side routes are always simulated; delete [experimental]`.
The delay swing target
must be finite and strictly between 0 and 100. `[variation] sigma` must be
finite and at least 0 (`0` disables variation).

Command-line overrides are checked the same way, before any tool runs or
candidate is scheduled (a fresh run directory and log are created by `main` at
invocation time): `--max-tran-ns` must be finite and above 0, and `--jobs`
and `--max-points` must be integers of at least 1.

A tool that cannot be started, exits non-zero or does not answer `--version` in
time is a typed startup error naming the executable, the exit status or the
timeout, and a bounded excerpt of its own stderr. A deck that exits non-zero
carries the same excerpt beside its log path.

| Command | What it does |
|---|---|
| `longhaul init [PATH]` | Write a commented starter `config.toml` template without creating a run directory (default: `config.toml`; `-` prints to stdout). `--template NAME` chooses `ngspice` (Magic RC, default) or `spectre` (custom `[rc] backend`); `--force` overwrites an existing file. |
| `longhaul demo` | Solve the packaged demo route; needs no PDK install. Flags: `--config PATH` (defaults to the packaged demo), `--root PATH`, `--gui`, `--set KEY=VALUE` (repeatable), `--max-tran-ns T`, `--json`. |
| `longhaul check` | Validate the config, tools, PDK and catalog, and plan any `--opt`/`--sweep` study file passed alongside `--config` (reporting its domain and layer/plane conflicts). `--update` adds tracked missing optional options at their defaults, deletes obsolete keys, and in any `--solve`/`--sweep`/`--opt` study file rewrites an old `[sides]` left/right table and drops no-longer-used keys (`optimize.budget_sims`, `optimize.tol`/`restarts`, `search.tol`/`restarts`) with their comment blocks. It is the only command that writes the config; every rewrite keeps a new backup (`.bak`, then `.bak.1`, `.bak.2`, ... first free) and never overwrites an existing one. Without `--update` it reports the changes and writes nothing. |
| `longhaul doctor` | Diagnose a config: missing paths, full load, local sample probe, staged-input check, and (when enabled) the same probe on the farm. |
| `longhaul solve` | Find the repeater count and the delay for one route. |
| `longhaul calibrate` | Find the coarsest per-layer `solve.tran_step_divisor` and `path.mesh_rc_fraction` within a tolerance of a fine reference; writes `calibration.md`/`calibration.json` in the run directory and prints a paste-ready TOML snippet (never edits the config). |
| `longhaul sweep` | Solve a grid of routes and plot the outputs. |
| `longhaul optimize` | Search designs by simulation: layer, width, spacing, shielding, driver, N (and limit); restarts until the domain is exhausted or `--max-minutes` elapses. |
| `longhaul gui` | Open the PyQt6 interface. `--theme NAME` (`longhaul` or `racing`) overrides `[gui] theme` for this session (default: config, else `longhaul`). `--resume RUN_DIR` makes `--config` optional when the snapshot carries `config_path`; it rejects `--root`/`--solve`/`--sweep`/`--opt` together with `--resume`. `--resume-last` resumes the newest saved GUI session under the workspace's runs directory. `--cache-from PATTERN [PATTERN ...]` (glob, quote it; repeatable) attaches earlier runs' probe caches read-only. |
| `longhaul help [TOPIC]` | Topic help: `logs`, `results`, `config`, `studies`, `calibration`, `agents`. No topic lists them. Each subcommand's `--help` epilog states its stdout/stderr contract, exit codes and log location. |
| `longhaul install-skills [PATH]` | Install the bundled `longhaul-debugging` agent skill (`SKILL.md`) into `PATH/.agents/skills/` and `PATH/.claude/skills/` (default: current directory; `--global` for the home directory). `--list` previews the bundled skills and `--dry-run` prints what would be written, both without writing; a modified existing copy is refused unless `--force`. |

Agents (and humans diagnosing runs) should start from `longhaul help logs` —
the run log is always recorded at VERBOSE level, so grep `WARNING` then
`INFO` rather than reading it whole — and `longhaul install-skills` installs
the skill that sequences that diagnosis (ask the user first).

`longhaul demo` reads the config and PDK subset inside the installed package
(Liberty, LEF, Magic tech files, ngspice models, OSDI and full-accuracy
extracted cell netlists), reduces the netlists with ideal cell wiring at runtime and
solves. It needs ngspice and Magic but no PDK checkout; `longhaul demo --gui`
opens the GUI on the same config (`--set`, `--max-tran-ns` and `--json` are
accepted by the demo parser and consumed only in non-GUI mode).

### Config updates

Runs never write the config. The updater tracks an explicit registry of 20
optional keys (`config_update.OPTIONS`): `liberty.skip_kinds`,
`liberty.index_dir`, `liberty.workers`, `execution.abort_on_failure`,
`measure.ir_drop.window_start_pct`, `measure.ir_drop.window_end_pct`,
`path.mesh`, `path.mesh_rc_fraction`, `rc.backend`, `solve.max_tran_range_ns`,
`cells.boundary_regex`, `solve.predriver`,
`solve.probe_window`, `solve.stimulus_ramp_ns`, `solve.tran_step_divisor`,
`solve.tran_step_scale`, `spice.simulator`, `spice.simulator_args`,
`spice.deck_lines` and `spice.deck_timeout_min`. New per-layer keys are written in scalar form. When a
main config file lacks one of those, it takes its
default for the run, and the CLI prints `<file> was not updated. This run uses
the default value for each missing option:` with the list, followed by the
command that adds them; the GUI shows the same notice in its status bar. Only
the main config file (`--config`, or the GUI's config) is concerned; sweep,
optimize and solve files are not. Other optional tables/keys — for example
`supply.vdd_boost_pct`, `side_routes.shield_tap_um`, `lef.ignore_layers`,
`rc.options`, `cells.rail_pins`, `spice.lpe.gds`/`prebuilt`/`prebuilt_libraries`
and `variation.sigma` — silently take their parser defaults and are neither
reported nor added by the updater.

`longhaul check --config <file> --update` is the only command that writes the
config: it adds each missing tracked key at its default — so loading the file
afterwards behaves exactly as it would have before — keeping a backup of the
old text beside it without overwriting an existing file: `<name>.bak`, or
`<name>.bak.1`, `.bak.2`, ... (the first free name; for example
`myconfig.toml.bak`). Every message names the backup actually written, e.g.
`updated <file>: added N new option(s) at their defaults (backup <name>.bak)`.
Every other byte of the file — comments, order, spacing — is kept, and an added
key sits at the end of its table with its comment above it.

An inserted value is active and pinned: a later longhaul that changes a
default leaves the value in this file alone; delete the line to follow the new
default. Keys inside optional feature tables (`[execution.lsf]`,
`[spice.lpe*]`, `[side_routes]`, `[variation]`) are never added, and neither
are required keys or the other untracked optional keys listed above.

`longhaul check` without `--update` reports the missing tracked options and
any removed keys still in the file as no longer used, and never writes.
`--update` also deletes those lines and their comment block; the retired
`path.pi_per_span` is migrated to `path.mesh = "auto"` (or dropped when
`path.mesh` is already present). Study files get the same cleanup:
`check --update --solve/--sweep/--opt FILE` rewrites an old `[sides]`
left/right table and deletes no-longer-used study keys (`optimize.budget_sims`,
`optimize.tol`, `optimize.restarts`, `search.tol`, `search.restarts`) with
their directly-above comments, printing `dropped no-longer-used option(s):
...` and naming the first free backup actually written. A config that
fails validation is never updated: `check --update` shows the existing error
instead. Whenever a command stops on a bad config it prints the error followed
by:

```
run: longhaul check --config <path>   (lists every problem and the options this config lacks)
run: longhaul check --config <path> --update   (adds the missing options at their defaults; needs a config that otherwise validates)
```

and the GUI shows the same two commands in its load-error message. Neither
suggests them for a file that is missing, unreadable or not TOML.

### Abort on the first failure

By default a sweep or an optimizer run carries on past a failure and reports
it with the rest. To stop at the first one instead:

```toml
[execution]
abort_on_failure = true
```

A failure is any simulation that fails, even one the stage search could have
worked around, and any point or candidate whose solve fails. In a sweep, a
point the wire-RC backend refuses when the run starts is one too, and the run
stops before simulating anything. Not failures: a route that cannot meet the
limit, an infeasible design, the points the sweep preview already lists as
skipped, and the candidates the optimizer skips for breaking a rule.

On the first failure the run cancels the work still in flight, farm jobs
included, and keeps the results so far: the sweep's CSV and plots, or the
optimizer's rows and best design. It names the point or candidate that failed
and its error, and the CLI exits 1. The setting is read when each run starts,
so reloading the config in the GUI applies it to the next run.

### Diagnosing a config

```sh
uv run longhaul doctor --config X [--local]
```

`longhaul doctor` prints four sections: **config**, **local simulation**,
**staged inputs**, and **farm**. It does not show the rich terminal load
progress bar (`doctor` calls `load_tech` without passing one).

- **config** names every parsed `Path` the config references that does not
  exist (in one pass, where `check` stops at the first load error), then runs
  the full load and reports the PVT, catalog (and warnings), simulator and
  Magic identities, `Wire RC` summary, simulator args/deck lines, a writable
  cache directory, and the Liberty pool sizing and active `skip_kinds`.
- **local simulation** runs one sample probe — the default route truncated to
  at most 1 mm, one stage — and prints its rise and fall delay and worst
  transition; it never reads or writes the probe cache, so a second doctor run
  simulates again. (Its first probe may write a measured `cache/drive/` entry.)
- **staged inputs** checks that every relative companion file named by a staged
  deck resolves beside its staged copy (the same staging the farm uses), and
  reports any unresolved companion as a `FAIL`.
- **farm**, when `[execution.lsf]` is enabled, checks `bsub`/`bjobs`/`bkill` on
  the PATH, that the run's farm directory
  (`<root>/runs/<run-id>/farm`) is writable (with a warning when its
  filesystem looks local, which execution hosts usually cannot see — the run
  root itself may still be local disk for TCP pilots, whose bootstrap is
  inline; the scheduler log then lands on the execution host, and only outside
  collateral plus the fallback/one-job paths need sharing), and that
  every configured `env` name is set here, then runs the same sample probe on
  the farm and prints its job id, execution host, queue wait and run time
  beside the local values: `match` when every value is within 0.1% of local,
  otherwise a warning with the differences. With pilots on (`pilot_idle_min >
  0`) the sample is a 1-pilot pool: doctor reports the bsub `-ptl` support and
  whether `pilot_pending_limit_min` is applied, the pilot TCP connect result,
  round-trip latency, any file-queue fallback reason, unreadable collateral
  paths on the execution host (FAIL, naming the path), and a pilot job that
  exits before connecting (FAIL with its job id, exit status or reason, and
  scheduler log path, the same message the pool gives). It also reports the
  scheduler calls
  made during the sample and prints the exact `bsub`
  line a probe job would use, says whether inputs are staged into each job or
  read in place (`stage_inputs = false`, one-job path only), reports how long
  the response took to become visible after the scheduler said DONE (a warning,
  with a hint to raise `grace_s`, when that lag passes half the grace period),
  and finally proves `bkill`
  works by submitting a sleeping job of its own and killing it. While a farm
  job waits in the queue the doctor also explains why it is pending (at most
  one explanation per 10 s), and a job that never starts fails naming that
  reason. A failed farm job reports the kept job directory and the scheduler
  log tail instead of a traceback.

Finding lines are `ok`, `warn` or `FAIL` (each `FAIL` with a one-line hint);
section headers, `bsub command:`, sample-route and progress lines are plain
text. The exit status is 0 with no `FAIL`, 1 with any `FAIL` and 130 on
Ctrl-C. `--local` skips the farm section (the `farm` section prints
`skipped (--local)`); otherwise without an enabled `[execution.lsf]` the farm
section is one `not configured` line and the exit status is decided by the
other sections.

### `longhaul solve`

```sh
uv run longhaul solve --config X [--solve FILE] [--set KEY=VALUE ...] [--max-tran-ns T] [--json] [--accurate]
```

`--set` overrides any scalar `RouteInputs` field except `sides` (the neighbor
settings come from a solve file or config defaults): `vth`, `family`, `drive`,
`length_um`, `layer`, `below_layer`, `above_layer`, `below_density`,
`above_density`, `below_scale`, `above_scale`, `width_factor`,
`spacing_factor`, `via_cuts`, `supply_pin_ohms`, `vdd_boost_pct`, `predriver`,
`shielded`.
Values are read with the same typed parsers the GUI uses, so a non-finite number
is refused here too. When you omit `via_cuts`, Solve can raise the configured
default to the smallest available count allowed for the wire width. The result
reports the count used. An explicit override below the minimum is rejected.
`--json` prints the result object: flat output-registry keys alongside nested
objects such as `route`, `probe`, `settings`, `facts`, `geometry`, `variation`,
`probe_keys`, and `failed`; the human summary and log line then go to stderr, so
`json.loads(stdout)` always works. Exit code 0 for `met` or `cannot_meet`, 1
for a failed simulation (or a `ConfigError`), 2 for a bad input / `RouteError` /
`PlanError` / `OSError` / argparse error, 130 on Ctrl-C/cancellation. A first
Ctrl-C cancels and prints `cancelling (Ctrl-C again to quit now)`; a second
exits at once with 130 (in-flight work killed; finished rows kept).

`--accurate` checks what the fast settings cost. It solves the route as
configured, then again with unreduced cell netlists (`[spice.lpe.reduce]
algorithm = "none"` on the same extractions) and at least 10 mesh pieces per
stage, everything else unchanged. When the two stage counts differ, the
configured N is also simulated with the accurate settings. All three
measurements use the selected executor, including LSF when enabled. The
extra column retains the configured end arrangement and uses the unreduced
driver resistance for its Elmore estimate. It prints a settings
line and one table of every metric: a column per result, then a `Δ abs`
(accurate − current, in the row's unit) and `Δ rel` (% of current) pair per
comparison; `*` marks a change over 1%. With `--json`, stdout carries the three
results, the settings and every row with its `delta_abs` (SI) and
`delta_rel_pct`; the table goes to stderr. The exit code follows the accurate
solve's status. Unreduced decks are much heavier than reduced ones, so expect a
longer run and more memory per simulation.

### Solve file

`--solve FILE` starts the route from a Solve file instead of the config
defaults; `--set` and `--max-tran-ns` then override it. The GUI's Solve tab
saves and loads the same file, and `longhaul gui --solve FILE` loads it at
startup. A Solve file holds any subset of the route fields, `max_tran_ns` and
`sigma` under `[solve]`, plus the neighbor settings under `[sides]` (see
[Sweeps](#sweeps) for the table's keys):

```toml
[solve]
length_um = 5000.0
vth = "std"
family = "buf"
drive = 4
layer = "Metal4"
below_layer = "Metal3"
above_layer = "TopMetal1"
below_density = 0.3
above_density = 0.3
width_factor = 1.0
spacing_factor = 1.0
below_scale = 1.0
above_scale = 1.0
via_cuts = 1
supply_pin_ohms = 50.0
vdd_boost_pct = 0.0
predriver = "sg13cmos5l_buf_4"
max_tran_ns = 0.5
sigma = 3.0

[sides]
period_ns = 20.0
timing = "launched"
mode = "opposite"
phase_deg = 0.0
stagger = 0.0
```

Fields the file omits keep the config defaults. `shielded = true` in `[solve]`
puts minimum-width grounded shields on both sides. Neighbor settings cannot be
set with `--set`; they come from a solve, sweep or optimize file.
Overriding a shielded Solve file with `--set shielded=false` activates
the file's `[sides]` settings, including phase and stagger. A
`cap_multiplier` key is refused here as it is in Sweep and Optimize files:
it was removed in 0.10.0 because coupling is never scaled — use
`below_scale` and `above_scale` for the layers below and above. An
`active` key in `[sides]` is likewise refused, true or false, as removed
in 0.10.0 — side routes are always simulated; delete the key. Old
`[sides] left/right` tables migrate when both sides are identical (one
symmetric setting, loaded with one warning; `check --update` rewrites the old
form and drops no-longer-used study keys); both `mode = "shield"` load as
`shielded = true` with one warning. Different left/right settings or a
one-sided shield are refused naming the difference and the new symmetric form.

### Calibrating the tech node

`longhaul calibrate` finds the coarsest automatic transient step and wire
mesh settings that keep results within a percent tolerance of a fine
reference, **separately for each routing layer**, and reports the speedups
they save. It never writes the config; it writes `calibration.md` and
`calibration.json` into the run directory and prints a paste-ready TOML
snippet (the fine reference itself is `solve.tran_step_divisor = 200` and
`path.mesh_rc_fraction = 0.0001`):

```sh
uv run longhaul calibrate --config X [--root R] [--tolerance PCT] \
  [--max-tran-ns X] [--layers L ...] [--set KEY=VALUE ...] [--jobs N] \
  [--max-cases-per-layer N] [--json]
```

Defaults: `--tolerance 0.2` percent, `--max-tran-ns` from the config,
`--layers` every routing layer in the stack, and `--max-cases-per-layer 6`.
`--set KEY=VALUE` pins a `RouteInputs` field the same way as `solve` (for
example `--set drive=4 --set length_um=3000` or `--set layer=Metal2`);
`--layers` selects a subset of layers and conflicts with `--set layer=...`
when they differ. Neighbor settings (`sides`) cannot be set with `--set`.
The config's default adjacent plane names are generalized to each calibrated
layer's own neighbors unless `--set below_layer=...` or `above_layer=...`
pins them. The command uses all local slots, or the farm when `[execution]
lsf` is enabled, like a sweep; `--jobs N` caps concurrent work.

For each selected layer it uses the default family's smallest, middle and
largest catalog drives and the default route length. Each drive is solved at
the limit using the current config rules to get N, producing cases at N and
2N (faster edges, shorter stages), capped per layer by
`--max-cases-per-layer`; skipped cap excess is listed in the report. A solve
that returns `cannot_meet`, or a case whose coarse measurement or reference is
really infeasible (period/slew band), is reported under skipped and does not
fail the run. A reference that fails for any other reason (for example a
simulator error or timeout) is a FAILED case reported in `calibration.md`,
`calibration.json` (`failed`) and on stderr with its log path; it is never a
silent skip, and the CLI exits 1 when failures leave any layer with fewer
than 1 measured case. Calibration runs every deck with no timeout
(`spice.deck_timeout_min` forced to 0; Ctrl-C still cancels the run). Every
case measures the coarse deck's
worst stage transition at its N (`t_worst`) — reusing the discovery solve's
coarse measurement when it already probed that N — and supplies it to the
auto step and mesh rules; the estimate fallback is never used as the
reference. Once a case's N and `t_worst` are known, its reference, current
config and all ten one-knob sweep simulations are submitted together on the
shared slot pool; cases overlap each other, and each layer's confirmations
start as soon as that layer's cases finish. References are prioritized in
the shared pool so an infeasible reference cancels that case's queued
sweeps. The pool never exceeds the slot budget (execution.local_max_jobs,
Tech workers, farm max_jobs, or --jobs).

The sweeps vary one knob at a time with the other at the reference:
`solve.tran_step_divisor` in `{5, 10, 20, 40, 80}` (at
`mesh_rc_fraction = 0.0001`) and `path.mesh_rc_fraction` in
`{0.1, 0.03, 0.01, 0.003, 0.001}` (at `tran_step_divisor = 200`). Each
candidate is compared against the per-case reference on worst transition,
rise delay and fall delay (`abs(candidate / reference - 1) * 100`); the
smallest stage transition is reported but never part of the verdict. Per
layer, the verdict is the smallest divisor and largest fraction whose worst
deviation over all of that layer's cases and verdict metrics is at most
`--tolerance`, then one confirmation run per case with both chosen values
together. If that combined confirmation exceeds tolerance, the two
single-knob steps (finer divisor only and finer fraction only) are tried in
the same wave; a passing one is kept, choosing the lower total measured
simulation wall per layer when both pass. Only if neither passes do both
knobs step finer and repeat. If even the finest pair fails, that layer
reports `within_tolerance: false` with the finest values. Each
per-case report row carries layer, drive, N, stage length, r*c per um²,
`t_worst`, chosen/reference/current wall times, deviations and smallest stage
transition; each per-layer verdict row adds the chosen values, worst
deviation and speedups versus the reference and versus the config's current
values.

When every calibrated layer gets the same values, the snippet is scalar:

```toml
[solve]
tran_step_divisor = 20
[path]
mesh_rc_fraction = 0.01
```

Otherwise the snippet uses per-layer tables with the most conservative layer
value as `default` (maximum divisor, minimum fraction) and lists only layers
that differ from it, with the measured worst deviation as a comment:

```toml
# worst deviation: 0.18% (tolerance 0.2%)
[solve.tran_step_divisor]
default = 40
Metal1 = 20
[path.mesh_rc_fraction]
default = 0.003
Metal1 = 0.01
```

`--json` prints only the JSON document to stdout (progress lines, the `log:`
line and report paths go to stderr); it carries `tolerance_pct`,
`max_tran_ns`, `cases` (per-case metrics, sweeps, confirmation attempts),
`layers` (per-layer verdicts, speedups, attempts), `skipped`, `failed`
(failed cases with reasons and log paths), `verdict` (`same_values`,
scalar/default values, `per_layer`, `within_tolerance`, `snippet`),
`snippet`, counts and report paths. Progress lines name `case i/total ...`
and never say "probe". Exit codes: 0 completed calibration (including
skipped real-infeasible cases), 1 for `ConfigError`, a failed simulation, or
any layer left with fewer than 1 measured case because of failures, 2 for
invalid flags/`RouteError`/`PlanError`/`OSError`/argparse, and 130 on
Ctrl-C/cancellation. Removed flags: `--target-pct` (use `--tolerance`),
`--golden-um` (the mesh fraction and step are calibrated automatically), and
`--solve` (use `--set`); passing one is an argparse error naming its
replacement.

### `longhaul sweep`

```sh
uv run longhaul sweep --config X --sweep F [--max-points N] [--out DIR] [--html] [--strict]
```

See [Sweeps](#sweeps).

### `longhaul gui`

```sh
uv run longhaul gui --config X [--root PATH]
uv run longhaul gui --config X --theme racing
uv run longhaul gui --config X --solve solve.toml --sweep sweep.toml --opt optimize.toml
uv run longhaul gui --resume ./longhaul/runs/<run-id> [--config X]
uv run longhaul gui --config X --cache-from 'longhaul/runs/*'
```

`--root` chooses the workspace umbrella. `--theme NAME` chooses `longhaul`
(the default palette) or `racing` (dark navy and yellow, silver detail, a red tab stripe) for this
session only, overriding `[gui] theme` without writing the config. `--resume`
cannot be combined with `--root`, `--solve`, `--sweep` or `--opt`; with
`--resume`, `--config` is optional when the saved snapshot carries
`config_path` (pass it to override).

`--solve` loads a Solve file into the Solve tab at startup, before any
`--sweep`/`--opt` file, so those tabs' first-open Import sees it. `--sweep`
and `--opt` preload the Sweep and Optimize tabs, exactly as opening
the tab and loading the file by hand would: the tab first copies the Solve
route, then the file loads over it. The window opens on the last tab loaded,
and nothing runs until you press Run in that tab. A file that does not parse,
or that this config cannot satisfy, stops the GUI with the error before the
window opens.

`--resume <run-directory>` reopens a previous GUI run directory in place,
restoring the Solve, Sweep, and Optimize tabs from the saved `gui_state.json`
checkpoint (written at launch, immediately when a study starts, throttled
every 10 s as Sweep points or Optimize candidates arrive, when a study
finishes, and on clean shutdown): controls, evaluated candidates and
sweep results, Optimize column filters, sort order, scatter-plot axes,
selected row, active tab, and window geometry — while reusing the run
directory's existing probe and extraction cache. A session that segfaults or
is killed by LSF mid-study can therefore be resumed from its last checkpoint
(interrupted runs are labelled `interrupted run recovered: ...`). If an older
crashed run directory has no `gui_state.json`, its completed probes in
`<run-directory>/cache` can still be reused with
`longhaul gui --config <config.toml> --cache-from <run-directory>`. `--config`
is optional with `--resume` (the saved config path is reused unless
overridden). Exact Longhaul version matching is required; a snapshot from a
different version is refused with a clear error before opening the window.

`--cache-from PATTERN [PATTERN ...]` attaches earlier runs' probe caches for
this GUI session, read-only: a probe already simulated in an attached cache
is reused, and every new probe still goes into this run's own cache. A
pattern is a glob (quote it so the shell does not expand it; several unquoted
values after one `--cache-from` or repeated flags also work) or a plain run
directory; a path naming a run's `cache/` directory normalises to the run.
The flag is allowed with `--resume`/`--resume-last` and exists only on `gui`,
not on `solve`, `sweep` or `optimize`.

Runs are skipped, losslessly, when they are this GUI's own run, are not run
directories (no `cache/`), recorded no probes (`cache/probes.jsonl` missing or
empty), or have only probes from another longhaul version. The version is
part of the probe key, so an other-version run could never hit. Same-version
runs attach even when their config differs; the summary counts the probes
recorded under this config's settings. Lookup tries this run's own cache
first, then attached caches newest `probes.jsonl` first, and copies nothing
into the own cache. Probes (`cache/probes/<key>/`), coarse search results
(`cache/seed-probes/`) and the solve journal (`cache/solves.jsonl`, used by
the Sweep and Optimize cache estimates) are read through; wire-cap, LPE and
reduced-netlist caches stay per run.
Coarse probes match across run directories when the generated netlists
and other inputs match. Editing a referenced SPICE file, including an
indirect include from `spice.deck_lines`, invalidates the affected probes.

At launch the CLI prints one summary line to stderr and logs it, for example:

```text
cache-from 'longhaul/runs/*': 41 runs, 9 attached (3120 probes for this config); skipped 25 other version, 6 no probes, 1 this run
```

The status bar then carries a permanent `cache-from: N runs` label (N
attached), with the summary and one line per run in its tooltip. While an LSF
pilot pool exists it also shows `LSF pilots <running>/<max_jobs> running ·
<pending> pending` (running TCP/file-fallback pilots and unconnected submitted
pilots, plus `· <n> via files` when pilots fell back), refreshed live and
hidden when the pool closes. A warning is
logged at WARNING level and colours the label as a warning only when a
pattern matched nothing (`cache-from: no run matched 'x'`) or nothing could
be attached (`cache-from: no usable run; probes will all be simulated`); the
GUI still launches. The session stores the patterns, not the expanded list,
so `--resume` re-expands them and picks up runs finished since; an explicit
`--cache-from` on resume replaces the stored patterns.

The menu bar holds **File** (Load…, Save, Save as…, Reload config, Quit),
**View** (Theme → Longhaul / Racing; Units → Time: Auto / ps / ns, Length: Auto / µm / mm),
**Tools** (Configure config.toml…) and **Help** (About longhaul). The Theme
radio items apply the chosen palette immediately by saving `[gui] theme` to the
config (keeping the usual numbered `.bak`) and rebuilding the window through the
same reload path as File > Reload config, including its running-jobs prompt.
The Units radio items save `[gui] time_unit` and `[gui] length_unit` to the
config and update all tabs, inputs (`Length`, `Max transition`, `Period`),
tables, plots, waveforms, schematic, and HTML Solve Reports live without
reloading; sub-micron wire geometry (width, spacing, pitch) and cell area stay
in `µm`/`µm²`, and saved TOML/JSON/CSV files remain canonical. The selected
theme covers the loading window, dialogs, schematic, waveform, Sweep plots,
Optimize scatter and log viewer; SVG/PNG schematic and report
exports keep their fixed dark/light export colors. `--theme` overrides the
config for one session without saving it.

The Racing theme:

![The Solve tab in the Racing theme: the same 5 mm route and met result, on a dark navy window with yellow headings, buttons and results, silver text and slider fills, and a red stripe under the selected tabs](docs/images/solve-racing.png)

**Load…**, **Save** and **Save as…** act on the current tab and use the
standard Open, Save and Save As shortcuts. Each tab's bottom bar has the same
Save, Save as… and Load… buttons.

The window has three main tabs: **Solve**, **Sweep** and **Optimize**. The Solve
tab puts the inputs and the results side by side in a draggable splitter. The
input pane is grouped by teal section headings: **Inputs**, **Geometry**,
**Neighbor Routes**, **Below**, **Above**, **Load** and **Supply**. **Inputs**
leads with **Length**, **Vth**, **Family**, **Drive**, **Routing layer**,
**Max transition** and **N sigma**.
**Geometry** holds Width, Spacing and Via cuts. **Neighbor Routes** holds
the inline `Side routes` controls (see [Side routes](#side-routes) below)
and, on the Solve tab, the track plan drawn to scale. **Below** opens with a **Metal below**
checkbox and the layer combo on the same row, with **Below density** and
**Below scale** under it; **Above** mirrors it with **Metal above**, the
layer-above combo, **Above density** and **Above scale**. Each checkbox is
a view over the existing encoding: unchecked means `FOX` below or `none`
above (the rules `fox`/`none` in the Optimize and Sweep tabs) and grays
that plane's combo, density and scale, while the combo then lists only
metals (in those tabs, `one_below`/`one_above` and the metals). Rechecking
restores the last metal choice, or the default rule. A backend whose
choices hold no metal disables the checkbox, with the usual unsupported
tooltip. Files keep `FOX`/`none`; nothing new is saved.
Every slider moves one defined step per wheel notch: one grid step for a numeric
slider, one choice for a discrete one. **Run solve** submits the snapshot the
controls hold, and **Auto update** (on by default) debounces and submits the
latest valid snapshot as the inputs settle. **Accurate solve**, between them,
runs the `longhaul solve --accurate` check on the inputs as they are at the
click: a modeless window shows its progress with its own **Cancel**, then the
comparison table (current, accurate and, when the stage counts differ, the
current N simulated accurately, each with a two-column Δ of abs and rel;
rows that change by more than 1% are bold) with **Copy text** and **Copy
JSON**. It runs as its own job, so Solve and Auto update carry on beside it.
The button is disabled when the config already is accurate (`algorithm =
"none"` with the accurate mesh minimum active).

![The Accurate solve window for a 2 mm route: current and accurate columns with the abs and rel deltas, rows changing by more than 1% in bold](docs/images/accurate-solve.png)

GUI values use one display format: `µm`, `µm²` and `×` for length, area and
scale factors, auto-scaled times (`6.46 ns`, `451 ps`), and one unit per table
column or plot axis chosen from its largest value. Controls show the unit beside
the value; labels, column headers and metric choices use one name per setting
across all three tabs. The CLI text, JSON, CSV and TOML keys keep their ASCII
names and units.

A route schematic sits at the top of the results pane, above the result views,
so it stays visible in both. It is derived from the accepted result only, and
is drawn in two stacked parts, **Overview** on top and **Zoom** below it:

- **Overview** shows every lane across the whole route, left to right: the
  **VICTIM** lane in the centre, the two symmetric same-layer neighbors
  beside it, and — when the neighbors switch (`same` or `opposite`, the modes
  that have an outer route) — a dimmed **outer · secondary** lane beyond each
  neighbor. A `static0` neighbor and a shielded route have no outer route and
  get no secondary lanes. Each lane is labelled with its mode and, where
  relevant, how far it is shifted (`shifted N µm` for a staggered neighbor),
  `held 0` for `static0`, `grounded` for a shielded route's two minimum-width
  shields, and the side's total coupling (`Cc …`) in the overview. Node **A** (input) starts the victim
  lane and node **B** (the delay target) ends it. The actual cell name sits
  with each shown repeater and an inverter gets a small output bubble. Every
  stage is drawn when they fit; a long route shows the first stages, an
  explicit omitted stage range (for example `Stages 4–60`) and the last
  stage. The layer, span length, width, spacing, reference layers and via
  cuts appear in the heading and facts line above the drawing.
- The end treatment follows the selected probe. With an end load, node B and
  the dashed boundary sit at the end-load input, after the last route span,
  and the actual load cell follows B: its input loading is in the simulation
  and its output is beyond the measured path. With a restorer, the boundary
  is the restorer output, after the inversion bubble; the restorer is shown
  in the timed path, the note **End load replaced by restorer** appears when
  that load was requested, the configured restorer fanout follows B and the
  normal end-load symbol is omitted. With an open end, the path ends at B
  with no receiver symbol.
- **Zoom** redraws one selected stage large, under a heading of the form
  `STAGE k OF N · <stage length> of <layer>`, followed by that stage's delay
  (tagged `worst delay` or `worst IR …` when that is why the stage was
  chosen, see below). Each interconnect is a pi model: the stage's repeater
  triangle, then the wire resistance labelled `R …` on the victim row (wire
  only, with no via term), and a `Cg/2 …` capacitor to ground at each end of
  the resistor — the solder dots sit at those two pi endpoints. When the
  stage's via resistance is nonzero, the via is drawn as separate compact
  via-pillar resistors in series: one at the driver output before the left
  `Cg/2` node, labelled `Rvia …` with sublabel
  `<N>-via pillar <pin_layer>→<route_layer>` (the cell's LEF pin layer to the
  route layer, with effective cut count `N`), and one at the receiver input
  after the right `Cg/2` node, labelled `Rvia …` with sublabel
  `<N>-via pillar <route_layer>→<receiver_pin_layer>` (using the end cell's
  LEF pin layer on the last stage with an end load or restorer; omitted on an
  open last stage). Each active stage driver and receiver (victim and driven
  neighbors, including an end load or restorer; not a grounded shield or open
  end) also carries vertical supply and ground rail taps: a top VDD bar
  (labelled `VDD <applied V>` on the victim driver, reflecting any VDD boost)
  and a ground symbol at the bottom, drawn symbols-only on receivers and driven
  neighbors. When `supply_pin_ohms > 0`, compact two-wiggle series resistors
  sit on both taps, labelled with the resistance on the victim driver (matching
  the netlist's `Rvp`/`Rvg`); at zero, straight taps run directly to the rail
  and ground. A footnote at the top right of
  the zoom box splits the stage's `Cg` to ground into its plane parts (for
  example `Cg = Metal3 below …`, `+ TopMetal1 above …`, `+ substrate …`,
  `(per stage, to ground)`; with no split available it reads
  `Cg = … / stage to ground`). Between the rows, dotted leads join solid
  capacitor plates labelled `Cc …`: these coupling capacitors have **no
  solder dots**, and their leads slant when the neighbor on that side is
  staggered. When a neighbor has an outer aggressor, a short secondary
  coupling stub labelled `Cc … · secondary` points from that neighbor
  toward its dimmed outer lane. The zoom repeats the overview's lane labels
  and mode glyphs for the three rows it draws (left neighbor, VICTIM,
  right neighbor).
- Reading the symbols: a triangle is a repeater, with a small bubble on its
  output when the cell inverts. The small step glyph beside a lane label
  shows its first edge — rising for the victim and for a `same` neighbor,
  falling for an `opposite` neighbor. A `static0` neighbor's repeaters are
  tied to ground (a `0` ground tie at its input). On a shielded route each
  neighbor is a grounded minimum-width wire with ground taps and no repeaters
  at all (labelled `grounded shield` in the zoom), and both sides are drawn
  the same. **A** is the input point and **B** is the delay target the
  measured delay is read at.
- Clicking a stage in the overview zooms that stage: the clicked column is
  bracketed in the overview, connectors drop from the bracket to the zoom
  box, and the zoom heading follows the selection (the overview heading
  hints `click a stage to zoom` whenever there is more than one stage to
  choose from). The stage zoomed by default is the worst-delay stage, or
  the worst-IR-drop
  stage when no per-stage delays are available, or stage 2 (stage 1 for a
  single-stage route) when neither is; the heading tags it `worst delay` or
  `worst IR …` accordingly. The zoom's right-hand repeater carries the
  following stage into view (`stage k+1 →` on the victim row), except on
  the last stage, where the end structure follows instead.
- A result with no selected probe has no confirmed stage count or topology, so
  the pane shows an honest empty state. A polarity repair is never inferred from
  the config. When the solve cannot meet its limit, the schematic shows the best
  attempt under **best attempt · N stages · misses the limit**, or says
  **no design meets the limit** when no stage count was tried; it never reads
  awaiting after a result has arrived.

**Export schematic…** in the Solve tab's bottom bar (beside Copy text and Copy
JSON; enabled once a schematic is shown) exports the current
schematic — overview plus the currently zoomed stage, with its heading and
facts line — as a presentation-ready slide. The save dialog offers four
filters, **SVG — dark theme**, **SVG — light theme**, **PNG — dark theme**
and **PNG — light theme**: SVG is scalable vector output, PNG is rendered at
twice the slide size, and the theme choice is independent of the app's own
dark/light setting (the file name defaults to
`<layer>_<family><drive>_L<length>_N<stages>_schematic.svg`). **Open after
saving** is checked by default, remembers its choice for the rest of the
session, and launches the exported SVG or PNG in the desktop's default viewer;
the status bar then reports a clickable `file://` link to the written file.

**Export HTML report…** in the Solve tab's bottom bar (beside Copy text, Copy
JSON and Export schematic…; enabled whenever there is a current
result and no solve is running) writes a single self-contained offline HTML
report. The Save As dialog offers two filters, **HTML report — dark theme
(*.html)** and **HTML report — light theme (*.html)**, choosing the report's
initial theme; the file name defaults to
`<layer>_<family><drive>_L<length>_N<n>_report.html` (without `_N<n>` when no
stage count was selected). **Open in browser after saving** is
checked by default, remembers its choice for the rest of the session, and
launches the saved file through the desktop's default HTML/browser opener; the
status bar reports a clickable `file://` link to it. The report contains, in
order:

1. **Route Schematic** — a scalable SVG of the Overview + Zoom schematic at the
   currently selected zoom stage, with both dark and light variants embedded and
   a **Download SVG** button.
2. **Inputs & Simulation Setup** — multi-column tables for everything that went
   into the shown result: Route & Cell, Wire, Stack & Geometry, Same-Layer Side
   Routes, Supply & Operating Point, Simulator & Extraction, and Provenance &
   Thresholds (including Liberty thresholds).
3. **Results** — headline KPI summary cards, the full output-registry tables,
   the per-stage breakdown table (highlighting the worst delay, transition and
   IR drop and marking the schematic zoom stage), and collapsible metric
   breakdown notes.
4. **End-of-Line Waveform** — a scalable SVG with both dark and light variants
   embedded and a **Download SVG** button.
5. **SPICE Netlist** — an interactive, zero-dependency, syntax-highlighted code
   viewer at the bottom: line numbers, click/Shift-click line selection, live
   search with match navigation, case-sensitive (`Aa`) and regex (`.*`)
   toggles, a matching-lines-only `Filter`, `:line` jump, a section jump-to
   menu, word wrap (`Wrap`), expand/compact height, `Copy`, and `Download .sp`,
   plus the stop-time note and the technology-changed warning when applicable.

The top bar carries a Dark/Light theme toggle and **Print / PDF**, which prints
in light theme with the light SVGs automatically. Everything is inline with no
external CDN or network dependencies.

The Sweep tab shows the plan's total point count as the draft changes; it does
not expose a planning budget, so nothing is thinned silently. A large plan is
not blocked or confirmed: **Run sweep** starts it, the shared footer **Stop
sweep** stops it (keeping the finished points), and solved points are cached
for the rerun. A sweep file can still set `max_points` for the CLI or a replay.

The results area has two tabs:

- **Results**: the top line names the current result snapshot and state. When
  the limit cannot be met it adds the block
  `Cannot meet max transition 0.05 ns. Best attempt: 64 stages, worst transition 97.3 ps.`
  (or just the first sentence when no stage count was tried), and the empty
  result tables stay hidden. Reachable results lead with base delay, late
  variation delay, arrival window, base delay / length, stages, energy per cycle
  and area, followed by grouped tables for the remaining registry values
  (timing, variation, structure, energy, supply, RC, wire, polarity), formatted
  through the output registry; a value the result does not carry is left out, and the
  polarity group appears only when the solve applied, or tried to apply, a
  polarity fix. Summary labels match the table labels; in particular **Base
  delay** is the late-critical edge's nominal delay while **Worst nominal
  delay** is the larger nominal edge delay. The two worst IR-drop rows are
  **Worst IR drop** (mV) and **Worst IR drop / VDD** (%).
- **End-of-line waveform**: the measured switching cycle over both
  windows, shaded and labelled, in two panels on one time axis, with the
  VDD/2 and `[measure] delay_target_swing_pct` levels marked and each
  window's delay bracket read from the probe's own delays. The upper panel is the victim at both ends. The lower
  panel is each driven neighbor at both ends (a shield neighbor is not
  drawn) beside the victim's end of line, with each same- or
  opposite-polarity neighbor's outer route far end drawn in the neighbor's
  colour, dash-dot. Left and right traces that coincide, as they do with one
  setting for both sides, are drawn once and labelled **both**. Its title
  gives, for each window,
  how far each neighbor's far end (and each outer route's far end) leads
  or trails the victim's at VDD/2, next to the victim's end-of-line
  transition: a neighbor that leads by
  about a transition has finished switching before the victim does, so it
  no longer couples into the victim's edge. The leads are read from the
  stored waveform, which keeps at most 2000 samples per cycle file.
  In the GUI, pointing at a trace or at its legend entry emboldens both: the
  trace is drawn wider and on top of the others. Where traces lie on each
  other the legend reaches the hidden one. Threshold lines do the same.

  ![The victim's rise and fall windows against time, with the delay markers and the neighbors below](docs/images/waveform.png)

  ![A 2 mm route between two opposite-switching neighbors: the victim's rise and fall windows above, the neighbors and their outer routes below, with each one's lead over the victim in the panel title](docs/images/waveform-sides.png)

Per-stage measurements are no longer a chart: they stay in the result data, in
`longhaul solve --json` (`probe.tran_rise_s`, `probe.tran_fall_s`,
`probe.stage_delay_rise_s`, `probe.stage_delay_fall_s`) and in the CLI exports.

**Copy text** and **Copy JSON** put the current result's text rendering and its
JSON on the clipboard. **Save**, **Save as…** and **Load…** write and read
the Solve file (see [Solve file](#solve-file)): every route field the tab shows,
Max transition, sigma and the neighbor settings as entered. **Save**
writes the tab's current file, overwriting it without asking, and is grayed out
until there is one (from Load, Save as…, or a file opened with the window).
**Save as…** writes to a chosen file and makes it current; **Load…** reads
a file and makes it current. The Sweep and Optimize tabs use the same three
buttons and rules. **File > Reload config** reopens each tab's current file,
including a file loaded or saved as in the tab.

The **SPICE Netlist** tab (beside Results and Waveforms) shows the top-level
SPICE deck(s) the solved design's chosen probe simulates, rebuilt through the
active simulator's own deck builder with the include/lib paths a real run uses
(not read from the probe cache, whose farm staging paths may be gone). The deck
explains itself: comments give the route, corner, input ramp and stop time, what
each block of elements is, and what every measurement means. **Pop out**
(enabled once a solve meets its limit) opens the same view in a non-modal window
titled with the solved design — not the current controls — and shows the
simulator, edge and probe key under the text; **Save as…** writes the
visible deck byte for byte. The stop time in a rebuilt deck is the cycle's
fixed stop (the quiet window plus two periods). If the technology has changed since the solve (a
reloaded config, or a result loaded from elsewhere), the window still shows the
deck the current technology would simulate and warns that its probe key differs
from the solved one.

The **Sweep** tab runs the same sweeps as `longhaul sweep`:

![A layer sweep with four metrics, each layer over its adjacent layers below and above](docs/images/sweep-tab.png)

- Pick the x axis under **Primary Axis** and up to three **Group by**
  parameters, each with values or a range; **While Layer Varies** sets the
  adjacent-layer rules. Those rule combos carry the same **Metal below** /
  **Metal above** checkboxes as the Solve tab: unchecked is the
  `fox`/`none` rule. The fixed-values table holds every parameter the sweep
  does not vary; **Import Solve tab parameters** fills it from the Solve
  tab (it also fills when the tab is first opened), and a
  **Below scale**/**Above scale** range editor prefills from the config's
  scale range. The metrics list and parameter
  table size to their content, and the preview collapses when empty.
- **Plan** previews the routes, points, cache hits and time, while the
  per-layer geometry stays in the settings pane. **Run sweep** starts the sweep
  on a worker thread and the footer **Stop sweep** stops it, keeping the finished
  points. The status line reads `running: k of M points · X/Y simulations`
  (active simulator slots over the run's simulation slots), then `done`,
  `stopped after k of M points` or `error`; counts of one use the singular.
- One plot per ticked output fills in live (redrawn at most every 200 ms). A
  legend sits above the plots when there is more than one series. Hovering a
  marker shows a floating readout card (default **Auto**: all swept parameters
  and all currently ticked **Metrics to Plot**); **Hover data…** beside
  **Enlarge** lets you customize which parameters and metrics appear, and
  custom selections are saved in the sweep `.toml` (`[hover]`). Click a plot,
  or pick it beside **Enlarge**, to open it enlarged in its own window; the
  Enlarge picker is disabled with the placeholder **Plot** until plots exist.
- The run is recorded under the run directory's `sweeps` folder, like the CLI.
- **Save**, **Save as…** and **Load…** write and read a sweep file;
  **Export…** copies `points.csv` and `sweep.toml` and writes a PNG per output
  and `index.html`.
- The Solve tab pauses while a sweep runs, shows "sweep running", and solves
  any edit made meanwhile once the sweep ends.

#### Side routes

All three tabs inline the **Side routes** controls directly in the setup
panel. The neighbors are always simulated and symmetric: one switching setting
applies to both sides. In the Solve and Optimize tabs the controls sit in the
**Neighbor Routes** section; in the Sweep tab they sit just above the parameter
table, since that table lists only what a sweep can vary.

- **Shielded** checkbox: grounded shields on both sides at 1x the layer's
  minimum width, tied down every `shield_tap_um` of the config's
  `[side_routes]` table. While checked, the switching group below is disabled
  (visible, greyed out), never hidden; only the period still applies.
- **Neighbor switching group** (disabled when shielded): **Mode** (`same`,
  `opposite` or `static0`), **Phase lag** (degrees, 0 to 180), **Stagger**
  (0 to 0.5 of a stage), and **Timing** (`launched` or `aligned`).
  Switching neighbors also get an outer route; aligned timing re-triggers each
  neighbor and outer-route repeater from a copy of the victim's same-stage
  signal (inverted for opposite polarity) and needs phase and stagger at 0 on
  switching sides. Choosing aligned zeroes and disables those fields; choosing
  launched again restores the typed values. A static0 neighbor is untouched by
  aligned timing (its stagger stays editable).
- **Period**: the switching period of the victim and its neighbors (the value
  shows `ns`). Half of it must exceed the input ramp; a stage count that cannot
  settle inside a half-period is reported infeasible (below).

Enablement in every tab: `shielded` locked/fixed at true disables the switching
group; locked/fixed at false enables it; and when `shielded` is free in Optimize
or an axis of a Sweep the switching group stays enabled, because the
`shielded = false` points are solved with it. In the Solve tab the checkbox
itself decides and the period always applies.

The Solve tab's **Neighbor Routes** section also draws the track plan to scale: the
victim on its track between the two neighbor centerlines (shield rects drawn at
1x minimum width), with the wire width, the space between the victim and a
neighbor wire, and that space against the requested space
(`S = spacing_factor * min_spacing(W_victim)`) — `0.26 µm ≥ 0.18 µm`, or `=`
on an exact fit. A centerline distance of two pitches or more (the tracks
between drawn dashed) means the nearer tracks were left empty to meet the
requested space. It redraws as the layer, width, spacing or Shielded changes,
without running anything.

Neighbor switching settings are fixed inputs of a study: a sweep's axes and an
optimize search's knobs never vary the switching settings themselves (though
`shielded` and `spacing_factor` are searchable route fields), and in a file they
live in the `[sides]` table. **Import Solve tab parameters** copies the Solve
settings as entered into the Sweep and Optimize tabs; the copy is independent,
so editing either tab's controls afterwards does not change the other. The
entered values are kept in the study (and in its file) as entered. The Solve
report and schematic show both sides the same: either identical switching
neighbors or two grounded shields.

A stage count whose signals cannot settle inside the half-period windows is
reported in the progress as `N=1: infeasible at 5 ns (...)` and skipped, not
failed. If no count meets the limit the result warns
`[sides] infeasible at the 5 ns period: N=...` with the counts that could not
settle. Victim energies are labelled **Victim E(0->1), incl. leakage** (and
the fall and cycle forms): the whole window's victim charge, leakage
included, so a per-edge victim energy can be negative when coupled charge
returns to the supply rail.

## Sweeps

`longhaul sweep` solves a grid of routes and draws one plot per output. With
`[execution] abort_on_failure = true` the run stops at the first failed point,
cancelling work in flight and keeping the points finished so far.

```sh
uv run longhaul sweep --config configs/sg13cmos5l_slow.toml --sweep my-sweep.toml
```

### Sweep file

```toml
[sweep]
name = "drive-vs-length"   # names the run directory
max_points = 200           # route budget; --max-points overrides it
x = { param = "length_um", from = 1000.0, to = 20000.0 }
group_by = [               # one curve per combination
  { param = "drive", values = [1, 4, 16] },
  { param = "layer", values = ["Metal3", "TopMetal1"] },
]
below = "one_below"        # layer-below rule, used when layer varies
above = "one_above"        # layer-above rule, used when layer varies
outputs = "all"            # or a list of output names, e.g. ["delay_base_s", "n_stages"]

[sweep.fixed]              # anything omitted takes the config default
family = "buf"
max_tran_ns = 0.5
```

Any scalar `RouteInputs` field, `max_tran_ns`, and `sigma`, can be the x axis
or a group-by parameter, but not both. Output names are the field names of
`longhaul solve --json`, so the CSV columns, the sweep file and the plots share
one vocabulary; `outputs` accepts only `outputs.plottable_names()` (panel-only
names are rejected) plus legacy aliases such as `gap_um`/`min_gap_um`. Numeric
ranges on `max_tran_ns` or `length_um` require both `from` and `to` (their grids
have no finite upper bound).

An optional `[sides]` table puts neighbor wires beside the victim wire and
simulates them switching together with it:

```toml
[sides]
period_ns = 20.0            # switching period of victim and neighbors
timing = "launched"         # launched together, or "aligned" (below)
mode = "opposite"           # same | opposite | static0
phase_deg = 0.0             # 0..180
stagger = 0.0               # 0..0.5 of a stage
```

`sides` is the one symmetric neighbor setting for both sides. `mode` is `same`
(switches with the victim), `opposite` (switches against it) or `static0` (held
at 0). A grounded shield is not a mode: set `shielded = true` on the route
(under `[solve]`, `[sweep.fixed]`, a Sweep axis/group, or Optimize `[lock]` /
`[free]`), and both sides become 1x minimum-width shields tied down every
`shield_tap_um` of `[side_routes]`; the switching settings do not apply.
`phase_deg` (0 to 180) delays a switching neighbor's waveform inside the period,
and `stagger` (0 to 0.5) shifts its repeaters along the wire by that fraction of
a stage. `timing` is `launched` (the default) or `aligned`; aligned re-triggers
every neighbor and outer-route repeater from the victim's same-stage signal
instead of launching it at A, and needs `phase_deg` and `stagger` at 0 on
same/opposite neighbors — see the GUI's Side routes section above.
Every key is optional, and a file without the table gets the defaults:
`opposite`, no phase lag or stagger, `launched` timing and a 20 ns period. An
`active` key, true or false, is refused as removed in 0.10.0 — side routes are
always simulated; delete the key. Half the period must exceed the input ramp,
and a stage count whose signals cannot settle inside a half-period window is
reported infeasible rather than solved.

Old files with `[sides] left/right` tables load when both sides are identical
(one symmetric setting, one warning) and when both are `mode = "shield"`
(`shielded = true`, one warning); `check --update` rewrites the old form in a
study file and drops its no-longer-used keys (`optimize.budget_sims`,
`optimize.tol`/`restarts`, `search.tol`/`restarts`) with their comment blocks.
Different left/right settings or a one-sided shield are refused naming the
difference and the new form. In Sweep files `shielded` and
`spacing_factor` may also be axes, group-by parameters, or fixed values:
`shielded` is two-valued (`false`/`true`) and `spacing_factor` samples its
number grid. Outputs may list `um_per_bit` ("Signal pitch", `um/bit`) and `tracks_per_bit` ("Tracks / bit").

Each same- or opposite-polarity neighbor also gets an outer route beyond
it: a copy of the victim chain (same stimulus, repeater placement and end)
on its own wire, laterally coupled to the neighbor. The neighbor is then
aggressed on both sides, like the victim is, instead of seeing a quiet
wire on its outer side. Only one outer route per side is simulated and
coupling stays nearest-neighbor only. Measured leads showed a victim's
neighbors switching well ahead of the victim, so a quiet outer side
understated the load; the outer copy, being a victim copy, keeps pace
with the victim by construction.

When `layer` varies, `below_layer` and `above_layer` cannot be swept as well:
they follow the layer through `below` and `above`. `below` is `one_below` (the
adjacent routing layer below, clamping to `FOX` on the bottom-most layer), `fox`,
or a layer name; `above` is `one_above` (the adjacent routing layer above,
clamping to `none` on the top-most layer), `none`, or a layer name. A concrete
layer name is refused when any swept layer cannot use it, naming the dropped
layers and the fix (use a rule or lock the layer); when every swept layer can
use it, it is allowed. `below_density` and `above_density` (0.1 to 1.0, normalized to
1.0 = every track populated at min width on pitch) can be swept when the RC
backend supports layer density; `FOX` (substrate) is always 100% solid. A `(vth, family, drive)`
combination missing from the catalog is skipped and listed under `skipped:`.

`below_scale` and `above_scale` are sweepable too — as axes, group-by
parameters and fixed values — except that sweeping `below_scale` when
the layer below is `FOX` (the `fox` rule, or a fixed `below_layer` of
`FOX`), or `above_scale` when there is no layer above, is refused, like
the densities: there is no plane cap to scale. `cap_multiplier` is
refused wherever it appears, as an axis `param` or in `[sweep.fixed]`,
naming `below_scale` and `above_scale` as its replacement: it was
removed in 0.10.0 because coupling is never scaled.

### Budget

`max_points` limits the number of distinct routes solved. A transition-limit
axis or grouping adds points on one route, not another route slot, but each
limit is its own probe: limit values are not free cache hits. The curve
count is the product of the group-by value counts (a numeric group-by range
takes `count` values, default 5). If it exceeds the budget the plan is refused,
and the message names the two fixes: raise the budget or group by fewer values.
A numeric x axis given only `from` and `to` gets
`min(grid size, max_points // curves)` values spread evenly over its range,
endpoints included, snapped to the slider grid. A `max_tran_ns` x axis is the
exception: it uses every value in its `from`/`to` grid, because limits share
one physical route, up to a limit of 1,000,000 plotted points. An explicit
`count` or `step` is never thinned: if its sampling would exceed `max_points`,
the plan is refused with the requested sample count, the resulting route count
and the budget, before any sample list is built. A categorical x axis is never
thinned. The planner refuses a plan that would draw more than 32 curves
(`MAX_CURVES = 32`); it does not truncate them. Before running, the command
prints the plan with the number of cached routes and an estimated time.

### The run directory

Without `--out` the run goes to
`<root>/runs/<run-id>/sweeps/<timestamp>-<name>/` (under the launch-directory
umbrella root described in [Cache and run directories](#cache-and-run-directories)).
The directory name is the run's
`sweep_id`, which every solve record carries.

- `sweep.toml`: the sweep as run, with a `[provenance]` table (config path,
  version, sweep_id, setting digests, x values, curves, skipped points)
- `points.csv`: one row per point, written as each point finishes
- `<output>.png`: one plot per output
- `index.html`: all plots on one interactive page (`--html`)

### Replays

A `sweep.toml` from a run directory is itself a sweep file. On a replay the
recorded setting digests are compared with the current ones; a difference
prints `warning: settings changed since this run was recorded: ...`, and
`--strict` turns that warning into exit 2. A plan with more than 32 curves is
refused before plotting (`MAX_CURVES = 32`).

The recorded settings hold the probe identity **and**, beside it, a versioned
`run_fingerprint`: the stage-scan settings, the inherited defaults, the grids a
run samples from, and the technology revision. A change that no deck reflects —
`solve.max_stages`, for instance — still moves the fingerprint, so strict replay
refuses the study while every probe it used stays valid and reusable.

A study written before fingerprints existed still imports and runs; the replay
says its stage scan and inherited defaults cannot be checked, and `--strict`
refuses it.

### Exit codes

- 0: every point finished as `met` or `cannot_meet`
- 1: at least one point failed, `abort_on_failure` stopped the run, or a
  `ConfigError` stopped the command
- 2: a sweep file/`PlanError`, `RouteError`, `OSError`, an argparse error, an
  out-of-domain override, an `--out` directory that already holds a
  `points.csv`, or `--strict` refusing a changed or unverifiable replay
- 130: Ctrl-C; the run is stopped and the partial results are written. The
  first Ctrl-C stops the run and prints `stopping (Ctrl-C again to quit now)`; a
  second Ctrl-C exits at once with 130, killing in-flight work and keeping the
  finished points. The CSV point status for an interrupted point stays
  `cancelled`.

## Optimizing a route

Anchoring the things you cannot change and searching the rest is a different
question from a sweep: instead of "what does each point do", it is "which design
is best". `longhaul optimize` answers it by simulating candidates, in batches:
every number it reports is a real SPICE solve, while the optional batch search
uses per-metric Gaussian-process surrogates only to choose which designs to
simulate.
With `[execution] abort_on_failure = true` the run stops at the first failed
candidate (the reference solve included), cancels the work in flight, and
keeps the rows and best design evaluated so far.

Say the length, the transition limit, the spacing and the plane/over rules are
fixed, and the layer, the driver and the wire width are yours to choose. The
shipped example leaves `# layer = "all"` commented out (uncomment it to search
layers too) and searches drive and width:

```toml
# configs/delay-example.optimize.toml (the shipped copy)
[optimize]
name = "delay-example"
search = "batch"    # "batch" (default, async) or "pattern"
explore_fraction = 0.1  # batch global-exploration share in [0, 1]; pattern ignores
jobs = 12             # candidates in flight
# max_minutes = 30.0  # optional wall-clock limit

[objective]
# The score is sum(weight * metric / the locked base design's metric).
# delay is the late variation delay; window is late - early; um_per_bit is the
# signal pitch (um/bit: k * track pitch, doubled when shielded); worst_tran is
# the measured worst transition across all stages; ir_drop is the peak IR drop
# in percent; tracks_per_bit is the bus tracks per bit. Active (> 0) criteria
# also define the table and export Pareto front.
# Alternatively, replace the weights with a single continuous cost equation:
#   expression = "delay / delay_ref + 0.5 * max(0, ir_drop - 3.0)**2"
# Variables use display units (ps, pJ, um2, um/bit, %, tracks/bit); *_ref is
# the locked base reference design in the same units.
delay = 1.0
window = 0.0
energy = 0.0
area = 0.0
um_per_bit = 0.0
worst_tran = 0.0
ir_drop = 0.0
tracks_per_bit = 0.0

[lock]
# Omitted RouteInputs fields inherit config.toml defaults; `max_tran_ns` must
# appear in either [lock] or [free].
length_um = 5000.0
max_tran_ns = 0.4
spacing_factor = 1.0
shielded = false
# Relative rules: the layer below follows one layer down and the layer above
# one layer up, so every candidate layer is compared like for like (FOX / none
# at the stack's ends).
below_layer = "one_below"
above_layer = "one_above"
below_density = 0.3
above_density = 0.3
below_scale = 1.0
above_scale = 1.0
family = "buf"
supply_pin_ohms = 50.0
vdd_boost_pct = 0.0
via_cuts = 1

[free]
# "all" expands to every routing layer / catalog value; a list names values; a
# { min, max, step } table is a range on the slider grid. spacing_factor = "all"
# uses the config's [wire.spacing_factor] range; shielded = "all" is [false, true].
#
# max_tran_ns can be searched too, as a list or a range, instead of locked above.
# It is the one knob whose delay response is U-shaped: a loose limit selects fewer
# stages and a tight one selects more, and neither end is usually the fastest.
# layer = "all"
drive = [1, 2, 4, 8, 16]
width_factor = { min = 1.0, max = 4.0, step = 0.5 }
# spacing_factor = [1.0, 1.5, 2.0]
# shielded = [false, true]

[search]
seed_max = 64         # the seed factorial's candidate budget

# Neighbor wires beside the victim wire, always simulated and symmetric: one
# mode/phase/stagger applies to both sides. `shielded = true` puts 1x
# minimum-width grounded shields on both sides and ignores the switching
# settings. Uncomment to change the defaults (see the README's Sweep file
# section for what each key means).
# [sides]
# period_ns = 20.0
# timing = "launched"
# mode = "opposite"
# phase_deg = 0.0
# stagger = 0.0
```

Omitted `[lock]` fields inherit config defaults; only `max_tran_ns` must appear
in `[lock]` or `[free]`. The valid `[free]` knobs are `vth`, `family`, `drive`,
`layer`, `width_factor`, `spacing_factor`, `shielded` and `max_tran_ns` (the
other route fields are anchored and monotonically better at a bound).
`spacing_factor = "all"` samples the config's `[wire.spacing_factor]` range;
`shielded = "all"` is two-valued (`false`, `true`) and `shielded` is also a
regular two-value knob (`[false, true]`). The optional `[search]` table sets
`seed_max` (default 64); old `tol` / `restarts` keys load with one warning and
are ignored. `[optimize] search` chooses the search strategy: `"batch"`
(default, async) or `"pattern"`; `--search MODE` overrides it. `[optimize]
explore_fraction` (a float in `[0, 1]`, default `0.1`) sets the async batch
search's cumulative share of global exploration proposals; pattern search
ignores it. `[optimize] weight_changes` is the recorded array of live weight
changes (`after_points`, `weights`) written into a run's `optimize.toml` and
accepted when replaying that file. `[optimize] sigma`
overrides the config's N-sigma for the study (default uses `variation.sigma`);
`[optimize] max_minutes` (or `--max-minutes` on the CLI) sets an optional
wall-clock limit above 0. An optional `[sides]`
table — the same symmetric one the Sweep file documents above — puts neighbor
wires beside the victim wire in every candidate the search solves; a file
without it uses the defaults (`opposite`, `launched`, 20 ns). Old left/right
sides tables migrate by the same rules (identical or both shield loads with one
warning); an `active` key is refused as removed in 0.10.0, as in Sweep files.
When saved from the GUI, an optional `[view]` section (`[view.table]` and
`[view.graph]`) also records the Optimize results table layout (show filter,
column order, hidden columns, sort column/order, and per-column filters) and
scatter plot settings (X, Y, Color, Size, Symbol, and log-axis toggles), and
restores them when the file is loaded again.

```sh
uv run longhaul optimize --config configs/sg13cmos5l_slow.toml \
  --opt configs/delay-example.optimize.toml \
  [--search MODE] [--jobs N] [--max-minutes MIN] [--out DIR] [--html] \
  [--strict] [--json]
```

`--search` overrides the problem's `optimize.search` (`batch` by default, or
`pattern`). `--jobs` overrides candidates in flight. The default comes from the
farm job cap, the explicit local cap, or half the local workers; the candidates
in a wave split its full slot budget (`batch = max(1, slots // candidates in
flight)`), locally and on the farm, and the reference point runs inside the
seed wave rather than alone before it.
`--out` chooses the output directory (refusing one that already holds
`candidates.csv`), `--html` adds `optimize.html`, `--strict` refuses a replay
whose recorded settings changed or lack a fingerprint, and `--json` prints only
the best-design document to stdout.

It prints each wave as it finishes and the winning design (illustrative
numbers; the current output also includes `log:`, `stop reason:` and `wrote`
lines). Each wave reports its points, average simulation slots busy against the
simulation slot budget (local slots, or the farm cap on LSF) and wall seconds;
the final line reports points solved (cached points), wall seconds per freshly
simulated point, waves and the run's overall slots busy:

```
log: /path/to/longhaul/runs/<run-id>/logs/optimize.log
wave 1 (seed): 25 points, slots 62% busy of 12, 7.6 s
reference: N=15 Metal4 buf_4 w=1 s=1 late variation delay 8.56 ns window 0 ps energy 4.218 pJ area 217.7 um2
best: N=3 TopMetal1 buf_16 w=1 s=1 | late variation delay 1.174 ns, window 0 ps, energy 2.237 pJ, area 136.1 um2, objective 0.1372
25 points solved (8 cached) · 0.4 s/point · 1 wave · slots 62% busy · stopped: exhausted
stop reason: the whole domain was evaluated
pareto: 2 designs
wrote /path/to/longhaul/runs/<run-id>/optimizations/<timestamp>-delay-example
```

`max_tran_ns` can be locked (above) or searched, like any other knob: put it under
`[free]` as a list or a range and drop it from `[lock]`. It is worth searching
because the delay is U-shaped in it — a loose limit picks few stages, a tight one
picks many, and the fastest design is usually in between. Across the 1,626 routes
with a full stage-count scan in this project's cache, the delay minimum sat
strictly inside the scanned range for 16% of them, by a median of 21% over the
loosest limit. The limit is part of the probe cache key, so each limit's probes
are distinct; changing it never reuses another limit's answer.

Anchoring `below_layer` and `above_layer` to `one_below` and `one_above` is
deliberate: they then follow each candidate layer across the whole stack
(clamping cleanly to `FOX` on the bottom-most layer and `none` on the top-most
layer), so every candidate is compared like for like. A concrete layer in those
keys is refused when freeing the routing layer would drop any freed layer,
naming the dropped layers and the fix (set the plane to a rule — `one_below`/
`fox` or `one_above`/`none` — or lock the layer); if every freed layer can use
it, it is allowed. When a lock omits either rule, the config's
raw default is inherited and keeps following each candidate layer instead of
freezing where the base happened to resolve it. `below_density` and
`above_density` are locked-only (never searched) because capacitance is monotonic
in metal density. `below_scale` and `above_scale` are lockable the same
way — a larger scale is always more capacitance, so they are never free
knobs, and putting either under `[free]` is refused saying so.
`cap_multiplier` in `[lock]` or `[free]` is refused as removed in 0.10.0,
naming `below_scale` and `above_scale` as its replacement. The same rules
apply in the GUI's fixed geometry, in a saved problem file, and in a Run.

### How the search runs

- **Candidates run in one pool.** One pool holds `jobs` candidates. The default is the enabled
  farm cap, the explicit local job cap, or half the local workers. Each wave
  hands its full slot budget down to the candidates in flight — locally and
  on the farm — as `batch = max(1, slots // points in the wave prefix)`, so
  the machine's local or farm cap is shared without oversubscribing. The
  reference point runs inside the seed wave. Pattern search and the internal
  barrier batch keep a wave barrier, publishing normalisers and decisions in
  submission order, so they stay deterministic; async batch has no wave
  barrier and decides by completion order with `finish_order` recorded in the
  raw journal. Cached probes answer without launching anything, and new
  probes are shared between concurrent candidates that need the same key.
- **The seed wave is a factorial.** With `layer` and `drive` free it evaluates
  every combination at the current width and spacing, which is where these
  knobs interact: a narrow wire on TopMetal1 and a wide one on Metal1 are not
  neighbours on a single axis.
- **Then a pattern search (`optimize.search = "pattern"`).** Around the best design it moves one step each way
  on every free numeric knob and to every value of each free categorical knob,
  all in one wave. An improving numeric move is extended up to four more steps
  in that direction; when nothing improves, the steps halve down to one grid
  quantum. Then the search restarts from a new unevaluated domain point, until
  the whole domain has been evaluated, the run is stopped, `max_minutes`
  elapses, or `abort_on_failure` stops it. There is no convergence tolerance and
  no simulation cap.
- **Batch search (`optimize.search = "batch"`, the default, or `--search batch`).** A domain of
  at most `3*Q` points (with `Q = max(1, slots // expected simulations per
  solve)`, starting at 3) is evaluated exhaustively in fixed order. Otherwise
  the first wave is the reference plus the seed factorial, filled to the slot
  budget by a seeded Latin-hypercube sample. The async scheduler then keeps the
  slot budget full at all times: whenever a point finishes, it updates the
  incumbent, trust-region counters and surrogates with that row and proposes a
  replacement for every free slot immediately; the incumbent's one-step pattern
  core and unclipped edge probes (`±2`, `±4`, `±8` grid steps and both grid
  ends) go first in the queue. There is one Gaussian-process model per metric
  on `log(metric)` for feasible rows plus a feasibility GP (Matern-5/2 ARD and
  categorical-overlap kernels, 500-row cap, probability >= 0.5); a candidate's
  score is the problem's weighted sum of reference-normalised posterior samples,
  with independent samples per metric. In-flight identities are excluded from
  proposals and hallucinated at the posterior mean for the fit. Of every
  cumulative proposal share `round(explore_fraction * n)` is global,
  alternating a whole-domain Thompson argmin (ignoring the trust region) and
  the unevaluated domain point farthest in encoded L2 from every evaluated or
  pending point (maximin, ties by the seeded RNG); the rest are trust-region
  proposals as before. Trust-region updates happen per `K = Q` finished points:
  side 0.5 starts, 3 successes double it (cap 1), `ceil(dims/Q)+1` failures
  halve it, and below one grid step with no improvement it resets for a fresh
  sample restart; the run never converges and ends only on the stop statuses
  below. A wave is now only reporting: every `Q` finished points logs one
  `wave N (async)` line and fires the wave callback. The original wave-barrier
  batch scheduler is kept internally for the benchmark comparison.
  Ordinal `drive`/`layer` are scaled by grid index, numeric
  `width_factor`/`spacing_factor`/`max_tran_ns` by value, and
  `vth`/`family`/`shielded` are one-hot. All random draws come from a hash of
  the problem TOML, so the run is reproducible given the same completion order:
  the raw journal records each row's `finish_order`, and a replay/resume uses
  that completion order (the GUI resume re-sorts restored rows by `finish_order`);
  already-evaluated identities are skipped.
- **Stop statuses.** `exhausted` (whole domain evaluated, replaces
  `converged`), `time_limit` (label "time limit reached"; in-flight points are
  cancelled and kept out of the results), `cancelled` (shown as "stopped" in the
  GUI; the CSV/JSON field stays `cancelled`), `aborted`, `no_feasible` and
  `infeasible` (whole domain evaluated, none feasible). `max_minutes` is a
  wall-clock limit in minutes; `[optimize] max_minutes` or `--max-minutes MIN`
  overrides it.
- **Ctrl-C.** The first Ctrl-C stops the run and prints `stopping (Ctrl-C again
  to quit now)`; finished rows stay and the run exits 130 after publishing
  candidates/best/pareto. A second Ctrl-C exits at once with 130, killing
  in-flight work and keeping the journal of finished rows. The human output
  ends with `stopped`; the stop status in CSV/JSON stays `cancelled`.
- **Every candidate is recorded**, including `cannot_meet`, failures and
  skipped combinations, so you can see what the search rejected.

### The objective and the Pareto front

The objective is `Σ weight · metric / reference`. The metrics are **late
delay** (`delay`), **arrival window** (`window`), energy, area and **signal
pitch** (`um_per_bit`, the routing width one bit consumes: `k * P` unshielded,
`2 * k_shield * P` shielded, where `P` is the layer's track pitch; wider
spacing or width raises `k`, an upper layer's larger pitch raises `P`). `delay` is
the worst-case bound that includes N-sigma variation; with `N = 0` or a
library without LVF data it is the measured base delay. `window` is
late − early, the uncertainty span the variation creates, and it is 0 at
`N = 0`. Each metric uses the locked
base design's positive value when available. If that value is missing or nonpositive,
the first positive value in a completed search wave supplies the reference
in candidate submission order. The reference then stays fixed for the run.
A metric contributes once it has a positive reference. With
`delay = 1, energy = 0.5`,
a one percentage point decrease in the delay ratio offsets a two percentage
point increase in the energy ratio.

The delay-optimal design is rarely the energy-optimal one, so every run also
writes the non-dominated eligible designs over delay, window, energy, area and
signal pitch as `pareto.csv` (rows without geometry use 0 for the signal-pitch
axis, keeping older four-metric tables equivalent). With Matplotlib installed
it also writes `pareto.png`. The GUI marks those rows in bold. Results tables
and exports include the `Spacing (× min)`, `Shielded`, `Signal pitch (µm/bit)`
and `Tracks / bit` columns (column picker ids `spacing_factor`, `shielded`,
`um_per_bit`, `tracks_per_bit`).

### The run directory

Without `--out` a run goes to
`<root>/runs/<run-id>/optimizations/<timestamp>-<name>/`:

- `optimize.toml`: the problem as run, with provenance (config, version,
  setting digests and the run fingerprint, candidate count). A run whose GUI
  weights changed while running records `[[optimize.weight_changes]]` tables
  (`after_points`, `weights`) beside the starting `[objective]`; loading and
  replaying the file applies them in launch order.
- `candidates.csv`: one row per evaluated candidate, written as it finishes;
  the raw journal carries `finish_order`, the completion sequence used to make
  async batch decisions and to replay/resume a run in the same order
- `pareto.csv`, `pareto.png` if Matplotlib is installed, and `optimize.html`
  when requested with `--html`
- `best.json`: the winning route, ready to paste into `longhaul solve` or the
  Solve tab; when live weights changed it is scored with the final weights and
  also lists `weights` and `weight_changes`

`--json` writes only the best design to stdout, as one document; every progress
line, wave summary and run path goes to stderr. A run stopped before a winner
exists writes no document at all and still exits 130.

Exit codes: 0 when a feasible winner was found and the run was not stopped or
aborted; 1 when no feasible design was found, when `abort_on_failure` stopped
the run as `"aborted"` (even if a winner exists), or for a `ConfigError`; 2 for
a bad problem file/`PlanError`, an out-of-domain `RouteError`, `OSError`, an
argparse error, an `--out` directory that already holds `candidates.csv`, or a
refused replay under `--strict`; 130 on Ctrl-C or a `cancelled` search, winner
or not (a `time_limit` stop is normal: exit 0 with a winner, 1 without).

### The Optimize tab

The GUI's third tab does the same search:

![The Optimize tab after a search, with the Pareto result highlighted in the table and plot](docs/images/optimize-tab.png)

A wider search over family, drive, width and routing layer fills the scatter plot: each dot is a simulated design, colored by stage count, with the Pareto front over the plotted axes drawn as the dashed line and the best design starred.

![A wider Optimize search: 24 candidates scattered over late variation delay and energy, with the Pareto front dashed and the best design starred](docs/images/optimize-scatter.png)

- **Import Solve tab parameters** replaces the snapshot explicitly, side routes
  included. The settings scroll; **Run optimization** stays pinned under them
  with **Apply new weights** beside it, and the file buttons and status line
  share the bottom bar with **Solve selected** and **Solve best**. The shared
  footer **Stop optimization** stops the run, keeping the finished candidates.
- **Fixed Parameters** is a heading over every anchored field, always shown,
  in the Solve tab's section order: length and N sigma (**Inputs**); via cuts
  (**Geometry**); the inline side-routes controls (**Neighbor Routes**); **Metal
  below** with the layer below, below density and below scale (**Below**);
  **Metal above** with the layer above, above density and above scale
  (**Above**); end load (**Load**); supply-pin resistance (**Supply**).
  Spacing is a searchable knob in **Search Parameters**. The Metal
  below/above checkboxes are views over `FOX`/`none` (the rules `fox`/`none`
  here): unchecked grays that plane's combo, density and scale. They are editable
  but never searched; Import replaces the route snapshot, side routes included.
  The detail panel has no Cap mult row; its Below/above row shows the density
  and scale together, e.g. `Metal3 (0.3, ×1.2)`.
- **Weighted Objectives** sits in the upper pane of a vertically resizable
  sidebar split above **Search Parameters**, **Fixed Parameters**, and
  **Optimization Settings** (drag the horizontal sizer bar between them to
  resize). It holds one weight per term. Each term is divided by
  the fixed reference design's value. Each weight has a fixed 0–1 slider with a
  0.01 step, an editable value and a live share (`w_i / Σw`). Late variation
  delay starts at 1.0, and the arrival window, energy, area, signal pitch
  (`µm/bit`) and worst transition at 0.0. When a set of weights in a loaded study exceeds the slider
  range, the GUI divides every weight in the set by its largest value to
  preserve the relative weights. This also applies to scheduled changes.
  All zero shows no shares (`—`) and keeps the existing no-objective error.
  While a run is active, dragging or typing edits the draft and updates the
  shares. **Apply new weights** becomes available when the draft weights
  differ from the active weights. Applying reflows the table, best and Pareto
  scores immediately with the frozen normalisers. It also rescales the pattern
  search or resets the async batch trust region around the new incumbent while
  in-flight points continue. A change is recorded once a solve point launches
  under it (two Applies before the next launch record only the second; Apply then Stop
  before any launch records nothing): the log gets one `weights changed
  at point N` INFO line, the status line shows `weights changed at point N`
  for 10 s, the run state and `optimize.toml` record
  `[[optimize.weight_changes]]` `{ after_points = n, weights = { ... } }`, and
  the final best, `best.json` and reports use the weights in force at the end
  and list the changes. Resume replays those recorded changes to restore the
  final scoring. The search space (locks, free knobs, grids, domain) cannot
  change live; stop and relaunch for that (the cache makes it cheap).
  After a run stops or finishes, **Apply new weights** re-ranks the designs it
  already solved: the table, the best design and **Solve best** follow the new
  weights, and the status line ends `ranked with the new weights`. Nothing is
  simulated or searched, and the run folder's files keep the run's own
  weights. **Run optimization** searches again under the new ones.
- **Search Parameters** lists every non-monotonic knob, **Max transition**,
  **Spacing** (default grid from `[wire.spacing_factor]`) and **Shielded**
  (`false`, `true`) included. Open a knob's padlock to search it and close it
  to select a fixed value. Numeric knobs have a **Range** (`min`, `max`,
  `step`) or **List** editor. Categorical knobs such as **Drive** have a
  checklist. A Boolean knob such as **Shielded** searches both values when
  unlocked and uses the value from its dropdown when locked. The neighbor
  switching group is editable when `shielded` is free or locked false, and
  greyed out when `shielded` is locked true.
- **Optimization Settings** holds the search name, **Search** (`Batch` by
  default, or `Pattern`), **Explore fraction** (the async batch global share in
  `[0, 1]`, default `0.1`; pattern search ignores it), **Candidates in flight**
  and **Max minutes** (optional; empty means no wall-clock limit), always shown.
- The run name, candidate count and state appear once in the header, and the
  bottom bar carries the live status line: while running it
  reads `running: 37 points solved (12 cached) · 4 points in flight · 22/24
  simulations · 18.2 s/point` (cached omitted when 0; `— s/point` until the
  first freshly simulated point). A point is one candidate solve; the 24 is the
  simulation slots the run may use (local slots: `local_max_jobs` when positive,
  else the local workers; on LSF `execution.lsf.max_jobs` — the same budget
  `run_wave` splits among points in flight). The 22 is simulations running
  right now, counted from start to end (cached answers are not simulations;
  stopped simulations count until they stop). The footer job report reads
  `37 points · 22/24 simulations`. A 1 s tick recomputes the recent rate over
  the last 10 freshly simulated points (cached and skipped points are instant
  and excluded), so a stall raises the reported seconds per point. The finished
  summary reads `done: nothing left to try · 52 points solved (12 cached) ·
  21.0 s/point · 91% of simulation slots busy` (`s/point` is run wall seconds
  divided by fresh points, omitted when there are 0 fresh; the slot share is
  the integral of running simulations over the integral of simulation slots,
  omitted when there is no timing data); stopped reads `stopped: 52 points kept · 21.0 s/point`;
  aborted keeps its reason suffix.
- The sortable results table keeps Pareto rows in bold and shows base delay,
  late variation delay, window and both whole-route sigmas alongside stages,
  energy and area. **Show** filters **Feasible**, **Failed** or
  **All** rows; hovering a cell of a rejected or failed row names the cap or
  failure.
- **Columns…** (after **Remove filters**) opens **Tools → Configure config.toml**
  on its **Optimize Table** page: a checkable, drag-to-reorder list of every
  table column (knob columns included) in configured order, with **Rank** always
  first and always shown. **Apply** changes the session; **Save to
  config.toml** writes `[gui] optimize_column_order` and
  `optimize_hidden_columns`. Dragging a column header reorders the table, and
  right-clicking a header opens a checkable column menu; both change the same
  in-memory layout, and Rank cannot be dragged or dropped past. The last
  visible non-Rank column cannot be unchecked. Hiding affects only the table:
  the scatter's X/Y/Color/Size/Symbol still list every column, filters on
  hidden columns keep applying and stay named in the status line, and sorting a
  hidden column falls back to Rank. The layout never affects probe keys,
  `run_settings` or the technology revision.
- **Solve selected** uses the row currently selected; **Solve best** and a
  double-click use the winning candidate. Both set the Solve tab to that exact
  route and **Max transition** and re-solve it. The status line says why the
  run ended: `exhausted` as "done: nothing left to try", `infeasible` as "done:
  no design meets the limit", `time_limit` as "time limit reached",
  `no_feasible` as "no feasible design found", `cancelled` as "stopped", and
  `aborted`.
- The scatter under the table (drag the divider between them to trade height)
  plots any two numeric columns, late variation delay against energy by default,
  each axis linear or **log**. **Color** takes any column (an ordered one,
  such as stages, as a scale), **Size** an optional physical magnitude and
  **Symbol** an optional discrete column; the
  key beside the plot explains the colours, the sizes, the symbols and the marks, so nothing
  covers the data. Hovering a dot shows a card with the plotted pair first, then
  the other measurements and the searched knobs, then the locked parameters.
- Selecting a row rings its dot and clicking a dot selects its row, both by
  candidate identity; the best design is a star, and when both axes are
  measurements a dashed staircase traces their two-axis front. The plot follows
  **Show**. Scroll zooms about the pointer, a drag pans, a right-drag zooms to a
  box, and a double-click or `F` shows every point again; a zoom
  survives new waves until an axis changes. Waves are coalesced at a bounded
  rate, so a burst of updates does not rebuild the table and plot per wave;
  selection and sort order survive a newer batch. Editing the draft leaves the
  accepted run and its summary on screen until the next run.
- **N sigma** is in the fixed parameters group and applies to this study; it is
  saved in the problem file, re-derives from cached probe sigmas, and is not an
  optimizer knob. The Solve and Sweep tabs each have their own N sigma control.
- **Save**, **Save as…** and **Load…** write and read the problem file.

Each results-table header except **Rank** has a small funnel. Clicking it opens
a filter for that column: a checklist with row counts for a discrete column
(Vth, Family, Drive, Layer, Stages), or inclusive min/max fields in the column's
display unit for a continuous one (with an option to keep rows that have no
value). A funnel is solid while its column is filtered. Every indicator follows
the rows that pass: ranks and the bold front rows are recomputed over them, the
best design (the scatter star and **Solve best shown**) is the best of them;
the scatter refits and draws only them, and the status line under the table reads
`showing 37 of 412 · 2 filters (Layer, Energy (pJ)) · bold = Pareto front over
late variation delay, window, energy and area (eligible designs)` (or
`412 candidates` followed by the same bold note, with no filter). A candidate's
score never changes with a filter: objectives stay
normalised by the run's reference design. **Remove filters** clears every
column filter at once and leaves the **Show** combo as it is; a popup's own
**Clear** removes just that column.

The Solve tab pauses while an optimization runs and comes back when it ends.

## Farm execution (LSF)

Solve, Sweep, Optimize and calibrate can run their simulations on an LSF farm,
including the per-cell drive-resistance deck. It is opt-in and off by default:
without an `[execution.lsf]` table (or with `enabled = false`) every operation
stays local. When enabled, the default is a
pool of long-lived pilot jobs (warm-filled to `max_jobs` at start, then sized
to demand up to that cap), holding the slot between simulations so a solve or
a wave does not pay LSF scheduling and dispatch latency for every simulation.
`pilot_idle_min` (default `10` minutes, `0` disables pilots) is how long a
connected pilot waits for its next request before exiting; `0` restores the
one-job-per-simulation path byte for byte. A single
solve gets all the configured slots (`max_jobs` on the farm or
`execution.local_max_jobs`/one per worker locally); a study solve receives
its share of the same slots. Run `longhaul doctor --config X`
(see [Diagnosing a config](#diagnosing-a-config)) to check this setup end to
end, including a real sample job, before a study does.

In the GUI, **Tools → Configure config.toml** opens the modeless settings
dialog (pages **LPE Reducer**, **Stage Search**, **Execution** and **Optimize
Table**, with **Reset / Apply / Save to config.toml / Close**). The **Stage
Search** page edits `solve.probe_window`, `solve.stimulus_ramp_ns`,
`solve.max_tran_range_ns`, `path.mesh`, `solve.tran_step_divisor` and
`path.mesh_rc_fraction`. Its **Execution**
page edits `spice.deck_timeout_min` (per-deck simulator timeout in minutes,
`0` = no timeout), enables LSF and edits every submission option, including
`pilot_idle_min`, `pilot_host`, `pilot_port` and `pilot_pending_limit_min`. Use
`execution.local_max_jobs` to cap simultaneous local simulator launches
independently of the farm cap. Set it to `0` for automatic scheduling (uses
the host's available worker slots, running independent Sweep points
concurrently); set it to `1` to run local Sweep points one at a time.

```toml
[execution.lsf]
enabled = true
queue = "example-batch"
project = "example-project"       # optional
max_jobs = 50                    # job slots: the window's total pilot pool in the GUI, one study's in the CLI
memory_mb = 1024                 # rusage[mem=...] reservation
timeout_s = 900                  # per simulation, queue wait included
# slots = 2                      # edge processes on one host (default 2)
# memory_limit_mb = 2048         # an enforced -M limit, separate from the reservation
# poll_interval_s = 5.0
# grace_s = 60.0                 # shared-filesystem visibility after DONE (one-job path)
# pilot_idle_min = 10.0          # pilot idle exit in minutes; 0 = one job per simulation
# pilot_host = "submit-host"     # address pilots connect to (default: submit host name)
# pilot_port = 0                 # 0 = OS-chosen; fixed port for firewalls
# pilot_pending_limit_min = 0.0  # bsub -ptl minutes when supported; 0 = off
# env = ["SPICE_LIB_DIR"]        # names forwarded to the job, never their values
# select = "type==X86_64"        # bare expression; select[...] comes first in -R
# stage_inputs = false           # one-job path: false reads the original files in place
```

Memory values are sent with an explicit `M` suffix, so the cluster's
`LSF_UNIT_FOR_LIMITS` setting never has to be copied into this file.

With the default `pilot_idle_min > 0`, `[execution.lsf]` warm-fills up to
`max_jobs` pilot jobs in one burst, one per slot, submitted in the background
as soon as a GUI session loads the config or a CLI
`solve`/`sweep`/`optimize` starts, so they can land while Liberty and wire
setup run. After that the pool sizes itself to demand: demand is the requests
queued or running in the pool (TCP and file-fallback alike; cancelling a
request removes it from demand at once), and the target is
`min(max_jobs, demand)`. Missing pilots are submitted in one burst while alive
pilots (connected plus submitted-not-connected) are below target. The initial
warm-fill pending pilots are exempt from release until the first request
arrives. Pilots connect to the advertised `pilot_host:pilot_port`. The host
defaults to the submit host's FQDN, or its hostname when the FQDN is a
localhost alias. A hostname uses a wildcard listener so its local resolver
entry can differ from the address seen by farm hosts. An IP literal or
localhost alias binds to that address. Port `0` lets the OS choose. The
session writes `<pool>/endpoint.json`
`{host, port, nonce}` and `<pool>/secret` (32 random bytes, mode `0600`) for
the file-queue fallback, and each pilot connects and proves it knows the
secret with an HMAC-SHA256 challenge-response handshake. TCP pilot
submissions pass an inline command to the scheduler shell, which starts
`<python> -m longhaul.farm_pilot --tcp HOST:PORT --nonce N --idle-min M
--pool-dir ...` with an allowlisted environment. The secret travels
only in the environment of the bsub process (`LONGHAUL_PILOT_SECRET`, hex),
never in argv and never in a file the TCP pilot must read. Messages are
length-prefixed JSON plus binary
blobs with an HMAC over their bytes, the pool nonce and per-direction sequence
numbers; peers that fail authentication or replay a message are refused with a
WARNING. After a pilot sends `hello` (pilot id, LSF job id, host, cpus), the
session pushes work over the socket when a request is queued (no queue poll, so
dispatch latency is one network round trip). Both sides heartbeat every 5 s.
Losing the connection or 60 s without a heartbeat makes the pilot kill its
simulation and exit at once; on the session side that requeues the running
request once, then fails it.

A work message carries `request.json`, the deck and every file under the run
root the decks reference (reduced cell netlists, wire/RC subckts). The pilot
writes them under its local `$TMPDIR` (LSF's per-job tmp, else `/tmp`),
rewrites the include paths, runs ngspice or Spectre locally, and returns the
measures and the small simulator log. Full artifacts (failed decks, logs, raw
output) come back over the socket only for failures, capped at 50 MB with a
truncation note. Files outside the run root (PDK models, `.lib`/`.include`
collateral) are never copied into the payload: they must be readable at the
same absolute path on the execution host, which each pilot checks and reports
(one WARNING naming the path per unreadable path; doctor reports them as
FAIL). **For TCP pilots the run root can therefore live on local disk** — the
probe cache still goes where `--root`/`$LONGHAUL_ROOT` says — and only the PDK
collateral outside it must be visible to the execution hosts. The inline
bootstrap needs no file under the run root. `-oo` still names
`<pool>/jobs/<name>/scheduler.log`; LSF creates it under the execution host's
own path, so with a local run root the submit host has no scheduler log (LSF
behaviour), and a pilot that exits before connecting is reported with its job
id, exit status and that path instead of hanging. The file-queue fallback is
different: it needs `<pool>` (`endpoint.json`, `secret`, `queue/`, `claimed/`,
`cancel/` and the heartbeat files) on a filesystem mounted at the same absolute
path on the execution hosts.

A pilot that cannot connect or authenticate within 30 s (3 tries) falls back to
the file queue automatically: it claims requests from `<pool>/queue/` by atomic
rename into `<pool>/claimed/<pilot>/` (re-opening the directory each poll and
ordering by sequence number) and writes its response atomically. File-mode
heartbeats are counters inside the files (`<pool>/session.heartbeat` and
`<pool>/claimed/<pilot>/heartbeat`); staleness is a counter unchanged for 60 s
of the reader's own monotonic clock, never a file time or cross-host wall clock
comparison. The session serves TCP and file-mode pilots at once and logs one
WARNING per pilot that fell back, with the reason. A pilot's scheduler wall
limit is `max(timeout_s, 12 h)`; it exits after `pilot_idle_min` with no work,
on `stop`, or when the session dies. The pool submits to its demand target in
one burst; connected idle pilots are left alone until they exit after
`pilot_idle_min`. When pending (submitted-not-connected) pilots exceed
`max(0, target - connected)` for 30 s (`PILOT_RELEASE_GRACE_S`, fixed), the
newest-submitted excess is released: cancelled with one batched `bkill`
(`cancel_many`, 200 ids per call; a scheduler without it gets one `cancel` per
id), recorded as ended (reason `released`) and never re-counted; a released
pilot that still connects is sent `stop` and exits. Each burst and release
logs one INFO line, e.g.
`LSF pilots: submitted 12 for 15 queued simulations (38 alive)` and
`LSF pilots: released 9 pending pilots (demand 3, 3 connected)`.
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
Cancelling a queued request removes it from the queue;
cancel reaches a running pilot as a message (or `<pool>/cancel/<request id>` in
file mode), and the pilot kills its own simulator process group and answers
cancelled. Closing a GUI session or exiting a CLI command sends `stop` and
`bkill`s every pilot still pending or running.

`bjobs` is used only for the rare case "a submitted pilot vanished before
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
on LSF) instead of a fabricated exit code).
Pending needs no `bjobs`: pending = submitted − connected − known ended (a
pilot that connected and later disconnected is ended). When
`pilot_pending_limit_min > 0` and the LSF supports `-ptl`, pilot submissions
add `-ptl <minutes>` (doctor reports support). While a pool exists the GUI
status bar shows `LSF pilots 38/50 running · 12 pending`, appending
`· 3 via files` when any pilot fell back, and the run log records pool changes
at INFO. Every scheduler call is logged at DEBUG with its command and id
count. Scheduler
timings from each request are recorded as provenance in `probes.jsonl`, never
in the numerical cache key, so local and farm runs reuse the same cached
probes.

With `pilot_idle_min = 0` the farm submits one `bsub` job per admitted,
uncached simulation and tracks it with `bjobs`; all active jobs share one
batched status call per `poll_interval_s` (chunks of 200), `bkill` cancels
only jobs this run submitted, including on timeout and cancellation, and
`stage_inputs` staging applies unchanged. `pilot_idle_min = 0` keeps the
one-job-per-simulation path unchanged; the same request validation, retry and
failed-deck packrat rules apply on both paths.

In a Sweep, every planned point is eligible from the start: point solves run
concurrently through the one run executor, and each point is reported as it
finishes. `max_jobs` caps pending plus running farm jobs across the whole
sweep, so freed slots refill from the next point's probes instead of waiting
for the current point to end. Concurrent points (on the farm, or with a
positive local cap) share the slots in flight:
`batch = max(1, slots // runnable points in the prefix)`. (In the GUI the cap
is the window's total, split between the running studies; in the CLI it caps
the one study.)
Cached probes submit nothing, and cancelling removes queued requests or cancels
running ones, keeping the points that already finished. With automatic local
scheduling, Sweep visits one route point at a time and that point uses all
local slots.

An LSF Optimize likewise keeps up to `max_jobs` candidates in flight. Before its
first probe, each point or candidate extracts its wire and cells on the submit
host (Magic, then the reducer); that local work is capped at half the machine's
workers however large `max_jobs` is, and only the simulations scale with the
farm.

The farm needs `bsub`, `bjobs` and `bkill` on the submit host and the same
Python environment and simulator on the execution hosts. Farm jobs and the
pilot pool always live under the run's own farm directory,
`<root>/runs/<run-id>/farm` under the launch umbrella
(`--root`/`$LONGHAUL_ROOT`, default `<launch-dir>/longhaul`; pilots use its
`pool/` subdirectory) — there is no configurable staging directory any
more (naming one in `[execution.lsf]` is a config error). With TCP pilots
(`pilot_idle_min > 0`) the run root may be on local disk: the bootstrap is
inline (no file under the run root is read), request payloads travel over the
socket and PDK/collateral outside the run root must be readable at the same
absolute path on the execution hosts — `longhaul doctor` checks that with its
1-pilot sample, including unreadable collateral paths. The scheduler `-oo` log
then lands on the execution host's local path, so the submit host cannot read
it; the pool reports a pilot that exits before connecting with its job id,
exit status and that path. The file-queue fallback needs the pool directory at
the same absolute path on the execution hosts; the one-job path
(`pilot_idle_min = 0`) likewise
launches from a directory on a shared filesystem mounted at the same absolute
path on the submit and execution hosts: the request points the worker at
staged input files by their absolute paths under that farm directory. For the
one-job path, staging
copies every file a deck references into the job directory; with
`stage_inputs = false` nothing is copied and decks point at
the originals by absolute path instead, so every model file (and anything it
includes) must be visible at the same absolute path on the execution hosts.
`select` adds a
host requirement as the first term of the `-R` resource string, e.g.
`type==X86_64` for hosts of one architecture. Each job/request directory lives
in a private (`0700`) tree there; failed directories are kept for their
scheduler logs and pruned after seven days, and successful ones are removed as
soon as the result is back. When a simulator fails on the farm, the worker
keeps that edge's deck and logs as
`<edge>.failed.sp`, `<edge>.failed.log` and, for Spectre,
`<edge>.failed.spectre.log`; they are also copied back into the probe's
quarantine under `probes/failed/`, and the error lists the logs after the
scheduler log.

Only the variables named by `env` (plus `PATH`, `HOME`, `PYTHONPATH`, `TMPDIR`
and `LSB_JOBID`) reach the worker: the one-job script and the pilot's inline
bootstrap both exec through `env -i`. The one-job path reads the configured
values from a private (`0600`) file; a pilot reads them from bsub's environment
(which also carries `LONGHAUL_PILOT_SECRET` for that job), never from argv and
never from the job spec or its log. A site whose LSF records the submission
environment as well should restrict that in its own LSF policy.

Ordinary CI needs none of that: the tests drive a fake scheduler. A real smoke
test (one probe, then a short study) is an opt-in check for a site with a farm
account.

## Results and JSON

`src/longhaul/outputs.py` defines one vocabulary — name, label, unit, group and
a function from a `SolveResult` to a value — that the results panel, the CLI
summary, the JSON and the sweep tool all read. That keeps them from disagreeing
about what a number means. Every name is a flat top-level key in `longhaul
solve --json`, alongside nested objects (`route`, `probe`, `settings`,
`facts`, `geometry`, `variation`, `probe_keys`, `failed`, etc.), so a script
never parses the summary text. Entries marked `plottable = False` are
panel/JSON-only (not sweep outputs); these include `delay_worst_s`,
`critical_edge`, `elmore_delay_s`, `worst_tran_stage`/`worst_tran_edge`, wire
`r_ohm_per_um`/`c_*_f_per_um`/`r_total_ohm`, `min_space_um`/`track_pitch_um`,
`vdd_v`, `ir_drop_v`/`ir_drop_stage`/`ir_drop_edge`, the RC component rows,
`via_r_stage_ohm`, and the polarity entries. `um_per_bit` ("Signal pitch",
`um/bit`) is plottable and participates in the Optimize objective and Pareto
front.

### RC

The **RC** group says what the route's wire presents, in two forms:

- **Raw C:** the wire capacitance as extracted at the route's geometry and
  densities: coupling + below + above + substrate, with no plane scale
  applied.
- **Effective C:** what the simulation uses. Only the planes are
  scaled — below by `below_scale` and above by `above_scale`; substrate and
  coupling stay as extracted. The coupling is lateral between the victim
  and the explicit neighbor wires, also unscaled. The
  effective detail closes with the scales in force —
  `below x 1.2, above x 1.1; substrate and coupling as extracted`, naming
  only the scales that are not 1, or `as extracted` when both are 1; whenever
  a probe is active it also appends `; the cycle deck simulates the neighbors`.

It lists both for the whole route (`Raw C, route`, `Effective C, route`) and per
stage (`Raw C / stage`, `Effective C / stage`), where a stage is the route over
the solved N. The effective per-stage value is broken into its parts:

- `Coupling, both sides`: to the two same-layer neighbors;
- `Below: <layer> at <density>%`: to the stripes of the layer below; with FOX
  below it reads `Below: FOX` and includes everything that reaches the substrate;
- `Above: <layer> at <density>%`: to the stripes of the layer above; hidden when
  there is no layer above and the backend reports nothing there;
- `Substrate, between the stripes below`: what reaches the substrate between the
  stripes of a metal layer below;
- `Above + below`: shown instead of the three above when the wire-RC backend
  reports ground cap without splitting it.

`Load / stage` adds the next cell's input pin to the effective wire C per stage.
`Wire R / stage` is the wire alone, at the corner temperature; `Via R / stage`
is a middle stage's up-via plus down-via. Each row's tooltip gives its
breakdown, and for the via row how the last stage differs. Total route R
(`r_total_ohm`) stays in the JSON and the sweep CSV but is not listed.

The panel's numbers come from the same wire model the deck is built from, and
the tests check that the deck's own R and C elements add up to them.

In JSON mode stdout carries one document and nothing else: progress, warnings,
the human summary and the log path all go to stderr, for `solve` and for
`optimize` alike. A command that has no result to report writes no document.
`sigma_multiplier` records the N in force, and the probe object carries the
per-stage 1σ arrays (`stage_sigma_*`).

The names are:

| Group | Names |
|---|---|
| timing | `delay_rise_s`, `delay_fall_s`, `delay_worst_s`, `delay_per_um_s`, `worst_tran_s`, `elmore_delay_s`, `worst_tran_stage`, `worst_tran_edge` |
| variation | `delay_base_s`, `delay_early_s`, `delay_late_s`, `sigma_early_s`, `sigma_late_s`, `window_s`, `critical_edge` |
| structure | `n_stages`, `stage_length_um`, `cells`, `area_um2`, `area_per_mm_um2`, `route_area_per_mm_um2` |
| energy | `energy_rise_j`, `energy_fall_j`, `energy_cycle_j`, `power_per_ghz_w`, `energy_per_mm_j`, `ideal_ratio`, `leakage_w` |
| supply | `vdd_v`, `cell_vdd_min_v`, `ir_drop_pct`, `ir_drop_v`, `ir_drop_rise_pct`, `ir_drop_fall_pct`, `ir_drop_stage`, `ir_drop_edge` |
| rc | `c_raw_total_f`, `c_total_f`, `c_raw_stage_f`, `c_stage_f`, `c_couple_stage_f`, `c_below_stage_f`, `c_above_stage_f`, `c_sub_stage_f`, `c_ground_stage_f`, `load_stage_f`, `r_stage_ohm`, `via_r_stage_ohm` |
| wire | `r_ohm_per_um`, `c_f_per_um`, `c_ground_f_per_um`, `c_couple_f_per_um`, `r_total_ohm`, `min_space_um`, `space_um`, `um_per_bit`, `tracks_per_bit`, `track_pitch_um` |
| polarity | `polarity_fix`, `polarity_alt_delay_s` |

Sweep files written before the rename may still list `gap_um` or `min_gap_um`
in their `outputs` list; they load and plot the new `space_um` and
`min_space_um` names (axis/fixed parameter names do not accept the old
aliases).

## Cache and run directories

Every CLI invocation creates a fresh run workspace under an umbrella root taken
from `--root PATH`, else `$LONGHAUL_ROOT`, else `<launch-dir>/longhaul`:

The time in a run folder's name is local time, as in its logs.

```
<root>/runs/<YYYYMMDD-HHMMSS>-<pid>/
  cache/          # probes.jsonl, solves.jsonl, probes/<key>/, drive/<key>.json, seed-probes/, magic/, lpe/, lpe_views/, lpe_reduced/
  logs/           # one log per invocation (<command>.log); GUI uses gui.log + study logs
  tmp/            # scratch, matplotlib config, doctor staging
  assets/         # space-free symlink aliases for paths containing spaces
  farm/           # LSF job/request directories and the pilot pool (farm/pool)
  sweeps/         # timestamp-name sweep run directories
  optimizations/  # timestamp-name optimize run directories
```

`run_dir.py` consults neither `$XDG_CACHE_HOME` nor `~/.cache`. Separate CLI
invocations get separate run directories and therefore isolated probe caches
unless the GUI attaches them with `gui --cache-from`: cache reuse happens
within one invocation (e.g. repeated probes in a solve/sweep/optimize run),
within a GUI session, via `longhaul gui --resume` (which reopens the existing
run directory and cache), or read-only from earlier runs via `longhaul gui
--cache-from PATTERN ...` (see [`longhaul gui`](#longhaul-gui)). `cache-from`
reads only `probes/<key>/`, `drive/`, `seed-probes/` and `solves.jsonl`; it
never writes into an attached cache. The `cache/` directory holds:

- `probes.jsonl`: one line per newly simulated probe (route, settings, N,
  delays, transitions, energy, plus farm execution provenance when applicable);
  `gui --cache-from` reads it (and `probes/<key>/`) from other runs, read-only
- `solves.jsonl`: one line per solve that returns, including cancelled and
  failed ones (route, limit, status, settings, and the key of every probe used
  and whether it came from cache). A route rejected as invalid, or a solve that
  **raises** before returning (for example a Magic timeout during the warm-up),
  is not recorded.
- `probes/<key>/`: the run directory of each probe, with `probes/failed/` for
  rejected runs and unreadable entries (published probe files: `cycle.sp`,
  `cycle.log`, `cycle_wave.dat`, `result.json`, `key.json`; farm runs add
  scheduler/packrat artifacts)
- `drive/<key>.json`: one measured cell's drive resistance and its delay/load
  record, keyed by the cell and drive-deck inputs with the same alias/cache
  canonicalisation as probes; a failed measurement moves its deck and log to
  `drive/failed/` and names them in the `ConfigError`. `--cache-from` reads
  these files read-only too.
- `seed-probes/<key>.json`: cached coarse-search crossings, read through from
  attached caches but only written into this run's own cache
- `magic/<key>.json`: extracted wire capacitances
- `lpe/<key>.spice`: LPE cell netlists extracted by Magic, one per cell
- `lpe_views/`: per-cell views split from `spice.lpe.prebuilt_libraries`
- `lpe_reduced/<key>.spice`: the same netlists after RC reduction

The settings recorded with each probe and solve are the config-only inputs,
one digest of the input files, the tool identities, the config path and the
technology revision. A study records those digests too, and beside them a
versioned **run fingerprint** of the resolved run inputs: how far the stage scan
may go, the defaults and grids every route inherits, and the technology
revision. The fingerprint decides whether a recorded study is still the same
experiment; the probe key decides whether a probe is still valid.

A probe's cache key is the digest of four parts: the simulator's identity
string; each deck's text and measurement/waveform metadata; the content of
every file those decks read (the `.include`, `.lib` and `pre_osdi` closure,
including files reached through a model library); and the post-processing
inputs longhaul reads outside the simulator (route, N, max transition limit,
PVT, thresholds, wire model, end structure and the cells used). The stimulus ramp reaches the key through the pre-driver deck text on the
no-limit path; `max_tran_ns` reaches it through the limit ramp into the
pre-driver; the resolved
automatic transient step and mesh piece count reach it through the deck text
too (including the layer-resolved values and coarse-measurement lookup);
`solve.max_tran_range_ns` is a GUI/check range only and never enters it. See
[Cache identity details](#cache-identity-details).

The max-transition limit is part of the key (see above), so each limit's
probes are distinct. The variation multiplier is not: changing `[variation]
sigma` re-derives the bounds from the sigma arrays already recorded in the
probe.

### The technology revision

`Tech.revision` identifies the technology one logical run reads: the content of
every configured file with everything those files include, including the
prebuilt LPE sources and the order of their search directories, both tool
builds, and the config-only settings that reach a simulation. It is a digest,
taken when the `Tech` is loaded; it is recorded with every probe and solve and
gates publishing under one run, but it is not part of the probe key.
`cache.TECH_REVISION_VERSION` records
the revision format, so a revision taken by an older longhaul is never compared
with one taken by a newer one; it was bumped when prebuilt sources joined the
identity, and again when file digests moved to the parsers.

- `Tech.begin_run()` opens the next logical run: it reads the file and tool
  identities again, re-derives the revision and, when the revision moved, drops
  the memoised cell netlists so the new run extracts and reduces them again
  under its own identity. A Solve, Sweep or Optimize run should call it once, at
  its boundary; every probe of that run then keys on one revision. Each
  `longhaul solve`, `longhaul sweep` and `longhaul optimize` calls it before it
  plans or probes anything.
- `Tech.changed_inputs()` lists the files whose content no longer matches the
  snapshot the revision was taken from, transitive includes included.
- A probe refuses to serve a cached result, and refuses to publish a new one,
  when `changed_inputs()` is not empty: a mid-run change to a file or to
  anything it includes stops the run with a `ConfigError` naming the files
  rather than publishing a result under an identity its inputs no longer have.

### Cache identity details

A probe's key covers only what determines its stored result. Each published
probe writes its parts to `key.json` beside `result.json`, so two misses can be
explained by diffing two files; a cached probe without `key.json` is still a
hit, and nothing in longhaul reads it. The key deliberately leaves out the
global file snapshot, the technology revision, the wire-RC backend identity,
resolved track geometry, and config settings that do not reach a deck or the
post-processing: a byte-identical simulation hits the cache however the rest
of the technology moved. A simulator plugin's identity is an opaque string of
its own choosing (for example a hash of the tool binary), compared and never
parsed; longhaul adds its own version and a key-format version
(`PROBE_KEY_VERSION`) to the key. The run's own cache directory (where the
reduced cell netlists live, under `lpe_reduced/`) keys as the fixed token
`$LONGHAUL_CACHE` in both the deck digest and the `files` map, the way asset
aliases are dealiased; those files are content-named and their digests stay in
the key, so two runs with identical inputs compute the same probe key and
`gui --cache-from` can reuse it. A deck is hashed with its comment and blank
lines removed, so adding or rewording comments never changes the key; an
element, card or `$&` measurement line still does.

A file's content is identified by the digest its parser computes in the same
read that parses it: Liberty, LEF and SPICE files, the whole include closure
included, carry the BLAKE3 digest open-eda-file-tools returns, so longhaul
reads each of them once per process however many identities need it.
Binaries (OSDI modules, GDS, the reduction tool) and Magic's technology files
are hashed with sha256. Each digest names its algorithm (`blake3:...`,
`sha256:...`). A file is read again only when its stat identity (device,
inode, size, modification and change times) moves.

- A cell with a prebuilt `<cell>.spice` is read from the first configured
  `spice.lpe.prebuilt` directory that holds it; a source appearing in an earlier
  directory, or two directories swapping order, selects a different source and
  therefore a different revision. A reduced netlist is keyed by its source and
  every file that source includes, with relative includes resolved against the
  file that names them, so a change to an include rebuilds the reduction.
- An LPE netlist's key includes the **requested port order**, because the
  `.subckt` line is rewritten to it and the deck wires the cell by position.
  Two orders for one cell are two cached netlists, and a reduced netlist derived
  from one is never served for the other. `Tech.cell_netlists` also refuses a
  netlist whose `.subckt` does not lead with the ports the catalog wires.
- A capacitance record that is missing, malformed, incomplete, carries an
  unexpected field or holds a value that is not a finite number is a cache
  miss: Magic extracts again and the replacement is published atomically over
  the bad file.

## Tests

```sh
uv run pytest -m "not slow"   # fast tier: needs no ngspice, Magic, cargo or PDK (tool identities are stubbed)
uv run pytest                 # both tiers: adds the tests that run ngspice and Magic
uv run pytest -n0 --pdb       # serially, to debug one failure
```

The suite runs in parallel (pytest-xdist), one worker per physical core the
process may use (`tests/conftest.py`). On a 12-core desktop the fast tier
(`-m "not slow"`, about 2640 tests) takes about 25 seconds and both tiers
together about 3 minutes; the slow tier is the simulation-backed tests (real
solves, calibration, convergence, energy). Run the fast tier while editing and
both before a commit. Any single test is stopped after 900 seconds
(`--timeout N` to change it, `--timeout 0` to turn it off), which leaves room
for much slower hosts.

Every fixture reads the vendored demo subset under `src/longhaul/demo/`, not
`~/pdk`, so the fast suite runs on a machine with no IHP PDK installed. Only
slow tests shell out to ngspice and Magic; the fast tier stubs tool identities
and simulation/extraction backends (and its guard fails a non-slow test that
tries to launch the real tools). The vendored `lsf-emulator` 0.4.0 backs the
slow farm tests, including emulated-host hidden output paths for
`-o`/`-oo`/`-e`/`-eo` and `bsub -ptl` / queue `PEND_TIME_LIMIT`.

`tests/test_packaging.py` checks that importing the CLI pulls in no Qt or
plotting module, that those packages stay optional, that the locked PyQt6
wheels are tagged for glibc 2.28, that every vendored binary stays within that
floor, that `vendor/wheels/` carries the pinned offline wheels and the built
sdist includes the wheelhouse, and that the wheel carries the expected native
platform tag/assets. The separate clean-install check, including the
`xvfb-run` xcb window check, is `scripts/smoke_install.sh`, described under
[Quick start](#quick-start).

The slow convergence tests check that results do not change by more than 0.5%
when the π-segment length or the transient time step is refined, at a long
point (`buf_4`, 3000 µm) and a short one (`inv_4`, 50 µm).
`tests/test_energy.py` checks the energy sanity bounds on real ngspice:
positive energies that add up, the ideal ratio on a short and a long route, and
the leakage magnitude.

## Project layout

```
src/longhaul/
  cli.py            command line: check, solve, calibrate, doctor, sweep, optimize, gui, demo
  solve.py          the smallest-passing-N search
  probe.py          one probe: the cycle deck, cache, waveform decimation
  deck.py           shared SPICE/deck rendering helpers
  active_deck.py    the cycle deck circuit (victim, neighbors, outer routes)
  transient.py      transient backend interface and retry machinery
  spectre.py        Spectre deck/runner/PSF backend
  psf.py            PSF ASCII parser
  meas_dialect.py   native measurement renderers (ngspice, HSPICE)
  measure.py        measurement evaluation and waveform signals
  model.py          RouteInputs, the π wire model, the Elmore estimate
  sides.py          side-route settings and validation
  tech.py           config + catalog + stack + tool identities
  config.py         the TOML schema and validation
  config_update.py  tracked-option reporting and `check --update`
  run_dir.py        launch umbrella and per-run workspace layout
  catalog.py        Liberty → selectable cells
  liberty.py        find and load Liberty sources
  drive.py          measured cell drive resistance (cached tiny deck, study executor)
  techlef.py        LEF layers and vias
  magic_cap.py      wire R/C from Magic extraction
  magic_rules.py    Magic tech rules
  lpe.py            cell extraction and RC reduction
  lpe_library.py    multi-cell prebuilt library splitting
  reduce.py         the vendored reducer's interface
  ngspice.py        run decks, parse measurements, cancel
  execution.py      local/LSF probe executor seam and run_executor
  lsf.py            LSF scheduler client/executor
  pilot.py          LSF pilot pool (TCP server, file fallback) and executor
  pilot_protocol.py pilot framing, HMAC challenge-response and sequence checks
  pilot_payload.py  portable request inputs (run-root payload, include rewrite)
  farm_worker.py    one-shot farm request worker
  farm_pilot.py     long-lived pilot worker loop
  outputs.py        one vocabulary for every number
  sweep.py          sweep planner/runner; sweep_spec.py schema; sweep_io.py exports
  optimize.py       optimizer search; optimize_spec.py schema; optimize_io.py exports
  batch_search.py   optional batch trust-region search with a GP surrogate
  calibrate.py      per-layer tech-node step/mesh calibration
  doctor.py         config/load/probe/farm diagnostics
  variation.py      LVF sigma and variation summaries
  gui/              PyQt6 interface, Solve, Sweep and Optimize tabs, report assets
  demo/             packaged demo config, PDK subset, OSDI and reducer binary
tests/              fast and slow tests
configs/            shipped TOML configs (including delay-example.optimize.toml)
vendor/             pinned RC reducer subtree and vendor/wheels/ offline wheelhouse
docs/               config-guide.md, spectre-bringup.md, design, plans and studies
```

## Known limitations

- LVF support covers `ocv_sigma_cell_rise` / `ocv_sigma_cell_fall` only.
  Transition variation and the moments-based groups (skewness, kurtosis,
  mean-shift) are not modelled. The bundled variation library is synthetic
  development data, not silicon characterization.
- The cycle deck's stop time is fixed by the period: the quiet window plus
  two periods. A stage count whose signals cannot settle inside a
  half-period is infeasible at that period and is skipped, not retried
  longer; a probe is accepted only when all delays and transitions are
  finite and the transitions positive.
- With the default `magic` wire-RC backend, wire capacitance comes from Magic
  extraction of a three-wire test structure, so it models a wire with
  neighbours on both sides, not an isolated one. A site `rc.backend` supplies
  its own RC model instead.
- Every solve uses the bundled reducer binary when `[spice.lpe.reduce] algorithm`
  is other than `none` (overridable with `$LONGHAUL_REDUCER`; the subtree
  rebuilds as shown above).
- The stage count is the first that meets the transition limit, not the
  delay-optimal one. If the limit is loose, a longer route may be able to use
  fewer, slower stages; lower the limit to explore that trade.

## License

MIT. See [LICENSE](LICENSE).
