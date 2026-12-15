# Issue #24: Liberty loading memory (revised after open-eda-file-tools#45 landed)

Starts after the side-routes and step-control changes. One worker. TDD, `uv run`, spaces
only, do not commit. Liberty files are read only through the open-eda-file-tools API.
Upstream (smprather/open-eda-file-tools, PR #47, issue #45 closed 2026-12-15) now does
both parser-side jobs: `cell_regex` look-around is widened by the parser itself (it emits a
`UserWarning` naming both patterns; the result over-selects, and the caller re-filters
with exact `re`), and `parse_file(..., max_memory_bytes=N)` is a Linux process-RSS ceiling
that raises `MemoryError` instead of OOM-aborting.

## Task 0: sync the pin (reviewer, before the worker starts)

Move the git pin in `pyproject.toml` and the README to upstream main
(`a53ca488a374117623ee97d73f52b848d0fca139` or newer), `uv lock`, run the full suite.

## Task 1: look-around, now upstream

Drop the issue's `_strip_lookaround`. In `liberty.py`: keep `liberty_cell_pattern` as it
is. Today `_parse_files` catches `ValueError` and re-parses everything unfiltered; with
the new parser a look-around pattern no longer raises, so make sure the widened parse is
used and the `UserWarning` is logged once per load through the Longhaul logger (not
printed raw). The catalog's exact `cells.regex` match is already the final filter; add a
test that a negative look-ahead pattern selects exactly the cells the Python `re` selects
after the final filter, and that no unfiltered parse happens (fake parse_file recording
the pattern it received).

## Task 2: memory-bounded pool plus the hard ceiling

`liberty.py`, `_parse_files`:
- Pool size: the largest N estimated peaks fit in 80% of available memory, floor 1.
  Estimated peak per file: `3.6 * decompressed size`, where the decompressed size is the
  file size times 8 for `.gz` (upstream's measured 3.1-3.6x of decompressed input; the
  issue measured 4.9 GB for a 667 MB gzip). Available memory: `MemAvailable`, lowered by
  a cgroup v2 limit (`memory.max - memory.current`) when set. Unreadable: today's limit.
- Pass `max_memory_bytes = floor(available * 0.9)` to every parse (the whole process
  ceiling), so a wrong estimate ends as a clear `MemoryError`; catch it and raise a
  `ConfigError` naming the file, the ceiling, and the two remedies (`[liberty] workers`,
  `cells.regex` to select fewer cells).
- Config `[liberty] workers` (integer, 0 = automatic, default 0) pins the pool size; add
  it to `config_update.py`'s option list and the README.
- Log one line when memory lowers the pool.
- Tests fake sizes and available memory; no large files.

## Task 3: doctor

`longhaul doctor` reports the Liberty pool size, the largest file's estimated peak and
available memory, and warns when one file alone exceeds the ceiling.
