"""A self-contained site wire-RC backend for the rc-seams end-to-end test.

Its only settings are in `[rc.options]`: `data` names a text file holding
the sheet resistance (ohm per square); the relative path resolves against
the config file through `Config.resolve_path`.
"""

from longhaul.wire_rc import RCPerUm, WireRCBackend


class SiteDataBackend(WireRCBackend):
    """RC from a data file: R from the file's sheet value, fixed capacitances."""

    def __init__(self, cfg):
        self._data = cfg.resolve_path(cfg.rc_options["data"])
        self._sheet = float(self._data.read_text().strip())

    @property
    def name(self) -> str:
        return "seams-site"

    @property
    def identity(self) -> str:
        return f"seams-site:{self._data}"

    def supports_over_under_planes(self) -> bool:
        return True

    def input_files(self):
        return [(self._data, "rc.options.data")]

    def summary(self, cfg) -> str:
        return f"data={self._data}"

    def rc_per_um(self, cfg, pvt, layer, width_um, spacing_um, below_layer,
                  above_layer, cap_multiplier, below_density=1.0,
                  above_density=1.0, rules=None, stack=None, cancel=None):
        return RCPerUm(
            r_ohm_per_um=self._sheet / width_um,
            c_f_per_um=2e-16 * cap_multiplier,
            c_ground_f_per_um=1.2e-16 * cap_multiplier,
            c_couple_f_per_um=0.8e-16 * cap_multiplier,
        )


def make_backend(cfg) -> SiteDataBackend:
    """The factory the test config names as `rc.backend`."""
    return SiteDataBackend(cfg)
