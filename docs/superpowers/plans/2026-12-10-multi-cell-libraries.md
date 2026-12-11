# Multi-Cell Extracted Libraries Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Let `[spice.lpe]` name multi-cell extracted libraries (a DSPF or SPICE file holding many `.subckt` definitions) and give each deck a per-cell view split from them. The view holds the cell, the helper subcircuits it uses and the library's global cards.

**Architecture:** A new module, `src/longhaul/lpe_library.py`, parses a library once into a `CellLibrary`. That object writes a content-addressed per-cell view into the cache, and the view then follows exactly the path a prebuilt per-cell file takes today: `reduced_cell_netlist`, then `_wired_netlist`. Cells are looked up in this order: the prebuilt directories first, then the libraries, then GDS extraction. Library files and their includes enter `input_file_hashes`, so editing a library changes the technology revision. That clears the per-cell memo, and the edited cell gets a new view file.

**Tech Stack:** Python 3.14, dataclasses, pytest. No simulator is needed for the parser tests; one ngspice test runs end to end.

**Spec:** GitHub issue #9, quoted here in full:

> **Allow pre-extracted cell views from a multi-cell DSPF library.** The prebuilt cell path expects a separate SPICE file per selected cell. Some extracted libraries are delivered as a single DSPF with many subcircuit definitions and no per-cell views. Let the user configure a multi-cell extracted source (or provide a supported splitter) so Longhaul can select the required buffer and inverter subcircuits for a deck. Use a small synthetic DSPF fixture to verify port-order preservation, required helper subcircuits and includes, explicit errors for missing or ambiguous definitions, and cache invalidation when a source changes. Existing per-cell prebuilt files should continue to work. Do not require an actual foundry library or a simulator license for parser tests.

**Sequencing:** implement this after the Vth model-sections plan (`2026-12-10-vth-model-sections.md`, issue #11) has landed. Both edit `config.py`, `cache.py`, `tech.py`, `README.md` and `tests/golden/run_settings.json`.

## Global Constraints

- **Do not commit, branch or stash.** Leave every change uncommitted for the user's review. Do not revert, reformat or "clean up" files this plan does not name.
- Run all Python through uv (`uv run pytest`, `uv run ruff`). Indent with spaces only.
- The config key is `[spice.lpe] prebuilt_libraries`, a list of files resolved against the config's directory like every other asset. It is optional and defaults to `()`. Each listed file must exist (`check_configured_files`).
- Lookup order per cell: the `prebuilt` directories (unchanged), then `prebuilt_libraries`, then `gds`. A config without `prebuilt_libraries` behaves exactly as today. The existing per-cell prebuilt tests must pass untouched.
- Cell and subcircuit names match case-insensitively (SPICE semantics), as `read_subckts` already does.
- Parsing rules, for SPICE and DSPF text alike:
  - A line whose first non-blank character is `*` is a comment, which covers DSPF's `*|` directives.
  - A `+` line continues the previous logical line.
  - `;` and `$` start inline comments.
  - Directives are case-insensitive: `.subckt`, `.ends` (with or without a name), `.include`/`.inc`, `.lib <file> <section>`, `.param`, `.global`, `.model`, `.end`.
- A view holds:
  - one header comment;
  - the library's top-level `.include`/`.inc`, `.lib <file> <section>`, `.param`, `.global` and `.model` cards, in library order, with every file path made absolute against the library's directory;
  - the cell's `.subckt`, its header joined onto one line;
  - every helper `.subckt` that the cell instantiates directly or transitively, each once, in first-reference order.
- A helper is an `X` instance whose subcircuit name (the last token that does not contain `=`) is defined in the same library. Any other `X` target, such as PDK device subcircuits like `sg13_lv_nmos`, is left as it is: the model includes define those.
- Body lines are copied verbatim. Only the cell's header changes:
  - it is joined onto one line;
  - when its ports do not already lead with the catalog's `subckt_ports`, it is reordered with `lpe.reorder_subckt_ports`, exactly as Magic extraction does: catalog ports first, extra ports last.
- Every failure is a `ConfigError` that names the library path and the cell or helper. The cases:
  - a missing cell;
  - a cell or needed helper defined more than once (case-insensitively), listing the line numbers;
  - a cell defined in more than one library;
  - a top-level card the view cannot carry (`.option`, `.temp`, a `.lib <name>` section header, an analysis card);
  - a top-level element line;
  - a nested `.subckt`;
  - a `.subckt` without `.ends`.
- A duplicate definition of a subcircuit the view does not need is ignored, consistent with `test_duplicate_subckt_of_unselected_cell_is_ignored`.
- Views are written atomically (temporary file plus `os.replace`) to `cache_dir / "lpe_views" / f"{cell}-{sha256(view_text)[:16]}.spice"`.
- Cache misses are acceptable. `cache.TECH_REVISION_VERSION` goes from 4 to 5. `tests/golden/run_settings.json` is regenerated once, in Task 3, and its diff must be only the added `lpe_prebuilt_libraries` key. The golden decks must not change.
- Full suite: `QT_QPA_PLATFORM=offscreen uv run pytest -q`. Ruff must report no new findings in the files you touch.

## Review Focus

- `X` lines that instantiate PDK device subcircuits not defined in the library must pass through untouched, not raise "missing helper". Every real extraction has them. The test goes in Task 1.
- A relative `.include` in the library must still resolve once the view lives in the cache, and still be there after reduction. The tests go in Tasks 1 and 2.
- A `.SUBCKT` header continued over `+` lines, upper-case directives and `.ENDS <name>` must all parse. The DSPF `*|` lines and inline comments must not be mistaken for cards. The test goes in Task 1.
- Editing the library during a GUI session must re-split the view at the next run, not reuse the memoized one. The test goes in Task 2.
- A duplicate of an unselected cell must not block loading. A duplicate of a selected cell or of a needed helper must. The tests go in Task 1.

---

### Task 1: Parse a library and write per-cell views

**Files:**
- Create: `src/longhaul/lpe_library.py`
- Test: `tests/test_lpe_library.py` (new; pure text, no simulator)

**Interfaces:**
- Produces:
  - `class CellLibrary`, built only by `read_library(path: Path) -> CellLibrary`, which raises `ConfigError` for the structural errors: a top-level card it cannot carry, a top-level element line, a nested `.subckt`, a missing `.ends`.
  - `CellLibrary.path: Path`.
  - `CellLibrary.defines(name: str) -> bool`, case-insensitive. True even when `name` is defined more than once.
  - `CellLibrary.view(cell: str, ports: Sequence[str]) -> str`, the view text. It raises for a missing cell, an ambiguous cell, an ambiguous needed helper and a missing port (through `reorder_subckt_ports`).
  - `find_cell(libraries: Sequence[CellLibrary], cell: str) -> CellLibrary | None`. It raises when more than one library defines `cell`.
  - `write_view(library: CellLibrary, cell: str, ports: Sequence[str], cache_dir: Path) -> Path`, the content-addressed view file described in Global Constraints.

- [ ] **Step 1: Write the failing tests.** The module-level fixture text is written to `tmp_path / "lib.dspf"` by a `_lib(tmp_path, text=SMALL) -> CellLibrary` helper, which also creates `tmp_path / "inc" / "devices.inc"`.

```python
SMALL = """*|DSPF 1.0
*|DESIGN "cells"
.include "inc/devices.inc"
.param lh_scale = 1
.SUBCKT BUF_X1 Y A
+ VDD VSS
*|NET A 0.1PF
Xh1 A VSS lh_tie
Xd0 Y A VSS VSS nfet_pdk w=1u ; a PDK device subcircuit
R1 A Y 10
.ENDS BUF_X1
.subckt lh_tie a b
Xn a b lh_inner
.ends
.subckt lh_inner a b
C0 a b 1f
.ends
.SUBCKT INV_X1 Y A VDD VSS
R1 A Y 10
.ENDS
"""
PORTS = ("Y", "A", "VDD", "VSS")

def test_a_view_holds_the_cell_and_every_helper_it_uses(tmp_path):
    text = _lib(tmp_path).view("BUF_X1", PORTS)
    assert ".subckt BUF_X1 Y A VDD VSS" in text.splitlines()
    assert "Xh1 A VSS lh_tie" in text and ".subckt lh_tie a b" in text
    assert ".subckt lh_inner a b" in text and "INV_X1" not in text

def test_pdk_device_subckts_pass_through(tmp_path):
    assert "Xd0 Y A VSS VSS nfet_pdk w=1u" in _lib(tmp_path).view("BUF_X1", PORTS)

def test_global_cards_are_carried_with_absolute_paths(tmp_path):
    text = _lib(tmp_path).view("BUF_X1", PORTS)
    assert f'.include "{tmp_path / "inc" / "devices.inc"}"' in text
    assert ".param lh_scale = 1" in text and "*|DSPF" not in text

def test_lookup_is_case_insensitive(tmp_path):
    assert ".subckt BUF_X1" in _lib(tmp_path).view("buf_x1", PORTS)

def test_a_matching_port_order_is_kept(tmp_path):
    assert ".subckt BUF_X1 Y A VDD VSS" in _lib(tmp_path).view("BUF_X1", PORTS)

def test_another_catalog_order_reorders_only_the_header(tmp_path):
    text = _lib(tmp_path).view("BUF_X1", ("A", "Y", "VDD", "VSS"))
    assert ".subckt BUF_X1 A Y VDD VSS" in text and "R1 A Y 10" in text

def test_a_missing_port_is_refused(tmp_path):
    with pytest.raises(ConfigError, match=r"missing ports \['VNW'\]"):
        _lib(tmp_path).view("BUF_X1", (*PORTS, "VNW"))

def test_a_missing_cell_is_refused(tmp_path):
    with pytest.raises(ConfigError, match=r"NAND2_X1.*not defined in .*lib\.dspf"):
        _lib(tmp_path).view("NAND2_X1", PORTS)

def test_a_duplicated_cell_is_refused(tmp_path):
    text = SMALL + ".subckt buf_x1 Y A VDD VSS\n.ends\n"
    with pytest.raises(ConfigError, match=r"BUF_X1.*defined 2 times.*lines 5, 21"):
        _lib(tmp_path, text).view("BUF_X1", PORTS)

def test_a_duplicate_the_view_does_not_need_is_ignored(tmp_path):
    text = SMALL + ".SUBCKT INV_X1 Y A VDD VSS\n.ENDS\n"
    assert ".subckt BUF_X1" in _lib(tmp_path, text).view("BUF_X1", PORTS)

def test_a_duplicated_helper_is_refused(tmp_path):
    text = SMALL + ".subckt lh_inner a b\n.ends\n"
    with pytest.raises(ConfigError, match=r"lh_inner.*defined 2 times"):
        _lib(tmp_path, text).view("BUF_X1", PORTS)

def test_helper_cycles_are_followed_once(tmp_path):
    text = SMALL.replace("C0 a b 1f", "Xback a b lh_tie")
    assert _lib(tmp_path, text).view("BUF_X1", PORTS).count(".subckt lh_tie") == 1

@pytest.mark.parametrize("card", [".option scale=1e-6", ".temp 25", ".lib corners", ".tran 1p 1n"])
def test_an_unsupported_top_level_card_is_refused(tmp_path, card):
    with pytest.raises(ConfigError, match=rf"{re.escape(card.split()[0])}.*line 3"):
        read_library(_write(tmp_path, SMALL.replace('.include "inc/devices.inc"', card)))

def test_a_top_level_element_is_refused(tmp_path):
    with pytest.raises(ConfigError, match=r"line 3"):
        read_library(_write(tmp_path, SMALL.replace('.include "inc/devices.inc"', "R9 a b 1")))

def test_a_subckt_without_ends_is_refused(tmp_path):
    with pytest.raises(ConfigError, match=r"INV_X1.*\.ends"):
        read_library(_write(tmp_path, SMALL.rstrip().removesuffix(".ENDS") + "\n"))

def test_a_cell_in_two_libraries_is_refused(tmp_path):
    a, b = _lib(tmp_path / "a"), _lib(tmp_path / "b")
    with pytest.raises(ConfigError, match=r"BUF_X1.*more than one library"):
        find_cell([a, b], "BUF_X1")

def test_views_are_content_addressed(tmp_path):
    lib = _lib(tmp_path)
    first = write_view(lib, "BUF_X1", PORTS, tmp_path / "cache")
    assert write_view(lib, "BUF_X1", PORTS, tmp_path / "cache") == first
    assert first.read_text() == lib.view("BUF_X1", PORTS)
    assert first.parent == tmp_path / "cache" / "lpe_views" and first.name.startswith("BUF_X1-")
    changed = _lib(tmp_path, SMALL.replace("R1 A Y 10", "R1 A Y 20"))
    assert write_view(changed, "BUF_X1", PORTS, tmp_path / "cache") != first
```

  `_write(tmp_path, text) -> Path` writes `lib.dspf` and the include file without parsing them. Create `tmp_path` subdirectories as needed. The duplicate test's line numbers (5 and 21) are 1-based physical lines in the file. Adjust them only if you change `SMALL`.

- [ ] **Step 2: Run them to verify they fail.**
Run: `uv run pytest tests/test_lpe_library.py -v`
Expected: FAIL with `ModuleNotFoundError: longhaul.lpe_library`.

- [ ] **Step 3: Implement `lpe_library.py`.** Parse once into logical lines (continuations joined, inline comments stripped for parsing), keeping each one's first physical line number and its raw physical lines. Index the subcircuits by lower-case name as lists of definitions, each with its joined header tokens, its raw body lines and the lower-case names of its `X` targets. `view` does a breadth-first walk over the targets the library defines. The header comment is `* longhaul view of <cell> from <library path>`. Reuse `config.spice_include` and `config.spice_token` to write the absolute include and `.lib` paths. Carried top-level cards keep their original directive spelling. The cell's joined header is written as `.subckt <name as defined> <ports...>`, with a lower-case directive as `reorder_subckt_ports` writes it. Helper headers are joined the same way.

- [ ] **Step 4: Run them to verify they pass.**
Run: `uv run pytest tests/test_lpe_library.py -v`
Expected: all PASS.

---

### Task 2: Configure libraries and feed their views to decks

**Files:**
- Modify: `src/longhaul/config.py` (the `Config` field `lpe_prebuilt_libraries`; `load_config`)
- Modify: `src/longhaul/cache.py` (`configured_file_keys`, `input_file_hashes`)
- Modify: `src/longhaul/tech.py` (`Tech.cell_netlists`, the memo, `begin_run`/`for_run`, `_check_lpe`)
- Modify: `tests/helpers.py` (a new `demo_cell_library` and `config_with_libraries`)
- Test: `tests/test_config.py`, `tests/test_tech.py`, `tests/test_cache.py`

**Interfaces:**
- Consumes: `read_library`, `find_cell`, `write_view` and `CellLibrary.defines` (Task 1).
- Produces:
  - `Config.lpe_prebuilt_libraries: tuple[Path, ...]`, declared as the last field, `= ()`.
  - `helpers.demo_cell_library(tmp_path, include=False) -> Path`. It concatenates the ten demo LPE files (`src/longhaul/demo/ihp-sg13cmos5l/lpe/*.spice`) into one `cells.dspf` with a `*|DSPF 1.0` header, upper-case `.SUBCKT`, and `.ENDS <name>`. With `include=True`, it also writes `extra.inc` beside it (one `.param lh_extra = 1`) and adds a top-level `.include "extra.inc"`.
  - `helpers.config_with_libraries(tmp_path, libraries, prebuilt=(), algorithm=None) -> Path`. It writes a config copy with `[spice.lpe] prebuilt = [...]` and `prebuilt_libraries = [...]`, and with `spice.lpe.reduce.algorithm` replaced when `algorithm` is given.

- [ ] **Step 1: Write the failing tests.**

```python
# tests/test_config.py
def test_prebuilt_libraries_default_to_none():
    assert load_config(CONFIG).lpe_prebuilt_libraries == ()

def test_prebuilt_libraries_resolve_beside_the_config(tmp_path):
    lib = demo_cell_library(tmp_path)
    cfg = load_config(config_with_libraries(tmp_path, ["cells.dspf"]))  # relative
    assert cfg.lpe_prebuilt_libraries == (lib.resolve(),)

# tests/test_cache.py
def test_a_missing_prebuilt_library_names_its_config_key(tmp_path):
    cfg = load_config(config_with_libraries(tmp_path, [str(tmp_path / "absent.dspf")]))
    with pytest.raises(ConfigError, match=r"spice\.lpe\.prebuilt_libraries"):
        check_configured_files(cfg)

def test_input_file_hashes_cover_libraries_and_their_includes(tmp_path):
    lib = demo_cell_library(tmp_path, include=True)
    hashes = input_file_hashes(load_config(config_with_libraries(tmp_path, [str(lib)])))
    assert str(lib.resolve()) in hashes and str((tmp_path / "extra.inc").resolve()) in hashes

# tests/test_tech.py (load_tech with FakeWireRCBackend; ngspice is on PATH in CI)
def test_a_multi_cell_library_supplies_every_cell(tmp_path):
    path = config_with_libraries(tmp_path, [str(demo_cell_library(tmp_path))])
    tech = load_tech(path, cache_dir=tmp_path / "cache", wire_rc_backend=FakeWireRCBackend())
    cells = [tech.catalog.get("std", "buf", 4), tech.catalog.get("std", "inv", 2)]
    nets = tech.cell_netlists(cells)
    assert all(p.parent.name == "lpe_reduced" for p in nets.values())
    assert ".subckt sg13cmos5l_buf_4 X A VDD VSS" in nets["sg13cmos5l_buf_4"].read_text()

def test_a_library_include_survives_reduction(tmp_path):
    lib = demo_cell_library(tmp_path, include=True)
    tech = load_tech(config_with_libraries(tmp_path, [str(lib)]), cache_dir=tmp_path / "cache",
                     wire_rc_backend=FakeWireRCBackend())
    (net,) = tech.cell_netlists([tech.catalog.get("std", "buf", 4)]).values()
    assert str((tmp_path / "extra.inc").resolve()) in net.read_text()

def test_prebuilt_directories_come_before_libraries(tmp_path):
    lpe = CONFIG.parent / "ihp-sg13cmos5l" / "lpe"
    path = config_with_libraries(tmp_path, [str(demo_cell_library(tmp_path))],
                                 prebuilt=[str(lpe)], algorithm="none")
    tech = load_tech(path, cache_dir=tmp_path / "cache", wire_rc_backend=FakeWireRCBackend())
    (net,) = tech.cell_netlists([tech.catalog.get("std", "buf", 4)]).values()
    assert net == lpe / "sg13cmos5l_buf_4.spice"

def test_libraries_count_as_lpe_coverage(tmp_path):
    # prebuilt = [], no gds: loads with the library, refuses without it
    with pytest.raises(ConfigError, match="LPE source GDS not found"):
        load_tech(config_with_libraries(tmp_path, []), cache_dir=tmp_path / "c",
                  wire_rc_backend=FakeWireRCBackend())

def test_load_refuses_an_ambiguous_catalog_cell_at_startup(tmp_path):
    lib = demo_cell_library(tmp_path)
    lib.write_text(lib.read_text() + ".subckt SG13CMOS5L_BUF_4 X A VDD VSS\n.ends\n")
    with pytest.raises(ConfigError, match=r"sg13cmos5l_buf_4.*defined 2 times"):
        load_tech(config_with_libraries(tmp_path, [str(lib)]), cache_dir=tmp_path / "c",
                  wire_rc_backend=FakeWireRCBackend())

def test_an_edited_library_is_resplit_at_the_next_run(tmp_path):
    lib = demo_cell_library(tmp_path)
    tech = load_tech(config_with_libraries(tmp_path, [str(lib)], algorithm="none"),
                     cache_dir=tmp_path / "cache", wire_rc_backend=FakeWireRCBackend())
    buf = tech.catalog.get("std", "buf", 4)
    (before,) = tech.cell_netlists([buf]).values()
    lib.write_text(lib.read_text().replace("C21 a_111_82.t1 VSS 0.11856f",
                                           "C21 a_111_82.t1 VSS 0.2f", 1))
    run = tech.for_run()
    (after,) = run.cell_netlists([buf]).values()
    assert run.revision != tech.revision and after != before
    assert "0.2f" in after.read_text()
```

  The `C21 ...` line appears exactly once in the demo LPE files (in `sg13cmos5l_buf_4.spice`). `begin_run` re-hashes the files, and when the revision moves it re-runs `_metadata`, which includes `_check_lpe`.

- [ ] **Step 2: Run them to verify they fail.**
Run: `uv run pytest tests/test_config.py tests/test_cache.py tests/test_tech.py -k "librar" -v`
Expected: FAIL, because `Config` has no field `lpe_prebuilt_libraries`.

- [ ] **Step 3: Implement it.**
  - `load_config`: `lpe_prebuilt_libraries=_optional_paths(root, "spice.lpe.prebuilt_libraries", base)`.
  - `configured_file_keys`: add `(p, "spice.lpe.prebuilt_libraries")` for each library. `input_file_hashes`: add the libraries to the `file_closure` sources, which already follows their includes.
  - `Tech`: add `_libraries: list[CellLibrary] | None`, a lazily read memo. `for_run` copies it as it copies `_netlists`, and `begin_run` clears it together with `_netlists` when the revision changes.
  - `cell_netlists`: when a cell has no prebuilt-directory file, use `find_cell`. On a hit, `write_view(..., cell.subckt_ports, self.cache_dir)`, then `reduced_cell_netlist`, then `_wired_netlist`, as the prebuilt branch does. On a miss, fall through to GDS.
  - `_check_lpe`: a cell counts as covered when a prebuilt directory has it or a library `defines` it. For each catalog cell that only a library covers, call `find_cell(...).view(cell.name, cell.subckt_ports)` once and discard the text. Ambiguity, helper and port errors then surface at load.

- [ ] **Step 4: Run them to verify they pass**, together with the existing prebuilt and golden tests.
Run: `uv run pytest tests/test_config.py tests/test_cache.py tests/test_tech.py tests/test_catalog.py tests/test_golden_probe_inputs.py -v`
Expected: all PASS. `test_the_shipped_run_settings_are_unchanged` may now fail. Leave it for Task 3, but make sure it is the only failure.

---

### Task 3: Identity, an end-to-end run, docs

**Files:**
- Modify: `src/longhaul/cache.py` (`_config_settings`, `TECH_REVISION_VERSION`)
- Modify: `tests/golden/run_settings.json` (regenerated)
- Modify: `README.md` (`### One netlist source per cell`)
- Test: `tests/test_cache.py`, `tests/test_deck.py`

**Interfaces:**
- Consumes: everything from Task 2.

- [ ] **Step 1: Write the failing tests.**

```python
# tests/test_cache.py
def test_run_settings_record_the_prebuilt_libraries(pdk, fake_tech):
    assert _config_settings(fake_tech)["lpe_prebuilt_libraries"] == []

# tests/test_deck.py (it has the ctx fixture)
@pytest.mark.slow
def test_a_library_view_simulates_like_its_per_cell_file(ctx, tmp_path):
    # sg13cmos5l_buf_4 with its end load (buf_4), L=1000 um, supply_pin_ohms=10.0,
    # n=2, rise. One deck includes the demo's per-cell LPE files unreduced. The other
    # includes the views write_view(read_library(demo_cell_library(tmp_path)), name,
    # cell.subckt_ports, tmp_path / "cache"). Pass each set as ctx.deck(..., netlists=...)
    # and run both with ngspice.run_with_retry in separate work directories.
    assert lib_out.values["delay"] == pytest.approx(dir_out.values["delay"], rel=1e-6)
```

- [ ] **Step 2: Run them to verify they fail.**
Run: `uv run pytest tests/test_cache.py -k librar -v`
Expected: FAIL with `KeyError: 'lpe_prebuilt_libraries'`.

- [ ] **Step 3: Implement it.** Add `"lpe_prebuilt_libraries": [str(p) for p in cfg.lpe_prebuilt_libraries]` beside `lpe_prebuilt` in `_config_settings`. Set `TECH_REVISION_VERSION = 5`, and change its comment to name prebuilt libraries.

- [ ] **Step 4: Regenerate the golden run settings and check the diff.** Save a copy of `tests/golden/run_settings.json` to the scratch directory. Then run `UPDATE_GOLDEN=1 uv run pytest tests/test_golden_probe_inputs.py -k run_settings`, then `diff <copy> tests/golden/run_settings.json`.
Expected: the only change is the added `"lpe_prebuilt_libraries": []`. Then `uv run pytest tests/test_golden_probe_inputs.py`: all 5 PASS, with the deck files untouched.

- [ ] **Step 5: Document it in `### One netlist source per cell`.** Replace "The PDK ships no LPE netlists", which is stale now that `prebuilt` exists, with:
  - the lookup order (`prebuilt` directories, then `prebuilt_libraries`, then `gds`);
  - what a view holds, and that PDK device subcircuits pass through;
  - which top-level cards are carried and which are refused;
  - case-insensitive names;
  - the error cases;
  - that views are cached under `lpe_views/`, keyed by content, and re-split when a library or anything it includes changes;
  - a two-line `[spice.lpe]` example.

- [ ] **Step 6: Run the full suite and the slow test.**
Run: `QT_QPA_PLATFORM=offscreen uv run pytest -q`, then `uv run pytest -m slow tests/test_deck.py -k library_view -v`, then `uv run ruff check` on every touched file.
Expected: every test passes, and ruff reports no finding on an added line.

- [ ] **Step 7: Stop without committing.** Report the changed files, the test counts and the golden run-settings diff.

## Out of Scope

- Using a library as the catalog's port source. `spice.netlists` still supplies the catalog's cells and port order.
- Splitting a flat, design-level DSPF that has top-level instance sections. It is refused as top-level elements.
- Streaming very large libraries. A library is read whole, once per technology revision.
