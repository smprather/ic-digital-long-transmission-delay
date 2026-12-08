"""Hatch wheel hook: the demo carries x86-64 Linux natives.

The demo's vendored reducer and OSDI modules are build artefacts for one
platform. A wheel that contains them is not `py3-none-any`; it is tagged for the
payload it actually carries. Building the same payload on another host must
fail rather than label those binaries as the build host's platform.
"""

import platform


def wheel_tag(system: str | None = None, machine: str | None = None) -> str:
    """The one wheel tag the bundled native payload supports."""
    system = platform.system() if system is None else system
    machine = platform.machine() if machine is None else machine
    if system != "Linux" or machine.lower() not in ("x86_64", "amd64"):
        raise RuntimeError(
            "Longhaul ships x86-64 Linux native assets (the vendored reducer and "
            f"demo OSDI modules); refusing to label them for {system} {machine}. "
            "Build on Linux x86-64, or replace the bundled natives and supply the "
            "wheel tag for that payload.")
    return "py3-none-linux_x86_64"


def get_build_hook():
    """The hook hatchling loads from this script."""
    from hatchling.builders.hooks.plugin.interface import BuildHookInterface

    class LonghaulWheelHook(BuildHookInterface):
        def initialize(self, version, build_data) -> None:
            if self.target_name != "wheel":
                return
            build_data["tag"] = wheel_tag()
            build_data["pure_python"] = False

    return LonghaulWheelHook
