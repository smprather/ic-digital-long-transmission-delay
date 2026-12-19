# Waveform Tools (`waveform_tools` / `waveform-tools`)

`waveform_tools` reads nutmeg files: the simulation output format
ngspice writes as `.raw`. A file holds one or more plots. Each plot
declares variables (time, voltages, currents, frequency, ...) and
then their values at every sweep point, either as ASCII `Values:` or
as a `Binary:` section of little-endian doubles, real or complex.

This is measured output data, not a netlist. It is deliberately a
separate package from `spice_tools`. The reader lives in
`core/src/nutmeg.rs`; the pyo3 layer in `src/nutmeg.rs` only exposes
that model. Window statistics, expressions, and derived measures
live in the Python layer at `waveform_tools/measure.py`. Reference
notes are in [`waveform/README.md`](waveform/README.md).

## Python API

```python
import waveform_tools

waveform = waveform_tools.parse("sim.raw")
waveform.title                    # str | None (first plot's Title:)
waveform.date                     # str | None
waveform.plots()                  # list[NutmegPlot], file order, all kept
plot = waveform.plot(0)           # or waveform.plot("Transient Analysis")
plot.name                         # Plotname:
plot.complex                      # Flags: complex
plot.points                       # point count
plot.variables()                  # list[NutmegVariable]: .name, .kind
series = plot.variable("v(out)")  # last match wins; KeyError if absent

series.name, series.kind, series.axis_name
series.values()                   # [float | complex], point order, as written
series.axis_values()              # first variable's values

series.value_at(1.5e-6)           # linear interpolation; outside -> ValueError
series.event(0.9)               # first crossing, either direction
series.event(0.9, direction="rise", start=1e-6, stop=5e-6)
series.all_events(0.9, direction="fall")
series.minimum(), series.maximum(), series.first(), series.last()
series.magnitude()                # complex series only -> real series
```

Unreadable files raise `OSError`. Malformed files raise `ValueError`
naming the plot and location: header counts are cross-checked against
the data actually present before any allocation is sized from them.

## Measurements

- `value_at(x)` linearly interpolates between bracketing axis points.
  An exact axis point returns its exact value. Outside the axis range
  is a `ValueError`. Nothing is clamped or extrapolated.
- `event(threshold, direction="cross", start=None, stop=None)` is
  one measurement: the first axis position where the series passes
  `threshold` while moving in `direction` (`"rise"`, `"fall"`,
  or `"cross"` for either slope), inside the optional axis window.
  `all_events(...)` returns every such position in file point order.
- A crossing is a sign change of `value - threshold` along the axis.
  Points exactly on the threshold count once, at the first such
  point, only when the signs on both sides differ. Flat runs on the
  threshold and tangent touches are not crossings. Direction is the
  slope dy/dx, so it stays correct on a decreasing axis.
- The axis must be finite and strictly monotonic (either direction).
  For a complex plot the axis is the real part of its first variable;
  any nonzero imaginary part makes measurements raise `ValueError`.
  Crossings and extrema need real series; use `magnitude()` first.
- Values are never resampled or converted. They stay as written.

## Signal measurements (`waveform_tools.measure`)

`Signal` wraps a series or an expression result as a
piecewise-linear function on the plot axis. The vocabulary
follows SPICE `.MEAS`: windows replace `FROM`/`TO`, event counts
replace `RISE=n`, and derived results are plain Python values
instead of `PARAM` strings.

```python
from waveform_tools.measure import Window, get_signal, ns, signals

voltages = signals(plot, kind="voltage")   # case-insensitive kind filter
v12 = get_signal(plot, "v(1)") + get_signal(plot, "v(2)")
v12.average(Window(ns(1), ns(2)))          # weighted mean, 1ns..2ns
first = v12.event(0.9, direction="rise")           # Crossing(x, threshold, direction)
second = v12.event(0.9, direction="rise", nth=2)   # SPICE RISE=2
v12[1.5e-6]                                # value_at by index
v12[Window(1e-6, 2e-6)]                    # slice by window
```

- Statistics (`average`, `integral`, `rms`, `stdev`) integrate
  trapezoidally with interpolated window edges, so non-uniform
  axes stay correct. `average` divides by window width and is
  not a sample mean. Zero-width windows raise `ValueError`.
  `median` is a sample median over the window slice.
  `minimum_in` and `maximum_in` return `Extremum(x, value)`.
- Events return `Crossing` records. `crossings` and
  `all_events` list them all. `event` returns one and raises
  `NoEventError` when absent. `event_after` starts the search
  at an axis position (the `TD` role). `crossing_between(a, b)`
  crosses two signals against each other at difference zero.
- Derived timing: `rise_time` and `fall_time` (fraction levels
  of the window span), `pulse_width` and `pulse_widths`,
  `period` and `periods`, `duty_cycle`, plus `delay` and
  `delay_between` for trigger/target pairs. Frequency helpers:
  `peak`, `bandwidth(level_db=-3.0)`, and `gain_db_at`.
- Transforms return new signals: `abs`, `magnitude`, `phase`
  (per point, no unwrapping), `real`, `imag`, `db`,
  `derivative`, and `cumulative_integral`. `abs` inserts a
  virtual zero point at each interpolated crossing, and
  `magnitude` inserts the closest-approach point of each
  complex segment, so minima and averages stay exact under
  the piecewise-linear model. Other transforms stay
  sample-wise between points.
- Arithmetic needs a shared axis range and never mixes real
  with complex. Refined axes resample by interpolation, which
  is exact for piecewise-linear signals. Every `Signal`
  method has a module function twin taking the signal first.
- Axis bounds stay in file units. The `ns`, `us`, `ms`, `hz`,
  `khz`, `mhz`, and `ghz` helpers only scale inputs for
  readability. `Report` optionally collects named results.
  There is no string expression language; operators are the
  expression language.

## No-event handling

No event is a designed outcome, distinct from a failed measurement:

- `series.event(...)` raises `waveform_tools.NoEventError`, a
  subclass of `LookupError` (not `ValueError`), when the window holds
  no matching crossing. Its message names the series, threshold,
  direction, and window.
- `series.all_events(...)` returns `[]` for the same window and
  never raises for no-event.
- Failures to measure at all (bad axis, bad window, complex series
  where a real one is needed, non-finite values in the window) raise
  `ValueError`. Branch on the type: `LookupError` means searched,
  not found; `ValueError` means cannot search.
- The CLI `measure --event` follows the same rule: no event exits
  non-zero with a one-line error. It never prints a guessed position.

## CLI

```bash
waveform-tools summary sim.raw
waveform-tools variables sim.raw                 # TSV: index, name, type
waveform-tools variables sim.raw --plot 1        # or --plot "AC Analysis"
waveform-tools measure sim.raw v(out) --at 1.5e-6
waveform-tools measure sim.raw v(out) --event 0.9 --direction rise --from 1e-6
waveform-tools measure sim.raw v(out) --min
```

Multi-plot files require `--plot` for `variables` and `measure`
(integer index tried before name). Single-plot files need none.

## Scope limits

- Modern ngspice hybrid layout only (ASCII header, then `Values:` or
  `Binary:`). The 1986 pure-binary struct format is not read.
- No gzip, no writing files back, no plotting, no FFT. Series
  values are never converted; `Signal` arithmetic resamples
  only by exact piecewise-linear interpolation.
- Future formats (VCD, FST, ...) would join as sibling readers in
  this package with their own storage. Event-based digital formats
  are never squeezed into the analog series container used here.
