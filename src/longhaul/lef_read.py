"""Memoized LEF parses through lef_tools, once per file set per process."""

import functools
from collections.abc import Sequence
from pathlib import Path

import lef_tools


@functools.lru_cache(maxsize=64)
def _parse_lef_cached(
    key: tuple[tuple[Path, tuple[int, ...]], ...],
) -> lef_tools.LefLibrary:
    return lef_tools.parse_lef([path for path, _stamp in key])


class _ParseLefFiles:
    """Callable memo around `lef_tools.parse_lef`, keyed by path stamps."""

    def __call__(self, paths: Sequence[Path]) -> lef_tools.LefLibrary:
        from longhaul.cache import _stamp

        key = []
        for raw in paths:
            path = Path(raw).resolve()
            key.append((path, _stamp(path)))
        return _parse_lef_cached(tuple(key))

    def cache_clear(self) -> None:
        _parse_lef_cached.cache_clear()


parse_lef_files = _ParseLefFiles()


def lef_digests(paths: Sequence[Path]) -> dict[Path, str]:
    """Resolved path -> blake3 digest from the same memoized parse."""
    library = parse_lef_files(paths)
    return {Path(path).resolve(): library.digests[Path(path).resolve()]
            for path in paths}
