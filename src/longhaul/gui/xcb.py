"""Qt's X11 plugin needs libxcb-cursor.so.0, which RHEL 8 ships only in EPEL.

From Qt 6.5 the xcb platform plugin links libxcb-cursor.so.0. RHEL 8 has its
package, xcb-util-cursor, only in EPEL, and without it the GUI aborts at start
on a real X display. The package carries the EPEL 8 build of the library
(native/, MIT; see vendor/PINNED.md) and loads it before Qt does. The dynamic
loader matches a later request for a library against the soname of those
already loaded, so when Qt's plugin asks for libxcb-cursor.so.0 it gets this
copy: no wrapper script, rpath or LD_LIBRARY_PATH is involved.

The system's own copy wins whenever there is one. The bundle's own needs
(libxcb, libxcb-image, libxcb-render-util) are in the RHEL 8 base repos, and
Qt's xcb plugin needs them anyway.
"""

import ctypes
import sys
from pathlib import Path

SONAME = "libxcb-cursor.so.0"
BUNDLED = Path(__file__).with_name("native") / SONAME


def preload_xcb_cursor(loader=ctypes.CDLL, platform: str = sys.platform) -> str | None:
    """Load libxcb-cursor.so.0 before Qt needs it: the system's, else the bundled
    EL8 build. Returns "system" or "bundled", or None off Linux or when neither
    loads; Qt then names the missing library itself, as it would have anyway."""
    if not platform.startswith("linux"):
        return None
    for source, name in (("system", SONAME), ("bundled", str(BUNDLED))):
        try:
            loader(name, mode=ctypes.RTLD_GLOBAL)
        except OSError:
            continue
        return source
    return None
