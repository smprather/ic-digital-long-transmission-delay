"""Everything read once at startup: config, libraries, cell catalog, layer stack, Magic rules."""

import copy
import importlib
import inspect
import json
import math
import os
import shutil
import threading
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from longhaul import spectre as spectre_module
from longhaul.cache import (
    changed_inputs,
    check_configured_files,
    default_cache_dir,
    input_file_hashes,
    reduction_settings,
    remove_stale_staging,
    technology_revision,
)
from longhaul.catalog import Catalog, Cell, build_catalog, lef_cell_candidates
from longhaul.compute import ComputeBudget, ComputeClient
from longhaul.config import PACKAGED_REDUCER, Config, load_config, resolve_models
from longhaul.errors import ConfigError, RouteError
from longhaul.execution import ProbeExecutor
from longhaul.lef_read import parse_lef_files
from longhaul.liberty import LibertyCache, Pvt, Thresholds, load_libraries
from longhaul.load_progress import LoadProgress
from longhaul.lpe import extract_cell_lpe
from longhaul.lpe_library import CellLibrary, find_cell, read_library, write_view
from longhaul.magic_cap import (
    CapGeometry,
    CapPerUm,
    extract_cap_per_um,
    magic_identity,
    reset_magic_identity,
)
from longhaul.magic_rules import MagicRules, read_magic_rules
from longhaul.meas_dialect import check_dialect
from longhaul.model import (
    EndSpec,
    RcMemo,
    RcMemoStore,
    RouteInputs,
    WireModel,
    above_choices,
    below_choices,
    default_route,
    end_spec,
    paired_above_choices,
    plane_pair_supported,
    rc_geometry,
    rc_precheck,
    scale_refusal,
    validate_route,
    wire_from_backend,
)
from longhaul.ngspice import CancelToken, ngspice_identity, raise_if_cancelled
from longhaul.reduce import reduced_cell_netlist
from longhaul.run_dir import (
    RunPaths,
    current_run_paths,
    pinned_run_paths,
)
from longhaul.spectre import SpectreTransientBackend
from longhaul.spice_read import first_subckt, parse_spice
from longhaul.techlef import LayerStack, layer_stack
from longhaul.transient import NgspiceTransientBackend, TransientSimBackend
from longhaul.wire_rc import MagicWireRCBackend, RCPerUm, WireRCBackend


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
    rules: MagicRules | None
    file_hashes: dict[str, str]
    ngspice_id: str
    magic_id: str
    cache_dir: Path
    workers: int
    wire_rc_backend: WireRCBackend
    transient_backend: TransientSimBackend
    # The parsed-Liberty memo, kept across run copies so a `begin_run`
    # rebuild reuses unchanged documents.
    liberty_cache: LibertyCache = field(default_factory=LibertyCache)
    run: RunPaths | None = None
    cache_from: tuple[Path, ...] = ()
    # The session's shared LSF pilot pool, carried by every run copy.
    pilot_pool: object | None = field(default=None, repr=False, compare=False)

    @property
    def logs_dir(self) -> Path:
        return self.run.logs_dir if self.run is not None else self.cache_dir / "logs"

    @property
    def tmp_dir(self) -> Path:
        return self.run.tmp_dir if self.run is not None else self.cache_dir / "tmp"

    @property
    def assets_dir(self) -> Path:
        return self.run.assets_dir if self.run is not None else self.cache_dir / "assets"

    @property
    def farm_dir(self) -> Path:
        return self.run.farm_dir if self.run is not None else self.cache_dir / "farm"

    @property
    def sweeps_dir(self) -> Path:
        return self.run.sweeps_dir if self.run is not None else self.cache_dir / "sweeps"

    @property
    def optimizations_dir(self) -> Path:
        return (self.run.optimizations_dir
                if self.run is not None else self.cache_dir / "optimizations")

    def __post_init__(self) -> None:
        self.revision = technology_revision(self)
        # The CLI default budget: an optional local limit, the farm capped
        # at the study's `max_jobs`, preparation (local extraction before a
        # solve's first probe) at half the workers, which is the width a
        # local study runs at, and every child at nice 10 (`study_nice=None`).
        settings = getattr(self.cfg, "execution_lsf", None)
        farm = settings.max_jobs if settings is not None and settings.enabled else None
        local = self.cfg.local_max_jobs or None
        self.compute = ComputeBudget(local=local, hard_local=local is not None,
                                     preparation=max(1, self.workers // 2), farm=farm)
        # Guards for the memoised cell work below; `for_run` shares them, so
        # copies of one technology still single-flight the same cell.
        self._libraries_lock = threading.Lock()
        self._netlists_lock = threading.Lock()
        self._cell_locks_guard = threading.Lock()
        self._cell_locks: dict[str, threading.Lock] = {}
        self._netlists_generation = 0
        self._begin_run_lock = threading.Lock()
        # Plan-time wire-RC answers, one memo per revision. Shared by `for_run`
        # copies so a search never re-asks, and scoped by revision so one copy
        # moving to a new revision never wipes another copy's answers.
        self._rc_store = RcMemoStore()
        self._drive_memo: dict[str, float] = {}

    revision: str = field(init=False, repr=False, default="")
    # The window's shared compute budget, carried by every run copy.
    compute: ComputeBudget = field(init=False, repr=False)
    compute_client: ComputeClient | None = field(init=False, repr=False, default=None)
    _begin_run_lock: threading.Lock = field(init=False, repr=False)
    _libraries_lock: threading.Lock = field(init=False, repr=False)
    _netlists_lock: threading.Lock = field(init=False, repr=False)
    _cell_locks_guard: threading.Lock = field(init=False, repr=False)
    _cell_locks: dict[str, threading.Lock] = field(init=False, repr=False)
    # Bumped whenever the memo is cleared for a new revision, so a build
    # that started under the old revision cannot memoise into the new one.
    _netlists_generation: int = field(init=False, repr=False)
    _rc_store: RcMemoStore = field(init=False, repr=False)
    _drive_memo: dict[str, float] = field(init=False, repr=False)

    @property
    def rc_memo(self) -> RcMemo:
        """Geometry → RCPerUm or refusal for this revision, filled by the plan-time
        precheck."""
        return self._rc_store.for_revision(self.revision)

    def client(self) -> ComputeClient:
        """This run's compute client, or the budget's shared default."""
        if self.compute_client is not None:
            return self.compute_client
        return self.compute.default_client

    def for_run(self, cancel: CancelToken | None = None,
                client: ComputeClient | None = None) -> Tech:
        """Refresh a worker's technology without changing the open window's metadata."""
        # replace() runs __post_init__, which hashes the backends this copy
        # shares with every other copy. Another copy's begin_run may already
        # have refreshed them in place, so the hash would claim the new
        # revision for netlists built under the old one: compare against the
        # revision these netlists were actually built under.
        previous = self.revision
        revision = replace(self)
        revision.revision = previous
        revision._netlists.update(self._netlists)
        revision._libraries = self._libraries
        revision.compute = self.compute
        revision.compute_client = client
        revision.pilot_pool = self.pilot_pool
        revision._begin_run_lock = self._begin_run_lock
        revision._libraries_lock = self._libraries_lock
        revision._netlists_lock = self._netlists_lock
        revision._cell_locks_guard = self._cell_locks_guard
        revision._cell_locks = self._cell_locks
        revision._rc_store = self._rc_store
        revision._drive_memo = self._drive_memo
        revision.begin_run(cancel)
        return revision

    def begin_run(self, cancel: CancelToken | None = None) -> str:
        """Open a logical run: read the file and tool identities again and re-derive
        the technology revision.

        Everything a run reads is then keyed on one revision. When the revision
        moved, the metadata read from those files is rebuilt and the memoised
        cell netlists are dropped, so the new run extracts and reduces them
        again under its own identity. Returns the revision.

        Serialized on a lock shared by every copy of one technology, so two
        tabs opening runs at the same moment cannot interleave the shared
        backends' identity refresh.
        """
        with self._begin_run_lock:
            return self._begin_run(cancel)

    def _begin_run(self, cancel: CancelToken | None = None) -> str:
        raise_if_cancelled(cancel)
        previous = self.revision
        # Everything is staged on a shallow draft and committed only once every
        # load and check below has succeeded, so a failure or a cancel leaves
        # this technology exactly as the previous run left it. (The backends
        # are shared objects and refresh in place; that is their contract.)
        draft = copy.copy(self)
        # Refresh both backends BEFORE hashing: a dynamic backend whose
        # refresh() re-discovers its input files (added, removed, renamed)
        # must have that post-refresh set hashed, or the first probe trips
        # _refuse_stale_inputs() on a footprint frozen before the refresh.
        transient_refresh = getattr(self.transient_backend, "refresh", None)
        if callable(transient_refresh):
            transient_refresh(cancel)
        if getattr(self.transient_backend, "requires_tools", False):
            self.transient_backend.refresh_identity(cancel)
            draft.ngspice_id = getattr(self.transient_backend, "ngspice_id", "")
        raise_if_cancelled(cancel)
        self.wire_rc_backend.refresh(cancel)
        if isinstance(self.wire_rc_backend, MagicWireRCBackend):
            # LPE/GDS extraction keys on Tech.magic_id, not the backend's copy.
            draft.magic_id = self.wire_rc_backend.magic_id
        elif self.magic_id or needs_gds_extraction(self.cfg, self.catalog):
            # A tool-needing site backend or GDS extraction runs Magic too.
            reset_magic_identity()
            draft.magic_id = magic_identity(cancel)
        raise_if_cancelled(cancel)
        draft.file_hashes = input_file_hashes(
            self.cfg, liberty_cache=self.liberty_cache,
            wire_rc_backend=self.wire_rc_backend,
            liberty_index_dir=liberty_index_dir(self.cfg, self.cache_dir), cancel=cancel)
        raise_if_cancelled(cancel)
        revision = technology_revision(draft)
        if revision != previous:
            draft.pvt, draft.th, draft.catalog, draft.stack, draft.rules = _metadata(
                self.cfg, liberty_cache=self.liberty_cache, cancel=cancel,
                index_dir=liberty_index_dir(self.cfg, self.cache_dir))
            _check_defaults(self.cfg, draft.catalog, draft.stack, self.wire_rc_backend)
            revision = technology_revision(draft)
        _check_vias(self.cfg, draft.pvt, draft.stack, draft.rules, self.wire_rc_backend)
        _check_planes(draft.stack, self.wire_rc_backend)
        if self.transient_backend.meas_dialect is not None:
            check_dialect(self.transient_backend.meas_dialect)
        raise_if_cancelled(cancel)
        if revision != previous:
            with self._netlists_lock:
                self._netlists.clear()
                self._netlists_generation += 1
            with self._libraries_lock:
                self._libraries = None
        (self.ngspice_id, self.magic_id, self.file_hashes, self.pvt, self.th,
         self.catalog, self.stack, self.rules) = (
            draft.ngspice_id, draft.magic_id, draft.file_hashes, draft.pvt, draft.th,
            draft.catalog, draft.stack, draft.rules)
        self.revision = revision
        return revision

    def changed_inputs(self) -> tuple[str, ...]:
        """The files whose content moved since this run's revision was taken."""
        return changed_inputs(self)

    def invalidate_netlists(self) -> None:
        """Clear memoised LPE/reduced netlists so future solves rebuild them."""
        with self._netlists_lock:
            self._netlists.clear()
            self._netlists_generation += 1

    def apply_cfg(self, cfg: Config, cancel: CancelToken | None = None) -> str:
        """Adopt a modified `Config` whose cell/stack metadata is unchanged,
        refreshing file hashes, LPE/netlist memoisation, and `revision`."""
        with self._begin_run_lock:
            _check_lpe(cfg, self.catalog)
            hashes = input_file_hashes(
                cfg, liberty_cache=self.liberty_cache,
                wire_rc_backend=self.wire_rc_backend,
                liberty_index_dir=liberty_index_dir(cfg, self.cache_dir))
            raise_if_cancelled(cancel)
            self.cfg = cfg
            self.file_hashes = hashes
            self.invalidate_netlists()
            self.revision = technology_revision(self)
            return self.revision

    def apply_mesh(self, mesh: str | float) -> str:
        """Adopt a new `path.mesh` and refresh `revision` without dropping LPE netlists."""
        from longhaul.config import DEFAULT_MESH

        if isinstance(mesh, str):
            if mesh != DEFAULT_MESH:
                raise ConfigError(
                    f'config key path.mesh must be "auto" or a finite number of um '
                    f"above 0, got {mesh!r}")
        elif (isinstance(mesh, bool) or not isinstance(mesh, (int, float))
              or not (math.isfinite(float(mesh)) and float(mesh) > 0)):
            raise ConfigError(
                f'config key path.mesh must be "auto" or a finite number of um '
                f"above 0, got {mesh!r}")
        else:
            mesh = float(mesh)
        with self._begin_run_lock:
            self.cfg = replace(self.cfg, mesh=mesh)
            self.revision = technology_revision(self)
            return self.revision

    def cap(self, geom: CapGeometry, cancel: CancelToken | None = None) -> CapPerUm:
        if self.cfg.magicrc is None:
            raise ConfigError("rc.magicrc is required for Magic capacitance extraction")
        if self.cfg.magic_style is None:
            raise ConfigError("rc.magic_style is required for Magic capacitance extraction")
        return extract_cap_per_um(geom, self.cfg.magicrc, self.cfg.magic_style, self.cache_dir,
                                  self.magic_id, cancel=cancel, tmp_dir=self.tmp_dir,
                                  assets_dir=self.assets_dir)

    def drive_ohms(self, cell: Cell, cancel: CancelToken | None = None,
                   executor: ProbeExecutor | None = None,
                   progress: Callable[[str], None] | None = None) -> float:
        """The cell's lazily measured drive resistance in ohms (cached per run)."""
        from longhaul import drive

        return drive.cell_drive_ohms(self, cell, cancel=cancel, executor=executor,
                                     progress=progress)

    def wire(self, route: RouteInputs, end_cell: Cell | None = None,
             cancel: CancelToken | None = None) -> WireModel:
        """Compute the wire model using the configured wire RC backend."""
        # Pin this tech's explicit run: the backend's own asset lookups
        # (Magic paths in capacitance extraction) read the ambient run, and
        # an explicit `run=` must not leak into another run's assets tree.
        with pinned_run_paths(self.run):
            return wire_from_backend(self.cfg, self.pvt, self.catalog, self.stack, self.rules,
                                     self.wire_rc_backend, route, end_cell=end_cell,
                                     cancel=cancel, rc_memo=self.rc_memo)

    def rc_refusal(self, route: RouteInputs) -> str | None:
        """The plan-time refusal for `route`'s geometry, if the backend gives one.

        A memo hit answers at once. A miss is evaluated here for a tool-free
        backend and stored, so a run that skipped planning (or whose memo was
        cleared by a revision move) cannot raise from the backend later; a
        tool-needing backend (Magic) is never evaluated.
        """
        backend = self.wire_rc_backend
        if backend is None or getattr(backend, "requires_tools", False):
            return None
        geometry = rc_geometry(self.stack, route, backend)
        refusal = rc_precheck(self, [geometry]).get(geometry)
        if refusal is not None:
            return refusal
        rc = self.rc_memo.get(geometry)
        if isinstance(rc, RCPerUm):
            return scale_refusal(rc, route, backend.name)
        return None

    def via_cut_ohm(self, cut: str) -> float:
        """One cut layer's resistance in ohms, from the wire-RC backend."""
        return self.wire_rc_backend.via_cut_ohm(self.cfg, self.pvt, cut, self.stack, self.rules)

    def end_spec(self, route: RouteInputs, kind: str | None = None) -> EndSpec:
        return end_spec(self.cfg, self.catalog, route, kind)

    def cells_for(self, route: RouteInputs, end: EndSpec) -> tuple[Any, ...]:
        """The route cell, pre-driver cell, end structure's cell, and selected
        decap (when N > 0), without duplicates."""
        cells: list[Any] = [self.catalog.get(route.vth, route.family, route.drive)]
        predriver_cell = self.catalog.resolve_predriver(
            route.predriver or self.cfg.predriver,
            route.vth,
            self.cfg.end_load_family,
            self.cfg.end_load_drive,
        )
        if predriver_cell.name not in {c.name for c in cells}:
            cells.append(predriver_cell)
        if end.cell is not None and end.cell.name not in {c.name for c in cells}:
            cells.append(end.cell)
        if getattr(route, "decap_count", 0) > 0:
            decap = self.catalog.resolve_decap(getattr(route, "decap_cell", ""))
            if decap is not None and decap.name not in {c.name for c in cells}:
                cells.append(decap)
        return tuple(cells)

    def _cell_libraries(self) -> list[CellLibrary]:
        """The configured multi-cell libraries, parsed once per revision.

        Concurrent first callers share one parse: the lock is held only
        while the (unparsed) libraries are built, never across a build
        for some other cell.
        """
        if self._libraries is None:
            with self._libraries_lock:
                if self._libraries is None:
                    self._libraries = [read_library(p)
                                       for p in self.cfg.lpe_prebuilt_libraries]
                return self._libraries
        return self._libraries

    def _cell_lock(self, name: str) -> threading.Lock:
        """The lock that single-flights one cell's build across threads."""
        with self._cell_locks_guard:
            lock = self._cell_locks.get(name)
            if lock is None:
                lock = threading.Lock()
                self._cell_locks[name] = lock
            return lock

    def _source_cell_netlist(self, cell: Cell, cancel: CancelToken | None) -> Path:
        """Find or extract a cell's unreduced netlist under its lock."""
        name = cell.name
        raise_if_cancelled(cancel)
        prebuilt = next((d / f"{name}.spice" for d in self.cfg.lpe_prebuilt
                         if (d / f"{name}.spice").is_file()), None)
        if prebuilt is not None:
            return prebuilt
        library = find_cell(self._cell_libraries(), name)
        if library is not None:
            return write_view(library, name, cell.subckt_ports, self.cache_dir)
        if self.cfg.lpe_gds is None:
            raise ConfigError(
                f"{name}: no prebuilt netlist and no spice.lpe.gds to extract it")
        if self.cfg.magicrc is None:
            raise ConfigError(
                "rc.magicrc is required for GDS extraction (spice.lpe.gds)")
        return extract_cell_lpe(
            name, self.cfg.lpe_gds, self.cfg.magicrc, self.cache_dir,
            self.magic_id, cell.subckt_ports, cancel=cancel, tmp_dir=self.tmp_dir,
            assets_dir=self.assets_dir)

    def cell_netlists(self, cells: Iterable[Cell],
                      cancel: CancelToken | None = None, *,
                      ideal_cell: bool = False) -> dict[str, Path]:
        """The extracted, reduced netlist file each cell's `.subckt` comes from, for the deck.

        Lookup order per cell: the prebuilt directories, then the multi-cell
        prebuilt libraries (split into a per-cell view), then GDS extraction.
        The work is memoised per cell name, so a solve touches Magic (or the
        library parser) once per cell. Concurrent requests for the same
        cell share one build under that cell's lock (waking at once on
        cancel); different cells still prepare in parallel. The coarse search
        can request ideal wiring with a separate cache entry per cell.
        """
        override = ideal_cell and (self.cfg.reduce_algorithm != "ideal-cell"
                                   or self.cfg.reduce_merge_devices is False)
        cfg = (replace(self.cfg, reduce_algorithm="ideal-cell", reduce_binary=PACKAGED_REDUCER,
                       reduce_merge_devices=None)
               if override else self.cfg)
        cells_by_name = {}
        for cell in cells:
            cells_by_name.setdefault(cell.name, cell)
        out = {}
        # Keyed by the effective reduction settings, not just the override: a
        # shallow-copied variant (Accurate solve's unreduced one) shares this
        # memo and must still get its own files.
        reduction = json.dumps(reduction_settings(cfg), sort_keys=True, default=str)
        for name, cell in cells_by_name.items():
            key = (name, reduction)
            lock = self._cell_lock(name)
            while not lock.acquire(timeout=0.05):
                if cancel is not None:
                    cancel.wait(0.05)
                raise_if_cancelled(cancel)
            try:
                built = self._netlists.get(key)
                if built is None:
                    with self._netlists_lock:
                        generation = self._netlists_generation
                    # Pin this tech's run: extraction passes assets_dir
                    # explicitly, and reduction's own asset lookups read the
                    # ambient run.
                    with pinned_run_paths(self.run):
                        source = self._source_cell_netlist(cell, cancel)
                        raise_if_cancelled(cancel)
                        built = _wired_netlist(
                            reduced_cell_netlist(cfg, self.cache_dir, source, cancel=cancel),
                            cell)
                    with self._netlists_lock:
                        # A revision clear while this build ran must not be
                        # undone by storing its (now stale) result; the
                        # in-flight caller still receives the path.
                        if generation == self._netlists_generation:
                            self._netlists[key] = built
                out[name] = built
            finally:
                lock.release()
        return out

    _netlists: dict[tuple[str, str], Path] = field(default_factory=dict, init=False, repr=False)
    _libraries: list[CellLibrary] | None = field(default=None, init=False, repr=False)


def _wired_netlist(path: Path, cell: Cell) -> Path:
    """`path`, once its `.subckt` leads with the ports the deck wires by position.

    A derived netlist left behind by an invalidated extraction is caught here
    rather than in a simulation whose every pin is wired to the wrong net.
    """
    try:
        doc = parse_spice(path)
    except FileNotFoundError:
        return path  # nothing to read; the deck reports the missing file
    sub = first_subckt(doc, cell.name)
    if sub is None:
        return path
    present = list(sub.ports)
    for p in cell.subckt_ports:
        hits = [t for t in present if t.lower() == p.lower()]
        if len(hits) > 1:
            raise ConfigError(
                f"netlist {path} declares {cell.name} port {p} as both {hits[0]} "
                f"and {hits[1]}; names that differ only in case are ambiguous")
    wired = tuple(present[:len(cell.subckt_ports)])
    if [t.lower() for t in wired] != [p.lower() for p in cell.subckt_ports]:
        raise ConfigError(
            f"netlist {path} declares {cell.name} ports {wired}, but the catalog "
            f"wires {cell.subckt_ports}; the netlist must declare the catalog's "
            f"ports in the catalog's order")
    return path


def _check_layer_names(cfg: Config, stack: LayerStack) -> None:
    """Refuse per-layer setting names that are not layers of the stack."""
    known = set(stack.names())
    names = ", ".join(stack.names())
    for key, setting in (("solve.tran_step_divisor", cfg.tran_step_divisor),
                         ("path.mesh_rc_fraction", cfg.mesh_rc_fraction)):
        unknown = sorted(name for name in setting.layers if name not in known)
        if unknown:
            raise ConfigError(
                f"config key {key} names unknown layer(s) {', '.join(unknown)}; "
                f"the stack layers are {names}. Fix the layer name and run "
                f"longhaul check --config {cfg.path}")


def _check_mappings(cfg: Config, stack: LayerStack) -> None:
    for name in stack.names():
        if name not in cfg.magic_layers:
            raise ConfigError(f"magic_layers has no entry for {name}")
        if name not in cfg.tc1_ppm_per_k:
            raise ConfigError(f"tc1_ppm_per_k has no entry for {name}")
    if "FOX" in cfg.magic_layers:
        pass  # FOX is a built-in sentinel; an optional mapping is harmlessly accepted
    for cut in stack.cuts:
        if cut not in cfg.magic_vias:
            raise ConfigError(f"magic_vias has no entry for {cut}")


def _check_ignored_layers(cfg: Config, routing_names: Sequence[str]) -> None:
    """Refuse ignoring a layer the configured default route uses.

    Resolved against the full routing order, before `ignore_layers` drops
    anything: a relative rule (`one_below`/`one_above`) counts as using the
    layer it resolves to there.
    """
    below = cfg.below_layer
    if below in ("fox", "FOX"):
        below = "FOX"
    elif below == "one_below" and cfg.layer in routing_names:
        at = routing_names.index(cfg.layer)
        below = routing_names[at - 1] if at > 0 else "FOX"
    above = cfg.above_layer
    if above == "one_above" and cfg.layer in routing_names:
        at = routing_names.index(cfg.layer)
        above = routing_names[at + 1] if at + 1 < len(routing_names) else "none"
    for role, name in (("wire.layer", cfg.layer), ("wire.below_layer", below),
                       ("wire.above_layer", above)):
        if name in cfg.lef_ignore_layers:
            raise ConfigError(
                f"[lef] ignore_layers lists {name!r}, but {role} uses it "
                f"in the default route")


def _check_defaults(cfg: Config, catalog: Catalog, stack: LayerStack,
                    wire_rc_backend=None) -> None:
    try:
        route = default_route(cfg, catalog, stack)
        # The end-load cell is checked for every Vth afterwards.
        validate_route(cfg, catalog, stack, replace(route, end_load=False),
                       wire_rc_backend=wire_rc_backend)
    except RouteError as e:
        raise ConfigError(f"wire.{e}") from None
    except KeyError:
        raise ConfigError(f"wire.layer: unknown routing layer {cfg.layer!r}") from None


def _check_end_load(cfg: Config, catalog: Catalog) -> None:
    for vth in catalog.vths():
        try:
            catalog.boundary_cell(vth, cfg.end_load_family, cfg.end_load_drive)
        except ConfigError:
            raise ConfigError(f"end_load cell {cfg.end_load_family}_{cfg.end_load_drive} "
                              f"missing for vth {vth}") from None
        if cfg.predriver:
            try:
                catalog.resolve_predriver(
                    cfg.predriver, vth, cfg.end_load_family, cfg.end_load_drive)
            except RouteError:
                raise ConfigError(
                    f"solve.predriver cell {cfg.predriver!r} missing for vth {vth}"
                ) from None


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


def _lpe_cells(catalog: Catalog) -> list[Any]:
    seen: set[str] = set()
    out: list[Any] = []
    for cell in (*catalog.cells.values(), *catalog.boundary_cells.values(),
                 *catalog.decaps.values()):
        if cell.name not in seen:
            seen.add(cell.name)
            out.append(cell)
    return out


def needs_gds_extraction(cfg: Config, catalog: Catalog) -> bool:
    """True when some catalog cell is in no prebuilt directory and no library.

    Builds no views; `_check_lpe` builds each library-only cell's view to
    surface errors at load.
    """
    libraries = [read_library(p) for p in cfg.lpe_prebuilt_libraries]
    return any(
        not any((d / f"{cell.name}.spice").is_file() for d in cfg.lpe_prebuilt)
        and find_cell(libraries, cell.name) is None
        for cell in _lpe_cells(catalog))


def _check_lpe(cfg: Config, catalog: Catalog) -> None:
    """The GDS is needed only for a cell with no prebuilt netlist; the reducer
    whenever the configured reduction is not "none".

    A cell is covered when a prebuilt directory holds it or a prebuilt
    library defines it. A cell only a library covers has its view built once
    here, so ambiguity, helper and port errors surface at load.
    """
    libraries = [read_library(p) for p in cfg.lpe_prebuilt_libraries]
    for cell in _lpe_cells(catalog):
        if any((d / f"{cell.name}.spice").is_file() for d in cfg.lpe_prebuilt):
            continue
        library = find_cell(libraries, cell.name)
        if library is not None:
            library.view(cell.name, cell.subckt_ports)
    if needs_gds_extraction(cfg, catalog):
        if cfg.lpe_gds is None or not cfg.lpe_gds.is_file():
            raise ConfigError(f"LPE source GDS not found: {cfg.lpe_gds} (spice.lpe.gds)")
    if cfg.reduce_algorithm == "none":
        return
    binary = cfg.reduce_binary
    if binary is None:
        raise ConfigError(
            "no RC reducer binary: set $LONGHAUL_REDUCER "
            "or set spice.lpe.reduce.algorithm = \"none\"")
    if not (binary.is_file() and os.access(binary, os.X_OK)):
        raise ConfigError(
            f"the RC reducer is missing or not executable: {binary} "
            f"(override with $LONGHAUL_REDUCER); build it with "
            f"`cargo build --release --manifest-path vendor/spice-subckt-rc-reduce/Cargo.toml`")


def _check_vias(cfg: Config, pvt: Pvt, stack: LayerStack, rules: MagicRules | None,
                backend: WireRCBackend) -> None:
    """Every cut layer's via resistance from the wire backend is positive and finite."""
    for cut in stack.cuts:
        value = backend.via_cut_ohm(cfg, pvt, cut, stack, rules)
        if not (math.isfinite(value) and value > 0):
            raise ConfigError(
                f"wire RC backend {backend.name} gives cut layer {cut} a via "
                f"resistance that is not positive and finite: {value!r}")


def _check_planes(stack: LayerStack, backend: WireRCBackend) -> None:
    """Every layer's below/above plane choices from the wire backend are valid.

    Checked at load, so a backend whose choices name an unknown or wrong-side
    layer, or whose sparse pair table leaves a choice with no partner, is
    refused by name before any window or study asks for them.
    """
    for layer in stack.names():
        belows = below_choices(stack, layer, backend)
        aboves = above_choices(stack, layer, backend)
        for below in belows:
            if not paired_above_choices(stack, layer, below, backend):
                raise ConfigError(
                    f"the {backend.name} backend offers {below!r} below {layer} "
                    f"but no above plane pairs with it")
        for above in aboves:
            if not any(plane_pair_supported(stack, layer, below, above, backend)
                       for below in belows):
                raise ConfigError(
                    f"the {backend.name} backend offers {above!r} above {layer} "
                    f"but no below plane pairs with it")


def _check_models(cfg: Config, pvt: Pvt, catalog: Catalog) -> None:
    """Every catalog Vth (drivers and decaps) resolves at the run corner, checked before any probe."""
    vths = sorted({*catalog.vths(), *(d.vth for d in catalog.decaps.values() if d.vth)})
    for vth in vths:
        resolve_models(cfg.models, pvt.corner, [vth])


def liberty_index_dir(cfg: Config, cache_dir: Path) -> Path:
    """Where liberty_tools cell-range indexes live (see load_libraries):
    [liberty] index_dir, else the run's cache."""
    if cfg.liberty_index_dir is not None:
        return cfg.liberty_index_dir
    return Path(cache_dir) / "liberty-index"


def _metadata(
    cfg: Config,
    liberty_cache: LibertyCache | None = None,
    progress: LoadProgress | None = None,
    cancel: CancelToken | None = None,
    index_dir: Path | None = None,
) -> tuple[Pvt, Thresholds, Catalog, LayerStack, MagicRules | None]:
    """Everything read from the config's files, checked against the config.

    The Liberty parse pool is not sized from the compute workers: it is
    pinned by [liberty] workers or sized from available memory inside
    load_libraries."""
    raise_if_cancelled(cancel)
    # Every LEF file is parsed once (memoized): pre-filtering candidate 1-in/1-out
    # macros here keeps Liberty from parsing multi-input gates, flops, or non-LEF cells.
    lef = parse_lef_files(cfg.lef_files)
    candidates = lef_cell_candidates(cfg, lef)
    raise_if_cancelled(cancel)
    if progress is not None:
        progress.phase("Reading Liberty")
    libs, pvt, th = load_libraries(cfg, cache=liberty_cache,
                                   progress=progress, cancel=cancel,
                                   index_dir=index_dir, cells=candidates)
    raise_if_cancelled(cancel)
    if progress is not None:
        progress.phase("Building the cell catalog")
    catalog = build_catalog(cfg, libs, lef=lef, index_dir=index_dir)
    if not catalog.cells:
        raise ConfigError(
            f"no usable buffer/inverter cells matched cells.regex {cfg.cell_regex!r} "
            f"across LEF {[str(p) for p in cfg.lef_files]} and Liberty")
    raise_if_cancelled(cancel)
    if progress is not None:
        progress.phase("Reading the tech LEF")
    routing_names = [layer.name for layer in sorted(
        (layer for layer in lef.layers() if layer.kind == "ROUTING"),
        key=lambda layer: (layer.routing_order is None, layer.routing_order or 0))]
    _check_ignored_layers(cfg, routing_names)
    stack = layer_stack(lef, ignore_layers=cfg.lef_ignore_layers)
    _check_layer_names(cfg, stack)
    rules = None
    if cfg.magic_tech is not None:
        if cfg.magic_style is None:
            raise ConfigError("rc.magic_style is required with rc.magic_tech")
        rules = read_magic_rules(cfg.magic_tech, cfg.magic_style)
        _check_mappings(cfg, stack)
    _check_end_load(cfg, catalog)
    _check_restorer(cfg, catalog)
    _check_lpe(cfg, catalog)
    _check_models(cfg, pvt, catalog)
    return pvt, th, catalog, stack, rules


def load_site_wire_backend(spec: str, cfg: Config) -> WireRCBackend:
    """Build the wire-RC backend named by `rc.backend` ("module:callable").

    The callable takes the config and must return a WireRCBackend. Every
    failure names `rc.backend` and the cause.
    """
    module_name, _colon, attr = spec.partition(":")
    try:
        factory = getattr(importlib.import_module(module_name), attr)
    except (ImportError, AttributeError) as e:
        raise ConfigError(f"rc.backend {spec!r}: {e}") from e
    try:
        backend = factory(cfg)
    except Exception as e:
        raise ConfigError(
            f"rc.backend {spec!r}: factory raised {type(e).__name__}: {e}") from e
    if not isinstance(backend, WireRCBackend):
        raise ConfigError(
            f"rc.backend {spec!r}: {factory!r} did not return a WireRCBackend "
            f"(got {type(backend).__name__})")
    return backend


def _check_rc_backend_signature(backend: WireRCBackend) -> None:
    """Refuse a site backend still declaring the removed cap_multiplier parameter."""
    if "cap_multiplier" in inspect.signature(backend.rc_per_um).parameters:
        raise ConfigError(
            f"wire RC backend {backend.name}: rc_per_um still takes cap_multiplier, "
            f"which was removed in 0.10.0; delete the parameter (longhaul scales the "
            f"plane caps itself)")


def load_tech(config_path: Path, cache_dir: Path | str | None = None,
              workers: int | None = None,
              wire_rc_backend: WireRCBackend | None = None,
              transient_backend: TransientSimBackend | None = None,
              liberty_cache: LibertyCache | None = None,
              progress: LoadProgress | None = None,
              cancel: CancelToken | None = None,
              *,
              run: RunPaths | None = None) -> Tech:
    """Load the technology, constructing the default backends only when none is given.

    An injected backend that declares `requires_tools = False` runs without the
    corresponding executable on the PATH, so a tool-free backend is a real
    alternative, not just a test stand-in.
    """
    active_run = current_run_paths() if run is None and cache_dir is None else run
    if active_run is not None:
        active_run.configure_matplotlib_env()
    with pinned_run_paths(run):
        # Context-local, so a concurrent load in another thread keeps its own
        # run, and every alias the load creates lands in this run's assets.
        return _load_tech(config_path, cache_dir, workers, wire_rc_backend,
                          transient_backend, liberty_cache, progress, cancel,
                          active_run)


def _load_tech(config_path: Path, cache_dir: Path | str | None, workers: int | None,
               wire_rc_backend: WireRCBackend | None,
               transient_backend: TransientSimBackend | None,
               liberty_cache: LibertyCache | None, progress: LoadProgress | None,
               cancel: CancelToken | None, active_run: RunPaths | None) -> Tech:
    cfg = load_config(config_path)
    if wire_rc_backend is not None:
        _check_rc_backend_signature(wire_rc_backend)
    check_configured_files(cfg)
    if cfg.simulator == "spectre" and cfg.osdi:
        raise ConfigError(
            "spice.osdi must be empty under Spectre: OSDI modules load only "
            "through ngspice's pre_osdi")
    resolved_workers = workers or os.cpu_count() or 1
    cache = LibertyCache() if liberty_cache is None else liberty_cache
    cache_dir = (active_run.cache_dir.resolve()
                 if cache_dir is None and active_run is not None
                 else (default_cache_dir() if cache_dir is None
                       else Path(cache_dir).resolve()))
    pvt, th, catalog, stack, rules = _metadata(
        cfg, liberty_cache=cache, progress=progress, cancel=cancel,
        index_dir=liberty_index_dir(cfg, cache_dir))
    raise_if_cancelled(cancel)
    if progress is not None:
        progress.phase("Identifying tools")
    remove_stale_staging(cache_dir / "probes")

    if transient_backend is None:
        if cfg.simulator == "spectre":
            transient_backend = SpectreTransientBackend(
                spectre_module.spectre_identity(),
                simulator_args=cfg.simulator_args,
                deck_timeout_min=cfg.deck_timeout_min)
            ngspice_id = ""
        else:
            ngspice_id = ngspice_identity()
            transient_backend = NgspiceTransientBackend(
                ngspice_id, simulator_args=cfg.simulator_args,
                deck_timeout_min=cfg.deck_timeout_min)
    elif transient_backend.requires_tools and transient_backend.tool == "ngspice":
        ngspice_id = ngspice_identity()
    else:
        ngspice_id = ""
    if transient_backend.meas_dialect is not None:
        check_dialect(transient_backend.meas_dialect)
    if wire_rc_backend is None and cfg.rc_backend != "magic":
        wire_rc_backend = load_site_wire_backend(cfg.rc_backend, cfg)
        _check_rc_backend_signature(wire_rc_backend)
    gds_needed = needs_gds_extraction(cfg, catalog)
    if gds_needed and cfg.magicrc is None:
        raise ConfigError("rc.magicrc is required for GDS extraction (spice.lpe.gds)")
    needs_magic = (wire_rc_backend is None or wire_rc_backend.requires_tools or gds_needed)
    for tool, needed in ((transient_backend.tool, transient_backend.requires_tools),
                         ("magic", needs_magic)):
        if needed and tool is not None and shutil.which(tool) is None:
            raise ConfigError(f"{tool} is not on the PATH")
    magic_id = magic_identity() if needs_magic else ""
    if wire_rc_backend is None:
        if cfg.magicrc is None:
            raise ConfigError("rc.magicrc is required for the magic wire RC backend")
        if cfg.magic_style is None:
            raise ConfigError("rc.magic_style is required for the magic wire RC backend")
        wire_rc_backend = MagicWireRCBackend(
            cfg.magicrc, cfg.magic_style, magic_id, cache_dir,
            magic_tech=cfg.magic_tech,
            tmp_dir=(active_run.tmp_dir if active_run is not None
                     else cache_dir / "tmp"),
            assets_dir=(active_run.assets_dir if active_run is not None
                        else cache_dir / "assets"))
    check_configured_files(cfg, wire_rc_backend)
    _check_defaults(cfg, catalog, stack, wire_rc_backend)
    _check_vias(cfg, pvt, stack, rules, wire_rc_backend)
    _check_planes(stack, wire_rc_backend)
    raise_if_cancelled(cancel)
    if progress is not None:
        progress.phase("Hashing input files")
    # No compute workers: the Liberty pool is [liberty] workers / memory-sized.
    file_hashes = input_file_hashes(cfg, liberty_cache=cache,
                                    wire_rc_backend=wire_rc_backend)

    tech = Tech(cfg, pvt, th, catalog, stack, rules, file_hashes, ngspice_id, magic_id,
                cache_dir, resolved_workers,
                wire_rc_backend, transient_backend, liberty_cache=cache,
                run=active_run)
    if progress is not None:
        progress.finished()
    return tech
