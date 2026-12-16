"""Packaging and import boundaries: the CLI must not drag in Qt or plotting."""

import importlib.util
import os
import shutil
import subprocess
import sys
import tomllib
import zipfile
from pathlib import Path

import pytest
from conftest import CONFIG

ROOT = Path(__file__).parents[1]
PYPROJECT = ROOT / "pyproject.toml"
HEAVY = ("PyQt6", "matplotlib", "plotly", "pyqtgraph")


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
    assert any("pyqtgraph" in dep.lower() for dep in extras["gui"])
    assert any("matplotlib" in dep.lower() for dep in extras["plots"])
    assert any("plotly" in dep.lower() for dep in extras["plots"])


def test_the_source_archive_carries_the_configs_and_reducer():
    build = tomllib.loads(PYPROJECT.read_text())["tool"]["hatch"]["build"]
    listed = " ".join(build["targets"]["sdist"]["include"])
    for needed in ("/configs", "/vendor", "/src", "/README.md", "/scripts",
                   "/hatch_build.py"):
        assert needed in listed, f"the sdist must include {needed}"
    excluded = " ".join(build["targets"]["sdist"]["exclude"])
    assert "vendor/spice-subckt-rc-reduce/target" in excluded


def test_open_eda_dependency_is_pinned_to_an_exact_git_commit():
    """A bare name resolves nowhere (unpublished) and a path source needs a sibling."""
    import re

    parsed = tomllib.loads(PYPROJECT.read_text())
    dep = next(d for d in parsed["project"]["dependencies"]
               if d.startswith("open-eda-file-tools"))
    match = re.fullmatch(
        r"open-eda-file-tools @ "
        r"git\+https://github\.com/smprather/open-eda-file-tools@([0-9a-f]{40})",
        dep)
    assert match, f"dependency must pin an exact git commit, got {dep!r}"
    sources = parsed["tool"].get("uv", {}).get("sources", {})
    assert "path" not in sources.get("open-eda-file-tools", {}), (
        "the sibling-checkout path source must go; the commit is the pin")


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
    for base in (ROOT / "vendor", ROOT / "src/longhaul/demo", ROOT / "src/longhaul/gui"):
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


def _hatch_build():
    path = ROOT / "hatch_build.py"
    spec = importlib.util.spec_from_file_location("longhaul_hatch_build", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_wheel_tag_matches_the_native_payload():
    hook = _hatch_build()
    assert hook.wheel_tag("Linux", "x86_64") == "py3-none-linux_x86_64"
    assert hook.wheel_tag("Linux", "amd64") == "py3-none-linux_x86_64"
    # The same x86-64 Linux payload may not be relabelled for another host.
    for system, machine in (("Darwin", "arm64"), ("Linux", "aarch64")):
        with pytest.raises(RuntimeError, match="x86-64 Linux"):
            hook.wheel_tag(system, machine)


def test_the_built_wheel_carries_its_platform_tag_and_theme(tmp_path):
    uv = shutil.which("uv")
    if uv is None:
        pytest.skip("uv is not installed")
    dist = tmp_path / "dist"
    dist.mkdir()
    result = subprocess.run(
        [uv, "build", "--wheel", "--out-dir", str(dist), str(ROOT)],
        capture_output=True, text=True, timeout=300)
    assert result.returncode == 0, result.stdout + result.stderr
    (wheel,) = dist.glob("longhaul-*.whl")
    assert wheel.name.endswith("-py3-none-linux_x86_64.whl"), wheel.name
    with zipfile.ZipFile(wheel) as archive:
        names = set(archive.namelist())
        (wheel_meta,) = [name for name in names if name.endswith(".dist-info/WHEEL")]
        metadata = archive.read(wheel_meta).decode()
        assert "Tag: py3-none-linux_x86_64" in metadata
        assert "Root-Is-Purelib: false" in metadata
        assert "longhaul/gui/theme.py" in names
        assert "longhaul/gui/report_assets/report.css" in names
        assert "longhaul/gui/report_assets/netlist_viewer.js" in names
        assert any(name.endswith("demo/bin/spice-subckt-rc-reduce") for name in names)
        assert any(name.endswith(".osdi") for name in names)
        # RHEL 8 has libxcb-cursor only in EPEL; the GUI carries its own.
        assert "longhaul/gui/native/libxcb-cursor.so.0" in names
        assert "longhaul/gui/native/COPYING.xcb-util-cursor" in names


def _write_reducer_stub(path: Path, exit_code: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n"
                    'if [ "$1" = "-h" ]; then echo usage; exit 0; fi\n'
                    f"exit {exit_code}\n")
    path.chmod(0o755)


def _smoke_copy(tmp_path: Path, prebuilt_works: bool) -> tuple[Path, Path]:
    """A disposable tree with the smoke script, a reducer stub and fake cargo."""
    copy = tmp_path / "copy"
    (copy / "scripts").mkdir(parents=True)
    shutil.copy2(ROOT / "scripts/smoke_install.sh", copy / "scripts/smoke_install.sh")
    module = copy / "vendor/spice-subckt-rc-reduce"
    module.mkdir(parents=True)
    (module / "Cargo.toml").write_text("[package]\nname = 'probe'\n")
    if prebuilt_works:
        _write_reducer_stub(module / "bin/spice-subckt-rc-reduce", 0)
    else:
        (module / "bin").mkdir()
        (module / "bin/spice-subckt-rc-reduce").write_text("#!/bin/sh\nexit 1\n")
        (module / "bin/spice-subckt-rc-reduce").chmod(0o755)

    fakebin = tmp_path / "fakebin"
    fakebin.mkdir()
    cargo = fakebin / "cargo"
    cargo.write_text(
        "#!/bin/sh\n"
        f'printf called > "{tmp_path}/cargo-called"\n'
        'manifest=""\n'
        'prev=""\n'
        'for arg in "$@"; do\n'
        '  if [ "$prev" = "--manifest-path" ]; then manifest="$arg"; fi\n'
        '  prev="$arg"\n'
        'done\n'
        'dir=$(dirname "$manifest")\n'
        'mkdir -p "$dir/target/release"\n'
        'printf "#!/bin/sh\\nif [ \\"$1\\" = \\"-h\\" ]; then echo usage; exit 0; fi\\n"'
        ' > "$dir/target/release/spice-subckt-rc-reduce"\n'
        'chmod +x "$dir/target/release/spice-subckt-rc-reduce"\n')
    cargo.chmod(0o755)
    return copy, fakebin


def test_smoke_reducer_fallback_is_runnable_and_exported(tmp_path):
    copy, fakebin = _smoke_copy(tmp_path, prebuilt_works=False)
    result = subprocess.run(
        ["bash", str(copy / "scripts/smoke_install.sh")], cwd=copy,
        capture_output=True, text=True, timeout=120,
        env={**os.environ, "PATH": f"{fakebin}{os.pathsep}{os.environ['PATH']}",
             "LONGHAUL_SMOKE_REDUCER_CHECK": "1"})
    assert result.returncode == 0, result.stdout + result.stderr
    fallback = copy / "vendor/spice-subckt-rc-reduce/target/release/spice-subckt-rc-reduce"
    assert f"LONGHAUL_REDUCER={fallback.resolve()}" in result.stdout
    assert (tmp_path / "cargo-called").is_file()
    assert subprocess.run([str(fallback), "-h"], capture_output=True).returncode == 0


def test_smoke_prebuilt_reducer_stays_fast(tmp_path):
    copy, fakebin = _smoke_copy(tmp_path, prebuilt_works=True)
    result = subprocess.run(
        ["bash", str(copy / "scripts/smoke_install.sh")], cwd=copy,
        capture_output=True, text=True, timeout=120,
        env={**os.environ, "PATH": f"{fakebin}{os.pathsep}{os.environ['PATH']}",
             "LONGHAUL_SMOKE_REDUCER_CHECK": "1"})
    assert result.returncode == 0, result.stdout + result.stderr
    prebuilt = copy / "vendor/spice-subckt-rc-reduce/bin/spice-subckt-rc-reduce"
    assert f"LONGHAUL_REDUCER={prebuilt.resolve()}" in result.stdout
    assert not (tmp_path / "cargo-called").exists()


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
