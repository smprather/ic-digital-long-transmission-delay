"""Wire RC backend interface for pluggable RC extraction.

A backend provides per-unit-length RC values for a routing layer at given
width/spacing. The default backend uses Magic extraction; alternate backends
can provide fixed reference geometry or analytical models.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from longhaul.config import Config
    from longhaul.magic_rules import MagicRules
    from longhaul.techlef import LayerStack


@dataclass(frozen=True)
class RCPerUm:
    """Per-unit-length RC values in SI units."""
    r_ohm_per_um: float
    c_f_per_um: float
    c_ground_f_per_um: float
    c_couple_f_per_um: float
    # Individual ground capacitance components (in aF/um, before cap_multiplier)
    # These are needed for route_facts which computes c_sw
    down_af_per_um: float = 0.0
    up_af_per_um: float = 0.0
    sub_af_per_um: float = 0.0

    @property
    def c_total_f_per_um(self) -> float:
        return self.c_ground_f_per_um + self.c_couple_f_per_um


class WireRCBackend(ABC):
    """Abstract base for wire RC backends.

    A backend computes R and C per micron for a routing layer at a specific
    width and spacing, with optional ground and coupling planes.
    """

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
        
        If False, the sweep/optimizer should not offer over/under plane choices
        for this backend.
        """

    @abstractmethod
    def rc_per_um(
        self,
        cfg: Config,
        layer: str,
        width_um: float,
        spacing_um: float,
        ground_plane: str | None,
        over_plane: str | None,
        cap_multiplier: float,
        rules: MagicRules | None,
        stack: LayerStack | None,
    ) -> RCPerUm:
        """Compute RC per micron for the given geometry.

        Args:
            cfg: The configuration (for rc_corner, tc_reference_c, etc.)
            layer: Routing layer name (e.g., "Metal4")
            width_um: Wire width in microns
            spacing_um: Wire spacing in microns
            ground_plane: Ground plane layer name, or None
            over_plane: Over plane layer name, or None
            cap_multiplier: Capacitance multiplier from config
            rules: MagicRules for sheet/contact resistance (may be None)
            stack: LayerStack for via stack computation (may be None)

        Returns:
            RCPerUm with resistance and capacitance in SI units.
        """


# Default backend using Magic extraction (current implementation)
class MagicWireRCBackend(WireRCBackend):
    """Wire RC backend using Magic extraction (the current implementation)."""

    def __init__(self, magicrc: Path, magic_style: str, magic_id: str, cache_dir: Path) -> None:
        self._magicrc = magicrc
        self._magic_style = magic_style
        self._magic_id = magic_id
        self._cache_dir = cache_dir
        # The cap_fn is created lazily on first use
        self._cap_fn = None

    @property
    def name(self) -> str:
        return "magic"

    @property
    def identity(self) -> str:
        # Include Magic identity and the tech/style paths
        from longhaul.magic_cap import magic_identity
        return f"magic:{magic_identity()}:magicrc={self._magicrc}:style={self._magic_style}"

    def supports_over_under_planes(self) -> bool:
        return True

    def rc_per_um(
        self,
        cfg: Config,
        layer: str,
        width_um: float,
        spacing_um: float,
        ground_plane: str | None,
        over_plane: str | None,
        cap_multiplier: float,
        rules: MagicRules | None,
        stack: LayerStack | None,
    ) -> RCPerUm:
        from longhaul.magic_cap import CapGeometry, extract_cap_per_um

        if rules is None:
            from longhaul.magic_rules import read_magic_rules
            rules = read_magic_rules(cfg.magic_tech, self._magic_style)

        # Sheet resistance
        sheet_ohm = rules.sheet(cfg.rc_corner, cfg.magic_layers[layer]) / 1000.0
        tc = cfg.tc1_ppm_per_k[layer] * 1e-6 * (cfg.tc_reference_c - cfg.tc_reference_c)  # zero for now
        r_per_um = sheet_ohm * (1.0 + tc) / width_um

        # Capacitance via Magic extraction
        geometry = CapGeometry(
            layer=cfg.magic_layers[layer],
            width_um=width_um,
            spacing_um=spacing_um,
            below=None if ground_plane in (None, "FOX", "none") else cfg.magic_layers[ground_plane],
            above=None if over_plane in (None, "none") else cfg.magic_layers[over_plane],
            variant=cfg.rc_corner,
        )
        cap = extract_cap_per_um(geometry, self._magicrc, self._magic_style, self._cache_dir,
                                 self._magic_id)

        return RCPerUm(
            r_ohm_per_um=r_per_um,
            c_f_per_um=cap.total_af * 1e-18 * cap_multiplier,
            c_ground_f_per_um=(cap.down_af + cap.up_af + cap.sub_af) * 1e-18 * cap_multiplier,
            c_couple_f_per_um=cap.couple_af * 1e-18 * cap_multiplier,
            down_af_per_um=cap.down_af * 1e-18 * cap_multiplier,
            up_af_per_um=cap.up_af * 1e-18 * cap_multiplier,
            sub_af_per_um=cap.sub_af * 1e-18 * cap_multiplier,
        )


# Analytical backend for testing without Magic
class AnalyticalWireRCBackend(WireRCBackend):
    """Simple analytical wire RC backend for testing without Magic.

    Uses parallel-plate and fringe-field approximations.
    """

    def __init__(
        self,
        sheet_ohm_per_sq: float = 0.69,
        eps_ox: float = 3.9,
        eps_air: float = 1.0,
        thickness_um: float = 0.5,
        spacing_um_default: float = 0.5,
    ) -> None:
        self._sheet_ohm_per_sq = sheet_ohm_per_sq
        self._eps_ox = eps_ox
        self._eps_air = eps_air
        self._thickness_um = thickness_um
        self._spacing_um_default = spacing_um_default

    @property
    def name(self) -> str:
        return "analytical"

    @property
    def identity(self) -> str:
        return f"analytical:sheet={self._sheet_ohm_per_sq}:eps_ox={self._eps_ox}:thickness={self._thickness_um}"

    def supports_over_under_planes(self) -> bool:
        return False

    def rc_per_um(
        self,
        cfg: Config,
        layer: str,
        width_um: float,
        spacing_um: float,
        ground_plane: str | None,
        over_plane: str | None,
        cap_multiplier: float,
        rules: MagicRules | None,
        stack: LayerStack | None,
    ) -> RCPerUm:
        import math

        # Resistance: sheet resistance / width
        r_per_um = self._sheet_ohm_per_sq / width_um

        # Capacitance: parallel plate to ground + fringe fields
        # C = eps * area / distance
        # Ground capacitance (parallel plate)
        c_ground = self._eps_ox * 8.854e-12 * width_um * 1e-6 / (self._thickness_um * 1e-6)  # F/um
        # Fringe/coupling capacitance (simplified)
        c_couple = self._eps_air * 8.854e-12 * 2 * math.pi * self._thickness_um * 1e-6 / math.log(1 + 2 * spacing_um / self._thickness_um)  # F/um

        total = (c_ground + c_couple) * cap_multiplier

        return RCPerUm(
            r_ohm_per_um=r_per_um,
            c_f_per_um=total,
            c_ground_f_per_um=c_ground * cap_multiplier,
            c_couple_f_per_um=c_couple * cap_multiplier,
            down_af_per_um=c_ground * cap_multiplier * 0.5,  # approximate split
            up_af_per_um=c_ground * cap_multiplier * 0.3,
            sub_af_per_um=c_ground * cap_multiplier * 0.2,
        )