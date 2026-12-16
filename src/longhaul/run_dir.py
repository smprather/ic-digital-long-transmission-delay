"""The launch-directory umbrella and per-run directories.

Everything longhaul writes for a study lives under one umbrella directory:
an explicit ``--root``, else ``$LONGHAUL_ROOT``, else ``<launch dir>/longhaul``
(the directory the process was launched from, captured once at import). Each
invocation gets its own run directory below ``<umbrella>/runs/<run-id>/`` so
concurrent studies never share a cache, log or temporary tree. Nothing here
consults ``XDG_CACHE_HOME``, ``TMPDIR`` or ``~/.cache``.
"""

import contextvars
import os
import threading
from collections.abc import Generator, Mapping, MutableMapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

LAUNCH_DIR: Path = Path.cwd().resolve()


def resolve_umbrella(root: Path | str | None = None, *,
                     launch_dir: Path | None = None,
                     environ: Mapping[str, str] = os.environ) -> Path:
    """The umbrella directory: explicit root, else $LONGHAUL_ROOT, else
    ``<launch dir>/longhaul``. A relative root resolves against the launch
    directory, never the process's current directory."""
    launch = LAUNCH_DIR if launch_dir is None else Path(launch_dir).expanduser()
    chosen = root if root else environ.get("LONGHAUL_ROOT")
    if not chosen:
        return (launch / "longhaul").resolve()
    path = Path(chosen).expanduser()
    return (path if path.is_absolute() else launch / path).resolve()


@dataclass(frozen=True)
class RunPaths:
    """One run's directories: ``<root>/runs/<run_id>/...``."""

    root: Path
    run_id: str
    run_dir: Path | None = None

    def __post_init__(self) -> None:
        root = Path(self.root)
        object.__setattr__(self, "root", root)
        if self.run_dir is None:
            object.__setattr__(self, "run_dir", root / "runs" / self.run_id)
        else:
            object.__setattr__(self, "run_dir", Path(self.run_dir))

    @property
    def _base_dir(self) -> Path:
        assert self.run_dir is not None
        return self.run_dir

    @property
    def cache_dir(self) -> Path:
        return self._base_dir / "cache"

    @property
    def logs_dir(self) -> Path:
        return self._base_dir / "logs"

    @property
    def tmp_dir(self) -> Path:
        return self._base_dir / "tmp"

    @property
    def assets_dir(self) -> Path:
        return self._base_dir / "assets"

    @property
    def farm_dir(self) -> Path:
        return self._base_dir / "farm"

    @property
    def sweeps_dir(self) -> Path:
        return self._base_dir / "sweeps"

    @property
    def optimizations_dir(self) -> Path:
        return self._base_dir / "optimizations"

    @property
    def mpl_config_dir(self) -> Path:
        return self.tmp_dir / "matplotlib"

    def configure_matplotlib_env(
            self, environ: MutableMapping[str, str] = os.environ) -> Path:
        """Point MPLCONFIGDIR inside this run, unless it already is inside
        the run directory or the umbrella. Returns the effective directory."""
        self.mpl_config_dir.mkdir(parents=True, exist_ok=True)
        existing = environ.get("MPLCONFIGDIR")
        if existing:
            resolved = Path(existing).expanduser().resolve()
            if resolved.is_relative_to(self._base_dir.resolve()) \
                    or resolved.is_relative_to(Path(self.root).resolve()):
                return Path(existing)
        environ["MPLCONFIGDIR"] = str(self.mpl_config_dir)
        return self.mpl_config_dir


def _run_id(now: datetime) -> str:
    return f"{now:%Y%m%d-%H%M%S}-{os.getpid()}"


def create_run_paths(root: Path | str | None = None, *,
                     launch_dir: Path | None = None,
                     environ: Mapping[str, str] = os.environ,
                     now: datetime | None = None,
                     activate: bool = True) -> RunPaths:
    """Create a fresh run directory (atomically, so concurrent launches in
    the same second never collide) and, by default, pin it as active."""
    umbrella = resolve_umbrella(root, launch_dir=launch_dir, environ=environ)
    base = _run_id(datetime.now(UTC) if now is None else now)
    attempt = 0
    while True:
        run_id = base if attempt == 0 else f"{base}-{attempt}"
        run_dir = umbrella / "runs" / run_id
        paths = RunPaths(root=umbrella, run_id=run_id, run_dir=run_dir)
        try:
            run_dir.mkdir(parents=True, exist_ok=False)
        except FileExistsError:
            attempt += 1
            continue
        break
    if activate:
        set_run_paths(paths)
    return paths


def open_run_paths(run_dir: Path | str, *, activate: bool = True) -> RunPaths:
    """Open an existing run directory (e.g. for `gui --resume`) without creating a new one."""
    resolved = Path(run_dir).expanduser().resolve()
    root = (resolved.parent.parent if resolved.parent.name == "runs"
            else resolved.parent)
    paths = RunPaths(root=root, run_id=resolved.name, run_dir=resolved)
    if activate:
        set_run_paths(paths)
    return paths


_lock = threading.Lock()
_pinned: RunPaths | None = None
_auto: RunPaths | None = None
# A context-local pin, checked before the process-wide `_pinned`:
# `pinned_run_paths` sets this instead of mutating `_pinned`, so concurrent
# worker threads (and contexts propagated through `copy_context().run`
# pools) each see exactly their own run and can never clear or leak
# another thread's pin on exit.
_context_pinned: contextvars.ContextVar[RunPaths | None] = contextvars.ContextVar(
    "longhaul_run_paths", default=None)


def set_run_paths(paths: RunPaths | None) -> RunPaths | None:
    """Pin `paths` as the active run (or clear the pin with None).
    Returns the previously pinned paths, if any. The lazily created auto
    run is never returned: restoring it would promote it to a permanent pin
    and break `current_run_paths()`'s umbrella-change reset."""
    global _pinned
    with _lock:
        previous = _pinned
        _pinned = paths
        return previous


@contextmanager
def pinned_run_paths(paths: RunPaths | None) -> Generator[None]:
    """Pin `paths` as the active run for the block, in this context only.

    The pin lives in a `contextvars.ContextVar`, never in the process-wide
    `_pinned` (which `set_run_paths` owns for CLI/GUI setup): concurrent
    worker threads each see their own run, one thread's exit cannot clear
    another's pin, and nothing leaks after the block. With None the ambient
    state is left untouched, so callers holding an explicit run can simply
    wrap their work in this."""
    if paths is None:
        yield
        return
    token = _context_pinned.set(paths)
    try:
        yield
    finally:
        _context_pinned.reset(token)


def reset_run_paths() -> None:
    """Clear both the pinned and the lazily created run state."""
    global _pinned, _auto
    with _lock:
        _pinned = None
        _auto = None
    _context_pinned.set(None)


def current_run_paths() -> RunPaths:
    """The active run paths: the pinned ones if set, else one auto-created
    for the current umbrella. If the umbrella moved (e.g. LONGHAUL_ROOT was
    set after the first call), the auto-created run is replaced."""
    global _auto
    context_pinned = _context_pinned.get()
    if context_pinned is not None:
        return context_pinned
    with _lock:
        if _pinned is not None:
            return _pinned
        umbrella = resolve_umbrella()
        if _auto is None or _auto.root != umbrella:
            _auto = RunPaths(root=umbrella,
                             run_id=_run_id(datetime.now(UTC)))
        return _auto
