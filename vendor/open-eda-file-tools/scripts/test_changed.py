"""Run the suites owned by the files changed since a Git base revision."""

from __future__ import annotations

import subprocess
import sys
from fnmatch import fnmatchcase
from pathlib import Path

CORE = "open-eda-file-tools-core"

# Source patterns, pytest filename patterns, Rust library filters, integration targets.
SUITES = {
    "lef": (
        ("lef_tools/*", "core/src/lef/*", "src/lef/*"),
        ("test_cell_lef.py", "test_lef_cli.py"),
        ("lef::",),
        ("issue16_lef", "issue18_lef", "issue19_lef"),
    ),
    "pex": (
        ("pex_tools/*", "core/src/pex.rs", "src/pex.rs"),
        ("test_pex.py",),
        (),
        ("pex_api",),
    ),
    "spice": (
        ("spice_tools/*", "core/src/spice.rs", "src/spice.rs", "crates/spice-netlist-syntax/*"),
        ("test_spice.py",),
        (),
        ("spice_api",),
    ),
    "spicefmt": (
        ("spice-netlist-ls/*",),
        (),
        (),
        (),
    ),
    "def": (
        ("def_tools/*", "core/src/def.rs", "core/src/def/*", "src/def.rs", "core/src/connectivity.rs"),
        ("test_def_*.py", "test_*instances.py", "test_net_shapes_routes.py", "test_real_world_def.py"),
        ("def::",),
        ("issue16_def", "issue18_floorplan", "issue18_pdn", "issue18_vias", "issue19_pins",
         "issue19_routes", "issue19_vias", "lef_def_conformance", "reference_pdn"),
    ),
    "sdc": (("sdc_tools/*", "core/src/sdc*", "src/sdc.rs"), ("test_sdc.py",), ("sdc::",), ("issue16_sdc",)),
    "waveform": (
        ("waveform_tools/*", "core/src/nutmeg.rs", "src/nutmeg.rs"),
        ("test_waveform*.py",),
        ("nutmeg::",),
        (),
    ),
    "timing": (("timing_data/*",), ("test_timing_data.py",), (), ()),
    "viewer": (("viewer/*", "logic2svg/*"), ("test_liberty_viewer*.py", "test_symbol_render.py"), (), ()),
    "otd": (("src/otd.rs", "core/src/publication.rs"), ("test_generated_design.py",), ("publication::",), ()),
    "input": (("core/src/input.rs",), (), ("input::",), ()),
    "threads": (("core/src/threads.rs", "src/threads.rs"), ("test_io_config.py",), ("threads::",), ()),
}

LIBERTY_SOURCE = (
    "liberty_tools/*", "liberty_format/*", "core/src/liberty*", "src/lib.rs",
    "src/liberty_*.rs", "src/table_interpolation.rs", "core/src/input.rs", "core/src/threads.rs",
    "core/Cargo.toml", "vendor/cargo/blake3/*",
)


def matches(path: str, patterns: tuple[str, ...]) -> bool:
    return any(fnmatchcase(path, pattern) for pattern in patterns)


def run(*command: str) -> None:
    print(f"+ {' '.join(command)}", flush=True)
    subprocess.run(command, check=True)


def run_spicefmt() -> None:
    command = ("cargo", "test", "--offline", "--locked")
    print(f"+ (cd spice-netlist-ls && {' '.join(command)})", flush=True)
    subprocess.run(command, cwd="spice-netlist-ls", check=True)


def main(base: str) -> None:
    changed = subprocess.check_output(
        ["git", "diff", "--name-only", "--no-renames", "-z", base, "HEAD"],
        text=True,
    ).split("\0")
    # This binding stub is shared by all formats. Type checking covers its
    # signatures, and affected parser paths select their own runtime suites.
    liberty = any(
        path != "liberty_tools/_native.pyi" and matches(path, LIBERTY_SOURCE)
        for path in changed
    )
    pytest_paths = {path for path in changed if matches(path, ("tests/test_*.py",)) and Path(path).is_file()}
    rust_tests = {
        Path(path).stem for path in changed
        if matches(path, ("core/tests/*.rs",)) and Path(path).is_file()
        and (not liberty or not matches(path, ("*liberty*", "*/core_api.rs", "*/stream_opener.rs")))
    }
    unit_filters = set()
    cargo = ("cargo", "test", "--offline", "--locked")
    spicefmt_needed = False
    for name, (sources, python, unit, integration) in SUITES.items():
        if not any(matches(path, sources) for path in changed):
            continue
        for pattern in python:
            pytest_paths.update(str(path) for path in Path("tests").glob(pattern))
        unit_filters.update(unit)
        rust_tests.update(integration)
        if name == "spicefmt":
            spicefmt_needed = True
        if name == "spice" and any(path.startswith("crates/spice-netlist-syntax/") for path in changed):
            run(*cargo, "-p", "spice-netlist-syntax")
            spicefmt_needed = True
    if spicefmt_needed:
        run_spicefmt()

    if liberty:
        # Liberty parser benchmarks run locally. Scoped CI exercises the
        # other affected formats, including their changed test files.
        non_liberty = tuple(pattern for _, python, _, _ in SUITES.values() for pattern in python)
        pytest_paths = {path for path in pytest_paths if matches(Path(path).name, non_liberty)}
    for module in sorted(unit_filters):
        run(*cargo, "-p", CORE, "--lib", module)
    if rust_tests:
        run(*cargo, "-p", CORE, *(arg for test in sorted(rust_tests) for arg in ("--test", test)))
    if pytest_paths:
        run(sys.executable, "-m", "pytest", "-q", *sorted(pytest_paths))


if __name__ == "__main__":
    main(sys.argv[1])
