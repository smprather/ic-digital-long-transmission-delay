"""Packaging and import boundaries: the CLI must not drag in Qt or plotting."""

import importlib.util
import os
import shutil
import subprocess
import sys
import tarfile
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


def test_numpy_is_a_core_dependency_for_batch_search():
    project = tomllib.loads(PYPROJECT.read_text())["project"]
    assert any(dep.lower().startswith("numpy") for dep in project["dependencies"])
    assert not any(dep.lower().startswith("numpy")
                   for dep in project["optional-dependencies"].get("gui", []))


def test_the_source_archive_carries_the_configs_and_reducer():
    build = tomllib.loads(PYPROJECT.read_text())["tool"]["hatch"]["build"]
    listed = " ".join(build["targets"]["sdist"]["include"])
    for needed in ("/configs", "/vendor", "/src", "/README.md", "/scripts",
                   "/hatch_build.py"):
        assert needed in listed, f"the sdist must include {needed}"
    excluded = " ".join(build["targets"]["sdist"]["exclude"])
    assert "vendor/spice-subckt-rc-reduce/target" in excluded
    assert "/vendor/open-eda-file-tools" in excluded, (
        "the sdist installs file-tools from vendor/wheels, not its 160 MB source")


def test_vendored_file_tools_source_matches_the_pin_and_wheels():
    """The subtree, the exact pin and the wheelhouse must name one release."""
    source = ROOT / "vendor/open-eda-file-tools"
    version = tomllib.loads((source / "pyproject.toml").read_text())["project"]["version"]
    dependencies = tomllib.loads(PYPROJECT.read_text())["project"]["dependencies"]
    assert f"open-eda-file-tools=={version}" in dependencies, (
        f"vendor/open-eda-file-tools is {version}; repin pyproject.toml to it")
    wheels = sorted(path.name for path in (ROOT / "vendor/wheels").glob(
        "open_eda_file_tools-*.whl"))
    assert wheels == [
        f"open_eda_file_tools-{version}-{tag}-{tag}-manylinux_2_28_x86_64.whl"
        for tag in ("cp314", "cp315")], wheels
    assert f"`v{version}`" in (ROOT / "vendor/PINNED.md").read_text()


def test_no_git_pins_and_vendored_wheels_cover_supported_pythons():
    """Airgapped/offline builds require version-pinned deps plus vendor/wheels."""
    import re

    parsed = tomllib.loads(PYPROJECT.read_text())
    all_specs = [
        *parsed["project"]["dependencies"],
        *(spec for group in parsed["project"].get("optional-dependencies", {}).values()
          for spec in group),
        *(spec for group in parsed.get("dependency-groups", {}).values()
          for spec in group),
    ]
    for spec in all_specs:
        assert "git+" not in spec and "://" not in spec, (
            f"direct/git URL breaks offline wheelhouse builds: {spec!r}"
        )

    sources = parsed["tool"].get("uv", {}).get("sources", {})
    for pkg, src in sources.items():
        assert "git" not in src and "url" not in src and "path" not in src, (
            f"non-registry uv source for {pkg!r} breaks offline builds: {src!r}"
        )

    find_links = parsed.get("tool", {}).get("uv", {}).get("find-links", [])
    assert "vendor/wheels" in find_links, (
        "pyproject.toml [tool.uv] must set find-links = ['vendor/wheels']"
    )

    eda_dep = next(d for d in parsed["project"]["dependencies"]
                   if d.startswith("open-eda-file-tools"))
    eda_match = re.fullmatch(r"open-eda-file-tools==([^\s;]+)", eda_dep)
    assert eda_match, f"open-eda-file-tools must be exact-pinned, got {eda_dep!r}"
    eda_ver = eda_match.group(1)

    lsf_dep = next(d for d in parsed["dependency-groups"]["dev"]
                   if d.startswith("lsf-emulator"))
    lsf_match = re.fullmatch(r"lsf-emulator==([^\s;]+)", lsf_dep)
    assert lsf_match, f"lsf-emulator must be exact-pinned, got {lsf_dep!r}"
    lsf_ver = lsf_match.group(1)

    wheelhouse = ROOT / "vendor/wheels"
    assert wheelhouse.is_dir(), "vendor/wheels wheelhouse directory missing"
    for py_tag in ("cp314", "cp315"):
        whl = wheelhouse / f"open_eda_file_tools-{eda_ver}-{py_tag}-{py_tag}-manylinux_2_28_x86_64.whl"
        assert whl.is_file(), f"missing vendored EL8 wheel: {whl.name}"
    lsf_whl = wheelhouse / f"lsf_emulator-{lsf_ver}-py3-none-any.whl"
    assert lsf_whl.is_file(), f"missing vendored wheel: {lsf_whl.name}"


def test_vendored_wheels_native_extensions_run_on_glibc_2_28(tmp_path):
    """Any compiled extension inside vendor/wheels must satisfy the EL8.10 floor."""
    wheelhouse = ROOT / "vendor/wheels"
    checked = 0
    for whl in sorted(wheelhouse.glob("*.whl")):
        with zipfile.ZipFile(whl) as archive:
            for member in archive.namelist():
                if not member.endswith(".so"):
                    continue
                extracted = tmp_path / f"{whl.stem}_{Path(member).name}"
                extracted.write_bytes(archive.read(member))
                versions = _glibc_versions(extracted)
                assert not versions or max(versions) <= (2, 28), (
                    f"{whl.name}:{member} needs glibc {max(versions)}"
                )
                checked += 1
    assert checked >= 2, "expected native .so extensions in vendored cp314/cp315 wheels"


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
        assert "longhaul/skills/longhaul-debugging/SKILL.md" in names
        assert any(name.endswith("demo/bin/spice-subckt-rc-reduce") for name in names)
        assert any(name.endswith(".osdi") for name in names)
        # RHEL 8 has libxcb-cursor only in EPEL; the GUI carries its own.
        assert "longhaul/gui/native/libxcb-cursor.so.0" in names
        assert "longhaul/gui/native/COPYING.xcb-util-cursor" in names
        assert not any(name.startswith("vendor/wheels/") for name in names)


def test_the_built_sdist_carries_the_vendored_wheelhouse(tmp_path):
    """The source archive must ship vendor/wheels so offline builds work from sdist."""
    import tarfile

    uv = shutil.which("uv")
    if uv is None:
        pytest.skip("uv is not installed")
    dist = tmp_path / "dist"
    dist.mkdir()
    result = subprocess.run(
        [uv, "build", "--sdist", "--out-dir", str(dist), str(ROOT)],
        capture_output=True, text=True, timeout=300, check=False)
    assert result.returncode == 0, result.stdout + result.stderr
    (sdist,) = dist.glob("longhaul-*.tar.gz")
    with tarfile.open(sdist, "r:gz") as archive:
        names = archive.getnames()
    for py_tag in ("cp314", "cp315"):
        assert any(
            n.endswith(f"vendor/wheels/open_eda_file_tools-2026.12.19-{py_tag}-{py_tag}-manylinux_2_28_x86_64.whl")
            for n in names
        ), f"missing {py_tag} open-eda-file-tools wheel in sdist"
    assert any(n.endswith("vendor/wheels/lsf_emulator-0.4.0-py3-none-any.whl") for n in names)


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
    prebuilt = copy / "src/longhaul/demo/bin/spice-subckt-rc-reduce"
    if prebuilt_works:
        _write_reducer_stub(prebuilt, 0)
    else:
        prebuilt.parent.mkdir(parents=True)
        prebuilt.write_text("#!/bin/sh\nexit 1\n")
        prebuilt.chmod(0o755)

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
        ' > "$dir/target/release/rc-reduce"\n'
        'chmod +x "$dir/target/release/rc-reduce"\n')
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
    fallback = copy / "vendor/spice-subckt-rc-reduce/target/release/rc-reduce"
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
    prebuilt = copy / "src/longhaul/demo/bin/spice-subckt-rc-reduce"
    assert f"LONGHAUL_REDUCER={prebuilt.resolve()}" in result.stdout
    assert not (tmp_path / "cargo-called").exists()


def test_smoke_names_packaged_files_that_are_not_committed(tmp_path):
    """uv builds the working tree: a local edit must not reach a release unseen."""
    copy, _ = _smoke_copy(tmp_path, prebuilt_works=True)
    (copy / "configs").mkdir()
    for name in ("edited.toml", "clean.toml", "unpackaged.toml"):
        (copy / "configs" / name).write_text("value = 1\n")
    git = ["git", "-C", str(copy), "-c", "user.name=test",
           "-c", "user.email=test@example.invalid"]
    for args in (["init", "-q"], ["add", "-A"], ["commit", "-q", "-m", "base"]):
        subprocess.run([*git, *args], check=True, capture_output=True)
    for name in ("edited.toml", "unpackaged.toml"):
        (copy / "configs" / name).write_text("value = 2\n")

    sdist = tmp_path / "longhaul-1.tar.gz"
    with tarfile.open(sdist, "w:gz") as archive:
        for name in ("edited.toml", "clean.toml"):
            archive.add(copy / "configs" / name, f"longhaul-1/configs/{name}")
    result = subprocess.run(
        ["bash", str(copy / "scripts/smoke_install.sh")], cwd=copy,
        capture_output=True, text=True, timeout=120, check=False,
        env={**os.environ, "LONGHAUL_SMOKE_SDIST_CHECK": str(sdist),
             "SMOKE_DIR": str(tmp_path / "smoke")})

    assert result.returncode == 0, result.stdout + result.stderr
    assert "WARNING" in result.stderr and "configs/edited.toml" in result.stderr
    assert "clean.toml" not in result.stderr
    assert "unpackaged.toml" not in result.stderr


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


def test_bundled_debugging_skill_ships_in_the_package():
    skill = ROOT / "src/longhaul/skills/longhaul-debugging/SKILL.md"
    assert skill.is_file()
    head = skill.read_text()[:600]
    assert "name: longhaul-debugging" in head and "description:" in head
