"""Wire RC backend interface for pluggable RC extraction.

A backend provides per-unit-length RC values for a routing layer at given
width/spacing. The default backend uses Magic extraction; alternate backends
can provide fixed reference geometry or analytical models.
"""

from __future__ import annotations

import math
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from longhaul.errors import ConfigError

if TYPE_CHECKING:
    from longhaul.config import Config
    from longhaul.liberty import Pvt
    from longhaul.magic_cap import CapPerUm
    from longhaul.magic_rules import MagicRules
    from longhaul.ngspice import CancelToken
    from longhaul.techlef import LayerStack

EPS0_F_PER_M = 8.854e-12


@dataclass(frozen=True)
class RCPerUm:
    """Per-unit-length RC values in SI units (ohm/um and F/um)."""

    r_ohm_per_um: float
    c_f_per_um: float
    c_ground_f_per_um: float
    c_couple_f_per_um: float

    @property
    def c_total_f_per_um(self) -> float:
        return self.c_ground_f_per_um + self.c_couple_f_per_um


class WireRCBackend(ABC):
    """Abstract base for wire RC backends.

    A backend computes R and C per micron for a routing layer at a specific
    width and spacing, with optional ground and coupling planes.
    """

    # True for backends whose identity and extracted values depend on an external
    # tool that Tech.begin_run() must re-identify.
    requires_tools = False

    @property
    @abstractmethod
    def name(self) -> str:
        """A short identifier for this backend (e.g., "magic", "analytical")."""

    @property
    @abstractmethod
    def identity(self) -> str:
        """A string that uniquely identifies this backend version/configuration.

        Used in the technology revision and probe key so that changing the
        backend invalidates cached results.
        """

    @abstractmethod
    def supports_over_under_planes(self) -> bool:
        """Whether the backend supports selecting ground/coupling planes.

        If False, the sweep/optimizer must not offer over/under plane choices
        for this backend, and route validation refuses a non-default plane.
        """

    @abstractmethod
    def rc_per_um(
        self,
        cfg: Config,
        pvt: Pvt,
        layer: str,
        width_um: float,
        spacing_um: float,
        ground_plane: str | None,
        over_plane: str | None,
        cap_multiplier: float,
        rules: MagicRules | None = None,
        stack: LayerStack | None = None,
        cancel: CancelToken | None = None,
    ) -> RCPerUm:
        """Compute RC per micron for the given geometry.

        Args:
            cfg: The configuration (for rc_corner, tc_reference_c, etc.)
            pvt: The process corner, voltage and temperature the run uses.
            layer: Routing layer name (e.g., "Metal4")
            width_um: Wire width in microns
            spacing_um: Wire spacing in microns
            ground_plane: Ground plane layer name, or None
            over_plane: Over plane layer name, or None
            cap_multiplier: Capacitance multiplier to apply; longhaul always
                passes 1.0 and scales the result itself
            rules: MagicRules for sheet/contact resistance (may be None)
            stack: LayerStack for via stack computation (may be None)
            cancel: Cancellation token checked before starting a tool

        Returns:
            RCPerUm with resistance in ohm/um and capacitance in F/um; the
            coupling is the total to both same-layer neighbors.
        """

    def via_cut_ohm(
        self,
        cfg: Config,
        pvt: Pvt,
        cut_layer: str,
        stack: LayerStack,
        rules: MagicRules | None = None,
    ) -> float:
        """The resistance of one cut, in ohms.

        The default reads the tech LEF's per-cut RESISTANCE; a backend whose
        stack carries none (and which supplies no values of its own) is
        refused by name. A site backend overrides this to supply its own.
        """
        ohm = stack.cut_ohm(cut_layer)
        if ohm is None:
            raise ConfigError(
                f"the tech LEF {cfg.lef_files[0]} gives cut layer {cut_layer} no "
                f"RESISTANCE, and wire RC backend {self.name} supplies none")
        return ohm


def _magic_keys(cfg: Config) -> tuple[Path, str, str]:
    """(magic_tech, magic_style, rc_corner), each refused by name when unset."""
    if cfg.magic_tech is None:
        raise ConfigError("rc.magic_tech is required for the magic wire RC backend")
    if cfg.magic_style is None:
        raise ConfigError("rc.magic_style is required for the magic wire RC backend")
    if cfg.rc_corner is None:
        raise ConfigError("rc.corner is required for the magic wire RC backend")
    return cfg.magic_tech, cfg.magic_style, cfg.rc_corner


def magic_via_cut_ohm(cfg: Config, cut_layer: str, rules: MagicRules) -> float:
    """One cut's resistance in ohms, from Magic rules contact resistance (mohm)."""
    if cfg.rc_corner is None:
        raise ConfigError("rc.corner is required for the magic wire RC backend")
    return rules.contact(cfg.rc_corner, cfg.magic_vias[cut_layer]) / 1000.0


class MagicWireRCBackend(WireRCBackend):
    """Wire RC backend using Magic extraction."""

    requires_tools = True

    def __init__(self, magicrc: Path, magic_style: str, magic_id: str, cache_dir: Path) -> None:
        self.magicrc = magicrc
        self.magic_style = magic_style
        self.magic_id = magic_id
        self.cache_dir = cache_dir

    @property
    def name(self) -> str:
        return "magic"

    @property
    def identity(self) -> str:
        return (f"magic:{self.magic_id}:magicrc={self.magicrc}:"
                f"style={self.magic_style}")

    def supports_over_under_planes(self) -> bool:
        return True

    def _cap_per_um(self, cfg: Config, layer: str, width_um: float, spacing_um: float,
                    ground_plane: str | None, over_plane: str | None,
                    cancel: CancelToken | None) -> CapPerUm:
        from longhaul.magic_cap import CapGeometry, extract_cap_per_um

        _tech, _style, corner = _magic_keys(cfg)
        geometry = CapGeometry(
            layer=cfg.magic_layers[layer],
            width_um=width_um,
            spacing_um=spacing_um,
            below=None if ground_plane in (None, "FOX", "none") else cfg.magic_layers[ground_plane],
            above=None if over_plane in (None, "none") else cfg.magic_layers[over_plane],
            variant=corner,
        )
        return extract_cap_per_um(geometry, self.magicrc, self.magic_style, self.cache_dir,
                                  self.magic_id, cancel=cancel)

    def rc_per_um(
        self,
        cfg: Config,
        pvt: Pvt,
        layer: str,
        width_um: float,
        spacing_um: float,
        ground_plane: str | None,
        over_plane: str | None,
        cap_multiplier: float,
        rules: MagicRules | None = None,
        stack: LayerStack | None = None,
        cancel: CancelToken | None = None,
    ) -> RCPerUm:
        from longhaul.ngspice import raise_if_cancelled

        raise_if_cancelled(cancel)
        magic_tech, magic_style, corner = _magic_keys(cfg)
        if cfg.tc_reference_c is None:
            raise ConfigError("rc.tc_reference_c is required for the magic wire RC backend")
        if rules is None:
            from longhaul.magic_rules import read_magic_rules
            rules = read_magic_rules(magic_tech, magic_style)

        sheet_ohm = rules.sheet(corner, cfg.magic_layers[layer]) / 1000.0
        tc = cfg.tc1_ppm_per_k[layer] * 1e-6 * (pvt.temperature - cfg.tc_reference_c)
        r_per_um = sheet_ohm * (1.0 + tc) / width_um

        cap = self._cap_per_um(cfg, layer, width_um, spacing_um, ground_plane,
                               over_plane, cancel=cancel)
        scale = 1e-18 * cap_multiplier
        ground = (cap.down_af + cap.up_af + cap.sub_af) * scale
        couple = cap.couple_af * scale
        return RCPerUm(
            r_ohm_per_um=r_per_um,
            c_f_per_um=cap.total_af * scale,
            c_ground_f_per_um=ground,
            c_couple_f_per_um=couple,
        )

    def via_cut_ohm(
        self,
        cfg: Config,
        pvt: Pvt,
        cut_layer: str,
        stack: LayerStack,
        rules: MagicRules | None = None,
    ) -> float:
        if rules is None:
            from longhaul.magic_rules import read_magic_rules
            magic_tech, magic_style, _corner = _magic_keys(cfg)
            rules = read_magic_rules(magic_tech, magic_style)
        return magic_via_cut_ohm(cfg, cut_layer, rules)


class AnalyticalWireRCBackend(WireRCBackend):
    """Analytical wire RC backend for tests and tool-free runs.

    Uses a parallel-plate ground term and a coplanar fringe term. The
    reported coupling is the total to both same-layer neighbors: each side
    is the coplanar pair term, so the total is twice it, as with the Magic
    backend's three-wire extraction. It models no ground or over plane;
    selecting one is an error, never a silent no-op.
    """

    def __init__(
        self,
        sheet_ohm_per_sq: float = 0.69,
        eps_ox: float = 3.9,
        eps_air: float = 1.0,
        thickness_um: float = 0.5,
    ) -> None:
        self._sheet_ohm_per_sq = sheet_ohm_per_sq
        self._eps_ox = eps_ox
        self._eps_air = eps_air
        self._thickness_um = thickness_um

    @property
    def name(self) -> str:
        return "analytical"

    @property
    def identity(self) -> str:
        return (f"analytical:sheet={self._sheet_ohm_per_sq}:eps_ox={self._eps_ox}:"
                f"eps_air={self._eps_air}:thickness={self._thickness_um}:neighbors=2")

    def supports_over_under_planes(self) -> bool:
        return False

    def rc_per_um(
        self,
        cfg: Config,
        pvt: Pvt,
        layer: str,
        width_um: float,
        spacing_um: float,
        ground_plane: str | None,
        over_plane: str | None,
        cap_multiplier: float,
        rules: MagicRules | None = None,
        stack: LayerStack | None = None,
        cancel: CancelToken | None = None,
    ) -> RCPerUm:
        from longhaul.ngspice import raise_if_cancelled

        raise_if_cancelled(cancel)
        if ground_plane not in (None, "FOX", "none") or over_plane not in (None, "none"):
            raise ValueError(
                f"the {self.name} backend does not model ground or over planes; "
                f"select ground_plane = FOX and over_layer = none")

        r_per_um = self._sheet_ohm_per_sq / width_um
        # Parallel plate: eps0 * eps_ox * w / t (F/m), converted to F/um.
        c_ground = (EPS0_F_PER_M * self._eps_ox * width_um / self._thickness_um) * 1e-6
        # Coplanar fringe field between two wires, per unit length (F/m), for
        # one neighbor pair; the reported coupling totals both same-layer
        # neighbors, one pair on each side.
        pair = (EPS0_F_PER_M * self._eps_air * math.pi
                / math.log1p(2 * spacing_um / self._thickness_um)) * 1e-6
        c_couple = 2 * pair
        ground = c_ground * cap_multiplier
        couple = c_couple * cap_multiplier
        return RCPerUm(
            r_ohm_per_um=r_per_um,
            c_f_per_um=ground + couple,
            c_ground_f_per_um=ground,
            c_couple_f_per_um=couple,
        )
