"""Everything read once at startup: config, libraries, cell catalog, layer stack, Magic rules."""

import os
import shutil
from dataclasses import dataclass, replace
from pathlib import Path

from longhaul.cache import (check_configured_files, default_cache_dir, input_file_hashes,
                            remove_stale_staging)
from longhaul.catalog import Catalog, build_catalog
from longhaul.config import Config, load_config
from longhaul.errors import ConfigError, RouteError
from longhaul.liberty import Pvt, Thresholds, load_libraries
from longhaul.magic_cap import CapGeometry, CapPerUm, extract_cap_per_um, magic_identity
from longhaul.magic_rules import MagicRules, read_magic_rules
from longhaul.model import RouteInputs, WireModel, default_route, validate_route, wire_model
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


def load_tech(config_path: Path, cache_dir: Path | str | None = None,
              workers: int | None = None) -> Tech:
    cfg = load_config(config_path)
    check_configured_files(cfg)
    libs, pvt, th = load_libraries(cfg)
    catalog = build_catalog(cfg, libs)
    stack = read_tech_lef(cfg.lef_files[0])
    rules = read_magic_rules(cfg.magic_tech, cfg.magic_style)
    _check_mappings(cfg, stack)
    _check_defaults(cfg, catalog, stack)
    _check_end_load(cfg, catalog)
    for tool in ("ngspice", "magic"):
        if shutil.which(tool) is None:
            raise ConfigError(f"{tool} is not on the PATH")
    ngspice_id = ngspice_identity()
    magic_id = magic_identity()
    file_hashes = input_file_hashes(cfg)
    cache_dir = default_cache_dir() if cache_dir is None else Path(cache_dir).resolve()
    remove_stale_staging(cache_dir / "probes")
    return Tech(cfg, pvt, th, catalog, stack, rules, file_hashes, ngspice_id, magic_id,
                cache_dir, workers or os.cpu_count() or 1)
