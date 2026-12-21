# README screenshots

Taken 2026-12-21 from longhaul 2026.12.10 at commit `27f8caf435`, by `scripts/readme_shots.py` on the packaged demo config with real ngspice solves (Qt offscreen). Retake them all with:

```sh
uv run python -I scripts/readme_shots.py /tmp/shots
cp /tmp/shots/*.png /tmp/shots/screenshots.json /tmp/shots/README.md docs/images/
```

`tests/test_readme_images.py` fails when a PNG no longer matches `screenshots.json`, so a hand-edited image is caught.

| Image | Size | Theme | Shows |
|---|---|---|---|
| `solve-results.png` | 1440x900 | `longhaul` | Solve tab, Results view: the demo's default 5 mm route, Auto update solve |
| `waveform.png` | 1440x900 | `longhaul` | Solve tab, End-of-line waveform view of the same 5 mm route |
| `accurate-solve.png` | 1100x860 | `longhaul` | Accurate solve window on the default route at 2 mm: current vs unreduced netlists at >= 10 mesh pieces/stage, with the abs/rel deltas |
| `sweep-tab.png` | 1600x1000 | `longhaul` | Sweep tab: buf_4 at 2 mm, 0.5 ns, layers Metal1..TopMetal1, outputs delay_base_s, worst_tran_s, n_stages, energy_cycle_j |
| `optimize-tab.png` | 1440x900 | `longhaul` | Optimize tab: buf, 2 mm, 0.5 ns, drive and width_factor free, delay 1.0 + energy 0.5, batch search over 25 candidates |
| `optimize-scatter.png` | 1440x900 | `longhaul` | Optimize tab: 1.5 mm, 0.5 ns, family/drive/width/layer free, delay 1.0 + energy 0.5 + area 0.25, batch search over 24 candidates |
| `waveform-sides.png` | 1440x900 | `longhaul` | Solve tab waveform: 2 mm route between two opposite-polarity neighbors |
| `solve-racing.png` | 1440x900 | `racing` | Solve tab, Results view in the Racing theme: the demo's default 5 mm route, Auto update solve |
