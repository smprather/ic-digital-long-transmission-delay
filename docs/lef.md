# LEF Tools (`lef_tools` / `lef-tools`)

`lef_tools` parses cell and technology LEF (Library Exchange Format) files.
The shared Rust backend provides typed macros, pins, ports, rectangles,
technology layers, and fixed and generated vias. All
geometry stays in **LEF microns**; a DEF's `UNITS DISTANCE MICRONS` never
modifies it. Plain `.lef` and gzipped `.lef.gz` inputs are supported.

## Python API

`parse_lef` accepts a single path or a sequence of paths. Passing `macros=`
streams each file and materializes only the named `MACRO` bodies. When multiple
files define the same macro, the last definition wins and every duplicated name
is reported once by `library.duplicate_macro_names()`.

```python
from lef_tools import parse_lef

library = parse_lef(["sky130_fd_sc_hd__buf_8.lef"], macros=["sky130_fd_sc_hd__buf_8"])
macro = library.macro("sky130_fd_sc_hd__buf_8")

print(macro.width_microns, macro.height_microns)
print(macro.origin_x_microns, macro.origin_y_microns)

for pin in macro.pins():
    print(pin.name, pin.direction, pin.use)
    for port in pin.ports():
        print(port.has_unsupported_geometry)
        for rect in port.rects():
            print(rect.layer, rect.x0_microns, rect.y0_microns, rect.x1_microns, rect.y1_microns)
        for polygon in port.polygons():
            print(polygon.layer, polygon.mask, polygon.bbox, polygon.points)
```

`library.digests` maps each input `pathlib.Path` to its whole-file `blake3:<hex>`
digest. The result uses the bytes as stored on disk, including gzip framing,
and is independent of macro selection.


### Technology layers and vias

Pass technology LEFs first to preserve their layer order. `macros=` filters
only macro bodies, so use `macros=[]` when you only need technology data.

```python
from lef_tools import parse_lef

library = parse_lef("sg13cmos5l_tech.lef", macros=[])
for layer in library.layers():
    if layer.kind == "ROUTING":
        print(layer.name, layer.routing_order, layer.direction,
              layer.width_um, layer.spacing_um, layer.sheet_resistance)

for name in ("Via1", "Via2", "Via3", "TopVia1"):
    print(name, library.layer(name).cut_resistance)  # 20, 20, 20, 4 ohms per cut

for via in library.vias():
    print(via.name, via.bot_routing_layer, via.cut_layer, via.top_routing_layer, via.resistance)
```

- `layers()` returns `LefLayer` objects in stack order with zero-based
  `stack_index`, `routing_order`, and `cut_order`. The first definition of each
  layer supplies its metadata. `layer(name)` looks up the exact case-sensitive
  name and raises `KeyError` if it is absent.
- Standard `kind` and `direction` values use uppercase LEF names. Unknown kinds
  preserve their original `TYPE` text, and a missing `TYPE` gives an empty
  string. Optional properties use `None`. `spacing_um` comes from the first
  unqualified `SPACING` statement. For layers that specify spacing only with
  `SPACINGTABLE`, such as Metal1 through Metal4 in this IHP file, it is `None`.
  `sheet_resistance` is in ohms per square and `cut_resistance` is in ohms per cut.
- `vias()` returns `LefVia` objects in first-seen order with the last definition
  of each name. `resistance` is the via's own `RESISTANCE` in ohms. Fixed-via
  layer roles are available when the core can resolve their layers against the
  stack.
- `via.layers` gives the shapes in declaration order with their masks, bounding
  boxes, and polygon points. Generated vias have bounding rectangles and
  expose their compact cut grid through `via.cut_array`. All via geometry is
  in microns.

### Routing-layer spacing and minimum cuts

```python
metal4 = library.layer("Metal4")
print(metal4.min_spacing(width_um=0.50, parallel_run_um=20.0))  # 0.24 microns
print(metal4.min_cuts(width_um=1.50))  # 2
```

- `spacing_table` exposes the `PARALLELRUNLENGTH` width and run-length axes and
  the grid, in microns. `min_spacing(width_um, parallel_run_um)` uses the last
  threshold at or below each argument. It uses the first row or column below
  the corresponding axis range. Without a parallel run-length table it
  returns `spacing_um`, which can be `None`.
- `unsupported_spacing_tables` lists the kinds of tables that were detected but
  left unevaluated, including `INFLUENCE` and `TWOWIDTHS`. The spacing lookup
  covers the parsed parallel table or scalar rule only.
- `minimum_cut_rules` keeps the cut count, width threshold and optional
  `WITHIN`, `FROMABOVE`, `FROMBELOW`, and `LENGTH ... WITHIN` qualifiers.
  `min_cuts(width_um)` returns the highest count for a via directly on a wire
  whose width exceeds the rule threshold. It considers both connection
  directions and returns 1 if no direct-wire rule applies. `LENGTH` rules
  apply to vias on attached thin wires. Use the raw rules when checking
  connection direction, cut proximity, or attached-wire geometry.

See the [typed Python API](ai-api.md#4-lef_tools--exact-python-api) for all fields.

## CLI

```bash
uv run lef-tools macros --lef cells.lef
uv run lef-tools show --lef cells.lef --macro sky130_fd_sc_hd__buf_8
```

## Rust physical layout API

`lef::parse_lef_with_options` can read the technology layer stack, fixed and
generated via definitions, and generated via rules. Trailing qualifiers on
generated-rule `SPACING` and `ENCLOSURE` statements are accepted, with the
base dimensions retained. Pass technology LEFs first
to preserve their layer order. The parser can select pin rectangles and
polygons by power or ground use or by hard-macro class. Obstruction geometry
has its own filter. All of this geometry stays in LEF microns.
Rust's `LayerData` exposes the same spacing grid, unsupported table kinds,
minimum-cut rules, and `min_spacing` and `min_cuts` methods.
Layer metadata includes the uppercase `lef58_type` subtype when the layer
supplies a quoted `LEF58_TYPE` property. A passivation opening has subtype
`PASSIVATION` and retains `LayerKind::Cut` and its position in the stack.
The subtype comes from the first `TYPE` statement in the quoted value, so
multi-statement values and a missing space before `;` still parse. A quoted
`LEF58_CUTCLASS` property supplies `cut_classes` (`name`, `width_um`, and
optional `length_um`) in declaration order.
[Rust API guide](ai-api.md#physical-layout-and-power-distribution)

## Key Invariants

Macro declarations are recognized at top level in both full and filtered
reads. Technology group names and extension payloads may contain the same
words as LEF declarations.

- **Coordinates are always in LEF microns.**
- **Port polygons are collected; other unsupported geometry is flagged.** `RECT` shapes return from `port.rects()` and `POLYGON` shapes (with `layer`, `mask`, `bbox`, and `points`) from `port.polygons()`; `port.layers()` lists each geometry layer once (rect layers first, then polygon layers). `PATH`, `VIA`, and `ITERATE` set `port.has_unsupported_geometry = True` while still returning the supported shapes.
- **Rectangles are normalized** so `x0 <= x1` and `y0 <= y1`, preserving negative and out-of-boundary coordinates (power rails routinely extend past the macro boundary).
- **`PROPERTYDEFINITIONS` sections are skipped** so property-type declarations (`MACRO <prop> STRING ;`) are never mistaken for macro definitions.
- **`SIZE` is optional.** A macro without `SIZE` parses with `has_size = False`, zero width and height, matching the reference parser's defaults.
- **Points may be parenthesized.** LEF 5.8 allows `RECT ( x y ) ( x y )` and parenthesized `POLYGON` vertices wherever a point appears (ports, OBS, VIA geometry, generated rules); both forms parse to the same model.
- **Generated `VIARULE`s may list two layers.** Obsolete two-layer rules (LEF 5.5 style) parse with `cut_layer = None` and no cut geometry; cut geometry on a two-layer rule is an error.
- **`TIMING` groups inside a macro are skipped without ending the macro.**
