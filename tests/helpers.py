"""Shared test helpers."""

import math
import re
import time
from dataclasses import replace
from pathlib import Path

from conftest import CONFIG


def _demo_text() -> str:
    """The test config, with every relative asset path absolute, so a
    copy written under tmp_path still resolves the vendored files."""
    text = CONFIG.read_text()
    for prefix in ('"ihp-sg13cmos5l/', '"bin/'):
        text = text.replace(prefix, f'"{CONFIG.parent}/{prefix[1:]}')
    return text

from longhaul.catalog import Catalog
from longhaul.config import Config, ModelLib, load_config
from longhaul.magic_cap import CapGeometry, CapPerUm
from longhaul.model import RouteInputs, default_route, wire_from_backend
from longhaul.transient import NgspiceTransientBackend
from longhaul.wire_rc import MagicWireRCBackend, RCPerUm, WireRCBackend


def config_with(tmp_path: Path, search_paths=None, source_regex=None) -> Config:
    """Load a copy of the reference config with Liberty settings replaced."""
    text = _demo_text()
    if search_paths is not None:
        arr = ", ".join(f'"{p}"' for p in search_paths)
        text, n = re.subn(
            r"^search_paths = .*$", lambda m: f"search_paths = [{arr}]",
            text, count=1, flags=re.MULTILINE)
        assert n == 1
    if source_regex is not None:
        text, n = re.subn(
            r"(\[\[liberty\.sources\]\]\nregex = ).*$",
            lambda m: f"{m.group(1)}'{source_regex}'",
            text, count=1, flags=re.MULTILINE)
        assert n == 1
    copy = tmp_path / "config_copy.toml"
    copy.write_text(text)
    return load_config(copy)


def config_with_source_regex(tmp_path: Path, regex: str) -> Config:
    return config_with(tmp_path, source_regex=regex)


def write_synthetic_lib(
    directory: Path,
    name: str,
    nom_voltage: float = 1.08,
    nom_temperature: float = 125.0,
    time_unit: str = "1ns",
    slew_derate_from_library: float | None = None,
    capacitive_load_unit: str | None = None,
    **thresholds: float,
) -> Path:
    """Write a minimal valid Liberty file named <name>.lib.

    `thresholds` overrides header attributes by Liberty name, e.g.
    slew_upper_threshold_pct_rise=90. `capacitive_load_unit` is the unit
    word, e.g. "ff"; the header line is left out when it is None.
    """
    attrs = {
        "slew_lower_threshold_pct_rise": 20,
        "slew_upper_threshold_pct_rise": 80,
        "slew_lower_threshold_pct_fall": 20,
        "slew_upper_threshold_pct_fall": 80,
        "input_threshold_pct_rise": 50,
        "input_threshold_pct_fall": 50,
        "output_threshold_pct_rise": 50,
        "output_threshold_pct_fall": 50,
    }
    attrs.update(thresholds)
    if slew_derate_from_library is not None:
        attrs["slew_derate_from_library"] = slew_derate_from_library
    lines = "\n".join(f"  {k} : {v};" for k, v in attrs.items())
    cap_line = ("" if capacitive_load_unit is None
                else f"  capacitive_load_unit (1, {capacitive_load_unit});\n")
    text = f"""library ({name}) {{
  delay_model : table_lookup;
  time_unit : "{time_unit}";
{cap_line}  voltage_unit : "1V";
  nom_voltage : {nom_voltage};
  nom_temperature : {nom_temperature};
{lines}
  cell (synthetic_cell) {{
    area : 1.0;
  }}
}}
"""
    path = directory / f"{name}.lib"
    path.write_text(text)
    return path


def config_with_cell_regex(tmp_path: Path, regex: str) -> Config:
    """Load a copy of the reference config with cells.regex replaced."""
    text = _demo_text()
    text, n = re.subn(
        r"^(\[cells\].*?^regex = )[^\n]*$", lambda m: f"{m.group(1)}'{regex}'",
        text, count=1, flags=re.MULTILINE | re.DOTALL)
    assert n == 1
    copy = tmp_path / "config_copy.toml"
    copy.write_text(text)
    return load_config(copy)


def config_with_netlists(tmp_path: Path, netlists) -> Config:
    """Load a copy of the reference config with spice.netlists replaced."""
    text = _demo_text()
    arr = ", ".join(f'"{p}"' for p in netlists)
    text, n = re.subn(
        r"^netlists = \[.*?\]$", lambda m: f"netlists = [{arr}]",
        text, count=1, flags=re.MULTILINE | re.DOTALL)
    assert n == 1
    copy = tmp_path / "config_copy.toml"
    copy.write_text(text)
    return load_config(copy)


def fake_cap(geometry) -> CapPerUm:
    return CapPerUm(500.0, 40.0, 0.0, 0.0)


class FakeWireRCBackend(MagicWireRCBackend):
    """The production Magic backend with a fixed extraction, for tool-free tests."""

    requires_tools = False

    def __init__(self, cap_fn=fake_cap):
        super().__init__(Path("/nonexistent/magicrc"), "style", "magic-test",
                         Path("/nonexistent/cache"))
        self.cap_fn = cap_fn

    @property
    def identity(self) -> str:
        return getattr(self, "identity_value", "magic:test")

    def input_files(self):
        return ()  # the fake magicrc path does not exist and is never read

    def refresh(self, cancel=None):
        # Tool-free fake: no identity to re-probe (the inherited Magic
        # refresh would look for the real magic binary).
        pass

    def _cap_per_um(self, cfg, layer, width_um, spacing_um, below_layer, above_layer,
                    below_density=1.0, above_density=1.0, stack=None, cancel=None,
                    neighbor_width_um=None):
        return self.cap_fn(CapGeometry(
            layer, width_um, spacing_um, below_layer, above_layer, cfg.rc_corner,
            below_density=below_density, above_density=above_density,
            neighbor_width_um=neighbor_width_um))


class SiteWireRCBackend(WireRCBackend):
    """A plain (non-Magic) backend with fixed RC; via resistance comes from the LEF."""

    requires_tools = False

    @property
    def name(self) -> str:
        return "site"

    @property
    def identity(self) -> str:
        return "site:test"

    def supports_over_under_planes(self) -> bool:
        return True

    def rc_per_um(self, cfg, pvt, layer, width_um, spacing_um, below_layer, above_layer,
                  below_density=1.0, above_density=1.0,
                  rules=None, stack=None, cancel=None, neighbor_width_um=None):
        return RCPerUm(0.05, 2e-16, 1.2e-16, 0.8e-16)


def site_wire_backend(cfg) -> SiteWireRCBackend:
    """The factory `helpers:site_wire_backend` in test configs names."""
    return SiteWireRCBackend()


class PlaneChoiceBackend(SiteWireRCBackend):
    """A site backend whose plane hooks return per-layer tuples (None elsewhere).

    `pairs` restricts which (below, above) combinations exist per layer; a
    layer missing from it allows every pair.
    """

    def __init__(self, below=None, above=None, name="planes", pairs=None):
        self._below = dict(below or {})
        self._above = dict(above or {})
        self._pairs = dict(pairs or {})
        self._plane_name = name

    @property
    def name(self) -> str:
        return self._plane_name

    def below_layer_choices(self, stack, layer):
        return self._below.get(layer)

    def above_layer_choices(self, stack, layer):
        return self._above.get(layer)

    def supports_plane_pair(self, stack, layer, below_layer, above_layer):
        pairs = self._pairs.get(layer)
        if pairs is None:
            return True
        return (below_layer, above_layer) in pairs


class WidthLimitBackend(PlaneChoiceBackend):
    """A site backend refusing widths above a limit on one layer (or all).

    Every `rc_per_um` call is counted, so a test can prove a run never asks
    for a geometry the plan already checked.
    """

    def __init__(self, layer, limit_um, **kwargs):
        super().__init__(**kwargs)
        self.limit_layer = layer
        self.limit_um = limit_um
        self.calls = 0

    def over_limit(self, layer, width_um) -> bool:
        return ((self.limit_layer is None or layer == self.limit_layer)
                and width_um > self.limit_um)

    def rc_per_um(self, cfg, pvt, layer, width_um, **kwargs):
        self.calls += 1
        if self.over_limit(layer, width_um):
            raise KeyError(f"{layer} has no table entry for {width_um:g} um")
        return super().rc_per_um(cfg, pvt, layer, width_um, **kwargs)


class NanCapBackend(WidthLimitBackend):
    """Refuses the same over-limit widths with a NaN capacitance, not an error."""

    def rc_per_um(self, cfg, pvt, layer, width_um, **kwargs):
        if self.over_limit(layer, width_um):
            self.calls += 1
            return RCPerUm(0.05, math.nan, 1.2e-16, 0.8e-16)
        return super().rc_per_um(cfg, pvt, layer, width_um, **kwargs)


class FixedTransientBackend(NgspiceTransientBackend):
    """The real ngspice deck/run path with a fixed identity and no tool requirement."""

    requires_tools = False
    # Test-double switch: a fixed fake run never offers the coarse-search preset,
    # so default solves fall back to the Liberty seed without launching a coarse run.
    search_accuracy_modes = frozenset()

    def __init__(self):
        super().__init__("ngspice-test")

    @property
    def identity(self) -> str:
        return getattr(self, "identity_value", "ngspice:test")


def patch_runner(monkeypatch, tech, runner):
    """Run a probe's decks through `runner` instead of the backend's own runner."""
    monkeypatch.setattr(tech.transient_backend, "run_with_retry", runner)


def route(pdk, **changes):
    """The default route with fields replaced."""
    return replace(default_route(pdk.cfg, pdk.catalog, pdk.stack), **changes)


def synthetic_route(**changes):
    """A complete route with no config or PDK behind it.

    Unit tests of scoring and scheduling only need the route's fields; a route
    built from the reference config would make them depend on the IHP PDK.
    """
    base = RouteInputs(
        vth="std", family="buf", drive=1, length_um=1000.0,
        layer="Metal3", below_layer="Metal2", above_layer="Metal4",
        width_factor=1.0, spacing_factor=1.0,
        via_cuts=1, supply_pin_ohms=0.0, end_load=False)
    return replace(base, **changes)


class _SyntheticLayer:
    """One routing layer's LEF minima, enough for validate_route()."""

    min_width_um = 0.2
    direction = "HORIZONTAL"
    pitch_x_um = 0.48
    pitch_y_um = 0.42
    offset_x_um = 0.0
    offset_y_um = 0.0

    def min_cuts(self, width_um):
        return 1

    def min_spacing(self, width_um):
        return 0.2


class _SyntheticStack:
    """The layer order and minima validate_route() checks, without a tech LEF."""

    _names = ("Metal1", "Metal2", "Metal3", "Metal4")

    def names(self):
        return self._names

    def index(self, name):
        return self._names.index(name)

    def layer(self, name):
        self.index(name)
        return _SyntheticLayer()


def synthetic_tech(workers=2):
    """The smallest technology stand-in that can validate a synthetic route.

    A wave driven by an injected solver never builds a deck or reads a file, so
    it needs only the catalog entry, the layer order and the bounds that
    validate_route() checks. This keeps optimizer scheduling tests PDK-free.
    """
    from types import SimpleNamespace

    cfg = SimpleNamespace(
        end_load_family="buf", end_load_drive=1,
        width_factor=SimpleNamespace(min=0.1),
        spacing_factor=SimpleNamespace(min=0.1),
        below_scale=SimpleNamespace(min=1.0),
        above_scale=SimpleNamespace(min=1.0),
        below_density=SimpleNamespace(min=0.1, max=1.0),
        above_density=SimpleNamespace(min=0.1, max=1.0),
        supply_pin_ohms=SimpleNamespace(min=0.0),
        vdd_boost_pct=SimpleNamespace(default=0.0, min=-10.0, max=20.0, step=1.0),
        via_cut_choices=(1, 2))
    cell = SimpleNamespace(name="synthetic_buf_1", inverting=False)
    return SimpleNamespace(
        cfg=cfg, catalog=Catalog({("std", "buf", 1): cell}),
        stack=_SyntheticStack(), workers=workers)


def _config_copy(tmp_path: Path, pattern: str, repl: str, flags: int = re.MULTILINE) -> Path:
    """Write a copy of the reference config with one regex substitution; return its path."""
    text, n = re.subn(pattern, lambda m: m.group(1) + repl if m.groups() else repl,
                      _demo_text(), count=1, flags=flags)
    assert n == 1, pattern
    copy = tmp_path / "config_copy.toml"
    copy.write_text(text)
    return copy


def config_with_osdi(tmp_path: Path, osdi_path: str) -> Path:
    """Config file whose osdi list is the single given path."""
    return _config_copy(tmp_path, r"^(osdi = )\[.*?\]$", f'["{osdi_path}"]', re.MULTILINE | re.DOTALL)


def config_without_magic_layer(tmp_path: Path, layer: str) -> Path:
    """Config file with `layer` removed from [rc.magic_layers]."""
    return _config_copy(tmp_path, rf"^{layer} = \"metal\d\"\n", "")


def config_with_end_load_drive(tmp_path: Path, drive: int) -> Path:
    """Config file with [end_load] drive replaced."""
    return _config_copy(tmp_path, r"(\[end_load\].*?^drive = )\d+", str(drive), re.MULTILINE | re.DOTALL)


def six_port_config(tmp_path: Path, rail_pins=None, lef_uses=("POWER", "GROUND"),
                    cells=("sg13cmos5l_buf_4", "sg13cmos5l_inv_2"), subckt_cells=None) -> Path:
    """A config copy whose named cells have six .subckt ports: VPW OUT VDD IN VNW VSS.

    The body is unchanged, so the two new ports connect to nothing inside the
    cell. `lef_uses` gives the LEF USE of (VNW, VPW), or None for no LEF taps.
    `rail_pins` defaults to {"VNW": "power", "VPW": "ground"}; {} appends no table.
    """
    if subckt_cells is None:
        subckt_cells = cells
    demo = load_config(CONFIG)
    net_text = demo.netlists[0].read_text()
    for cell in subckt_cells:
        net_text, n = re.subn(
            rf"^\.subckt {re.escape(cell)} (\S+) (\S+) VDD VSS\s*$",
            rf".subckt {cell} VPW \1 VDD \2 VNW VSS",
            net_text, count=1, flags=re.MULTILINE)
        assert n == 1, cell
    net_copy = tmp_path / "sixport.spice"
    net_copy.write_text(net_text)
    lef_text = demo.lef_files[1].read_text()
    if lef_uses is not None:
        pins = ""
        for pin, use in (("VNW", lef_uses[0]), ("VPW", lef_uses[1])):
            pins += (f"  PIN {pin}\n    DIRECTION INOUT ;\n    USE {use} ;\n"
                     "    PORT\n      LAYER Metal1 ;\n        RECT 0 0 0.1 0.1 ;\n    END\n"
                     f"  END {pin}\n")
        for cell in cells:
            lef_text, n = re.subn(rf"^END {re.escape(cell)}$",
                                  lambda m: pins + m.group(0),
                                  lef_text, count=1, flags=re.MULTILINE)
            assert n == 1, cell
    lef_copy = tmp_path / "sixport.lef"
    lef_copy.write_text(lef_text)
    text = _demo_text()
    text, n = re.subn(r"^files = \[.*?\]$",
                      lambda m: f'files = ["{demo.lef_files[0]}", "{lef_copy}"]',
                      text, count=1, flags=re.MULTILINE | re.DOTALL)
    assert n == 1
    text, n = re.subn(r"^netlists = \[.*?\]$",
                      lambda m: f'netlists = ["{net_copy}"]',
                      text, count=1, flags=re.MULTILINE | re.DOTALL)
    assert n == 1
    if rail_pins is None:
        rail_pins = {"VNW": "power", "VPW": "ground"}
    if rail_pins:
        body = "".join(f'{pin} = "{role}"\n' for pin, role in rail_pins.items())
        text += f"\n[cells.rail_pins]\n{body}"
    path = tmp_path / "sixport.toml"
    path.write_text(text)
    return path


def two_vth_catalog(catalog: Catalog) -> Catalog:
    """The catalog plus a copy of every cell under Vth "lvt" (same devices)."""
    cells = dict(catalog.cells)
    for (vth, family, drive), cell in catalog.cells.items():
        cells[("lvt", family, drive)] = replace(cell, vth="lvt")
    return Catalog(cells, list(catalog.warnings))


def two_vth_models(tmp_path: Path) -> tuple[ModelLib, ...]:
    """A four-section model file and its corner/Vth-keyed entries.

    Corner sections hold a harmless .param; each device section nests the
    demo's own model library at mos_ss, so decks run the same devices.
    """
    demo_lib = load_config(CONFIG).models[0].path
    path = tmp_path / "models.lib"
    path.write_text(
        ".lib Corner_SS\n.param longhaul_corner=1\n.endl Corner_SS\n"
        ".lib Corner_TT\n.param longhaul_corner=2\n.endl Corner_TT\n"
        f".lib STD_Devices\n.lib {demo_lib} mos_ss\n.endl STD_Devices\n"
        f".lib LVT_Devices\n.lib {demo_lib} mos_ss\n.endl LVT_Devices\n")
    return (ModelLib(path, "Corner_SS", corners=("SS",)),
            ModelLib(path, "Corner_TT", corners=("TT",)),
            ModelLib(path, "STD_Devices", vths=("std",)),
            ModelLib(path, "LVT_Devices", vths=("lvt",)))


def demo_cell_library(tmp_path: Path, include: bool = False) -> Path:
    """The ten demo LPE files concatenated as one multi-cell library.

    The .subckt/.ends directives are upper-cased (the ends gain the cell
    name); ports and bodies are verbatim. With `include`, an `extra.inc`
    holding one .param sits beside the library and is included at the top.
    """
    lpe_dir = CONFIG.parent / "ihp-sg13cmos5l" / "lpe"
    parts = ["*|DSPF 1.0\n"]
    if include:
        (tmp_path / "extra.inc").write_text(".param lh_extra = 1\n")
        parts.append('.include "extra.inc"\n')
    for source in sorted(lpe_dir.glob("*.spice")):
        lines = source.read_text().splitlines()
        name = source.stem
        for i, line in enumerate(lines):
            tokens = line.split()
            if len(tokens) >= 2 and tokens[0].lower() == ".subckt":
                name = tokens[1]
                lines[i] = ".SUBCKT " + " ".join(tokens[1:])
            elif tokens and tokens[0].lower() == ".ends":
                lines[i] = f".ENDS {name}"
        parts.append("\n".join(lines) + "\n")
    path = tmp_path / "cells.dspf"
    path.write_text("".join(parts))
    return path


def config_with_libraries(tmp_path: Path, libraries, prebuilt=(), algorithm=None) -> Path:
    """Config copy with [spice.lpe] prebuilt/prebuilt_libraries (and algorithm)."""
    text = _demo_text()
    def listed(name, values):
        return f"{name} = [" + ", ".join(f'"{v}"' for v in values) + "]"
    text, n = re.subn(r"^prebuilt = \[.*?\]$",
                      lambda m: listed("prebuilt", prebuilt) + "\n"
                      + listed("prebuilt_libraries", libraries),
                      text, count=1, flags=re.MULTILINE | re.DOTALL)
    assert n == 1
    if algorithm is not None:
        text, n = re.subn(r"^algorithm = .*$",
                          lambda m: f'algorithm = "{algorithm}"',
                          text, count=1, flags=re.MULTILINE)
        assert n == 1
    path = tmp_path / "libraries.toml"
    path.write_text(text)
    return path


def demo_config_copy(tmp_path: Path, text: str | None = None,
                     name: str = "demo.toml") -> Path:
    """A copy of the demo config whose asset paths keep pointing at the demo's files."""
    path = tmp_path / name
    path.write_text(_demo_text() if text is None else text)
    return path


def _toml_literal(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_toml_literal(item) for item in value) + "]"
    return f'"{value}"'


def config_with_key(tmp_path: Path, dotted: str, value) -> Path:
    """Config file whose dotted key is set to `value`, replacing the reference line.

    The key must already exist in the reference config; the section is found by
    its header, so a dotted key such as `spice.lpe.reduce.algorithm` works.
    """
    *section_parts, key = dotted.split(".")
    section = ".".join(section_parts)
    literal = _toml_literal(value)
    out = []
    in_section = not section
    replaced = False
    for line in _demo_text().splitlines():
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            in_section = stripped.strip("[]") == section
        elif in_section and "=" in stripped and stripped.split("=", 1)[0].strip() == key:
            out.append(f"{key} = {literal}")
            replaced = True
            continue
        out.append(line)
    assert replaced, dotted
    copy = tmp_path / "config_copy.toml"
    copy.write_text("\n".join(out) + "\n")
    return copy


def config_with_tran_step(tmp_path: Path, value) -> Path:
    """Config file with [solve] tran_step replaced."""
    return config_with_key(tmp_path, "solve.tran_step", value)


def config_with_reduce(tmp_path: Path, algorithm: str) -> Path:
    """Config file with [spice.lpe.reduce] algorithm replaced."""
    return config_with_key(tmp_path, "spice.lpe.reduce.algorithm", algorithm)


def fake_drive_ohms(cell, cancel=None, executor=None, progress=None):
    """A fixed measured drive resistance for tool-free tests."""
    return 1000.0


def fake_tech(pdk, cache_dir: Path, cap_fn=fake_cap, wire_rc_backend=None):
    """A Tech stand-in built from the PDK fixture, with a fake wire extraction.

    `wire` goes through the same `wire_from_backend` path as `Tech.wire`, so a
    test exercises the production backend seam rather than a parallel model.
    """
    from types import SimpleNamespace

    from longhaul.model import RcMemo, rc_geometry, rc_precheck, scale_refusal
    from longhaul.wire_rc import RCPerUm

    wire_rc_backend = wire_rc_backend or FakeWireRCBackend(cap_fn)
    transient_backend = FixedTransientBackend()

    tech = SimpleNamespace(
        cfg=pdk.cfg, pvt=pdk.pvt, th=pdk.th, catalog=pdk.catalog, stack=pdk.stack,
        rules=pdk.rules, file_hashes={}, ngspice_id="ngspice-test", magic_id="magic-test",
        cache_dir=cache_dir, workers=2,
        wire_rc_backend=wire_rc_backend,
        transient_backend=transient_backend,
        rc_memo=RcMemo())

    def wire(route, end_cell=None, cancel=None):
        return wire_from_backend(tech.cfg, tech.pvt, tech.catalog, tech.stack, tech.rules,
                                 wire_rc_backend, route, end_cell=end_cell,
                                 cancel=cancel, rc_memo=tech.rc_memo)

    tech.wire = wire

    def rc_refusal(route):
        geometry = rc_geometry(tech.stack, route, wire_rc_backend)
        refusal = rc_precheck(tech, [geometry]).get(geometry)
        if refusal is not None:
            return refusal
        rc = tech.rc_memo.get(geometry)
        if isinstance(rc, RCPerUm):
            return scale_refusal(rc, route, wire_rc_backend.name)
        return None

    tech.rc_refusal = rc_refusal
    tech.via_cut_ohm = lambda cut: wire_rc_backend.via_cut_ohm(
        tech.cfg, tech.pvt, cut, tech.stack, tech.rules)
    # Stands in for the extraction, which needs Magic: every cell maps to the first
    # PDK netlist, so a fake deck includes a real file with the cells' subckts.
    tech.cell_netlists = lambda cells, cancel=None: {c.name: pdk.cfg.netlists[0] for c in cells}
    def _cells_for(route, end):
        cells = [tech.catalog.get(route.vth, route.family, route.drive)]
        predriver_cell = tech.catalog.resolve_predriver(
            getattr(route, "predriver", "") or tech.cfg.predriver,
            route.vth,
            tech.cfg.end_load_family,
            tech.cfg.end_load_drive,
        )
        if predriver_cell.name not in {c.name for c in cells}:
            cells.append(predriver_cell)
        if end.cell is not None and end.cell.name not in {c.name for c in cells}:
            cells.append(end.cell)
        if getattr(route, "decap_count", 0) > 0 and getattr(tech.catalog, "decaps", None):
            decap = tech.catalog.resolve_decap(getattr(route, "decap_cell", ""))
            if decap is not None and decap.name not in {c.name for c in cells}:
                cells.append(decap)
        return tuple(dict.fromkeys(cells))

    tech.cells_for = _cells_for
    tech.drive_ohms = fake_drive_ohms
    return tech


def canned_result(route, max_tran_ns, status="met", n_stages=3, polarity_fix=None,
                  sweep_id=None, seconds=1.0, simulated=1, probe_keys=()):
    """A SolveResult for a fake solve: delays scale with the route length."""
    from longhaul.probe import ProbeResult
    from longhaul.solve import SolveResult

    probe = None
    if status == "met":
        delay = route.length_um * 1.4e-12
        probe = ProbeResult(
            key="k", n_stages=n_stages, stage_length_um=route.length_um / n_stages,
            delay_rise_s=delay, delay_fall_s=delay * 1.2,
            tran_rise_s=(1e-10,) * n_stages, tran_fall_s=(1e-10,) * n_stages,
            run_dir=Path("/nonexistent"), seconds=0.1, ngspice_runs=2, cached=False)
    return SolveResult(
        route=route, max_tran_s=max_tran_ns * 1e-9, status=status,
        n_stages=n_stages if status == "met" else None, probe=probe,
        best_n=8 if status == "cannot_meet" else None, best_worst_tran_s=None,
        probe_keys=tuple(probe_keys), simulated=simulated, cached=0, ngspice_runs=2,
        seconds=seconds, cell_count=n_stages if status == "met" else None,
        cell_area_um2=None, error="boom" if status == "failed" else None,
        facts=None, polarity_fix=polarity_fix, sweep_id=sweep_id)


def small_plan(pdk):  # 2 curves x 3 lengths, two limits each
    from longhaul.sweep import plan_sweep
    from longhaul.sweep_spec import parse_sweep

    return plan_sweep(parse_sweep({"sweep": {
        "x": {"param": "length_um", "from": 1000.0, "to": 3000.0}, "max_points": 6,
        "group_by": [{"param": "drive", "values": [1, 4]},
                     {"param": "max_tran_ns", "values": [0.5, 0.3]}]}}),
        pdk.cfg, pdk.catalog, pdk.stack, pdk.th)


def three_points(pdk):
    """A met, a cannot_meet and a failed PointResult on the default route."""
    from longhaul.sweep import Point, PointResult

    r = route(pdk)
    curve = (("drive", 1),)
    pt = Point(0.5, 1000.0, curve)
    return [PointResult(r, pt, canned_result(r, 0.5, "met")),
            PointResult(r, pt, canned_result(r, 0.1, "cannot_meet")),
            PointResult(r, pt, None, "boom")]


def _plan_points(plan, status_of, fixes=None):
    """PointResults for every planned point; status_of(i) names the i-th status."""
    from longhaul.sweep import PointResult

    out = []
    for i, (pr, pt) in enumerate((r, p) for r in plan.routes for p in r.points):
        status = status_of(i)
        fix = fixes[i] if fixes else None
        if status == "failed":
            out.append(PointResult(pr.route, pt, None, "boom"))
        else:
            out.append(PointResult(pr.route, pt, canned_result(
                pr.route, pt.max_tran_ns, status, polarity_fix=fix)))
    return out


def line_plan(pdk, statuses, fixes=None):
    """One curve over lengths 1000..3000 (three points); the PointResults follow `statuses`."""
    from longhaul.sweep import plan_sweep
    from longhaul.sweep_spec import parse_sweep

    plan = plan_sweep(parse_sweep({"sweep": {
        "x": {"param": "length_um", "from": 1000.0, "to": 3000.0}, "max_points": 3}}),
        pdk.cfg, pdk.catalog, pdk.stack, pdk.th)
    return plan, _plan_points(plan, lambda i: statuses[i], fixes)


def two_curve_plan(pdk):
    """drive=1 and drive=4 over three lengths, every point met."""
    from longhaul.sweep import plan_sweep
    from longhaul.sweep_spec import parse_sweep

    plan = plan_sweep(parse_sweep({"sweep": {
        "x": {"param": "length_um", "from": 1000.0, "to": 3000.0}, "max_points": 6,
        "group_by": [{"param": "drive", "values": [1, 4]}]}}),
        pdk.cfg, pdk.catalog, pdk.stack, pdk.th)
    return plan, _plan_points(plan, lambda i: "met")


def fake_sweep_solve(tech, route, max_tran_ns, cancel=None, progress=None, sweep_id=None):
    """A stand-in for the solve a sweep runs."""
    return canned_result(route, max_tran_ns, sweep_id=sweep_id)


HELD: list = []


def keep_alive(widget):
    """Hold a test window strongly until pytest-qt has closed it (see conftest).

    A MainWindow is in a reference cycle (window -> sweep tab -> main) and pytest-qt holds
    windows by weakref, so without this the cyclic GC can delete the C++ window while Qt
    is still processing events during teardown."""
    HELD.append(widget)
    return widget


def canned(route, max_tran_ns, status="met"):
    from longhaul.probe import ProbeResult
    from longhaul.solve import SolveResult

    probe = ProbeResult(
        key="k", n_stages=3, stage_length_um=route.length_um / 3, delay_rise_s=1.2e-9,
        delay_fall_s=1.3e-9, tran_rise_s=(0.3e-9, 0.4e-9, 0.35e-9),
        tran_fall_s=(0.25e-9, 0.45e-9, 0.3e-9), run_dir=Path("."), seconds=0.1,
        ngspice_runs=2, cached=False)
    met = status == "met"
    return SolveResult(
        route=route, max_tran_s=max_tran_ns * 1e-9, status=status,
        n_stages=3 if met else None, probe=probe if met else None,
        best_n=None if met else 8, best_worst_tran_s=None if met else 0.9e-9,
        probe_keys=("k",), simulated=1, cached=0, ngspice_runs=2, seconds=0.1,
        cell_count=3 if met else None, cell_area_um2=10.0 if met else None,
        error="boom" if status == "failed" else None)


def fake_solve(tech, route, max_tran_ns, cancel=None, progress=None):
    """A stand-in for the main tab's solve."""
    return canned(route, max_tran_ns)


# -- driving the Optimize scatter with real Qt events ----------------------------
#
# The scatter is a pyqtgraph scene: these send the same QMouseEvent/QWheelEvent/
# QKeyEvent a user would, to the plot's viewport, so pyqtgraph's own hover, click,
# drag and wheel handling runs. Positions are viewport (= scene) pixels.


DRAG_STEP_S = 0.012  # just past pyqtgraph's 100 Hz mouse-move rate limit


def _mouse(view, kind, pos, button, buttons):
    from PyQt6.QtCore import QPointF, Qt
    from PyQt6.QtGui import QMouseEvent
    from PyQt6.QtWidgets import QApplication

    viewport = view.plot.viewport()
    pos = QPointF(pos)
    event = QMouseEvent(kind, pos, QPointF(viewport.mapToGlobal(pos.toPoint())),
                        button, buttons, Qt.KeyboardModifier.NoModifier)
    QApplication.sendEvent(viewport, event)


def plot_hover(view, pos):
    """Move the pointer, no button held, to `pos`."""
    from PyQt6.QtCore import QEvent, Qt

    _mouse(view, QEvent.Type.MouseMove, pos, Qt.MouseButton.NoButton,
           Qt.MouseButton.NoButton)


def plot_click(view, pos, button=None):
    from PyQt6.QtCore import QEvent, Qt

    button = button or Qt.MouseButton.LeftButton
    _mouse(view, QEvent.Type.MouseButtonPress, pos, button, button)
    _mouse(view, QEvent.Type.MouseButtonRelease, pos, button, Qt.MouseButton.NoButton)


def plot_double_click(view, pos):
    from PyQt6.QtCore import QEvent, Qt

    left, none = Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton
    _mouse(view, QEvent.Type.MouseButtonPress, pos, left, left)
    _mouse(view, QEvent.Type.MouseButtonRelease, pos, left, none)
    _mouse(view, QEvent.Type.MouseButtonDblClick, pos, left, left)
    _mouse(view, QEvent.Type.MouseButtonRelease, pos, left, none)


def plot_drag(view, start, end, button, steps=6, check=None):
    """Press at `start`, move to `end` in `steps`, release. `check()` runs after
    the last move, before the release (e.g. to see a zoom box being drawn)."""
    from PyQt6.QtCore import QEvent, QPointF, Qt

    start, end = QPointF(start), QPointF(end)
    _mouse(view, QEvent.Type.MouseButtonPress, start, button, button)
    for i in range(1, steps + 1):
        # pyqtgraph drops scene moves under 10 ms apart (its mouseRateLimit), and a
        # drag only starts on a move it keeps; a hand never moves this fast.
        time.sleep(DRAG_STEP_S)
        _mouse(view, QEvent.Type.MouseMove, start + (end - start) * (i / steps),
               Qt.MouseButton.NoButton, button)
    if check is not None:
        check()
    _mouse(view, QEvent.Type.MouseButtonRelease, end, button, Qt.MouseButton.NoButton)


def plot_wheel(view, pos, notches=1):
    """Turn the wheel `notches` clicks (positive zooms in) with the pointer at `pos`."""
    from PyQt6.QtCore import QPoint, QPointF, Qt
    from PyQt6.QtGui import QWheelEvent
    from PyQt6.QtWidgets import QApplication

    viewport = view.plot.viewport()
    pos = QPointF(pos)
    event = QWheelEvent(pos, QPointF(viewport.mapToGlobal(pos.toPoint())), QPoint(0, 0),
                        QPoint(0, 120 * notches), Qt.MouseButton.NoButton,
                        Qt.KeyboardModifier.NoModifier, Qt.ScrollPhase.NoScrollPhase, False)
    QApplication.sendEvent(viewport, event)


def plot_key(view, key, text=""):
    from PyQt6.QtCore import QEvent, Qt
    from PyQt6.QtGui import QKeyEvent
    from PyQt6.QtWidgets import QApplication

    QApplication.sendEvent(view.plot, QKeyEvent(QEvent.Type.KeyPress, key,
                                                Qt.KeyboardModifier.NoModifier, text))


def plot_leave(view):
    from PyQt6.QtCore import QEvent
    from PyQt6.QtWidgets import QApplication

    QApplication.sendEvent(view.plot.viewport(), QEvent(QEvent.Type.Leave))


def plot_area_point(view, fx, fy):
    """The viewport pixel at fractions (fx, fy) of the data area, from its top left."""
    from PyQt6.QtCore import QPointF

    rect = view.vb.sceneBoundingRect()
    return QPointF(rect.left() + fx * rect.width(), rect.top() + fy * rect.height())


def settle_layout(view, turns=50):
    """Run the event loop until the plot's layout stops moving. pyqtgraph lays
    out its axes and view on posted events, so right after a show or a resize
    its pixel mapping can still be the old one."""
    from PyQt6.QtWidgets import QApplication

    last = None
    for _ in range(turns):
        QApplication.processEvents()
        now = (view.vb.sceneBoundingRect(), view.plot.viewport().size())
        if now == last:
            return
        last = now


def fake_app_exec(monkeypatch, done, timeout=20.0):
    """Stand in for `QApplication.exec()` with a real nested event loop.

    Runs until `done()` is true, or raises after `timeout` seconds. The
    session's failure path calls `QCoreApplication.exit()`, which leaves Qt's
    thread-wide quit flag set: outside the process's one real `exec()` every
    later event loop (including pytest-qt's waits) then returns at once,
    starving the rest of the suite. So `exit()` is intercepted too, ending
    the test's loop instead. Returns the recorded exit codes.
    """
    from PyQt6.QtCore import QCoreApplication, QEventLoop, QTimer
    from PyQt6.QtWidgets import QApplication

    loops, codes = [], []

    def execute(self):
        loop = QEventLoop()
        loops.append(loop)
        deadline = time.monotonic() + timeout
        poll = QTimer()
        poll.setInterval(10)

        def check():
            if done() or time.monotonic() > deadline:
                loop.quit()

        poll.timeout.connect(check)
        poll.start()
        try:
            code = loop.exec()
        finally:
            loops.remove(loop)
            poll.stop()
        if not done():
            raise TimeoutError("the GUI did not finish starting")
        # A failure can land before the loop starts (exit() is then recorded
        # with no loop to end); its code is still what exec() must return.
        return codes[-1] if codes else code

    def exit_(self, code=0):
        codes.append(int(code))
        if loops:  # inside the test's loop: end it as the real exec() would
            loops[-1].exit(int(code))

    monkeypatch.setattr(QCoreApplication, "exit", exit_)
    monkeypatch.setattr(QApplication, "exec", execute)
    return codes


def assert_ir_drops_match(got, want, vdd, *, rel=0.015, floor_v=2.5e-5):
    """Every IR window's drop, VDD - (avg vp - avg vg), agrees with the reference.

    ngspice snaps a window's ends to its own time steps, while the Python
    engine interpolates them. On the demo decks the drops differ by at most
    0.73 % (120 uV of 19 mV, 2026-12-14); with the pre-driver stimulus the
    largest relative difference is 2.55 % on a 0.83 mV window (21 uV,
    2026-12-20, other windows <= 0.91 %), so this checks the drop itself
    within `rel` of the reference plus `floor_v`, not each rail's average to a
    relative bound that would exceed the drop.
    """
    tails = [name[len("irp_"):] for name in want if name.startswith("irp_")]
    assert tails, "no IR windows to compare"
    for tail in tails:
        ref = vdd - (want[f"irp_{tail}"] - want[f"irg_{tail}"])
        val = vdd - (got[f"irp_{tail}"] - got[f"irg_{tail}"])
        assert abs(val - ref) <= rel * abs(ref) + floor_v, (tail, val, ref)


def orient_cycle_values(deck, values: dict) -> dict:
    """Make canned cycle crossings physical for `deck`: a falling node crosses
    its upper slew level first, and every node settles from the previous edge
    (`pre<k>`) before the rise window opens."""
    from longhaul.active_deck import cycle_arrivals
    from longhaul.deck import QUIET_S

    arrivals = cycle_arrivals(deck.measures)
    rise_start = QUIET_S + (deck.tstop_s - QUIET_S) / 2
    for edge, edge_arrivals in arrivals.items():
        for k, arrival in enumerate(edge_arrivals, start=1):
            lo, hi = f"lo{k}_{edge}", f"hi{k}_{edge}"
            if arrival == "fall" and lo in values and hi in values:
                values[lo], values[hi] = (max(values[lo], values[hi]),
                                          min(values[lo], values[hi]))
    for k in range(1, len(arrivals["rise"]) + 1):
        values.setdefault(f"pre{k}", rise_start - 10e-12)
    return values


def cycle_values(deck, transition_s: float, *, q_rise: float = 2e-13,
                 q_fall: float = 1.8e-13, i_init: float = 1e-6) -> dict:
    """Canned cycle-deck measurements with a chosen stage transition."""
    from longhaul.deck import QUIET_S

    period = (deck.tstop_s - QUIET_S) / 2
    measured = deck.n_stages + (1 if deck.end is not None
                                and deck.end.kind == "restorer" else 0)
    window = period / 2
    step = window / (measured + 4)
    values = {"q_rise": q_rise, "q_fall": q_fall, "i_init": i_init}
    half = transition_s / 2
    for edge, base in (("rise", QUIET_S + period), ("fall", QUIET_S + 1.5 * period)):
        values[f"a_{edge}"] = base + step / 2
        values[f"inlo_{edge}"] = base + 35e-12
        values[f"inhi_{edge}"] = base + 65e-12
        for k in range(1, measured + 1):
            at = base + step / 2 + k * step
            values[f"lo{k}_{edge}"] = at - half
            values[f"hi{k}_{edge}"] = at + half
            values[f"at{k}_{edge}"] = at
    return orient_cycle_values(deck, values)
