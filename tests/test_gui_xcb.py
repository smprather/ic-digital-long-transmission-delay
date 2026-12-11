"""The bundled libxcb-cursor: Qt's X11 plugin needs it, and RHEL 8 has it only in EPEL."""

import ctypes
import hashlib
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from longhaul.gui import xcb

ROOT = Path(__file__).parents[1]
SONAME = "libxcb-cursor.so.0"
# xcb-util-cursor-0.1.3-9.el8.x86_64 from EPEL 8; see vendor/PINNED.md.
PINNED_SHA256 = "283f9e71cf0f8ed788a939384dca9333dbe455e8d87956b6529e6a1205cb9bca"


class _Loader:
    """Stands in for ctypes.CDLL: records each request, fails the listed names."""

    def __init__(self, failing=()):
        self.failing, self.calls = set(failing), []

    def __call__(self, name, mode=0):
        self.calls.append((name, mode))
        if name in self.failing:
            raise OSError(f"{name}: cannot open shared object file")
        return object()


def test_the_system_library_wins_when_there_is_one():
    loader = _Loader()
    assert xcb.preload_xcb_cursor(loader, "linux") == "system"
    assert loader.calls == [(SONAME, ctypes.RTLD_GLOBAL)]


def test_the_bundled_library_stands_in_when_the_system_has_none():
    loader = _Loader(failing={SONAME})
    assert xcb.preload_xcb_cursor(loader, "linux") == "bundled"
    assert loader.calls == [(SONAME, ctypes.RTLD_GLOBAL),
                            (str(xcb.BUNDLED), ctypes.RTLD_GLOBAL)]


def test_neither_loading_leaves_qt_to_report_it():
    loader = _Loader(failing={SONAME, str(xcb.BUNDLED)})
    assert xcb.preload_xcb_cursor(loader, "linux") is None


def test_other_platforms_load_nothing():
    loader = _Loader()
    assert xcb.preload_xcb_cursor(loader, "darwin") is None
    assert loader.calls == []


def test_the_bundled_library_is_the_pinned_el8_build():
    assert xcb.BUNDLED.name == SONAME
    assert hashlib.sha256(xcb.BUNDLED.read_bytes()).hexdigest() == PINNED_SHA256
    assert PINNED_SHA256 in (ROOT / "vendor/PINNED.md").read_text()
    licence = xcb.BUNDLED.with_name("COPYING.xcb-util-cursor").read_text()
    assert "Permission is hereby granted" in licence


def _run(code: str) -> str:
    result = subprocess.run([sys.executable, "-c", textwrap.dedent(code)],
                            check=False, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout.strip()


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="ELF loader")
def test_a_loaded_bundle_answers_qts_request_by_soname():
    """Qt's xcb plugin asks the loader for libxcb-cursor.so.0 by soname. Once the
    bundled copy is loaded from its path, that request must resolve to it, with no
    LD_LIBRARY_PATH: RTLD_NOLOAD succeeds only for a library already loaded."""
    out = _run(f"""
        import ctypes, os
        try:
            ctypes.CDLL({str(xcb.BUNDLED)!r}, mode=ctypes.RTLD_GLOBAL)
        except OSError as error:
            raise SystemExit(print("skip:", error))
        ctypes.CDLL({SONAME!r}, mode=os.RTLD_NOLOAD)
        maps = open("/proc/self/maps").read()
        print(sorted({{line.split()[-1] for line in maps.splitlines()
                      if "libxcb-cursor" in line}}))
        """)
    if out.startswith("skip:"):
        pytest.skip(f"this host lacks the bundle's xcb dependencies ({out})")
    assert out == repr([str(xcb.BUNDLED)])


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="ELF loader")
def test_importing_the_gui_loads_the_library_before_qt_can_need_it():
    out = _run("""
        import sys
        import longhaul.gui
        maps = open("/proc/self/maps").read()
        print("libxcb-cursor" in maps, "PyQt6" in sys.modules)
        """)
    # Loaded, and without importing Qt: the CLI's import boundary still holds.
    assert out in ("True False", "False False")
    if out == "False False":
        pytest.skip("neither the system nor the bundled library loads on this host")
