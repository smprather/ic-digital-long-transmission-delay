"""Shared test helpers."""

import re
from dataclasses import replace
from pathlib import Path

from conftest import CONFIG

from longhaul.catalog import Catalog
from longhaul.config import Config, load_config
from longhaul.magic_cap import CapGeometry, CapPerUm
from longhaul.model import RouteInputs, default_route, wire_from_backend
from longhaul.transient import NgspiceTransientBackend
from longhaul.wire_rc import MagicWireRCBackend


def config_with(tmp_path: Path, search_paths=None, source_regex=None) -> Config:
    """Load a copy of the reference config with Liberty settings replaced."""
    text = CONFIG.read_text()
    if search_paths is not None:
        arr = ", ".join(f'"{p}"' for p in search_paths)
        text, n = re.subn(
            r"^search_paths = .*$", lambda m: f"search_paths = [{arr}]",
            text, count=1, flags=re.M)
        assert n == 1
    if source_regex is not None:
        text, n = re.subn(
            r"(\[\[liberty\.sources\]\]\nregex = ).*$",
            lambda m: f"{m.group(1)}'{source_regex}'",
            text, count=1, flags=re.M)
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
    text = CONFIG.read_text()
    text, n = re.subn(
        r"^(\[cells\].*?^regex = )[^\n]*$", lambda m: f"{m.group(1)}'{regex}'",
        text, count=1, flags=re.M | re.S)
    assert n == 1
    copy = tmp_path / "config_copy.toml"
    copy.write_text(text)
    return load_config(copy)


def config_with_netlists(tmp_path: Path, netlists) -> Config:
    """Load a copy of the reference config with spice.netlists replaced."""
    text = CONFIG.read_text()
    arr = ", ".join(f'"{p}"' for p in netlists)
    text, n = re.subn(
        r"^netlists = \[.*?\]$", lambda m: f"netlists = [{arr}]",
        text, count=1, flags=re.M | re.S)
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

    def _cap_per_um(self, cfg, layer, width_um, spacing_um, ground_plane, over_plane,
                    cancel=None):
        return self.cap_fn(CapGeometry(layer, width_um, spacing_um, ground_plane,
                                       over_plane, cfg.rc_corner))


class FixedTransientBackend(NgspiceTransientBackend):
    """The real ngspice deck/run path with a fixed identity and no tool requirement."""

    requires_tools = False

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
        layer="Metal3", ground_plane="Metal2", over_layer="Metal4",
        width_factor=1.0, spacing_factor=1.0, cap_multiplier=1.0,
        via_cuts=1, supply_pin_ohms=0.0, end_load=False)
    return replace(base, **changes)


class _SyntheticStack:
    """The layer order validate_route() checks, without a tech LEF."""

    _names = ("Metal1", "Metal2", "Metal3", "Metal4")

    def names(self):
        return self._names

    def index(self, name):
        return self._names.index(name)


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
        cap_multiplier=SimpleNamespace(min=0.1),
        supply_pin_ohms=SimpleNamespace(min=0.0),
        via_cut_choices=(1, 2))
    cell = SimpleNamespace(name="synthetic_buf_1", inverting=False)
    return SimpleNamespace(
        cfg=cfg, catalog=Catalog({("std", "buf", 1): cell}),
        stack=_SyntheticStack(), workers=workers)


_SHIPPED_BINARY = 'binary = "../vendor/spice-subckt-rc-reduce/target/release/spice-subckt-rc-reduce"'


def _absolute_reducer(text: str) -> str:
    """Point the reducer at this tree's vendor build.

    The copy lives outside configs/, so the shipped relative `binary` would not
    resolve; an absolute path finds the reducer the way the shipped config does.
    """
    assert text.count(_SHIPPED_BINARY) == 1
    binary = CONFIG.parents[1] / "vendor/spice-subckt-rc-reduce/target/release/spice-subckt-rc-reduce"
    return text.replace(_SHIPPED_BINARY, f'binary = "{binary}"')


def _config_copy(tmp_path: Path, pattern: str, repl: str, flags: int = re.M) -> Path:
    """Write a copy of the reference config with one regex substitution; return its path."""
    text, n = re.subn(pattern, lambda m: m.group(1) + repl if m.groups() else repl,
                      CONFIG.read_text(), count=1, flags=flags)
    assert n == 1, pattern
    text = _absolute_reducer(text)
    copy = tmp_path / "config_copy.toml"
    copy.write_text(text)
    return copy


def config_with_osdi(tmp_path: Path, osdi_path: str) -> Path:
    """Config file whose osdi list is the single given path."""
    return _config_copy(tmp_path, r"^(osdi = )\[.*?\]$", f'["{osdi_path}"]', re.M | re.S)


def config_without_magic_layer(tmp_path: Path, layer: str) -> Path:
    """Config file with `layer` removed from [rc.magic_layers]."""
    return _config_copy(tmp_path, rf"^{layer} = \"metal\d\"\n", "")


def config_with_end_load_drive(tmp_path: Path, drive: int) -> Path:
    """Config file with [end_load] drive replaced."""
    return _config_copy(tmp_path, r"(\[end_load\].*?^drive = )\d+", str(drive), re.M | re.S)


def _toml_literal(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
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
    for line in CONFIG.read_text().splitlines():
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
    copy.write_text(_absolute_reducer("\n".join(out) + "\n"))
    return copy


def config_with_tran_step(tmp_path: Path, value) -> Path:
    """Config file with [solve] tran_step replaced."""
    return config_with_key(tmp_path, "solve.tran_step", value)


def config_with_reduce(tmp_path: Path, algorithm: str) -> Path:
    """Config file with [spice.lpe.reduce] algorithm replaced."""
    return config_with_key(tmp_path, "spice.lpe.reduce.algorithm", algorithm)


def fake_tech(pdk, cache_dir: Path, cap_fn=fake_cap):
    """A Tech stand-in built from the PDK fixture, with a fake wire extraction.

    `wire` goes through the same `wire_from_backend` path as `Tech.wire`, so a
    test exercises the production backend seam rather than a parallel model.
    """
    from types import SimpleNamespace

    wire_rc_backend = FakeWireRCBackend(cap_fn)
    transient_backend = FixedTransientBackend()

    tech = SimpleNamespace(
        cfg=pdk.cfg, pvt=pdk.pvt, th=pdk.th, catalog=pdk.catalog, stack=pdk.stack,
        rules=pdk.rules, file_hashes={}, ngspice_id="ngspice-test", magic_id="magic-test",
        cache_dir=cache_dir, workers=2,
        wire_rc_backend=wire_rc_backend,
        transient_backend=transient_backend)

    def wire(route, end_cell=None, cancel=None):
        return wire_from_backend(tech.cfg, tech.pvt, tech.catalog, tech.stack, tech.rules,
                                 wire_rc_backend, route, end_cell=end_cell, cancel=cancel)

    tech.wire = wire
    # Stands in for the extraction, which needs Magic: every cell maps to the first
    # PDK netlist, so a fake deck includes a real file with the cells' subckts.
    tech.cell_netlists = lambda cells, cancel=None: {c.name: pdk.cfg.netlists[0] for c in cells}
    tech.cells_for = lambda route, end: tuple(dict.fromkeys(
        c for c in (tech.catalog.get(route.vth, route.family, route.drive), end.cell)
        if c is not None))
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
