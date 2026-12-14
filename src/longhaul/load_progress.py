"""Progress observer for a technology load.

`load_tech` reports named phases in load order and, for the Liberty read,
one event per file (weighted by on-disk size downstream). The base class
shows nothing; the CLI's rich bar and the GUI's loading panel subclass it.
A failing load raises as usual and `finished` is never called.
"""

from dataclasses import dataclass
from pathlib import Path


def human_size(n: int) -> str:
    """A byte count short: `981 B`, `340 kB`, `1.2 MB`, `4.5 GB`."""
    if n >= 1_000_000_000:
        return f"{n / 1e9:.1f} GB"
    if n >= 1_000_000:
        return f"{n / 1e6:.1f} MB"
    if n >= 1_000:
        return f"{n / 1e3:.0f} kB"
    return f"{n} B"


@dataclass(frozen=True)
class LibertyFile:
    """One matched Liberty file at load start."""

    path: Path
    size: int  # bytes on disk (compressed size for .gz)
    reused: bool  # served by the LibertyCache, not parsed


class LoadProgress:
    """No-op load observer; subclasses override what they show."""

    def phase(self, name: str) -> None:
        """A named phase begins (everything but Liberty is a spinner phase)."""

    def liberty_started(self, files: list[LibertyFile]) -> None:
        """The full matched Liberty set, before any file is parsed."""

    def liberty_file_started(self, path: Path) -> None:
        """One file's parse began (called from a parse thread)."""

    def liberty_file_progress(self, path: Path, done: int, total: int) -> None:
        """One file's parse advanced: `done` of `total` units (parse thread).

        `total` is fixed and `done` never decreases; the last call has
        `done == total`. A file that never reports still counts in full
        when it finishes.
        """

    def liberty_file_done(self, path: Path) -> None:
        """One file's parse ended, failed or not (called from a parse thread)."""

    def finished(self) -> None:
        """The load completed successfully, exactly once."""
