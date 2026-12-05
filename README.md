# longhaul

longhaul computes how many repeaters (buffer stages) a long ASIC route needs,
and the resulting delay. It builds an ngspice deck of the route on the IHP
SG13CMOS5L standard cells (buffer chain, distributed RC wire, via and supply
resistance), simulates it, and searches for the smallest stage count N whose
worst stage transition is within a maximum limit. Wire capacitance comes from
Magic extraction. Results are cached, so repeated queries are fast.

## Prerequisites

- [uv](https://docs.astral.sh/uv/)
- A sibling checkout of `open-eda-file-tools` (the project depends on it as an
  editable path dependency, `../open-eda-file-tools`; the shipped config
  expects it at `~/open-eda-file-tools`)
- ngspice 46
- Magic 8.3
- The IHP Open PDK at `~/pdk`
- The OSDI files in `~/SG13CMOS5L-custom-cells/tech/osdi`

After pulling `~/open-eda-file-tools`, rebuild its compiled extension:

```
uv sync --reinstall-package open-eda-file-tools
```

## Install

```
uv sync
```

## Usage

All commands take `--config`; the shipped config is
`configs/sg13cmos5l_slow.toml`.

```
# Check that the tools, PDK and OSDI files are found
uv run longhaul check --config configs/sg13cmos5l_slow.toml

# Solve for the repeater count of a 3000 um route
uv run longhaul solve --config configs/sg13cmos5l_slow.toml --set length_um=3000

# Override any route input (repeatable), set the limit, get JSON
uv run longhaul solve --config configs/sg13cmos5l_slow.toml \
  --set length_um=5000 --set layer=Metal5 --max-tran-ns 0.4 --json

# Open the GUI
uv run longhaul gui --config configs/sg13cmos5l_slow.toml
```

### GUI

- Cell controls choose the threshold-voltage flavour, cell family and drive
  strength of the repeater.
- Sliders snap to a quantum, with a tick at every quantum and a value label
  under the major ticks (wire width and spacing factors, capacitance
  multiplier, supply-pin resistance and the max transition). The quanta are
  the `step` keys in the config and `solve.max_tran_step_ns`. Arrow keys move
  one quantum and PageUp/PageDown move one label. Each continuous slider has
  an editable max box next to it, which snaps to the grid, to widen or narrow
  its range.
- Via-cut radio buttons choose the number of via cuts.
- The end-load checkbox switches the load on the last stage on or off.

Each change cancels the running solve and starts a new one after a short
debounce, so dragging a slider does not queue up simulations.

## Cache

Simulation results live in `$XDG_CACHE_HOME/longhaul/`, or
`~/.cache/longhaul/` when that is unset, empty or relative. It holds:

- `probes.jsonl`: one line per newly simulated probe (route, settings, N,
  delays, transitions)
- `solves.jsonl`: one line per solve request, including cancelled and failed
  ones (route, limit, status, settings, and the key of every probe used and
  whether it came from cache). A route rejected as invalid is not recorded.
- `probes/<key>/`: the run directory of each probe, with `probes/failed/` for
  rejected runs and unreadable entries
- `magic/<key>.json`: extracted wire capacitances

The settings recorded with each probe and solve are the config-only inputs,
one digest of the input files, the tool identities and the config path.

A probe's cache key hashes:

- the route and N;
- the rise and fall decks as generated, with the stop time left out, which
  covers the config-only settings and the extracted wire capacitance;
- the content of the Liberty, LEF, netlist, OSDI and Magic tech files, and of
  the model libraries with everything they include;
- the ngspice build with its spinit and `~/.spiceinit`, the Magic build, and
  the longhaul version.

The max-transition limit is never part of it, so changing the limit reuses
earlier probes.

## Tests

```
uv run pytest -m "not slow"   # fast; needs no ngspice or Magic
uv run pytest                 # includes slow tests (ngspice, Magic, the PDK)
```

The slow convergence tests check that results do not change by more than 0.5%
when the pi-segment length or the transient time step is refined.

## Known limitations

- `[experimental] pull_ohms` is an experiment hook that adds a pull resistor
  from each stage's ground to true ground. It is off (0) by default and is not
  validated.
- The first transient stop time is an estimate: the wire's RC plus the
  driver's Liberty resistance charging each stage. When a measurement is
  missing, the probe doubles the stop time, up to 64 times the estimate; the
  retry carries the correctness, and a probe is accepted only when all delays
  and transitions are finite and the transitions positive.
- Wire capacitance comes from Magic extraction of a three-wire test structure,
  so it models a wire with neighbours on both sides, not an isolated one.
