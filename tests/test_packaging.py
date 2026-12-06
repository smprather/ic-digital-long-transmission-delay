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
