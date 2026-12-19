"""Build the selectable-cell catalog from Liberty, LEF and SPICE netlists."""

import re
import statistics
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

import lef_tools

from longhaul.config import Config
from longhaul.errors import ConfigError, RouteError
from longhaul.liberty import LoadedLibrary, library_units
from longhaul.spice_read import parse_spice
from longhaul.variation import CellVariation, from_arc


@dataclass(frozen=True)
class TransitionTable:
    """One output transition table in SI: transition at each input slew and load."""

    edge: str  # "rise" or "fall"
    slews_s: tuple[float, ...]  # input_net_transition axis, seconds
    loads_f: tuple[float, ...]  # total_output_net_capacitance axis, farads
    values_s: tuple[tuple[float, ...], ...]  # values_s[i][j] at slews_s[i], loads_f[j]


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
    min_slew_rise_in: float  # Liberty time units
    min_slew_fall_in: float
    max_slew: float
    width_um: float
    height_um: float
    drive_ohms: float  # delay-vs-load slope at the smallest slew, the larger output edge
    input_cap_f: float  # input pin capacitance
    # LVF early/late 1σ delay spread, None when the library has no sigma tables.
    variation: CellVariation | None = None
    # Auxiliary .subckt ports tied to a primary rail: (pin, "power"|"ground").
    aux_rails: tuple[tuple[str, str], ...] = ()
    transition_tables: tuple[TransitionTable, ...] = ()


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

    def vths(self) -> list[str]:
        return sorted({v for v, _, _ in self.cells})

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


def _slew_axis(cell_name: str, out_pin, input_pin: str, kind: str) -> list[float]:
    arcs = out_pin.timing_arcs(related_pin=input_pin)
    values: list[float] = []
    for arc in arcs:
        table = arc.table(kind)
        if table is None:
            continue
        roles = table.axis_roles()
        if "input_net_transition" not in roles:
            raise ConfigError(
                f"{cell_name}: {kind} table has no input_net_transition axis")
        axis = table.index_1 if roles.index("input_net_transition") == 0 else table.index_2
        values.extend(axis)
    if not values:
        raise ConfigError(f"{cell_name}: no {kind} table for pin {input_pin}")
    return values


def _drive_ohms(cell_name: str, out_pin, input_pin: str, kinds: Sequence[str],
                time_s: float, cap_f: float) -> float:
    """Driver resistance: the least-squares slope of delay against load in the row of the
    smallest input slew, the larger over the given delay tables, in ohms."""
    slopes = []
    for kind in kinds:
        for arc in out_pin.timing_arcs(related_pin=input_pin):
            table = arc.table(kind)
            if table is None:
                continue
            roles = table.axis_roles()
            if sorted(roles) != ["input_net_transition", "total_output_net_capacitance"]:
                raise ConfigError(f"{cell_name}: {kind} table axes are {roles}, expected "
                                  "input_net_transition and total_output_net_capacitance")
            by_slew = roles.index("input_net_transition") == 0
            slews, loads = ((table.index_1, table.index_2) if by_slew
                            else (table.index_2, table.index_1))
            if len(loads) < 2:
                raise ConfigError(f"{cell_name}: {kind} table has fewer than two loads")
            row = slews.index(min(slews))
            delays = [table.value_at(row, j) if by_slew else table.value_at(j, row)
                      for j in range(len(loads))]
            slopes.append(statistics.linear_regression(loads, delays).slope)
    return max(slopes) * time_s / cap_f


def _transition_tables(out_pin, input_pin: str,
                       time_s: float, cap_f: float) -> tuple[TransitionTable, ...]:
    """The arc's rise/fall transition tables in SI.

    Only tables over exactly (input slew, output load) are kept; any other
    shape is skipped silently, because this only feeds an estimate and must
    never refuse a catalog.
    """
    tables = []
    for arc in out_pin.timing_arcs(related_pin=input_pin):
        for kind, edge in (("rise_transition", "rise"), ("fall_transition", "fall")):
            table = arc.table(kind)
            if table is None:
                continue
            roles = table.axis_roles()
            if set(roles) != {"input_net_transition", "total_output_net_capacitance"}:
                continue
            by_slew = roles.index("input_net_transition") == 0
            slews, loads = ((table.index_1, table.index_2) if by_slew
                            else (table.index_2, table.index_1))
            values = tuple(
                tuple((table.value_at(i, j) if by_slew else table.value_at(j, i)) * time_s
                      for j in range(len(loads)))
                for i in range(len(slews)))
            tables.append(TransitionTable(
                edge=edge,
                slews_s=tuple(s * time_s for s in slews),
                loads_f=tuple(c * cap_f for c in loads),
                values_s=values))
    return tuple(tables)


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
    """Macro names in `lef` matching `cells.regex` with 1 signal input and 1 signal output."""
    rx = re.compile(cfg.cell_regex)
    return tuple(sorted(
        name for name in lef.macro_names()
        if rx.fullmatch(name) is not None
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


def build_catalog(cfg: Config, libraries: list[LoadedLibrary],
                  lef: lef_tools.LefLibrary | None = None) -> Catalog:
    rx = re.compile(cfg.cell_regex)
    if lef is None:
        lef = lef_tools.parse_lef(list(cfg.lef_files))
    subckts, dup_subckts = _scan_subckts(cfg.netlists)
    dup_macros = set(lef.duplicate_macro_names())
    cells: dict[tuple[str, str, int], Cell] = {}
    warnings: list[str] = []

    for lib in libraries:
        time_s, cap_f = library_units(lib)
        for name in lib.doc.cells():
            m = rx.fullmatch(name)
            if m is None:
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

            vth, family, drive = _attributes(cfg, lib, name, cell, m)
            key = (vth, family, drive)
            if key in cells:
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

            rise_kind, fall_kind = (
                ("cell_fall", "cell_rise") if inverting else ("cell_rise", "cell_fall"))
            rise_axis = _slew_axis(name, out, inp.name, rise_kind)
            fall_axis = _slew_axis(name, out, inp.name, fall_kind)
            cells[key] = Cell(
                name=name, vth=vth, family=family, drive=drive,
                inverting=inverting, input_pin=inp.name, output_pin=out.name,
                power_pin=power, ground_pin=ground, subckt_ports=ports,
                pin_layer=layer,
                min_slew_rise_in=min(rise_axis),
                min_slew_fall_in=min(fall_axis),
                max_slew=max(rise_axis + fall_axis),
                width_um=macro.width_microns, height_um=macro.height_microns,
                drive_ohms=_drive_ohms(name, out, inp.name, (rise_kind, fall_kind),
                                       time_s, cap_f),
                input_cap_f=_input_cap_f(name, inp),
                variation=_cell_variation(name, out, inp.name, time_s, cap_f),
                aux_rails=aux_rails,
                transition_tables=_transition_tables(out, inp.name, time_s, cap_f))
    decaps = _build_decaps(cfg, lef, dup_macros, subckts, dup_subckts)
    warnings += _prefilter_warnings(cfg, lef, libraries, cells)
    return Catalog(cells, warnings, decaps)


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
