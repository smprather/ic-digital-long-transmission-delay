"""Packaging and import boundaries: the CLI must not drag in Qt or plotting."""

import os
import subprocess
import sys
import tomllib
from pathlib import Path

from conftest import CONFIG

ROOT = Path(__file__).parents[1]
PYPROJECT = ROOT / "pyproject.toml"
HEAVY = ("PyQt6", "matplotlib", "plotly", "mplcursors")


def test_cli_and_solve_stay_free_of_qt_and_plotting_imports():
    """check/solve run on a bare install; a bad override exits before any tools."""
    script = "\n".join((
        "import sys",
        "from longhaul.cli import main",
        f"assert main(['solve', '--config', {str(CONFIG)!r}, "
        "'--set', 'bogus=1']) == 2",
        f"loaded = [name for name in {HEAVY!r} if name in sys.modules]",
        "assert not loaded, loaded",
    ))
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True,
        env={**os.environ, "QT_QPA_PLATFORM": "offscreen"})
    assert result.returncode == 0, result.stdout + result.stderr


def test_gui_and_plotting_are_optional_extras():
    project = tomllib.loads(PYPROJECT.read_text())["project"]
    core = " ".join(project["dependencies"]).lower()
    for package in HEAVY:
        assert package.lower() not in core, f"{package} must not be a core dependency"
    extras = project["optional-dependencies"]
    assert any("pyqt6" in dep.lower() for dep in extras["gui"])
    assert any("matplotlib" in dep.lower() for dep in extras["gui"])
    assert any("mplcursors" in dep.lower() for dep in extras["gui"])
    assert any("matplotlib" in dep.lower() for dep in extras["plots"])
    assert any("plotly" in dep.lower() for dep in extras["plots"])


def test_the_source_archive_carries_the_configs_and_reducer():
    build = tomllib.loads(PYPROJECT.read_text())["tool"]["hatch"]["build"]
    listed = " ".join(build["targets"]["sdist"]["include"])
    for needed in ("/configs", "/vendor", "/src", "/README.md", "/scripts"):
        assert needed in listed, f"the sdist must include {needed}"
    excluded = " ".join(build["targets"]["sdist"]["exclude"])
    assert "vendor/spice-subckt-rc-reduce/target" in excluded


def _glibc_versions(binary: Path) -> set[tuple[int, int]]:
    import re
    import shutil

    objdump = shutil.which("objdump")
    if objdump is None:
        import pytest

        pytest.skip("objdump is not installed")
    symbols = subprocess.run([objdump, "-T", str(binary)], capture_output=True,
                             text=True, check=True).stdout
    return {tuple(map(int, v.split("."))) for v in re.findall(r"GLIBC_(\d+\.\d+)", symbols)}


def test_vendored_binaries_run_on_glibc_2_28():
    """EL8.10 is the floor: a binary built on a newer host would not start there."""
    binaries = []
    for base in (ROOT / "vendor", ROOT / "src/longhaul/demo"):
        for path in base.rglob("*"):
            # target/ is local cargo output, never shipped (the sdist excludes it).
            if "target" in path.parts:
                continue
            if path.is_file() and path.open("rb").read(4) == b"\x7fELF":
                binaries.append(path)
    assert binaries, "no vendored binaries found"
    for binary in binaries:
        versions = _glibc_versions(binary)
        assert not versions or max(versions) <= (2, 28), (
            f"{binary} needs glibc {max(versions)}")


def test_pyqt6_is_capped_for_el8():
    """Qt 6.10 needs glibc 2.34; EL8.10 has 2.28, so the declared specifier caps it."""
    document = tomllib.loads(PYPROJECT.read_text())
    project = document["project"]
    specs = [*project["dependencies"],
             *project["optional-dependencies"].get("gui", []),
             *project["optional-dependencies"].get("all", []),
             *document.get("dependency-groups", {}).get("dev", [])]
    pyqt6 = [spec for spec in specs if spec.lower().startswith("pyqt6")]
    assert pyqt6
    for spec in pyqt6:
        assert "<6.10" in spec.replace(" ", ""), (
            f"{spec}: Qt 6.10+ needs glibc 2.34, above EL8.10's 2.28")


def test_locked_qt_wheels_are_manylinux_2_28():
    """Both PyQt6 packages must resolve to EL8-tagged wheels.

    Lowering only the PyQt6 minimum is not enough: PyQt6-Qt6 carries the Qt
    runtime, and its 6.10+ wheels are manylinux_2_34."""
    lock = tomllib.loads((ROOT / "uv.lock").read_text())
    packages = {pkg["name"]: pkg for pkg in lock["package"]}
    for name in ("pyqt6", "pyqt6-qt6"):
        wheels = [w["url"] for w in packages[name]["wheels"]
                  if "x86_64" in w["url"] and "linux" in w["url"]]
        assert wheels, f"{name} has no Linux x86-64 wheel"
        for url in wheels:
            assert "manylinux_2_28" in url or "manylinux2014" in url, (
                f"{name} wheel is not EL8-compatible: {url.rsplit('/', 1)[-1]}")
