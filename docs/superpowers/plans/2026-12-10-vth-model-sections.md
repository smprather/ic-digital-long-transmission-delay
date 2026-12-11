# Model Sections by Corner and Vth Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Let each `[[spice.models]]` entry name the corner(s) and Vth flavor(s) it applies to, and build every deck's ordered `.lib` lines from the run's corner and the Vths of the cells that deck actually instantiates.

**Architecture:** `ModelLib` gains optional `corners` and `vths` (empty means "applies to all"). A pure function, `config.resolve_models(models, corner, vths)`, returns the ordered, de-duplicated `(path, section)` includes for one deck, or raises an actionable `ConfigError` for a missing mapping. `build_deck` calls it with the Vths of the route cell and the end cell. `tech._metadata` calls it for every catalog Vth at load, so a missing mapping fails at startup and never in the middle of a sweep. The Spectre backend (#8) will reuse the same function.

**Tech Stack:** Python 3.14, dataclasses, `tomllib`, pytest, ngspice (one end-to-end test).

**Spec:** GitHub issue #11, quoted here in full:

> **Resolve ordered device-model sections by corner and cell Vth.** Model includes are global to the deck and templated only by corner. Multiple entries can already name the same file, but that does not select the right ordered sections for each Vth. Some model files separate corner parameters from device definitions and require both sections, with case-sensitive names. Allow ordered model includes keyed by corner and Vth, preserving exact section spelling and a way to express common includes. Build each deck from the Vth of the cells it actually instantiates, including the receiver or restorer, and avoid duplicate includes without changing their required order. Keep one PVT per run. Include resolved model identities in the cache key and test two Vth flavors with synthetic model sections, including missing mappings and the existing corner-only case.

**Sequencing:** implement this after the rail-pins plan (`2026-12-10-rail-pins.md`, issue #10) has landed. Both edit `config.py`, `deck.py`, `README.md` and the tests beside them.

## Global Constraints

- **Do not commit, branch or stash.** Leave every change uncommitted for the user's review. Do not revert, reformat or "clean up" files this plan does not name. The tree holds other uncommitted work.
- Run all Python through uv (`uv run pytest`, `uv run ruff`). Indent with spaces only.
- The config syntax for one entry: `path` and `section` as today, plus an optional `corner` and an optional `vth`. Each is a string or a non-empty list of strings. An entry without `corner` applies at every corner, and one without `vth` applies to every Vth (a common include). An entry with any other key is refused.
- Section names are written exactly as configured. The only substitution is today's `{corner}` template, which keeps producing the corner in lower case (`mos_{corner}` → `mos_ss`) so that existing configs are unchanged.
- Corner and Vth matching is exact and case-sensitive. The corner is `pvt.corner`, the `[liberty.corner_names]` value such as `SS`. A Vth is the catalog's Vth string.
- Include order is config order. When two chosen entries resolve to the same `(path, section)`, the first occurrence stays and later ones are dropped.
- One PVT per run: nothing here loops over corners.
- Every new error is a `ConfigError` that names `spice.models`, the run corner and, for a Vth gap, the Vth.
- A corner-only config such as the shipped demo produces byte-identical decks: the golden deck files in `tests/golden/` must pass without regenerating. The run settings gain the new keys (Task 3). Regenerate only `tests/golden/run_settings.json`, and only in Task 3.
- Full suite: `QT_QPA_PLATFORM=offscreen uv run pytest -q`. Ruff must report no new findings in the files you touch.

## Review Focus

- A misspelled entry key (`vt = "lvt"`, `corners = [...]`) must not be silently ignored: that would turn a Vth-specific section into a common one. Refuse unknown keys. The test goes in Task 1.
- A Vth-keyed config with one catalog Vth unmapped must fail at load, not at the first probe of that Vth hours into a sweep. The test goes in Task 2.
- `corner = "ss"` when the run corner is `SS` must fail with a message showing both spellings, not silently include nothing. The test goes in Task 1.
- A deck whose restorer has another Vth must get both flavors' sections, with any shared section exactly once at its first position. The tests go in Tasks 1 and 2.
- LSF staging must copy every resolved model file and keep each section name's exact spelling. The test goes in Task 3.

---

### Task 1: Parse keyed entries and resolve them

**Files:**
- Modify: `src/longhaul/config.py` (`ModelLib`, a new `ModelInclude`, a new `resolve_models`, the `spice.models` loop in `load_config`)
- Test: `tests/test_config.py`, plus a new `tests/test_model_sections.py`

**Interfaces:**
- Produces:
  - `ModelLib(path: Path, section: str, corners: tuple[str, ...] = (), vths: tuple[str, ...] = ())`.
  - `@dataclass(frozen=True) class ModelInclude: path: Path; section: str`, holding the section already resolved.
  - `resolve_models(models: Sequence[ModelLib], corner: str, vths: Iterable[str]) -> tuple[ModelInclude, ...]`.

- [ ] **Step 1: Write the failing resolution tests** in `tests/test_model_sections.py`. These are pure: the files need not exist.

```python
A, B = Path("/m/corner.lib"), Path("/m/devices.lib")
FLAVORS = (ModelLib(A, "Corner_SS", corners=("SS",)), ModelLib(A, "Corner_TT", corners=("TT",)),
           ModelLib(B, "LVT_Devices", vths=("lvt",)), ModelLib(B, "SVT_Devices", vths=("svt",)))

def test_a_corner_only_entry_resolves_as_before():
    assert resolve_models((ModelLib(A, "mos_{corner}"),), "SS", ["std"]) == (
        ModelInclude(A, "mos_ss"),)

def test_each_vth_gets_its_corner_and_device_sections_in_order():
    assert resolve_models(FLAVORS, "SS", ["lvt"]) == (
        ModelInclude(A, "Corner_SS"), ModelInclude(B, "LVT_Devices"))
    assert resolve_models(FLAVORS, "SS", ["svt"]) == (
        ModelInclude(A, "Corner_SS"), ModelInclude(B, "SVT_Devices"))

def test_two_vths_follow_config_order_not_vth_order():
    assert resolve_models(FLAVORS, "SS", ["svt", "lvt"]) == (
        ModelInclude(A, "Corner_SS"), ModelInclude(B, "LVT_Devices"),
        ModelInclude(B, "SVT_Devices"))

def test_a_shared_section_is_included_once_at_its_first_place():
    models = (ModelLib(A, "Corner_SS", vths=("lvt",)), ModelLib(B, "LVT", vths=("lvt",)),
              ModelLib(A, "Corner_SS", vths=("svt",)), ModelLib(B, "SVT", vths=("svt",)))
    assert resolve_models(models, "SS", ["lvt", "svt"]) == (
        ModelInclude(A, "Corner_SS"), ModelInclude(B, "LVT"), ModelInclude(B, "SVT"))

def test_section_spelling_is_kept_exactly():
    assert resolve_models((ModelLib(A, "TT_Lib"),), "SS", ["std"]) == (
        ModelInclude(A, "TT_Lib"),)

def test_a_vth_without_a_mapping_is_refused():
    with pytest.raises(ConfigError, match=r"spice\.models.*Vth hvt.*corner SS"):
        resolve_models(FLAVORS, "SS", ["hvt"])

def test_a_corner_without_a_mapping_is_refused():
    with pytest.raises(ConfigError, match=r"spice\.models.*corner FF"):
        resolve_models(FLAVORS, "FF", ["lvt"])

def test_corner_matching_is_case_sensitive():
    with pytest.raises(ConfigError, match=r"corner SS.*'ss'"):
        resolve_models((ModelLib(A, "c", corners=("ss",)),), "SS", ["std"])
```

- [ ] **Step 2: Write the failing parse tests** in `tests/test_config.py`. `load_config` resolves paths but never opens model files, so `/m/a.lib` is fine here. A local helper `_with_models(tmp_path, entries: str) -> Path` replaces the demo's single `[[spice.models]]` block in `helpers._demo_text()` (regex `^\[\[spice\.models\]\]\npath = .*\nsection = .*\n`) with the given TOML text and writes the copy.

```python
def test_a_model_entry_without_keys_applies_everywhere():
    (m,) = load_config(CONFIG).models
    assert (m.corners, m.vths) == ((), ())

def test_model_entries_take_a_corner_and_vth_string_or_list(tmp_path):
    cfg = load_config(_with_models(tmp_path,
        '[[spice.models]]\npath = "/m/a.lib"\nsection = "Corner_SS"\ncorner = "SS"\n'
        '[[spice.models]]\npath = "/m/b.lib"\nsection = "Dev"\nvth = ["lvt", "svt"]\n'))
    assert [(m.section, m.corners, m.vths) for m in cfg.models] == [
        ("Corner_SS", ("SS",), ()), ("Dev", (), ("lvt", "svt"))]

def test_an_empty_model_key_list_is_refused(tmp_path):
    with pytest.raises(ConfigError, match=r"spice\.models\[0\]\.vth"):
        load_config(_with_models(tmp_path,
            '[[spice.models]]\npath = "/m/a.lib"\nsection = "x"\nvth = []\n'))

def test_an_unknown_model_entry_key_is_refused(tmp_path):
    with pytest.raises(ConfigError, match=r"spice\.models\[0\].*vt.*corner, path, section, vth"):
        load_config(_with_models(tmp_path,
            '[[spice.models]]\npath = "/m/a.lib"\nsection = "x"\nvt = "lvt"\n'))
```

- [ ] **Step 3: Run them to verify they fail.**
Run: `uv run pytest tests/test_model_sections.py tests/test_config.py -k "model" -v`
Expected: FAIL, with `ImportError` for `ModelInclude`/`resolve_models` and `TypeError` for the new `ModelLib` keywords.

- [ ] **Step 4: Implement it.**
  - **Parsing:** each `[[spice.models]]` entry accepts exactly `path`, `section`, `corner` and `vth`. List the allowed keys sorted in the error.
  - **`corner`/`vth`:** each is a string (giving a 1-tuple) or a non-empty list of strings.
  - **`resolve_models`, the corner filter:** keep entries with no `corners`, or with `corner` in `corners`. If any entry has `corners` and none of those includes the run corner, raise: `no [[spice.models]] entry for corner SS; entries name corners ['ss']`.
  - **`resolve_models`, the Vth filter:** if any entry anywhere has `vths`, every requested Vth must appear in the `vths` of an entry that passed the corner filter. Otherwise raise: `no [[spice.models]] entry for Vth hvt at corner SS; add one with vth = "hvt"`.
  - **`resolve_models`, the selection:** choose the corner-filtered entries that have no `vths` or share a Vth with the request. Resolve each section with `section.format(corner=corner.lower())`, then de-duplicate in order (`dict.fromkeys` over `ModelInclude`).

- [ ] **Step 5: Run them to verify they pass.**
Run: `uv run pytest tests/test_model_sections.py tests/test_config.py -v`
Expected: all PASS.

---

### Task 2: Decks include their cells' sections; load checks every Vth

**Files:**
- Modify: `src/longhaul/deck.py` (the `Deck` dataclass; the `.lib` loop in `build_deck`)
- Modify: `src/longhaul/tech.py` (`_metadata` gains `_check_models`)
- Modify: `tests/helpers.py` (new `two_vth_catalog`)
- Test: `tests/test_deck.py`, `tests/test_tech.py`

**Interfaces:**
- Consumes: `resolve_models`, `ModelLib` and `ModelInclude` (Task 1).
- Produces:
  - `Deck.models: tuple[ModelInclude, ...] = ()`, the resolved includes in deck order.
  - `tech._check_models(cfg: Config, pvt: Pvt, catalog: Catalog) -> None`.
  - `helpers.two_vth_catalog(catalog: Catalog) -> Catalog`, holding the catalog's cells plus a copy of each with `vth="lvt"` (via `dataclasses.replace`), keyed `("lvt", family, drive)`.

- [ ] **Step 1: Write the failing tests.** The synthetic models in `tests/test_deck.py` are `FLAVORS`-shaped entries in a `two_vth_models(tmp_path)` helper. They point at a real file written under `tmp_path` that holds four sections (`Corner_SS`, `Corner_TT`, `STD_Devices`, `LVT_Devices`). Each device section is a nested `.lib <the demo's cornerMOSlv.lib, absolute and unquoted> mos_ss` closed by `.endl`; each corner section is a `.param` line closed by `.endl`. Entries: `Corner_SS` (corner SS), `Corner_TT` (corner TT), `STD_Devices` (vth std), `LVT_Devices` (vth lvt). Build decks with `cfg = replace(pdk.cfg, models=two_vth_models(tmp_path))` and `cat = two_vth_catalog(pdk.catalog)`. Build the wire from the same catalog, `wire_model(pdk.cfg, pdk.pvt, cat, pdk.stack, pdk.rules, route, cap_fn=fake_cap)`: `wire_model` looks the route's cells up by Vth, so `pdk.model_args` (the std-only catalog) would raise for `lvt`.

```python
def _libs(deck):
    return [line for line in deck.text.splitlines() if line.startswith(".lib ")]

def test_a_deck_includes_the_sections_of_its_cells_vth(pdk, tmp_path):
    # route(pdk, vth="lvt"), default end load (lvt too), n=2, rise
    assert [line.split()[-1] for line in _libs(deck)] == ["Corner_SS", "LVT_Devices"]
    assert [m.section for m in deck.models] == ["Corner_SS", "LVT_Devices"]

def test_a_restorer_of_another_vth_brings_its_sections(pdk, tmp_path):
    # route vth "lvt", end=EndSpec("restorer", cat.get("std", "inv", 2), 3)
    assert [line.split()[-1] for line in _libs(deck)] == [
        "Corner_SS", "STD_Devices", "LVT_Devices"]

def test_corner_only_models_keep_todays_lib_line(ctx):
    (line,) = _libs(ctx.deck(ctx.route(), 2))
    assert line.endswith(" mos_ss")

def test_a_two_section_vth_library_runs_in_ngspice(pdk, ctx, tmp_path):
    # the lvt deck above, L=1000 um, run with ngspice.run_with_retry as
    # test_a_deck_with_spaced_asset_paths_runs does; same devices as the std deck
    assert out.values["delay"] == pytest.approx(std_out.values["delay"], rel=1e-4)
```

  In `tests/test_tech.py`:

```python
def test_load_refuses_a_catalog_vth_without_model_sections(pdk, tmp_path):
    path = Path("/m/x.lib")  # _check_models reads no file
    models = (ModelLib(path, "Corner_SS", corners=("SS",)),
              ModelLib(path, "STD_Devices", vths=("std",)))
    with pytest.raises(ConfigError, match=r"Vth lvt at corner SS"):
        _check_models(replace(pdk.cfg, models=models), pdk.pvt, two_vth_catalog(pdk.catalog))

def test_load_accepts_a_fully_mapped_two_vth_catalog(pdk, tmp_path):
    _check_models(replace(pdk.cfg, models=two_vth_models(tmp_path)), pdk.pvt,
                  two_vth_catalog(pdk.catalog))  # no error
```

  (`two_vth_models` lives in `tests/helpers.py` so that both test files can use it.)

- [ ] **Step 2: Run them to verify they fail.**
Run: `uv run pytest tests/test_deck.py tests/test_tech.py -k "vth or section or models" -v`
Expected: FAIL. The deck includes all four sections, and `_check_models` does not exist.

- [ ] **Step 3: Implement it.**
  - In `build_deck`, replace the `for lib in cfg.models` loop with `resolve_models(cfg.models, pvt.corner, [c.vth for c in cells])`, where `cells` is the existing route-cell-plus-end-cell list. Write each line as `.lib {spice_token(m.path)} {m.section}`, which is exactly today's format, and pass the tuple to `Deck(models=...)`.
  - `_check_models` calls `resolve_models` once per `catalog.vths()` entry. `_metadata` calls it after `_check_lpe`.

- [ ] **Step 4: Run them to verify they pass**, together with the golden decks.
Run: `uv run pytest tests/test_deck.py tests/test_tech.py tests/test_golden_probe_inputs.py -k "not run_settings" -v`
Expected: all PASS. The golden decks are unchanged and must not be regenerated.

---

### Task 3: Cache identity, LSF staging, docs

**Files:**
- Modify: `src/longhaul/cache.py` (`_config_settings["models"]`)
- Modify: `tests/golden/run_settings.json` (regenerated, see Step 4)
- Modify: `src/longhaul/demo/demo.toml` (the comment above `[[spice.models]]`; no key changes)
- Modify: `README.md` (new `### Device model sections` subsection after `### The deck`)
- Test: `tests/test_cache.py`, `tests/test_lsf.py`

**Interfaces:**
- Consumes: `ModelLib.corners`, `ModelLib.vths` and `Deck.models` (Tasks 1 and 2).

- [ ] **Step 1: Write the failing tests.**

```python
# tests/test_cache.py
def test_run_settings_record_model_corners_and_vths(pdk, fake_tech):
    (entry,) = _config_settings(fake_tech)["models"]
    assert entry["corners"] == [] and entry["vths"] == []

def test_probe_key_follows_the_resolved_model_sections(pdk, fake_tech, tmp_path):
    route = helpers.route(pdk)
    before = probe_key(fake_tech, route, 3)
    (m,) = fake_tech.cfg.models
    fake_tech.cfg = replace(fake_tech.cfg, models=(replace(m, section="MOS_{corner}"),))
    assert probe_key(fake_tech, route, 3) != before  # exact spelling reaches the key

# tests/test_lsf.py
def test_stage_inputs_stages_every_model_section_file(tmp_path):
    # two model files under tmp_path; deck text with
    #   .lib <corner.lib> Corner_SS
    #   .lib <devices.lib> LVT_Devices
    staged = stage_inputs(text, tmp_path / "staging")
    # both files copied under staging; each line points into staging and still ends
    # with its exact section name
```

  `fake_tech` is a `SimpleNamespace`, so reassigning `cfg` is enough. If the fixture is shared at module scope, build a local copy instead.

- [ ] **Step 2: Run them to verify they fail.**
Run: `uv run pytest tests/test_cache.py tests/test_lsf.py -k "model" -v`
Expected: `test_run_settings_record_model_corners_and_vths` FAILS with `KeyError: 'corners'`. The other two may already pass, because deck text and staging already carry the lines. Keep them as pins either way.

- [ ] **Step 3: Implement it.** `_config_settings["models"]` entries become `{"path", "section", "corners": list(m.corners), "vths": list(m.vths)}`. The probe key needs nothing else: it hashes the deck text, which holds every resolved `.lib` line, and `file_hashes` covers every model file's content. State that in a one-line comment beside the key.

- [ ] **Step 4: Regenerate the golden run settings and check the diff.**
Run: `UPDATE_GOLDEN=1 uv run pytest tests/test_golden_probe_inputs.py -k run_settings`, then `git diff --no-index` against a copy saved before the run, or `git diff tests/golden/run_settings.json` if the file is tracked by then.
Expected: the only change is `"corners": []` and `"vths": []` inside the one `models` entry. Then run `uv run pytest tests/test_golden_probe_inputs.py` without the variable: all 5 PASS. Quote the diff in your report to the user.

- [ ] **Step 5: Document it.**
  - Rewrite the `demo.toml` comment above `[[spice.models]]`: optional `corner` and `vth` (string or list), and entries without them are common. Leave the keys unchanged.
  - In the README subsection, give a two-flavor example that separates corner parameters from device definitions:
    - `Corner_SS` (corner SS) and `Corner_TT` (corner TT) from one file;
    - `LVT_Devices` (vth lvt) and `SVT_Devices` (vth svt) from another.
  - State the rules: config order, first occurrence wins, exact spelling, case-sensitive matching, the `{corner}` lower-case template for back-compatibility, every catalog Vth checked at startup, and one PVT per run.

- [ ] **Step 6: Run the full suite.**
Run: `QT_QPA_PLATFORM=offscreen uv run pytest -q`, then `uv run ruff check` on every touched file.
Expected: every test passes, and ruff reports no finding on an added line.

- [ ] **Step 7: Stop without committing.** Report the changed files, the test counts and the golden run-settings diff.

## Out of Scope

- Multiple PVTs in one run, or corners chosen per deck.
- Templates beyond `{corner}` (no `{vth}`). A section is spelled out per entry.
- OSDI modules per Vth: `spice.osdi` stays global.
