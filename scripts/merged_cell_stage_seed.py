"""Prototype that removes cell parasitic caps from the configured full deck."""

from longhaul.catalog import Cell
from longhaul.errors import ConfigError, SimulationFailed
from longhaul.model import end_spec
from longhaul.probe import simulate
from longhaul.reduce import _rebase_references
from longhaul.solve import _aimed_search
from longhaul.spice_read import parse_spice
from longhaul.stage_seed import StageSeed, stage_seed


def without_cell_caps(source, target):
    """Keep the merged transistors and their instance parameters exactly as reduced."""
    omit = set()
    for subckt in parse_spice(source).subckts():
        for instance in subckt.instances():
            if instance.kind == "C":
                start = instance.line - 1
                omit.update(range(start, start + len(instance.source.splitlines())))
            elif instance.kind not in ("M", "X"):
                raise ConfigError(f"{source.name}: residual {instance.kind} in cell view")
    if not omit:
        return source
    lines = source.read_text().splitlines(keepends=True)
    target.write_text("".join(line for i, line in enumerate(lines) if i not in omit))
    _rebase_references(source, target)
    return target


class MergedCellSeed:
    def __init__(self, tech, directory):
        self.tech = tech
        self.directory = directory
        self.probes = []
        self.fallback = None

    def __call__(self, cell, wire, route, limit_ns, max_stages):
        tech = self.tech
        cfg = tech.cfg
        try:
            if (cfg.reduce_algorithm not in ("ideal-cell", "lump")
                    or not getattr(cfg, "reduce_merge_devices", True)):
                raise ConfigError("the merged-cell benchmark requires ideal-cell or lump "
                                  "with device merging enabled")
            self.directory.mkdir(parents=True, exist_ok=True)
            cells = tech.cells_for(route, end_spec(cfg, tech.catalog, route))
            configured = tech.cell_netlists(cells)
            # Keep the configured decap, if present. Only standard cells change.
            netlists = configured.copy()
            for item in cells:
                if isinstance(item, Cell):
                    netlists[item.name] = without_cell_caps(
                        configured[item.name], self.directory / f"{item.name}.spice")
            if netlists == configured:
                self.fallback = "configured cell views already have no explicit caps"
                return None

            def seed_probe(tech, route, n, cancel, **kwargs):
                self.probes.append(n)
                return simulate(tech, route, n, cancel, netlists=netlists, **kwargs)

            initial = stage_seed(cell, wire, route, limit_ns, max_stages)
            status, chosen, error, _logs = _aimed_search(
                tech, route, initial.n, limit_ns * 1e-9, limit_ns, max_stages,
                min(2, cfg.probe_window), None, seed_probe, None, {}, {},
                lambda *_: None, None, None,
            )
            if status == "met":
                n = chosen.n_stages
                return StageSeed(n, None, None, f"starting at N={n}: merged-cell SPICE seed")
            self.fallback = error or status
        except (ConfigError, OSError, SimulationFailed) as error:
            self.fallback = str(error)
        return None
