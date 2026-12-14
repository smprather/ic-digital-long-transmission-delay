# Self-contained Site Wire-RC Backends (#23) Implementation Plan

**Goal:** A site `WireRCBackend` (`rc.backend = "module:callable"`) lives entirely in
its own module. It gets its own config table, declares its own input files, refreshes
its own identity, describes itself, finds LEF cut sizes, and survives auxiliary
routing layers in the tech LEF, all with no patches to longhaul's core.

**Issue:** smprather/ic-digital-long-transmission-delay#23. Read it first.

**Rules:**
- TDD, and `uv run` for everything.
- Spaces only, and no new ty or ruff findings against the base commit.
- Commit on the worktree branch as you go.
- Every collateral read goes through open-eda-file-tools (`lef_tools` here), once per
  file. Backend data files are not collateral: hash them raw (`sha256:`), as
  `cache._raw_digest` does.
- The probe key and technology revision may change (bump `TECH_REVISION_VERSION` /
  `PROBE_KEY_VERSION` if what they cover changes). Golden decks must not change.

## Decisions (mine; implement exactly)

1. **`[rc.options]`.**
   - Add `Config.rc_options: Mapping[str, Any]`, parsed from an optional TOML table
     `[rc.options]`. Accept any TOML values, store them read-only (for example a
     `MappingProxyType` of a deep copy), and default to an empty mapping.
   - Add `Config.config_dir -> Path` (the config file's directory) and
     `Config.resolve_path(value: str | Path) -> Path`, which resolves relative paths
     against `config_dir`.
   - Classify `rc_options` in `tests/test_probe_key_coverage.py` like `rc_backend`:
     the options change wire values.
   - Record `rc_options` in `cache._config_settings`, so it reaches the technology
     revision and `run_settings`. It must be JSON-serialisable there: convert
     tables and lists recursively.
   - An `[rc]` table holding only `options`, with no `backend`, still means Magic.
2. **Backend input files and refresh.** Add two methods to `WireRCBackend` in
   `wire_rc.py`, both with defaults:
   ```python
   def input_files(self) -> Sequence[tuple[Path, str]]:
       """(path, config_key) pairs to check, hash and track; default ()."""
   def refresh(self, cancel: CancelToken | None = None) -> None:
       """Re-identify external tools and drop stale caches at begin_run; default no-op."""
   ```
   - `MagicWireRCBackend` implements both: its files are `rc.magic_tech` and
     `rc.magicrc`, and `refresh` does what `Tech._begin_run` does for Magic today.
   - `Tech._begin_run` then calls `self.wire_rc_backend.refresh(cancel)` for any
     backend. Delete the Magic special case there, except what LPE/GDS extraction
     needs for itself.
   - `configured_file_keys`, `check_configured_files`, `input_file_hashes`,
     `technology_revision` and `longhaul doctor` include the active backend's
     `input_files()`, deduplicated by resolved path, with the first role winning.
     Where these functions take only `cfg`, give them an optional `wire_rc_backend`
     argument and pass it from every caller that has the Tech. Don't build a
     backend just to ask.
   - A missing declared file is a `ConfigError` naming its config key, as for the
     Magic files today.
3. **Check the defaults against the real backend.** In `load_tech`, run
   `_check_defaults` after the wire-RC backend is constructed, and pass the backend to
   `validate_route`. Tests:
   - a default route whose non-adjacent planes only the backend's
     `below_layer_choices` / `above_layer_choices` allow now loads;
   - a default `below_layer = "FOX"` that the backend does not offer raises
     `ConfigError` at load.
4. **Summary and provenance.**
   - Add `WireRCBackend.summary(self, cfg: Config) -> str | None`, defaulting to None.
   - `longhaul check` prints `Wire RC: <name> — <summary>` when the summary is not
     None, otherwise `Wire RC: <name>`. `doctor` prints the same line.
   - `_config_settings` gains `"rc_backend": cfg.rc_backend`. The identity is
     already in `technology_revision`; also add it to `run_settings` as
     `wire_rc_backend_identity`, for provenance.
   - Give Magic a summary: its style and magicrc path.
5. **LEF cut sizes.** Add
   `LayerStack.cut_size(cut: str) -> tuple[float, float] | None` in `techlef.py`:
   - from the cut layer's `lef_layer.cut_classes`, the class with the smallest
     `width_um * length_um`, as `(width_um, length_um)`;
   - otherwise a square `(width_um, width_um)` from the cut layer's `width_um`;
   - otherwise None.
   Read it from the already-parsed `lef_tools` layer; never re-parse. Test it with a
   small tech LEF fixture that has `LEF58_CUTCLASS`, and with one that has only `WIDTH`.
6. **`[lef] ignore_layers`.**
   - Add an optional list of layer names: `Config.lef_ignore_layers: tuple[str, ...]`.
   - `read_tech_lef` drops those layers before it builds the routing/cut order.
   - A name that is not in the LEF is a `ConfigError`.
   - Ignoring a layer that the default route or a configured choice uses is a
     `ConfigError` naming both.
   - The existing `expected one cut layer between X and Y` error gains the hint:
     `; if Y is not a signal layer, list it under [lef] ignore_layers`.
   - No automatic filtering by LEF58_TYPE: guessing could drop a real layer.

## Tests to add

One test per decision at least, plus an end-to-end test:
`test_a_site_backend_needs_no_core_patch`.
- Write a backend module under `tests/` (the existing site-backend fixtures show the
  pattern). It reads a data file named in `[rc.options]` (a relative path), declares
  it through `input_files()`, and returns RC from it.
- Load the tech:
  - the data file's digest is in `tech.file_hashes`;
  - `check_configured_files` fails when the file is missing;
  - touching its contents changes `technology_revision`;
  - `longhaul check` prints its summary.

## Docs

README: in the site-backend contract section, document:
- `[rc.options]` and `resolve_path`;
- the three new optional methods;
- `[lef] ignore_layers`;
- `LayerStack.cut_size`.

## Verify and report

- Full suite and slow tests green in the worktree.
- `longhaul check` on the demo config prints the Magic line.
- A demo solve gives the same numbers as on main; there will be one round of cache
  misses.
- Report to `/tmp/claude-1000/s/493897740780/scratchpad/muse/rc-seams-report.md`, then
  reply `worker2: rc seams done`.
- If blocked, write `rc-seams-question.md` there and stop.
