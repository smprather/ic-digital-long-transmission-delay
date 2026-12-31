"""Build the selectable-cell catalog from Liberty, LEF and SPICE netlists."""

import math
import re
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

import lef_tools
import liberty_tools

from longhaul.config import DEFAULT_LIBERTY_SKIP_KINDS, Config
from longhaul.errors import ConfigError, RouteError
from longhaul.liberty import LoadedLibrary, library_units
from longhaul.logging_setup import logger
from longhaul.spice_read import parse_spice
from longhaul.variation import CellVariation, from_arc


@dataclass(frozen=True)
class Cell:
    name: str
    vth: str
    family: str
    drive: int
    inverting: bool
    input_pin: str
    output_pin: str
    power_pin: str
    ground_pin: str
    subckt_ports: tuple[str, ...]
    pin_layer: str
    width_um: float
    height_um: float
    input_cap_f: float  # input pin capacitance
    # LVF early/late 1σ delay spread, None when the library has no sigma tables.
    variation: CellVariation | None = None
    # Auxiliary .subckt ports tied to a primary rail: (pin, "power"|"ground").
    aux_rails: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class DecapCell:
    name: str
    power_pin: str
    ground_pin: str
    subckt_ports: tuple[str, ...]
    width_um: float
    height_um: float
    aux_rails: tuple[tuple[str, str], ...] = ()
    vth: str | None = None


def _natural_sort_key(name: str) -> tuple[tuple[int, int | str], ...]:
    return tuple((0, int(part)) if part.isdigit() else (1, part.lower())
                 for part in re.split(r"(\d+)", name) if part)


@dataclass
class Catalog:
    cells: dict[tuple[str, str, int], Cell]
    warnings: list[str] = field(default_factory=list)
    decaps: dict[str, DecapCell] = field(default_factory=dict)
    boundary_cells: dict[tuple[str, str, int], Cell] = field(default_factory=dict)
    vth_order: tuple[str, ...] = ()
    vth_nldm_delays: dict[str, float] = field(default_factory=dict)
    vth_nldm_cell: str | None = None

    def _boundary_pool(self) -> dict[tuple[str, str, int], Cell]:
        return self.boundary_cells if self.boundary_cells else self.cells

    def boundary_cell(self, vth: str, family: str, drive: int) -> Cell:
        pool = self._boundary_pool()
        try:
            return pool[(vth, family, drive)]
        except KeyError:
            if (vth, family, drive) in self.cells:
                return self.cells[(vth, family, drive)]
            raise ConfigError(
                f"no boundary cell for vth={vth!r}, family={family!r}, drive={drive}"
            ) from None

    def boundary_names(self, vth: str | None = None) -> tuple[str, ...]:
        pool = self._boundary_pool()
        names = {
            cell.name
            for (c_vth, _fam, _drv), cell in pool.items()
            if vth is None or c_vth == vth
        }
        if not names and vth is not None:
            names = {cell.name for cell in pool.values()}
        return tuple(sorted(names, key=_natural_sort_key))

    def resolve_predriver(
        self,
        name: str | None,
        vth: str,
        default_family: str,
        default_drive: int,
    ) -> Cell:
        pool = self._boundary_pool()
        if name:
            for (c_vth, _fam, _drv), cell in pool.items():
                if cell.name == name and c_vth == vth:
                    return cell
            for cell in pool.values():
                if cell.name == name:
                    return cell
            for (c_vth, _fam, _drv), cell in self.cells.items():
                if cell.name == name and c_vth == vth:
                    return cell
            for cell in self.cells.values():
                if cell.name == name:
                    return cell
            raise RouteError(f"predriver: unknown cell {name!r}")
        if (vth, default_family, default_drive) in pool:
            return pool[(vth, default_family, default_drive)]
        if (vth, default_family, default_drive) in self.cells:
            return self.cells[(vth, default_family, default_drive)]
        matching = [
            cell for (c_vth, _fam, _drv), cell in pool.items() if c_vth == vth
        ]
        if matching:
            return sorted(matching, key=lambda c: _natural_sort_key(c.name))[0]
        return self.get(vth, default_family, default_drive)

    def vths(self) -> list[str]:
        present = {v for v, _, _ in self.cells}
        if not self.vth_order:
            return sorted(present)
        rank = {v: i for i, v in enumerate(self.vth_order)}
        return sorted(present, key=lambda v: (rank.get(v, len(rank)), v))

    def families(self, vth: str) -> list[str]:
        return sorted({f for v, f, _ in self.cells if v == vth})

    def drives(self, vth: str, family: str) -> list[int]:
        return sorted(d for v, f, d in self.cells if v == vth and f == family)

    def decap_names(self) -> tuple[str, ...]:
        return tuple(sorted(self.decaps, key=_natural_sort_key))

    def decap(self, name: str) -> DecapCell:
        try:
            return self.decaps[name]
        except KeyError:
            raise RouteError(f"decap_cell: unknown decap cell {name!r}") from None

    def resolve_decap(self, name: str | None) -> DecapCell | None:
        """Resolve `name` (or 'auto'/'no_preference'/empty -> first decap), or None if no decaps."""
        names = self.decap_names()
        if not names:
            return None
        if not name or name in ("auto", "no_preference"):
            return self.decaps[names[0]]
        return self.decap(name)

    def get(self, vth: str, family: str, drive: int) -> Cell:
        try:
            return self.cells[(vth, family, drive)]
        except KeyError:
            raise ConfigError(
                f"no cell for vth={vth!r} family={family!r} drive={drive}"
            ) from None

    def nearest_drive(self, vth: str, family: str, drive: int) -> int:
        drives = self.drives(vth, family)
        if not drives:
            raise ConfigError(f"no cells for vth={vth!r} family={family!r}")
        return min(drives, key=lambda d: (abs(d - drive), -d))


def _scan_subckts(
    paths: Sequence[Path],
) -> tuple[dict[str, tuple[str, ...]], set[str]]:
    """Return (lower-cased name -> ports, names defined more than once)."""
    result: dict[str, tuple[str, ...]] = {}
    duplicates: set[str] = set()
    for path in paths:
        for sub in parse_spice(path).subckts():
            key = sub.name.lower()
            if key in result:
                duplicates.add(key)
            result[key] = tuple(sub.ports)
    return result, duplicates


def read_subckts(paths: Sequence[Path]) -> dict[str, tuple[str, ...]]:
    """Map lower-cased subckt name to its ports, joining `+` continuations.

    A repeated name keeps the last definition; build_catalog rejects repeats
    for selected cells.
    """
    return _scan_subckts(paths)[0]


def _classify(function: str | None, input_pin: str) -> bool | None:
    """Return inverting flag, or None when the function is neither."""
    if function is None:
        return None
    f = "".join(function.split()).strip('"')
    if f == input_pin:
        return False
    if f in (f"!{input_pin}", f"!({input_pin})", f"{input_pin}'"):
        return True
    return None


def _input_cap_f(cell_name: str, pin) -> float:
    caps = [c for c in (pin.capacitance_farads, pin.rise_capacitance_farads,
                        pin.fall_capacitance_farads) if c is not None]
    if not caps:
        raise ConfigError(f"{cell_name}: input pin {pin.name} has no capacitance")
    return max(caps)


def _cell_variation(cell_name: str, out_pin, input_pin: str,
                    time_s: float, cap_f: float) -> CellVariation | None:
    """The arc's LVF tables in SI, or None when the library carries no sigma data."""
    variation = None
    for arc in out_pin.timing_arcs(related_pin=input_pin):
        found = from_arc(arc, time_s, cap_f, where=f"{cell_name} {input_pin}->{out_pin.name}")
        if found is not None and variation is not None:
            raise ConfigError(f"{cell_name}: more than one timing arc carries LVF data "
                              f"for {input_pin}->{out_pin.name}")
        variation = found or variation
    return variation


def _attributes(cfg: Config, lib: LoadedLibrary, name: str, cell, m) -> tuple[str, str, int]:
    groups = m.groupdict()
    family = groups.get("family") or cell.cell_footprint
    if family is not None:
        family = family.strip('"')
    if not family:
        raise ConfigError(f"{name}: no family (no regex group, no cell_footprint)")
    drive_text = groups.get("drive")
    if drive_text is None:
        t = re.search(r"(\d+)$", name)
        if t is None:
            raise ConfigError(f"{name}: no drive (no regex group, no trailing integer)")
        drive_text = t.group(1)
    vth = groups.get("vth") or lib.vth
    return vth, family, int(drive_text)


def _lef_rail_pins(name: str, macro, rail_pins: Mapping[str, str]) -> tuple[str, str]:
    pins = [(p.name, p.use) for p in macro.pins()]
    for pin_name, use in pins:
        if use in ("power", "ground") and rail_pins.get(pin_name, use) != use:
            raise ConfigError(
                f"{name}: LEF pin {pin_name} has USE {use.upper()} but "
                f"cells.rail_pins maps it to {rail_pins[pin_name]!r}")
    primary = {}
    for use in ("power", "ground"):
        all_pins = [pin_name for pin_name, pin_use in pins if pin_use == use]
        if not all_pins:
            raise ConfigError(f"{name}: LEF has no {use} pin")
        remaining = [pin_name for pin_name in all_pins if pin_name not in rail_pins]
        if not remaining:
            raise ConfigError(
                f"{name}: cells.rail_pins leaves no primary {use} pin "
                f"(LEF {use} pins {all_pins}); leave the primary {use} pin "
                f"out of cells.rail_pins")
        if len(remaining) > 1:
            raise ConfigError(
                f"{name}: LEF has several unmapped {use} pins {remaining}; "
                f"map the auxiliary {use} pins in cells.rail_pins, "
                f"leaving one primary {use} pin")
        primary[use] = remaining[0]
    return primary["power"], primary["ground"]


def _lef_details(name: str, macro, in_pin: str, out_pin: str,
                 rail_pins: Mapping[str, str]):
    power, ground = _lef_rail_pins(name, macro, rail_pins)
    layers = set()
    for pin_name in (in_pin, out_pin):
        try:
            pin = macro.pin(pin_name)
        except KeyError:
            raise ConfigError(f"{name}: LEF macro has no pin {pin_name}") from None
        for port in pin.ports():
            layers.update(r.layer for r in port.rects())
    if len(layers) != 1:
        raise ConfigError(
            f"{name}: input and output pin rects must share one layer, "
            f"found {sorted(layers)}")
    return power, ground, layers.pop()


def _lef_rejection(macro, rail_pins: Mapping[str, str]) -> str | None:
    """Why `macro` is not a 1-in/1-out repeater candidate, or None when it is.

    Rails are pins with USE POWER/GROUND or named in `cells.rail_pins` (an
    auxiliary well or body pin may carry any USE). The two remaining pins
    must be one input and one output, with USE SIGNAL, CLOCK or none.
    """
    non_rail = [p for p in macro.pins()
                if p.use not in ("power", "ground") and p.name not in rail_pins]
    if len(non_rail) != 2:
        names = ", ".join(p.name for p in non_rail) or "none"
        return (f"needs exactly two non-rail LEF pins, found {len(non_rail)} ({names}); "
                f"map auxiliary rail pins in [cells.rail_pins]")
    odd = [p for p in non_rail if p.use not in (None, "signal", "clock")]
    if odd:
        return (f"LEF pin {odd[0].name} has USE {odd[0].use.upper()}, not SIGNAL or CLOCK; "
                f"map it in [cells.rail_pins] if it is a rail")
    directions = sorted(str(p.direction) for p in non_rail)
    if directions != ["input", "output"]:
        return f"needs one LEF input and one output pin, found {', '.join(directions)}"
    return None


def lef_cell_candidates(cfg: Config, lef: lef_tools.LefLibrary) -> tuple[str, ...]:
    """Macro names in `lef` matching `cells.regex` or `cells.boundary_regex`
    with 1 signal input and 1 signal output."""
    rx = re.compile(cfg.cell_regex)
    bx = re.compile(cfg.boundary_regex) if cfg.boundary_regex else None
    return tuple(sorted(
        name for name in lef.macro_names()
        if (rx.fullmatch(name) is not None
            or (bx is not None and bx.fullmatch(name) is not None))
        and _lef_rejection(lef.macro(name), cfg.rail_pins) is None
    ))


def _prefilter_warnings(cfg: Config, lef: lef_tools.LefLibrary,
                        libraries: list[LoadedLibrary],
                        cells: Mapping[tuple[str, str, int], Cell]) -> list[str]:
    """Explain what the LEF pre-filter kept out of Liberty, which never sees it."""
    rx = re.compile(cfg.cell_regex)
    read = {name for lib in libraries for name in lib.doc.cells()}
    warnings = []
    for name in sorted(lef.macro_names()):
        if rx.fullmatch(name) is None or name in read:
            continue  # a cell Liberty read is explained by the catalog itself
        reason = _lef_rejection(lef.macro(name), cfg.rail_pins)
        if reason is not None:
            warnings.append(f"{name} dropped by the LEF pre-filter: {reason}")
    used = {cell.name for cell in cells.values()}
    for lib in libraries:
        if not any(name in used for name in lib.doc.cells()):
            warnings.append(
                f"{lib.path}: contributes no cells; only cells matching cells.regex "
                f"with a 1-in/1-out macro in [lef] files are read (is its LEF missing?)")
    return warnings


def _pick_vth_reference_group(
    cfg: Config,
    cells: Mapping[tuple[str, str, int], Cell],
) -> tuple[tuple[str, int] | None, dict[str, Cell]]:
    """Pick the `(family, drive)` present across the most Vth flavors."""
    by_group: dict[tuple[str, int], dict[str, Cell]] = {}
    for (vth, family, drive), cell in cells.items():
        by_group.setdefault((family, drive), {})[vth] = cell
    candidates = [(grp, vmap) for grp, vmap in by_group.items() if len(vmap) >= 2]
    if not candidates:
        return None, {}

    def _score(item: tuple[tuple[str, int], dict[str, Cell]]):
        (family, drive), vmap = item
        return (
            -len(vmap),
            (family, drive) != (cfg.default_family, cfg.default_drive),
            family != cfg.default_family,
            abs(drive - cfg.default_drive),
            family,
            drive,
        )

    return min(candidates, key=_score)


def _cell_nldm_tables(
    cell: Cell,
    lib: LoadedLibrary,
    *,
    index_dir: Path | None = None,
) -> list[tuple[object, bool, float, float, float, float]]:
    """Extract `(table, slew_is_axis1, min_slew_s, max_load_f, time_s, cap_f)`
    for `cell`'s `cell_rise`/`cell_fall` NLDM tables, re-reading only `cell`
    from `lib.path` (indexed, ~0.5 ms) when `cell_delay` was skipped."""
    time_s, cap_f = library_units(lib)

    def _from_doc(doc) -> list[tuple[object, bool, float, float, float, float]]:
        try:
            doc_cell = doc.cell(cell.name)
            out_pin = doc_cell.pin(cell.output_pin)
        except (KeyError, AttributeError):
            return []
        arcs = list(out_pin.timing_arcs())
        chosen = [a for a in arcs if a.related_pin == cell.input_pin] or arcs
        found: list[tuple[object, bool, float, float, float, float]] = []
        for arc in chosen:
            arc_tables = set(arc.tables())
            for kind in ("cell_rise", "cell_fall"):
                if kind not in arc_tables:
                    continue
                tbl = arc.table(kind)
                i1 = list(tbl.index_1 or ())
                i2 = list(tbl.index_2 or ())
                if not i1 or not i2:
                    continue
                v1 = str(getattr(tbl, "index_1_variable", "") or "").lower()
                v2 = str(getattr(tbl, "index_2_variable", "") or "").lower()
                if "capacitance" in v1 and "transition" in v2:
                    slew_is_1 = False
                    slews, loads = i2, i1
                else:
                    slew_is_1 = True
                    slews, loads = i1, i2
                found.append((
                    tbl,
                    slew_is_1,
                    min(slews) * time_s,
                    max(loads) * cap_f,
                    time_s,
                    cap_f,
                ))
            if found:
                break
        return found

    tables = _from_doc(lib.doc)
    if tables:
        return tables
    if not lib.path or not lib.path.is_file():
        return []
    skip = [k for k in DEFAULT_LIBERTY_SKIP_KINDS if k != "cell_delay"]
    kwargs: dict = {
        "cell_regex": f"^{re.escape(cell.name)}$",
        "skip_kinds": skip,
    }
    if index_dir is not None:
        kwargs["index_dir"] = index_dir
    try:
        single_doc = liberty_tools.parse_file(lib.path, **kwargs)
    except Exception as exc:  # noqa: BLE001 - best-effort NLDM check
        logger("catalog").debug("NLDM Vth check skipped for %s (%s): %s",
                                cell.name, lib.path, exc)
        return []
    return _from_doc(single_doc)


def _measure_vth_nldm_order(
    cfg: Config,
    cells: Mapping[tuple[str, str, int], Cell],
    cell_libs: Mapping[tuple[str, str, int], LoadedLibrary],
    *,
    index_dir: Path | None = None,
) -> tuple[dict[str, float], str | None]:
    """Measure NLDM delay at common (min-slew, max-load) for the best shared cell.

    Returns `(delays_by_vth_s, reference_label)` where higher delay = weaker Vth.
    """
    group, vmap = _pick_vth_reference_group(cfg, cells)
    if group is None:
        return {}, None
    family, drive = group
    per_vth: dict[str, list[tuple[object, bool, float, float, float, float]]] = {}
    for vth, cell in vmap.items():
        lib = cell_libs.get((vth, family, drive))
        if lib is None:
            continue
        tables = _cell_nldm_tables(cell, lib, index_dir=index_dir)
        if tables:
            per_vth[vth] = tables
    if len(per_vth) < 2:
        return {}, None

    # Common physical corner inside every Vth's NLDM table: sharpest shared slew,
    # heaviest shared load (prevents smaller max_capacitance on HVT from biasing).
    eval_slew_s = max(t[2] for tables in per_vth.values() for t in tables)
    eval_load_f = min(t[3] for tables in per_vth.values() for t in tables)
    if not (math.isfinite(eval_slew_s) and math.isfinite(eval_load_f) and eval_load_f > 0):
        return {}, None

    delays: dict[str, float] = {}
    for vth, tables in per_vth.items():
        vals: list[float] = []
        for tbl, slew_is_1, _ms, _ml, time_s, cap_f in tables:
            s_val = eval_slew_s / time_s
            c_val = eval_load_f / cap_f
            a1, a2 = (s_val, c_val) if slew_is_1 else (c_val, s_val)
            try:
                raw = float(tbl.interpolate(a1, a2))
            except Exception:  # noqa: BLE001
                continue
            if math.isfinite(raw):
                vals.append(raw * time_s)
        if vals:
            delays[vth] = sum(vals) / len(vals)
    if len(delays) < 2:
        return {}, None
    return delays, f"{family}_{drive}"


def _format_delay_s(seconds: float) -> str:
    if abs(seconds) >= 1e-9:
        return f"{seconds * 1e9:.3g} ns"
    return f"{seconds * 1e12:.3g} ps"


def _vth_order_mismatch_warning(
    configured_order: Sequence[str],
    delays: Mapping[str, float],
    ref_cell: str,
) -> str | None:
    """Return a warning when `configured_order` disagrees with NLDM delays."""
    measured = [v for v in configured_order if v in delays]
    if len(measured) < 2:
        return None
    inverted = False
    for a, b in zip(measured, measured[1:]):
        da, db = delays[a], delays[b]
        tol = 0.005 * max(abs(da), abs(db))
        if da + tol < db:
            inverted = True
            break
    if not inverted:
        return None
    expected = sorted(delays, key=lambda v: (-delays[v], v))
    detail = ", ".join(f"{v}={_format_delay_s(delays[v])}" for v in expected)
    return (
        f"cells.vth_order ({list(measured)}) disagrees with NLDM delay at "
        f"min-slew/max-load for {ref_cell} — expected weakest -> strongest "
        f"{expected} ({detail})"
    )


def build_catalog(cfg: Config, libraries: list[LoadedLibrary],
                  lef: lef_tools.LefLibrary | None = None,
                  *, index_dir: Path | None = None) -> Catalog:
    rx = re.compile(cfg.cell_regex)
    bx = re.compile(cfg.boundary_regex) if cfg.boundary_regex else None
    if lef is None:
        lef = lef_tools.parse_lef(list(cfg.lef_files))
    subckts, dup_subckts = _scan_subckts(cfg.netlists)
    dup_macros = set(lef.duplicate_macro_names())
    cells: dict[tuple[str, str, int], Cell] = {}
    cell_libs: dict[tuple[str, str, int], LoadedLibrary] = {}
    boundary_cells: dict[tuple[str, str, int], Cell] = {}
    warnings: list[str] = []

    for lib in libraries:
        time_s, cap_f = library_units(lib)
        for name in lib.doc.cells():
            m = rx.fullmatch(name)
            mb = bx.fullmatch(name) if bx is not None else None
            if m is None and mb is None:
                continue
            cell = lib.doc.cell(name)
            pins = [cell.pin(p) for p in cell.pins()]
            ins = [p for p in pins if p.direction == "input"]
            outs = [p for p in pins if p.direction == "output"]
            if len(ins) != 1 or len(outs) != 1:
                warnings.append(
                    f"{name} dropped: needs exactly one input and one output "
                    f"pin, found {len(ins)} input and {len(outs)} output")
                continue
            inp, out = ins[0], outs[0]
            if out.three_state:
                warnings.append(f"{name} dropped: output is three-state")
                continue
            inverting = _classify(out.function, inp.name)
            if inverting is None:
                warnings.append(
                    f"{name} dropped: output function {out.function!r} is "
                    f"neither a buffer nor an inverter of {inp.name}")
                continue

            primary_match = m if m is not None else mb
            assert primary_match is not None
            vth, family, drive = _attributes(cfg, lib, name, cell, primary_match)
            key = (vth, family, drive)
            if m is not None and key in cells:
                raise ConfigError(
                    f"{name}: duplicate catalog key {key}, already used by "
                    f"{cells[key].name}")

            try:
                macro = lef.macro(name)
            except KeyError:
                raise ConfigError(f"{name}: no LEF macro in {[str(p) for p in cfg.lef_files]}") from None
            if name in dup_macros:
                raise ConfigError(f"{name}: LEF macro is defined more than once")
            for signal_pin, role_name in ((inp.name, "input"), (out.name, "output")):
                if signal_pin in cfg.rail_pins:
                    raise ConfigError(
                        f"cells.rail_pins maps {signal_pin}, the {role_name} of {name}; "
                        f"a signal pin cannot tie to a rail")
            power, ground, layer = _lef_details(name, macro, inp.name, out.name,
                                                cfg.rail_pins)
            if name.lower() in dup_subckts:
                raise ConfigError(f"{name}: .subckt is defined more than once")
            ports = subckts.get(name.lower())
            if ports is None:
                raise ConfigError(
                    f"{name}: no .subckt in {[str(p) for p in cfg.netlists]}")
            for required in (inp.name, out.name, power, ground):
                if required not in ports:
                    raise ConfigError(f"{name}: .subckt has no port {required}")
            known = {inp.name, out.name, power, ground}
            for port in ports:
                if port not in known and port not in cfg.rail_pins:
                    raise ConfigError(
                        f"{name}: .subckt port {port} is not the input, output or a "
                        f"rail; map it to \"power\" or \"ground\" in [cells.rail_pins] "
                        f"if it ties to a primary rail")
            aux_rails = tuple((port, cfg.rail_pins[port]) for port in ports
                              if port in cfg.rail_pins)

            built = Cell(
                name=name, vth=vth, family=family, drive=drive,
                inverting=inverting, input_pin=inp.name, output_pin=out.name,
                power_pin=power, ground_pin=ground, subckt_ports=ports,
                pin_layer=layer,
                width_um=macro.width_microns, height_um=macro.height_microns,
                input_cap_f=_input_cap_f(name, inp),
                variation=_cell_variation(name, out, inp.name, time_s, cap_f),
                aux_rails=aux_rails)
            if m is not None:
                cells[key] = built
                cell_libs[key] = lib
            if mb is not None:
                b_vth, b_family, b_drive = _attributes(cfg, lib, name, cell, mb)
                b_key = (b_vth, b_family, b_drive)
                if b_key in boundary_cells and boundary_cells[b_key].name != name:
                    raise ConfigError(
                        f"{name}: duplicate boundary cell key {b_key}, already used by "
                        f"{boundary_cells[b_key].name}")
                boundary_cells[b_key] = built
    decaps = _build_decaps(cfg, lef, dup_macros, subckts, dup_subckts)
    warnings += _prefilter_warnings(cfg, lef, libraries, cells)
    nldm_delays, nldm_cell = _measure_vth_nldm_order(
        cfg, cells, cell_libs, index_dir=index_dir)
    source_order = tuple(dict.fromkeys(src.vth for src in cfg.liberty_sources))
    if cfg.vth_order:
        vth_order = cfg.vth_order
        if nldm_delays and nldm_cell is not None:
            mismatch = _vth_order_mismatch_warning(
                tuple(dict.fromkeys((*cfg.vth_order, *source_order))),
                nldm_delays,
                nldm_cell,
            )
            if mismatch is not None:
                warnings.append(mismatch)
                logger("catalog").warning("%s", mismatch)
                print(f"warning: {mismatch}", file=sys.stderr)
    elif nldm_delays:
        nldm_ranked = tuple(sorted(nldm_delays, key=lambda v: (-nldm_delays[v], v)))
        vth_order = tuple(dict.fromkeys((*nldm_ranked, *source_order)))
    else:
        vth_order = source_order
    return Catalog(
        cells, warnings, decaps, boundary_cells,
        vth_order=vth_order,
        vth_nldm_delays=nldm_delays,
        vth_nldm_cell=nldm_cell,
    )


def _build_decaps(
    cfg: Config,
    lef: lef_tools.LefLibrary,
    dup_macros: set[str],
    subckts: Mapping[str, tuple[str, ...]],
    dup_subckts: set[str],
) -> dict[str, DecapCell]:
    if not cfg.decap_regex:
        return {}
    decap_rx = re.compile(cfg.decap_regex)
    matched_names = [name for name in lef.macro_names() if decap_rx.fullmatch(name)]
    if not matched_names:
        raise ConfigError(
            f"decap.regex {cfg.decap_regex!r} matched no LEF macros in "
            f"{[str(p) for p in cfg.lef_files]}")
    decaps: dict[str, DecapCell] = {}
    for name in sorted(matched_names, key=_natural_sort_key):
        if name in dup_macros:
            raise ConfigError(f"{name}: LEF macro is defined more than once")
        macro = lef.macro(name)
        power, ground = _lef_rail_pins(name, macro, cfg.rail_pins)
        if name.lower() in dup_subckts:
            raise ConfigError(f"{name}: .subckt is defined more than once")
        ports = subckts.get(name.lower())
        if ports is None:
            raise ConfigError(
                f"{name}: no .subckt in {[str(p) for p in cfg.netlists]}")
        for required in (power, ground):
            if required not in ports:
                raise ConfigError(f"{name}: .subckt has no port {required}")
        known = {power, ground}
        for port in ports:
            if port not in known and port not in cfg.rail_pins:
                raise ConfigError(
                    f"{name}: .subckt port {port} is not a primary rail; map it to "
                    f"\"power\" or \"ground\" in [cells.rail_pins] if it ties to a rail")
        aux_rails = tuple((port, cfg.rail_pins[port]) for port in ports
                          if port in cfg.rail_pins)
        match = decap_rx.fullmatch(name)
        vth = match.groupdict().get("vth") if match is not None else None
        decaps[name] = DecapCell(
            name=name, power_pin=power, ground_pin=ground, subckt_ports=ports,
            width_um=macro.width_microns, height_um=macro.height_microns,
            aux_rails=aux_rails, vth=vth,
        )
    if cfg.decap_default_cell not in ("auto", "no_preference") and cfg.decap_default_cell not in decaps:
        raise ConfigError(
            f"config key decap.default_cell {cfg.decap_default_cell!r} matched none of "
            f"{list(decaps)}")
    return decaps
