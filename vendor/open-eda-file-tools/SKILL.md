---
name: open-eda-file-tools
description: Work with Rust-backed Liberty, LEF, DEF, SDC, SPEF/DSPF, SPICE, and nutmeg waveform files through the open-eda-file-tools Python packages and CLIs. Use for parsing, querying, measuring, converting, or writing any of these EDA formats, and for extending the parsers themselves.
---

# open-eda-file-tools

One distribution ships several Python libraries and CLIs over a
shared plain-Rust core (`core/`), wrapped by a thin PyO3 layer
(`src/`, module `liberty_tools._native`).

## Start here

Read `docs/ai-api.md` first. It is the single-page, token-dense
reference for every package, signature, CLI invocation, and
invariant. Follow its links into `docs/cli.md` and the per-tool
guides (`docs/liberty.md`, `docs/lef.md`, `docs/def.md`,
`docs/sdc.md`, `docs/pex.md`, `docs/waveform.md`, `docs/spice.md`,
`docs/timing-data.md`, `docs/otd.md`) only when you need depth.
`CLAUDE.md` records the architectural rules that must not break.

## Packages

| Package | Format | CLI |
| --- | --- | --- |
| `liberty_tools` | Liberty `.lib` | `liberty-tools`, `liberty-view`, `liberty-format` |
| `lef_tools` | Cell and technology LEF | `lef-tools` |
| `def_tools` | DEF designs | `def-tools` |
| `sdc_tools` | SDC constraints via Tcl | `sdc-tools` |
| `timing_data` | Clock roles, reports, OTD | `sta-tools` |
| `pex_tools` | SPEF/DSPF parasitics | `pex-tools` |
| `spice_tools` | SPICE netlists | `spice-tools` |
| `waveform_tools` | Nutmeg waveform output | `waveform-tools` |

## Build and test

```bash
uv sync --dev
uv run maturin develop --release   # required after any Rust change
uv run pytest -q
cargo test --workspace
uv run ruff check .
uv run ty check
```

Architecture: parsing and storage live in `core/`; the bindings
in `src/` only convert and expose. Never re-implement parser
logic in the bindings or in Python wrappers.

## Rules that bite

- Documentation stays in sync in the same change: `docs/ai-api.md`,
  `docs/cli.md`, the per-tool guide, `README.md`, `CLAUDE.md`,
  and the `.pyi` stubs. The docs site (`mkdocs build --strict`)
  and the `llms.txt` page list in `scripts/build_llms.py` must
  cover every public page.
- No design files are committed. Tests generate inputs or use
  inline strings, except the ngspice collateral under
  `tests/fixtures/nutmeg/` (see `docs/test-collateral.md`).
- Writer edits are surgical: rewrite only changed attributes in
  the original source, never re-emit a parsed model.
- Heavy native work releases the GIL and runs inside the shared
  thread budget (`set_threads` / `--threads`).
- Measurements never guess: a missing event raises
  `waveform_tools.NoEventError`; a failed measurement raises
  `ValueError`. Values stay in file units, unconverted.

## Example

```python
import waveform_tools
from waveform_tools.measure import Window, get_signal, ns

waveform = waveform_tools.parse("sim.raw")
plot = waveform.plot(0)
v12 = get_signal(plot, "v(1)") + get_signal(plot, "v(2)")
print(v12.average(Window(ns(1), ns(2))))
print(v12.event(0.9, direction="rise"))
```
