# Below/Above Layer Rename, Adjacent-Only Selection, and Layer Density Design

Date: 2026-12-12

## Goals

1. **Remove "ground plane" terminology everywhere**:
   - The layer below a digital routing layer is populated with PG and signal nets, not a dedicated ground plane — except for `FOX` (continuous silicon substrate), which truly is a 100% conductive ground plane.
   - Rename `ground_plane` → `below_layer` and `over_layer` → `above_layer` across config TOML, Solve/Sweep/Optimize files, CLI, CSV columns, Python APIs, GUI labels ("Layer below" / "Layer above"), and documentation.
   - Rename sweep rule keys `plane` → `below` and `over` → `above`.

2. **Restrict neighboring layers to adjacent-only (`one_below`/`FOX`, `one_above`/`none`)**:
   - Real studies model either an in-block route (`one_below` + `one_above`) or global routing with sparse PG/signal loading approximated via adjacent layers and density.
   - For a routing layer at stack index `i`:
     - Valid `below_layer` choices: `("FOX",)` when `i == 0` (bottom-most routing layer), else `("FOX", names[i - 1])`.
     - Valid `above_layer` choices: `("none",)` when `i == len(names) - 1` (top-most routing layer), else `(names[i + 1], "none")`.
   - Removes `M±2` parallel-stripe alignment ambiguity and aligns with foundry 3-layer RC lookup tables (which reliably provide `1-above`, `1-below`, and `FOX`-below).
   - Bottom-most and top-most routing layers resolve relative rules cleanly without skipping or validation errors:
     - `below = "one_below"` on the bottom-most layer resolves to `"FOX"`.
     - `above = "one_above"` on the top-most layer resolves to `"none"`.

3. **Normalized metal density on below/above routing layers**:
   - Separate `below_density` and `above_density` route parameters, range `[0.1, 1.0]`, step `0.1`, default `0.3`.
   - Normalized so `1.0` = every track on that routing layer populated at LEF `min_width` on LEF `pitch` tracks (falling back to `min_width + min_spacing` when LEF omits `PITCH`). Even at `1.0`, actual areal metal coverage is `min_width / pitch` (e.g. ~50% when width == spacing).
   - `FOX` is an always-present tech-independent sentinel representing the continuous substrate (always 100% solid conductive ground plane; `below_density` has no effect when `below_layer == "FOX"`).
   - `"none"` above has no metal above (`above_density` has no effect when `above_layer == "none"`).
   - Sweepable in Sweep (like other numeric parameters); locked-only (not free) in Optimize because capacitance is monotonic with density.

4. **RC backend capability detection**:
   - `WireRCBackend` gains `supports_layer_density() -> bool` (defaulting to `False` so analytical and site LUT backends disable density automatically unless they opt in).
   - `MagicWireRCBackend` overrides `supports_layer_density()` to return `True` and synthesizes an on-track orthogonal stripe pattern in Magic.
   - Non-layout backends that return `False` have density controls grayed out in the GUI, reject density sweep axes with a clear `PlanError`, and keep default/fixed density values harmlessly ignored so the same study files remain portable across backends.

## Detailed Design Decisions & Fallbacks

| Decision | Choice | Lives in | Cost to reverse |
| --- | --- | --- | --- |
| Rename scope | Clean break: `ground_plane` → `below_layer`, `over_layer` → `above_layer`, `plane` → `below`, `over` → `above`; helpful error message if legacy keys appear in config/TOML | `config.py`, `model.py`, `sweep_spec.py`, `sweep.py`, `optimize_spec.py`, `cli.py`, GUI | Low (add alias map if ever needed) |
| Layer choices | Adjacent-only: `FOX` or `names[i-1]` below; `names[i+1]` or `none` above. Removes `top` and `two_below`/`two_above` rules | `model.py`, `sweep.py`, `optimize_spec.py`, GUI | Low (relax index comparison in `below_choices`/`above_choices`) |
| Track spacing for stripes | LEF `min_width_um` on LEF `pitch` (across layer's preferred direction), falling back to `min_width + min_spacing` | `model.py`, `wire_rc.py` | Trivial (one helper function) |
| Pattern generator | Smallest period `q <= 20` with `|p/q - d| <= 0.05 * d` (exact for all 0.1 and 0.05 steps, within 5% relative for arbitrary floats), distributed uniformly via Bresenham step `floor((k+1)*p/q) - floor(k*p/q)` | `magic_cap.py` | Trivial (pure function) |
| Magic net connectivity | Stripes span `[-20-s-w, 20+2w+s]` laterally and tie to a vertical spine at `x = -20-s-w` (outside the wire fringe) so Magic extracts one single connected net (`gp`/`op`) rather than hundreds of floating nodes | `magic_cap.py` | Trivial |
| Differential extraction span | Snap `L2 - L1` to `ceil(100 / max_period) * max_period` (at least 100 um) so the coarser layer has zero period-truncation bias even on wide top metals | `magic_cap.py` | Trivial |
| Config `[wire.below_density]` / `[wire.above_density]` | Optional TOML tables defaulting to `Range(default=0.3, min=0.1, max=1.0, step=0.1)` so existing tech configs don't fail if omitted; shipped demo configs include them explicitly | `config.py`, demo/configs | Trivial |
| `FOX` in `rc.magic_layers` | No longer required (ignored if present) since `FOX` is a built-in sentinel mapping to `below=None` | `tech.py` | Trivial |
| Sweep of `below_density`/`above_density` when `layer` also varies | Allowed: bottom-most layer (`FOX`) and top-most layer (`none`) evaluate at their constant substrate/open value (identical probe cache key, zero duplicate simulation). Sweeping `below_density` with fixed `below_layer = "FOX"` (or `above_density` with fixed `above_layer = "none"`) raises `PlanError`. | `sweep.py` | Low |
| `WireRCBackend.rc_per_um` | Renamed params `below_layer`, `above_layer`; optional `below_density: float = 1.0`, `above_density: float = 1.0`. `wire_from_backend` only passes density kwargs when `supports_layer_density()` is True. | `wire_rc.py`, `model.py` | Low |
| Cache invalidation | Bump `magic_cap.PARSER_VERSION` to 3 and `cache.RUN_FINGERPRINT_VERSION` to 4; include `below_width_um`, `below_pitch_um`, `below_density`, `above_width_um`, `above_pitch_um`, `above_density` in `CapGeometry` (normalized to `None`/`1.0` when layer is `FOX`/`none` so unused density shares cache entries). | `magic_cap.py`, `cache.py` | Trivial |
