"""Wire RC backend interface for pluggable RC extraction.

A backend provides per-unit-length RC values for a routing layer at given
width/spacing. The default backend uses Magic extraction; alternate backends
can provide fixed reference geometry or analytical models.
"""

from __future__ import annotations

import math
from abc import ABC, abstractmethod
from collections.abc import Sequence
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
    c_below_f_per_um: float | None = None
    c_above_f_per_um: float | None = None
    c_sub_f_per_um: float | None = None
    # Optional for unequal widths. If omitted, the backend is also queried
    # at the neighbor's width to get its series resistance.
    neighbor_r_ohm_per_um: float | None = None

    @property
    def c_total_f_per_um(self) -> float:
        return self.c_ground_f_per_um + self.c_couple_f_per_um


class WireRCBackend(ABC):
    """Abstract base for wire RC backends.

    A backend computes R and C per micron for a routing layer at a specific
    width and spacing, with optional below and above reference planes (the
    adjacent metals by default; see below_layer_choices/above_layer_choices).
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
        """Whether the backend supports selecting below/above metal layers.

        If False, the sweep/optimizer must not offer below/above layer choices
        for this backend, and route validation refuses non-default choices
        (other than FOX below and none above).
        """

    def input_files(self) -> Sequence[tuple[Path, str]]:
        """(path, config_key) pairs to check, hash and track; default ()."""
        return ()

    def refresh(self, cancel: CancelToken | None = None) -> None:
        """Re-identify external tools and drop stale caches at begin_run; default no-op."""

    def summary(self, cfg: Config) -> str | None:
        """One-line description for `longhaul check` and doctor, or None."""
        return None

    def supports_layer_density(self) -> bool:
        """Whether the backend models metal density on below/above routing layers.

        Defaults to False so lookup-table or analytical backends that do not
        synthesize layer geometry automatically gray out density controls unless
        they explicitly opt in.
        """
        return False

    def below_layer_choices(self, stack: LayerStack,
                            layer: str) -> tuple[str, ...] | None:
        """The below planes this backend can model for `layer`, or None.

        None (the default) means the choices downstream code has always
        offered: FOX and the layer directly below. A tuple replaces them for
        this layer; downstream normalizes it into stack order (FOX first,
        then metals lowest to highest) and refuses, with a ConfigError naming
        this backend, an empty tuple or one naming anything but FOX or a
        metal below `layer`. Consulted only when supports_over_under_planes()
        is True.
        """
        return None

    def above_layer_choices(self, stack: LayerStack,
                            layer: str) -> tuple[str, ...] | None:
        """The above planes this backend can model for `layer`, or None.

        The mirror of below_layer_choices: None means the layer directly
        above and "none"; a tuple (normalized lowest metal first, "none"
        last) may name only metals above `layer` or "none".
        """
        return None

    def supports_plane_pair(self, stack: LayerStack, layer: str,
                            below_layer: str, above_layer: str) -> bool:
        """Whether the backend can model both planes together for `layer`.

        `below_layer` is "FOX" or a metal below `layer`; `above_layer` is
        "none" or a metal above `layer`. Both are already resolved and are
        among the layer's choices. The default, True, models every
        combination the choice hooks offer; a backend with a sparse table
        overrides this, and every planning path then refuses or filters a
        missing pair before a run starts.
        """
        return True

    @abstractmethod
    def rc_per_um(
        self,
        cfg: Config,
        pvt: Pvt,
        layer: str,
        width_um: float,
        spacing_um: float,
        below_layer: str | None,
        above_layer: str | None,
        below_density: float = 1.0,
        above_density: float = 1.0,
        rules: MagicRules | None = None,
        stack: LayerStack | None = None,
        cancel: CancelToken | None = None,
        neighbor_width_um: float | None = None,
    ) -> RCPerUm:
        """Compute RC per micron for the given geometry.

        Args:
            cfg: The configuration (for rc_corner, tc_reference_c, etc.)
            pvt: The process corner, voltage and temperature the run uses.
            layer: Routing layer name (e.g., "Metal4")
            width_um: Wire width in microns
            spacing_um: Edge-to-edge spacing in microns
            below_layer: Reference plane below the route (a metal layer, or
                None for FOX/substrate)
            above_layer: Reference plane above the route (a metal layer, or
                None for no layer above)
            below_density: Normalized track occupancy (0, 1] on below_layer
            above_density: Normalized track occupancy (0, 1] on above_layer
            rules: MagicRules for sheet/contact resistance (may be None)
            stack: LayerStack for via stack and neighbor track geometry (may be None)
            cancel: Cancellation token checked before starting a tool
            neighbor_width_um: Width of each same-layer neighbor (the victim's
                width for signal neighbors, the layer minimum for a shield).
                A backend that ignores this field treats the neighbors as the
                victim's width, so its coupling is insensitive to narrower shields.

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


def layer_track_dims(stack: LayerStack | None, layer_name: str | None) -> tuple[float | None, float | None]:
    """(min_width_um, track_pitch_um) for a routing layer, or (None, None).

    Uses the tech LEF pitch across the layer's preferred routing direction,
    falling back to `min_width + min_spacing` when the LEF omits pitch.
    """
    if stack is None or layer_name is None:
        return None, None
    lyr = stack.layer(layer_name)
    w = lyr.min_width_um
    pitch = (lyr.pitch_y_um if lyr.direction == "HORIZONTAL"
             else lyr.pitch_x_um if lyr.direction == "VERTICAL"
             else None)
    if pitch is None or not math.isfinite(pitch) or pitch <= 0:
        pitch = w + lyr.min_spacing(w)
    return w, pitch


class MagicWireRCBackend(WireRCBackend):
    """Wire RC backend using Magic extraction."""

    requires_tools = True

    def __init__(self, magicrc: Path, magic_style: str, magic_id: str, cache_dir: Path,
                 magic_tech: Path | None = None,
                 tmp_dir: Path | None = None,
                 assets_dir: Path | None = None) -> None:
        self.magicrc = magicrc
        self.magic_style = magic_style
        self.magic_id = magic_id
        self.cache_dir = cache_dir
        self.magic_tech = magic_tech
        self.tmp_dir = tmp_dir
        # Same asset tree as Tech.cap, so the plan-time precheck and the
        # solve-time extraction alias magicrc to the same path.
        self.assets_dir = assets_dir

    @property
    def name(self) -> str:
        return "magic"

    @property
    def identity(self) -> str:
        return (f"magic:{self.magic_id}:magicrc={self.magicrc}:"
                f"style={self.magic_style}")

    def supports_over_under_planes(self) -> bool:
        return True

    def input_files(self) -> Sequence[tuple[Path, str]]:
        files = []
        if self.magic_tech is not None:
            files.append((Path(self.magic_tech), "rc.magic_tech"))
        if self.magicrc is not None:
            files.append((Path(self.magicrc), "rc.magicrc"))
        return files

    def refresh(self, cancel: CancelToken | None = None) -> None:
        from longhaul.magic_cap import magic_identity, reset_magic_identity

        reset_magic_identity()
        self.magic_id = magic_identity(cancel)

    def summary(self, cfg: Config) -> str | None:
        return f"style={self.magic_style}, magicrc={self.magicrc}"

    def supports_layer_density(self) -> bool:
        return True

    def _cap_per_um(self, cfg: Config, layer: str, width_um: float, spacing_um: float,
                    below_layer: str | None, above_layer: str | None,
                    below_density: float, above_density: float,
                    stack: LayerStack | None,
                    cancel: CancelToken | None,
                    neighbor_width_um: float | None = None) -> CapPerUm:
        from longhaul.magic_cap import CapGeometry, extract_cap_per_um

        _tech, _style, corner = _magic_keys(cfg)
        below_name = None if below_layer in (None, "FOX", "none") else below_layer
        above_name = None if above_layer in (None, "none") else above_layer
        below_w, below_p = layer_track_dims(stack, below_name)
        above_w, above_p = layer_track_dims(stack, above_name)
        geometry = CapGeometry(
            layer=cfg.magic_layers[layer],
            width_um=width_um,
            spacing_um=spacing_um,
            below=None if below_name is None else cfg.magic_layers[below_name],
            above=None if above_name is None else cfg.magic_layers[above_name],
            variant=corner,
            below_width_um=below_w,
            below_pitch_um=below_p,
            below_density=1.0 if below_name is None else below_density,
            above_width_um=above_w,
            above_pitch_um=above_p,
            above_density=1.0 if above_name is None else above_density,
            neighbor_width_um=neighbor_width_um,
        )
        return extract_cap_per_um(geometry, self.magicrc, self.magic_style, self.cache_dir,
                                  self.magic_id, cancel=cancel, tmp_dir=self.tmp_dir,
                                  assets_dir=getattr(self, "assets_dir", None))

    def rc_per_um(
        self,
        cfg: Config,
        pvt: Pvt,
        layer: str,
        width_um: float,
        spacing_um: float,
        below_layer: str | None,
        above_layer: str | None,
        below_density: float = 1.0,
        above_density: float = 1.0,
        rules: MagicRules | None = None,
        stack: LayerStack | None = None,
        cancel: CancelToken | None = None,
        neighbor_width_um: float | None = None,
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
        sheet_ohm *= 1.0 + tc
        r_per_um = sheet_ohm / width_um

        cap_kwargs = {}
        if neighbor_width_um is not None:
            import inspect

            try:
                accepts = ("neighbor_width_um" in inspect.signature(self._cap_per_um).parameters
                           or any(p.kind is inspect.Parameter.VAR_KEYWORD
                                  for p in inspect.signature(self._cap_per_um).parameters.values()))
            except (TypeError, ValueError):
                accepts = False
            if accepts:
                cap_kwargs["neighbor_width_um"] = neighbor_width_um
        cap = self._cap_per_um(cfg, layer, width_um, spacing_um, below_layer,
                               above_layer, below_density, above_density,
                               stack, cancel=cancel, **cap_kwargs)
        scale = 1e-18
        below = cap.down_af * scale
        above = cap.up_af * scale
        sub = cap.sub_af * scale
        ground = (cap.down_af + cap.up_af + cap.sub_af) * scale
        couple = cap.couple_af * scale
        return RCPerUm(
            r_ohm_per_um=r_per_um,
            neighbor_r_ohm_per_um=sheet_ohm / (neighbor_width_um or width_um),
            c_f_per_um=cap.total_af * scale,
            c_ground_f_per_um=ground,
            c_couple_f_per_um=couple,
            c_below_f_per_um=below,
            c_above_f_per_um=above,
            c_sub_f_per_um=sub,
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

    Uses a parallel-plate substrate term and a coplanar fringe term. The
    reported coupling is the total to both same-layer neighbors: each side
    is the coplanar pair term, so the total is twice it, as with the Magic
    backend's three-wire extraction. It models no below or above metal layers;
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
        below_layer: str | None,
        above_layer: str | None,
        below_density: float = 1.0,
        above_density: float = 1.0,
        rules: MagicRules | None = None,
        stack: LayerStack | None = None,
        cancel: CancelToken | None = None,
        neighbor_width_um: float | None = None,
    ) -> RCPerUm:
        from longhaul.ngspice import raise_if_cancelled

        raise_if_cancelled(cancel)
        if below_layer not in (None, "FOX", "none") or above_layer not in (None, "none"):
            raise ValueError(
                f"the {self.name} backend does not model below or above metal layers; "
                f"select below_layer = FOX and above_layer = none")

        r_per_um = self._sheet_ohm_per_sq / width_um
        # Parallel plate: eps0 * eps_ox * w / t (F/m), converted to F/um.
        c_ground = (EPS0_F_PER_M * self._eps_ox * width_um / self._thickness_um) * 1e-6
        # Coplanar fringe field between two wires, per unit length (F/m), for
        # one neighbor pair; the reported coupling totals both same-layer
        # neighbors, one pair on each side.
        pair = (EPS0_F_PER_M * self._eps_air * math.pi
                / math.log1p(2 * spacing_um / self._thickness_um)) * 1e-6
        c_couple = 2 * pair
        return RCPerUm(
            r_ohm_per_um=r_per_um,
            neighbor_r_ohm_per_um=self._sheet_ohm_per_sq / (neighbor_width_um or width_um),
            c_f_per_um=c_ground + c_couple,
            c_ground_f_per_um=c_ground,
            c_couple_f_per_um=c_couple,
            c_below_f_per_um=0.0,
            c_above_f_per_um=0.0,
            c_sub_f_per_um=c_ground,
        )
