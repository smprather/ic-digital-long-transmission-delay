"""The CLI's rich load bar, rendered on stderr by `RichLoadProgress`.

One transient line while the load runs: a byte-weighted bar with the phase
name, elapsed time and the Liberty files in flight during the read; a
spinner for the other phases. On finish the live line is replaced by one
kept summary line. Callers gate on `sys.stderr.isatty()` (see cli._load),
so piped output never changes.
"""

import threading
import time
from pathlib import Path

from rich.console import Console
from rich.progress import (
    BarColumn,
    Progress,
    SpinnerColumn,
    TextColumn,
    TimeElapsedColumn,
)

from longhaul.load_progress import LibertyFile, LoadProgress, human_size


class RichLoadProgress(LoadProgress):
    """A rich transient bar plus a kept summary line, on `console` (stderr)."""

    def __init__(self, console: Console) -> None:
        self._console = console
        self._lock = threading.Lock()
        self._progress: Progress | None = None
        self._task = None
        self._t0 = time.monotonic()
        self._liberty_t0: float | None = None
        self._liberty_s = 0.0
        self._files: dict[Path, LibertyFile] = {}
        self._in_flight: dict[Path, None] = {}
        # Each in-flight file's fraction of its bytes parsed so far; a file
        # that never reports contributes nothing until it finishes.
        self._partial: dict[Path, float] = {}
        self._done_bytes = 0
        self._done_files = 0
        self._reused = 0

    # -- phases ---------------------------------------------------------------

    def phase(self, name: str) -> None:
        with self._lock:
            self._ensure(name)
            if name == "Reading Liberty":
                self._liberty_t0 = time.monotonic()
            else:
                if self._liberty_t0 is not None:
                    self._liberty_s = time.monotonic() - self._liberty_t0
                    self._liberty_t0 = None
                assert self._progress is not None and self._task is not None
                self._progress.update(self._task, description=name, total=None,
                                      completed=0, stats="")

    # -- Liberty files --------------------------------------------------------

    def liberty_started(self, files: list[LibertyFile]) -> None:
        with self._lock:
            self._ensure("Reading Liberty")
            self._files = {f.path: f for f in files}
            self._in_flight = {}
            self._partial = {}
            self._reused = sum(1 for f in files if f.reused)
            self._done_files = self._reused
            self._done_bytes = sum(f.size for f in files if f.reused)
            assert self._progress is not None and self._task is not None
            self._progress.update(
                self._task, total=sum(f.size for f in files),
                completed=self._done_bytes, stats=self._stats())

    def liberty_file_started(self, path: Path) -> None:
        with self._lock:
            self._in_flight[path] = None
            self._refresh()

    def liberty_file_progress(self, path: Path, done: int, total: int) -> None:
        with self._lock:
            if total > 0:
                self._partial[path] = min(1.0, done / total)
            self._refresh()

    def liberty_file_done(self, path: Path) -> None:
        with self._lock:
            self._in_flight.pop(path, None)
            self._partial.pop(path, None)
            info = self._files.get(path)
            if info is not None:
                self._done_bytes += info.size
                self._done_files += 1
            self._refresh()

    def finished(self) -> None:
        with self._lock:
            if self._liberty_t0 is not None:
                self._liberty_s = time.monotonic() - self._liberty_t0
                self._liberty_t0 = None
            if self._progress is not None:
                self._progress.stop()
                self._progress = None
            total_s = time.monotonic() - self._t0
            total_bytes = sum(f.size for f in self._files.values())
            count = len(self._files)
            files = f"{count} file" if count == 1 else f"{count} files"
            summary = (f"loaded in {total_s:.1f} s: Liberty {files}, "
                       f"{human_size(total_bytes)} in {self._liberty_s:.1f} s")
            if self._reused:
                summary += f" ({self._reused} reused)"
            self._console.print(summary)

    # -- internals --------------------------------------------------------------

    def _ensure(self, description: str) -> None:
        if self._progress is not None:
            return
        self._progress = Progress(
            SpinnerColumn(),
            TextColumn("[progress.description]{task.description}"),
            BarColumn(),
            TextColumn("{task.fields[stats]}"),
            TimeElapsedColumn(),
            console=self._console,
            transient=True,
        )
        self._progress.start()
        self._task = self._progress.add_task(description, total=None, stats="")

    def _completed_bytes(self) -> int:
        partial = sum(self._files[path].size * fraction
                      for path, fraction in self._partial.items()
                      if path in self._files)
        return min(self._done_bytes + int(partial),
                   sum(f.size for f in self._files.values()))

    def _refresh(self) -> None:
        if self._progress is not None and self._task is not None:
            self._progress.update(self._task, completed=self._completed_bytes(),
                                  stats=self._stats())

    def _stats(self) -> str:
        total = sum(f.size for f in self._files.values())
        names = ", ".join(p.name for p in self._in_flight)
        stats = f"{self._done_files}/{len(self._files)} files · {human_size(self._done_bytes)}/{human_size(total)}"
        if names:
            stats += f" · {names}"
        return stats
