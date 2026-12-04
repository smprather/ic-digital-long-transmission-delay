"""Everything read once at startup: config, libraries, cell catalog, layer stack, Magic rules."""

import os
import shutil
from dataclasses import dataclass
from pathlib import Path

from longhaul.cache import input_file_hashes
from longhaul.catalog import Catalog, build_catalog
from longhaul.config import Config, load_config
from longhaul.errors import ConfigError
from longhaul.liberty import Pvt, Thresholds, load_libraries
from longhaul.magic_cap import CapGeometry, CapPerUm, extract_cap_per_um, magic_identity
from longhaul.magic_rules import MagicRules, read_magic_rules
from longhaul.model import RouteInputs, WireModel, resolve_over, wire_model
from longhaul.ngspice import ngspice_identity
from longhaul.techlef import LayerStack, read_tech_lef


@dataclass(eq=False)
class Tech:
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

    def cap(self, geom: CapGeometry) -> CapPerUm:
        return extract_cap_per_um(geom, self.cfg.magicrc, self.cfg.magic_style, self.cache_dir,
                                  self.magic_id)

    def wire(self, route: RouteInputs) -> WireModel:
        return wire_model(self.cfg, self.pvt, self.catalog, self.stack, self.rules, route,
                          self.cap)


def _check_files(cfg: Config) -> None:
    files = [*cfg.lef_files, *cfg.netlists, *(m.path for m in cfg.models), *cfg.osdi,
             cfg.magic_tech, cfg.magicrc]
    for path in files:
        if not path.is_file():
            raise ConfigError(f"configured file does not exist: {path}")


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


def _check_defaults(cfg: Config, stack: LayerStack) -> None:
    names = stack.names()
    if cfg.layer not in names:
        raise ConfigError(f"layer {cfg.layer!r} is not a routing layer of the stack")
    index = stack.index(cfg.layer)
    if cfg.ground_plane != "FOX" and (
            cfg.ground_plane not in names or stack.index(cfg.ground_plane) >= index):
        raise ConfigError(f"ground_plane {cfg.ground_plane!r} must be FOX or a layer below "
                          f"{cfg.layer}")
    over = resolve_over(stack, cfg.layer, cfg.over_layer)
    if over != "none" and (over not in names or stack.index(over) <= index):
        raise ConfigError(f"over_layer {cfg.over_layer!r} must be none, top or a layer above "
                          f"{cfg.layer}")


def _check_end_load(cfg: Config, catalog: Catalog) -> None:
    for vth in catalog.vths():
        try:
            catalog.get(vth, cfg.end_load_family, cfg.end_load_drive)
        except ConfigError:
            raise ConfigError(f"end_load cell {cfg.end_load_family}_{cfg.end_load_drive} "
                              f"missing for vth {vth}") from None


def load_tech(config_path: Path, cache_dir: Path | None = None,
              workers: int | None = None) -> Tech:
    cfg = load_config(config_path)
    _check_files(cfg)
    libs, pvt, th = load_libraries(cfg)
    catalog = build_catalog(cfg, libs)
    stack = read_tech_lef(cfg.lef_files[0])
    rules = read_magic_rules(cfg.magic_tech, cfg.magic_style)
    _check_mappings(cfg, stack)
    _check_defaults(cfg, stack)
    _check_end_load(cfg, catalog)
    for tool in ("ngspice", "magic"):
        if shutil.which(tool) is None:
            raise ConfigError(f"{tool} is not on the PATH")
    ngspice_id = ngspice_identity()
    magic_id = magic_identity()
    file_hashes = input_file_hashes(cfg)
    if cache_dir is None:
        cache_dir = Path(os.environ.get("XDG_CACHE_HOME", "~/.cache")).expanduser() / "longhaul"
    return Tech(cfg, pvt, th, catalog, stack, rules, file_hashes, ngspice_id, magic_id,
                cache_dir, workers or os.cpu_count() or 1)
