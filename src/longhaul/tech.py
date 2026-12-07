"""Everything read once at startup: config, libraries, cell catalog, layer stack, Magic rules."""

import os
import shutil
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from pathlib import Path

from longhaul.cache import (changed_inputs, check_configured_files, default_cache_dir,
                            input_file_hashes, remove_stale_staging, technology_revision)
from longhaul.catalog import Catalog, Cell, build_catalog
from longhaul.config import Config, load_config
from longhaul.errors import ConfigError, RouteError
from longhaul.liberty import Pvt, Thresholds, load_libraries
from longhaul.magic_cap import CapGeometry, CapPerUm, extract_cap_per_um, magic_identity
from longhaul.magic_rules import MagicRules, read_magic_rules
from longhaul.lpe import extract_cell_lpe
from longhaul.model import (
    EndSpec, RouteInputs, WireModel, default_route, end_spec, validate_route, wire_model,
)
from longhaul.ngspice import CancelToken, ngspice_identity, raise_if_cancelled
from longhaul.reduce import reduced_cell_netlist
from longhaul.techlef import LayerStack, read_tech_lef
from longhaul.transient import TransientSimBackend, _ngspice_build_deck, _ngspice_run_deck
from longhaul.wire_rc import WireRCBackend, MagicWireRCBackend, AnalyticalWireRCBackend


@dataclass(eq=False)
class Tech:
    """One loaded problem: the config, everything read from it, and the revision
    that identifies it.

    `revision` is the technology revision of the current logical run: the
    identity of every file it reads (transitive includes included), of both tool
    builds and of the config-only settings. A Solve, Sweep or Optimize run keys
    every probe on the single revision it started with, and `begin_run` opens
    the next one. Tasks 5 and 8 read `revision` for replay and probe admission.
    """

    cfg: Config
    pvt: Pvt
    th: Thresholds
    catalog: Catalog
    stack: LayerStack
    rules: MagicRules
    file_hashes: dict[str, str]
    ngspice_id: str
    magic_id: str
    cache_dir: Path
    workers: int
    wire_rc_backend: WireRCBackend
    transient_backend: TransientSimBackend

    def __post_init__(self) -> None:
        self.revision = technology_revision(self)

    revision: str = field(init=False, repr=False, default="")

    def for_run(self, cancel: CancelToken | None = None) -> "Tech":
        """Refresh a worker's technology without changing the open window's metadata."""
        revision = replace(self)
        revision._netlists.update(self._netlists)
        revision.begin_run(cancel)
        return revision

    def begin_run(self, cancel: CancelToken | None = None) -> str:
        """Open a logical run: read the file and tool identities again and re-derive
        the technology revision.

        Everything a run reads is then keyed on one revision. When the revision
        moved, the metadata read from those files is rebuilt and the memoised
        cell netlists are dropped, so the new run extracts and reduces them
        again under its own identity. Returns the revision.
        """
        raise_if_cancelled(cancel)
        previous = self.revision
        self.file_hashes = input_file_hashes(self.cfg)
        self.ngspice_id = ngspice_identity()
        magic_identity.cache_clear()
        self.magic_id = magic_identity()
        revision = technology_revision(self)
        if revision != previous:
            self._netlists.clear()
            self.pvt, self.th, self.catalog, self.stack, self.rules = _metadata(self.cfg)
            revision = technology_revision(self)
        self.revision = revision
        return revision

    def changed_inputs(self) -> tuple[str, ...]:
        """The files whose content moved since this run's revision was taken."""
        return changed_inputs(self)

    def cap(self, geom: CapGeometry, cancel: CancelToken | None = None) -> CapPerUm:
        return extract_cap_per_um(geom, self.cfg.magicrc, self.cfg.magic_style, self.cache_dir,
                                  self.magic_id, cancel=cancel)

    def _wire_geometry(self, route: RouteInputs) -> tuple[float, float, int]:
        """The wire's width, spacing and via cuts, from the LEF rules alone."""
        layer = self.stack.layer(route.layer)
        width = route.width_factor * layer.min_width_um
        spacing = route.spacing_factor * layer.min_spacing(width)
        return width, spacing, max(route.via_cuts, layer.min_cuts(width))

    def _via_stack_ohm(self, pin_layer: str, layer: str, cuts: int) -> float:
        total_mohm = sum(self.rules.contact(self.cfg.rc_corner, self.cfg.magic_vias[via])
                         for via in self.stack.vias_between(pin_layer, layer))
        return total_mohm / 1000.0 / cuts

    def wire(self, route: RouteInputs, end_cell: Cell | None = None,
             cancel: CancelToken | None = None) -> WireModel:
        """Compute the wire model using the configured wire RC backend."""
        # Use the wire RC backend to get RC per micron
        cell = self.catalog.get(route.vth, route.family, route.drive)
        end_cell = end_cell or self.catalog.get(route.vth, self.cfg.end_load_family, self.cfg.end_load_drive)
        width, spacing, cuts = self._wire_geometry(route)
        
        ground_plane = None if route.ground_plane in ("FOX", "none") else route.ground_plane
        over_plane = None if route.over_layer == "none" else route.over_layer
        
        rc = self.wire_rc_backend.rc_per_um(
            cfg=self.cfg,
            layer=route.layer,
            width_um=width,
            spacing_um=spacing,
            ground_plane=ground_plane,
            over_plane=over_plane,
            cap_multiplier=route.cap_multiplier,
            rules=self.rules,
            stack=self.stack,
        )
        
        return WireModel(
            width_um=width, spacing_um=spacing, cuts=cuts,
            r_ohm_per_um=rc.r_ohm_per_um, c_f_per_um=rc.c_f_per_um,
            c_ground_f_per_um=rc.c_ground_f_per_um,
            c_couple_f_per_um=rc.c_couple_f_per_um,
            cap=None,  # CapGeometry not needed when using backend
            via_up_ohm=self._via_stack_ohm(cell.pin_layer, route.layer, cuts),
            via_down_ohm=self._via_stack_ohm(cell.pin_layer, route.layer, cuts),
            via_down_end_ohm=self._via_stack_ohm(end_cell.pin_layer, route.layer, cuts),
        )

    def end_spec(self, route: RouteInputs, kind: str | None = None) -> EndSpec:
        return end_spec(self.cfg, self.catalog, route, kind)

    def cells_for(self, route: RouteInputs, end: EndSpec) -> tuple[Cell, ...]:
        """The route cell plus the end structure's cell, without duplicates."""
        cells = [self.catalog.get(route.vth, route.family, route.drive)]
        if end.cell is not None and end.cell.name not in {c.name for c in cells}:
            cells.append(end.cell)
        return tuple(cells)

    def cell_netlists(self, cells: Iterable[Cell],
                      cancel: CancelToken | None = None) -> dict[str, Path]:
        """The extracted, reduced netlist file each cell's `.subckt` comes from, for the deck.

        Each cell is extracted (and reduced) on demand and cached; the work is
        memoised per cell name, so a solve touches Magic once per cell.
        """
        names = list(dict.fromkeys(cell.name for cell in cells))
        out = {}
        for name in names:
            if name not in self._netlists:
                cell = next(c for c in cells if c.name == name)
                raise_if_cancelled(cancel)
                generated = extract_cell_lpe(
                    name, self.cfg.lpe_gds, self.cfg.magicrc, self.cache_dir, self.magic_id,
                    cell.subckt_ports, cancel=cancel)
                # A cancelled extraction must not start the reduction.
                raise_if_cancelled(cancel)
                self._netlists[name] = _wired_netlist(
                    reduced_cell_netlist(self.cfg, self.cache_dir, generated, cancel=cancel),
                    cell)
            out[name] = self._netlists[name]
        return out

    _netlists: dict[str, Path] = field(default_factory=dict, init=False, repr=False)


def _wired_netlist(path: Path, cell: Cell) -> Path:
    """`path`, once its `.subckt` leads with the ports the deck wires by position.

    A derived netlist left behind by an invalidated extraction is caught here
    rather than in a simulation whose every pin is wired to the wrong net.
    """
    try:
        text = path.read_text()
    except OSError:
        return path  # nothing to read; the deck reports the missing file
    for line in text.splitlines():
        if not line.lower().lstrip().startswith(".subckt"):
            continue
        tokens = line.split()
        if len(tokens) < 2 or tokens[1].lower() != cell.name.lower():
            continue
        wired = tuple(tokens[2:2 + len(cell.subckt_ports)])
        if wired != tuple(cell.subckt_ports):
            raise ConfigError(
                f"netlist {path} declares {cell.name} ports {wired}, but the catalog "
                f"wires {cell.subckt_ports}; the cached netlist is stale")
        return path
    return path


def _check_mappings(cfg: Config, stack: LayerStack) -> None:
    for name in stack.names():
        if name not in cfg.magic_layers:
            raise ConfigError(f"magic_layers has no entry for {name}")
        if name not in cfg.tc1_ppm_per_k:
            raise ConfigError(f"tc1_ppm_per_k has no entry for {name}")
    if "FOX" not in cfg.magic_layers:
        raise ConfigError("magic_layers has no entry for FOX")
    for cut in stack.cuts:
        if cut not in cfg.magic_vias:
            raise ConfigError(f"magic_vias has no entry for {cut}")


def _check_defaults(cfg: Config, catalog: Catalog, stack: LayerStack) -> None:
    try:
        route = default_route(cfg, catalog, stack)
        # The end-load cell is checked for every Vth afterwards.
        validate_route(cfg, catalog, stack, replace(route, end_load=False))
    except RouteError as e:
        raise ConfigError(f"wire.{e}") from None
    except KeyError:
        raise ConfigError(f"wire.layer: unknown routing layer {cfg.layer!r}") from None


def _check_end_load(cfg: Config, catalog: Catalog) -> None:
    for vth in catalog.vths():
        try:
            catalog.get(vth, cfg.end_load_family, cfg.end_load_drive)
        except ConfigError:
            raise ConfigError(f"end_load cell {cfg.end_load_family}_{cfg.end_load_drive} "
                              f"missing for vth {vth}") from None


def _check_restorer(cfg: Config, catalog: Catalog) -> None:
    for vth in catalog.vths():
        try:
            restorer = catalog.get(vth, cfg.restore_family, cfg.restore_drive)
        except ConfigError:
            raise ConfigError(
                f"[polarity] restorer cell {cfg.restore_family}_{cfg.restore_drive} "
                f"missing for vth {vth}") from None
        # The deck measures the restorer as one more inversion; a buffer would
        # leave the signal inverted and the edges measured the wrong way round.
        if not restorer.inverting:
            raise ConfigError(
                f"[polarity] restore_family = {cfg.restore_family!r} does not invert "
                f"({restorer.name}); the restorer must be an inverting cell")


def _check_lpe(cfg: Config) -> None:
    """Every cell is extracted, so the GDS is always needed; the reducer unless `none`."""
    if not cfg.lpe_gds.is_file():
        raise ConfigError(f"LPE source GDS not found: {cfg.lpe_gds} (spice.lpe.gds)")
    if cfg.reduce_algorithm == "none":
        return
    binary = Path(cfg.reduce_binary)
    if not (binary.is_file() and os.access(binary, os.X_OK)):
        raise ConfigError(
            f"the RC reducer is missing or not executable: {binary} "
            f"(spice.lpe.reduce.binary); build it with "
            f"`cargo build --release --manifest-path vendor/spice-subckt-rc-reduce/Cargo.toml`")


def _metadata(cfg: Config) -> tuple[Pvt, Thresholds, Catalog, LayerStack, MagicRules]:
    """Everything read from the config's files, checked against the config."""
    libs, pvt, th = load_libraries(cfg)
    catalog = build_catalog(cfg, libs)
    stack = read_tech_lef(cfg.lef_files[0])
    rules = read_magic_rules(cfg.magic_tech, cfg.magic_style)
    _check_mappings(cfg, stack)
    _check_defaults(cfg, catalog, stack)
    _check_end_load(cfg, catalog)
    _check_restorer(cfg, catalog)
    _check_lpe(cfg)
    return pvt, th, catalog, stack, rules


def load_tech(config_path: Path, cache_dir: Path | str | None = None,
              workers: int | None = None,
              wire_rc_backend: WireRCBackend | None = None,
              transient_backend: TransientSimBackend | None = None) -> Tech:
    cfg = load_config(config_path)
    check_configured_files(cfg)
    pvt, th, catalog, stack, rules = _metadata(cfg)
    for tool in ("ngspice", "magic"):
        if shutil.which(tool) is None:
            raise ConfigError(f"{tool} is not on the PATH")
    ngspice_id = ngspice_identity()
    magic_id = magic_identity()
    file_hashes = input_file_hashes(cfg)
    cache_dir = default_cache_dir() if cache_dir is None else Path(cache_dir).resolve()
    remove_stale_staging(cache_dir / "probes")
    
    # Create default backends if not provided
    if wire_rc_backend is None:
        wire_rc_backend = MagicWireRCBackend(cfg.magicrc, cfg.magic_style, magic_id, cache_dir)
    if transient_backend is None:
        # The default ngspice backend is used implicitly via probe.py functions
        # We'll create a simple wrapper
        from longhaul.transient import _ngspice_build_deck, _ngspice_run_deck
        class NgspiceBackend:
            name = "ngspice"
            @property
            def identity(self):
                return f"ngspice:{ngspice_id}"
            def build_deck(self, *args, **kwargs):
                return _ngspice_build_deck(*args, **kwargs)
            def run_deck(self, *args, **kwargs):
                return _ngspice_run_deck(*args, **kwargs)
            def parse_output(self, *args, **kwargs):
                from longhaul.transient import _ngspice_parse_output
                return _ngspice_parse_output(*args, **kwargs)
        transient_backend = NgspiceBackend()
    
    return Tech(cfg, pvt, th, catalog, stack, rules, file_hashes, ngspice_id, magic_id,
                cache_dir, workers or os.cpu_count() or 1,
                wire_rc_backend, transient_backend)
