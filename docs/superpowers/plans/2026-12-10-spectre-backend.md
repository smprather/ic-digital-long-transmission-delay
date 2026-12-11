# Configurable Spectre Backend Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Let a config choose Spectre (HSPICE-format netlist) instead of ngspice, and choose the wire-RC backend independently, so that a site can run Spectre with its own characterized wire RC, via resistance and pre-extracted cell views. Neither ngspice nor Magic, nor any Magic technology file, may be required where they are not used.

**Architecture:**
- **Measurements:** the deck builder stops writing ngspice `meas` text directly. Instead it produces simulator-neutral `Measure` specs (`measure.py`), and ngspice renders them as `meas` lines byte-identical to today's. Spectre gets no measure statements: its backend reads the transient waveforms (PSF ASCII, `psf.py`) and evaluates the same specs in Python.
- **Circuit and decks:** the circuit (elements, includes, models, node sets, stop time, step) is built once (`deck.build_circuit`). Both simulators read the same SPICE cards for it, rendered once by `deck.render_shared`: `.option TEMP=`, `.lib`, `.include`, the elements, `.nodeset` and `.tran`. Each simulator then adds only what it alone needs: ngspice its `.control` blocks, and Spectre `.option probe`/`.probe` plus one Spectre-language `options` line.
- **Selection:** `[spice] simulator` selects the transient backend, and `[rc] backend` selects the wire-RC backend (`"magic"` or a site `module:callable`).
- **Vias:** via resistance comes through the wire-RC backend. Magic keeps its contact rules. Any other backend defaults to the tech LEF's cut-layer `RESISTANCE` and may override it.
- **Tool checks:** `load_tech` requires a tool or a Magic setting only when the selected backend or GDS extraction needs it.
- **Farm:** the LSF worker learns to run Spectre requests.

**Tech Stack:** Python 3.14, dataclasses, `importlib`, pytest. ngspice runs in the cross-check tests. A fake `spectre` shell script stands in for Spectre: none is installed here.

**Spec:** GitHub issue #8, quoted here in full:

> **Add a configurable Spectre backend independent of wire RC and cell source.** The interfaces added in #2 separate wire RC from transient simulation, but the public configuration does not select a Spectre backend. Add explicit simulator selection so users can run Spectre with independently selected wire RC and extracted cell views, without requiring a particular extractor or capacitance-table format. In particular, allow a caller to reuse the existing Magic path where appropriate or select a configured alternative. LEF can supply geometry and via rules, but does not by itself supply characterized wire RC; never silently invent those values. Keep ngspice as the default. Add synthetic deck and output fixtures covering simulator selection, tool checks, and cache identity. Verify a Spectre configuration does not require ngspice and that the default ngspice path does not require Spectre.

**User decisions this plan carries:**
- Spectre measurements are computed in Python from the waveforms, not with Spectre's own measurement statements.
- **Share SPICE `.` cards wherever both simulators read them** (user, 2026-12-10). The Spectre deck is read in Spectre's SPICE mode. Anything only Spectre needs may be written in the Spectre language, between `simulator lang=` switches.
- The site's proprietary data (wire RC and, where it differs from the LEF, via resistance) lives in the user's own overlay project. It reaches longhaul through `[rc] backend = "module:callable"`, and no foundry Magic technology file exists.
- Everything stays uncommitted for review.

**Sequencing:** implement this after #10, #11 and #9 (rail pins, Vth model sections, multi-cell libraries). This plan relies on `deck.port_nodes`, `config.resolve_models` and `Deck.models`.

**Spectre facts this plan relies on.** These come from the *Spectre Circuit Simulator Reference* (product version 19.1, January 2020) and the *Affirma Spectre Circuit Simulator User Guide* (4.4.6). The plan carries every fact it uses, so the implementer does not need the manuals.
- **Command line:**
  - `spectre <options> <netlist>`, with the options before the netlist: `spectre -format psfascii -raw <dir> +log <file> <netlist>`.
  - `+log` copies the log to the file.
  - `-V` prints the version, and `-W` prints the subversion.
  - Site defaults for any option can come from the `SPECTRE_DEFAULTS` environment variable.
  - Exit status: `0` normal, `1` an analysis stopped on an error, `2` the simulation stopped early on a Spectre error, `3` stopped by the user or the OS.
- **Language modes:**
  - A netlist that does not end in `.scs`, and does not start with `simulator lang=spectre`, is read in SPICE mode.
  - The first line is the title card and is ignored.
  - `simulator lang=spice` and `simulator lang=spectre` switch the mode for the lines that follow.
- **Case:**
  - SPICE mode lowercases names (nodes, instances, models) except in quoted strings.
  - Spectre mode is case-sensitive.
  - Spectre-language lines must therefore use lower-case names. File paths are expected to keep their case; HSPICE model decks with mixed-case paths depend on it.
- **SPICE cards:**
  - The SPICE reader stops reading at `.end`. Anything Spectre must see goes before it, and a Spectre-language block switches back with `simulator lang=spice` before `.end`.
  - `.lib <file> <section>` is HSPICE's section include.
  - The reader follows SPICE2G/SPICE3 syntax. That makes `.tran <tstep> <tstop> <tstart> <tmax>` positional, with `tmax` as the maximum step, and makes `.option TEMP=<C>` set the temperature.
  - Spectre reads HSPICE `.probe` statements; its options `dotprobefmt` and `hierprobe` control how probed signals are named. With `.option probe` (HSPICE's meaning, which the user recalls Spectre honoring), only the probed signals are written.
  - The first transient from a SPICE `.tran` card is written as `timeSweep.tran`.
- **Spectre statements:** `<name> options precision="%.12g"` is the one Spectre-only line. PSF ASCII's default `precision="%g"` keeps only 6 significant digits, and SPICE mode has no card for it.
- **Currents:** a Spectre terminal current (`<inst>:p`) is positive into the component, the same sign as ngspice's `i(vsense)`.
- **Output:** newer releases are reported to add a second suffix, giving `timeSweep.tran.tran`.
- **Node names:** none of the deck's node names is on Spectre's reserved-word list. The names are `in`, `o<k>`, `p<k>`, `vp<k>`, `vg<k>`, `eo`, `vdd`, `vdd_r`, `vddl` and `vddl_r`; the reserved words include `end`, `ic`, `nodeset`, `save` and `to`.

**Still unconfirmed:** `docs/spectre-bringup.md` is the checklist for the first run against a real Spectre: what to look for, how to check it, and what to change. The agent at the user's site works through it. The main open items are:
- the PSF ASCII layout that the installed release actually writes (Task 2's grammar is the one public parsers accept);
- the output file name;
- the text that `-W` prints;
- that `.tran`'s fourth field sets the maximum step, `.option TEMP=` the temperature, and `.option probe` limits the output to the `.probe` signals;
- the trace names of probed signals (`in` or `v(in)`, `vsense:p` or `i(vsense)`) and the current's sign;
- that unquoted `.lib` paths keep their case;
- whether the SPICE reader accepts the ` $` inline tags in DSPF-derived cell views.

## Global Constraints

- **Do not commit, branch or stash.** Leave every change uncommitted for the user's review. Do not revert, reformat or "clean up" files this plan does not name.
- Run all Python through uv (`uv run pytest`, `uv run ruff`). Indent with spaces only.
- **ngspice and Magic stay the defaults and stay byte-identical, with one planned exception.** With `[spice] simulator` and `[rc] backend` absent or at their defaults, every ngspice deck, every via value and `cache.run_settings` stay exactly as they are. `tests/test_golden_probe_inputs.py` must pass **without regenerating** any existing golden file.
  - The one exception is Task 3. It moves ngspice's `tran` command out of the control block, as a shared `.tran` card, with `run` in its place. The three ngspice golden decks are regenerated once for that, and they may show exactly that change and nothing else.
  - The reviewer checked on two demo routes that this gives bit-identical measurements and waveform files on ngspice 47.
  - Task 3 also adds one new golden file, for Spectre.
- **No Spectre is installed here.** Every Spectre-facing module docstring, and the README, must say that the Spectre path is written from the 19.1 documentation and not yet run against a real Spectre, and must point to `docs/spectre-bringup.md`. The tests use a fake `spectre` script. If a name this plan gives changes during implementation, update the checklist to match: it refers to `render_shared`, `render_spectre`, `spice_signal`, `run_spectre_deck`, `spectre_identity`, `read_psf_ascii`, `Waveforms.signal`, `evaluate`, `via_cut_ohm` and `load_site_wire_backend`.
- **Simulator-specific text lives only in the simulator renderers and modules:**
  - `ngspice.py` and `render_ngspice`: `.control`, `run`, `meas`, `$&`, `wrdata`, `pre_osdi`;
  - `spectre.py`: `.option probe`, `.probe`, `simulator lang=`, `options`, PSF handling.
  
  Everything else is a SPICE card both simulators read, and it comes from `render_shared` alone. Do not add a simulator-specific line to the shared ones; if one simulator needs a card the other rejects, it goes in that simulator's renderer.
- **Python measurements follow ngspice `meas` semantics.**
  - A crossing is the first crossing of `level` in its direction (`rise`: previous sample below the level and this one at or above it; `fall`: the mirror), linearly interpolated.
  - `trig`/`targ` crossings are found independently from t = 0; the value is `t_targ - t_trig`.
  - `when` is the crossing time.
  - `avg` and `integ` use the trapezoid rule, with linearly interpolated end points; `avg` divides by the interval.
  - A crossing that never happens leaves its measurement missing, which raises `MeasurementMissing` so that the existing stop-time retry applies.
- Tool rules:
  - ngspice is required only when the selected transient backend is ngspice, and Spectre only when it is Spectre.
  - Magic is required only when the wire backend is Magic or some catalog cell needs GDS extraction (no prebuilt file or library covers it).
  - A missing tool is a `ConfigError` naming it: `"<tool> is not on the PATH"`.
- **Magic settings are required only by Magic.**
  - Every `[rc]` key except `backend` is required only when `rc.backend` is `"magic"`. Those keys are `magicrc`, `magic_tech`, `magic_style`, `corner`, `tc_reference_c`, `magic_layers`, `magic_vias` and `tc1_ppm_per_k`.
  - GDS extraction additionally requires `rc.magicrc`.
  - A missing required key is a `ConfigError` naming the key and what needs it.
- `spice.osdi` must be empty under Spectre: OSDI modules are ngspice's. The error names the key.
- Wire RC and via resistance are never invented:
  - `[rc] backend` accepts only `"magic"` (the default) or `"<module>:<callable>"`, where the callable takes the `Config` and returns a `WireRCBackend`.
  - The analytical backend stays test-only and is not selectable from config.
  - Every backend RC result must have positive, finite `r_ohm_per_um` and `c_f_per_um`, and non-negative, finite ground and coupling parts. Anything else is a `ConfigError` naming the backend and the geometry.
  - Every via cut resistance must be positive and finite. A cut layer with no LEF `RESISTANCE`, under a backend that does not supply its own, is a `ConfigError` at load naming the cut layer, the LEF file and the backend.
- Full suite: `QT_QPA_PLATFORM=offscreen uv run pytest -q`, plus `uv run pytest -m slow` for the tests this plan marks slow. Ruff must report no new findings in the files you touch.
- **Type checking uses ty:** `ty check <files>`. Every file you create must be clean, and a file you change must gain no new finding. To check that, compare with the committed version: `git archive HEAD src tests pyproject.toml | tar -x -C <tmp>`, then `ty check --python .venv/` on the same files there, ignoring its unresolved imports. Narrow optional values with an explicit check rather than `assert` or `# type: ignore`.

## Review Focus

- The measurement refactor must not move a single character of an ngspice deck. The golden decks pin this, and the test is in Task 1. Task 3's `.tran` move is the only allowed change to them.
- The Python engine and ngspice `meas` must agree on a real deck: every `tr_k`, `d_k`, `delay`, `t_settle`, `i_init` and `q_route`. The slow test is in Task 1.
- Two configs must load on hosts that lack the other simulator. The tests are in Task 5, and GDS extraction still demanding Magic is tested in Task 7.
  - A Spectre config with a site wire backend and **no Magic keys at all** must load on a host with neither ngspice nor Magic.
  - The default config must load without Spectre.
- Via resistance under a site backend must come from the tech LEF (or the backend), never from Magic rules or a made-up value. A LEF cut layer without `RESISTANCE` must be refused at load. The tests are in Task 6.
- A site wire backend that returns zero, negative or NaN RC must be refused, not simulated. The test is in Task 7.

---

### Task 1: Simulator-neutral measurements

**Files:**
- Create: `src/longhaul/measure.py`
- Modify: `src/longhaul/deck.py` (build `Measure` specs; render the ngspice `meas` lines from them; `Deck.measures`)
- Modify: `src/longhaul/ngspice.py` (`parse_measurements` uses `check_measurements`)
- Test: `tests/test_measure.py` (new), `tests/test_deck.py`

**Interfaces:**
- Produces, in `measure.py`:
  - `@dataclass(frozen=True) class Signal: kind: str; name: str`. `kind` is `"v"` for a node voltage or `"i"` for the current into a voltage source's positive terminal. `name` is the node name, or the source's element name exactly as the deck writes it (`"VSENSE"`).
  - `@dataclass(frozen=True) class Crossing: signal: Signal; level: float; edge: str`, where `edge` is `"rise"` or `"fall"`.
  - `@dataclass(frozen=True) class Measure: name: str; kind: str; trig: Crossing | None = None; targ: Crossing | None = None; signal: Signal | None = None; start_s: float = 0.0; stop_s: float | None = None; stop_at: str | None = None`. `kind` is one of `"trig_targ"`, `"when"`, `"avg"`, `"integ"`. `when` uses `targ`, and `integ` ends at the value of the earlier measure named by `stop_at`.
  - `evaluate(measures: Sequence[Measure], time: Sequence[float], signals: Mapping[Signal, Sequence[float]]) -> dict[str, float]`. It evaluates in order, so `stop_at` can use an earlier result, and it omits a measure it cannot compute.
  - `check_measurements(found: Mapping[str, float], names: Sequence[str]) -> dict[str, float]`. This is today's tail of `parse_measurements`, moved: missing or non-finite values raise `MeasurementMissing`, and a non-positive `tr_*` raises `SimulationFailed`.
  - `saved_signals(measures: Sequence[Measure], waveform: Sequence[Signal]) -> tuple[Signal, ...]`, every signal the measures and the waveform read, in first-use order.
- Produces, in `deck.py`:
  - `Deck.measures: tuple[Measure, ...] = ()`, in today's `meas` line order.
  - `Deck.waveform: tuple[Signal, ...] = ()`, which is `(v(in), v(<target>))`.
  - `ngspice_meas_line(m: Measure) -> str`.

- [ ] **Step 1: Write the failing engine tests** in `tests/test_measure.py`. They use synthetic waveforms with exact answers.

```python
T = [0.0, 1.0, 2.0, 3.0, 4.0]
V, I = Signal("v", "x"), Signal("i", "VSENSE")
UP = {V: [0.0, 0.0, 1.0, 1.0, 1.0], I: [2.0, 2.0, 4.0, 4.0, 4.0]}

def test_a_rising_crossing_is_interpolated():
    m = Measure("t", "when", targ=Crossing(V, 0.25, "rise"))
    assert evaluate([m], T, UP) == {"t": pytest.approx(1.25)}

def test_trig_and_targ_are_found_independently():
    m = Measure("d", "trig_targ", trig=Crossing(V, 0.8, "rise"), targ=Crossing(V, 0.2, "rise"))
    assert evaluate([m], T, UP)["d"] == pytest.approx(1.2 - 1.8)  # may be negative, as in ngspice

def test_a_missing_crossing_leaves_the_measure_out():
    m = Measure("t", "when", targ=Crossing(V, 0.5, "fall"))
    assert evaluate([m], T, UP) == {}

def test_avg_and_integ_use_the_trapezoid_with_interpolated_ends():
    avg = Measure("a", "avg", signal=I, start_s=0.5, stop_s=2.5)
    settle = Measure("s", "when", targ=Crossing(V, 0.5, "rise"))
    integ = Measure("q", "integ", signal=I, start_s=1.0, stop_at="s")
    out = evaluate([avg, settle, integ], T, UP)
    assert out["a"] == pytest.approx(3.0)  # (2*0.5 + 3*1 + 4*0.5) / 2
    assert out["q"] == pytest.approx(1.25)  # I from 2 to 3 over [1.0, 1.5]

def test_check_measurements_keeps_todays_rules():
    with pytest.raises(MeasurementMissing, match="delay"):
        check_measurements({"tr_1": 1e-12}, ["delay", "tr_1"])
    with pytest.raises(SimulationFailed, match="tr_1"):
        check_measurements({"tr_1": 0.0}, ["tr_1"])
```

- [ ] **Step 2: Write the failing deck tests** in `tests/test_deck.py`.

```python
def test_the_ngspice_meas_lines_are_rendered_from_the_measures(ctx):
    d = ctx.deck(ctx.route(), 3)
    rendered = [ngspice_meas_line(m) for m in d.measures]
    assert rendered == [line for line in d.text.splitlines() if line.startswith("meas tran ")]
    assert {m.name for m in d.measures} == set(d.names)
    assert d.waveform[0] == Signal("v", "in")
```

  The golden decks in `tests/test_golden_probe_inputs.py` are the byte-level check, and they must pass unchanged.

- [ ] **Step 3: Run them to verify they fail.**
Run: `uv run pytest tests/test_measure.py tests/test_deck.py -k "measure or crossing or avg or meas_lines" -v`
Expected: FAIL with `ModuleNotFoundError: longhaul.measure`.

- [ ] **Step 4: Implement it.**
  - `build_deck` builds `Measure` objects where it builds the `meas` strings today, keeping today's order: `tr_k`, `delay`, `d_k`, `t_settle`, `i_init`, `q_route`. It writes `ngspice_meas_line(m)` for each.
  - `ngspice_meas_line` formats each kind:
    - a signal as `v(<node>)` or `i(<name lower-cased>)`;
    - a crossing as `<signal> val=<level:.6g> <edge>=1`;
    - `when` as `when <signal>=<level:.6g> <edge>=1`;
    - a time as `0` when it is 0, otherwise `f"{t * 1e12:g}p"`;
    - `integ`'s end as `to=$&<stop_at>`.
  - Delete `SETTLE_REF` from `deck.py` once nothing uses it. Its comment moves to `ngspice_meas_line`.

- [ ] **Step 5: Write the slow cross-check against ngspice** in `tests/test_measure.py`, marked `@pytest.mark.slow`. Build `ctx`-style decks for two routes: buf_4 with an end load, n=3, rise, L=2000 um, `supply_pin_ohms=10.0`; and inv_4 at a restorer end, n=2, fall. For each, take the deck text and insert one line before its last `.endc`: `wrdata all.dat <every saved_signals(deck.measures, deck.waveform) as v(node) / i(name)>`. Run it with `ngspice.run_with_retry`, read `all.dat` (a time column, then one column per signal), evaluate `deck.measures`, and compare with ngspice's values. Times (`delay`, `tr_*`, `d_*`, `t_settle`) must agree to `rel=1e-3`; `i_init` and `q_route` to `rel=1e-2`.
  - `wrdata` writes `time v1 time v2 …` pairs unless `wr_singlescale` is set. The deck already sets it before its own `wrdata`, so put the new line after the deck's `wrdata`.
  - If ngspice prints too few digits for these tolerances, add `set numdgt=12` beside it. Report it if that still does not reach them.

- [ ] **Step 6: Run everything in this task.**
Run: `uv run pytest tests/test_measure.py tests/test_deck.py tests/test_ngspice.py tests/test_golden_probe_inputs.py -m "slow or not slow" -v`
Expected: all PASS, with no golden file regenerated.

- [ ] **Step 7: Stop for review.** Every later task builds on this refactor, so stop here. Report the changed files, the cross-check's largest relative difference for each measure, and the golden test result. Wait for the user's go-ahead before starting Task 2.

---

### Task 2: Read and write PSF ASCII waveforms

**Files:**
- Create: `src/longhaul/psf.py`
- Create: `tests/fixtures/spectre/tiny.tran`, a hand-written PSF ASCII file (see Step 1)
- Test: `tests/test_psf.py` (new)

**Interfaces:**
- Produces:
  - `@dataclass(frozen=True) class Waveforms: time: tuple[float, ...]; traces: dict[str, tuple[float, ...]]`.
  - `read_psf_ascii(path: Path) -> Waveforms`. Trace names match case-insensitively, and the sweep becomes `time`. It raises `SimulationFailed` naming the file in any of these cases:
    - a missing or out-of-order section;
    - a point that does not give every trace;
    - a group whose value list is not exactly its member count;
    - a non-numeric value.
  - `Waveforms.signal(s: Signal) -> tuple[float, ...]`. `v` looks up the node name; `i` looks up `<name>:p`. It raises `SimulationFailed` naming the signal when the trace is absent.
  - `write_psf_ascii(path: Path, time: Sequence[float], traces: Mapping[str, Sequence[float]]) -> None`. This is test support for the fake Spectre, kept in `psf.py` so that the format lives in one place. It writes `%.12g` numbers, with every trace as a plain (ungrouped) trace.

**The grammar `read_psf_ascii` accepts.** This is the grammar public PSF ASCII parsers accept. Do not copy code from any of them: the best-known one, `psf_utils`, is GPL-3.
- **Tokens:**
  - double-quoted strings, with backslash escapes;
  - `(`, `)` and `*`;
  - upper-case keywords;
  - numbers in integer form (`0`, `-3`) or real form (`1.5`, `1e-12`, `-2.5E+03`);
  - `nan`, `NaN`, `inf` and `-inf`. Accept them, so that `check_measurements` can report them.
- **Sections:** `HEADER`, `TYPE`, `SWEEP`, `TRACE`, `VALUE` and `END`, in that order.
  - `HEADER` holds string/value pairs.
  - `TYPE` holds `"<name>"` followed by kind keywords and `PROP( … )`, `STRUCT( … )` or `ARRAY( * )` blocks. Skip it entirely, balancing parentheses.
  - `SWEEP` holds `"time" "<type>"` with an optional `PROP( … )`.
  - `TRACE` holds `"<name>" "<type>"` with an optional trailing `PROP( … )`, or `"<group>" GROUP <n>` followed by its `n` member traces.
- **`VALUE`:** repeated points. Each point is `"time" <number>`, then one entry per top-level trace or group, in `TRACE` order.
  - A trace entry is `"<name>" <number>`, or `"<name>" "<type>" <number>`; ignore the type string.
  - A group entry is `"<group>" ( <n numbers> )`, in member order.
  - Any value may be followed by `PROP( … )`, which is skipped.

- [ ] **Step 1: Write the fixture and the failing tests.** `tiny.tran` exercises every optional form above:
  - `HEADER`, with `"PSFversion" "1.00"` and `"simulator" "spectre"`;
  - `TYPE`, with `"V" FLOAT DOUBLE PROP( "key" "node" )` and `"I" FLOAT DOUBLE PROP( "key" "branch" )`;
  - `SWEEP`, with `"time" "sweep" PROP( "key" "sweep" )`;
  - `TRACE`, with:
    - `"in" "V"`;
    - then `"grp" GROUP 2`, followed by `"ro" "V"` and `"vsense:p" "I" PROP( "units" "A" )`;
  - `VALUE`, holding three time points: `0`, `1e-12` and `2e-12`. Each point is a `"time" <t>` line, an `"in" <v>` line (written `"in" "V" <v>` at the second point), and a `"grp" ( <ro> <i> )` line;
  - `END`.

```python
def test_a_tiny_psf_file_reads_its_traces():
    w = read_psf_ascii(FIXTURES / "tiny.tran")
    assert w.time == (0.0, 1e-12, 2e-12)
    assert w.signal(Signal("v", "in")) == (0.0, 0.6, 1.2)
    assert w.signal(Signal("v", "ro")) == (1.2, 0.6, 0.0)
    assert w.signal(Signal("i", "VSENSE")) == (-1e-6, -2e-6, -1e-6)  # Spectre lower-cases it

def test_a_written_file_reads_back(tmp_path):
    write_psf_ascii(tmp_path / "w.tran", [0.0, 1e-12], {"in": [0.0, 1.0], "vsense:p": [1e-6, 2e-6]})
    w = read_psf_ascii(tmp_path / "w.tran")
    assert w.signal(Signal("i", "VSENSE")) == (1e-6, 2e-6)

def test_a_missing_trace_names_the_signal():
    with pytest.raises(SimulationFailed, match=r"v\(p3\)"):
        read_psf_ascii(FIXTURES / "tiny.tran").signal(Signal("v", "p3"))

@pytest.mark.parametrize("cut", ["END", "\"grp\" ( 0.6 -2e-06 )"])
def test_a_damaged_file_names_itself(tmp_path, cut):
    text = (FIXTURES / "tiny.tran").read_text().replace(cut, "", 1)
    (tmp_path / "t.tran").write_text(text)
    with pytest.raises(SimulationFailed, match="t.tran"):
        read_psf_ascii(tmp_path / "t.tran")
```

  Write the fixture's second group entry exactly as `"grp" ( 0.6 -2e-06 )` so that the second parametrized case removes it.

- [ ] **Step 2: Run them to verify they fail.**
Run: `uv run pytest tests/test_psf.py -v`
Expected: FAIL with `ModuleNotFoundError: longhaul.psf`.

- [ ] **Step 3: Implement `psf.py`** to the grammar above. Put the "not confirmed against real Spectre output" note in the module docstring.

- [ ] **Step 4: Run them to verify they pass.**
Run: `uv run pytest tests/test_psf.py -v`
Expected: all PASS.

---

### Task 3: One circuit, shared SPICE cards; the Spectre deck

**Files:**
- Modify: `src/longhaul/deck.py` (split `build_circuit` from `build_deck`; add `spice_signal`, `render_shared` and `render_ngspice`)
- Create: `src/longhaul/spectre.py` (`render_spectre`, `build_spectre_deck`)
- Modify: `tests/test_deck.py`. Six places read the `tran` line and must read the `.tran` card instead. They are near lines 136, 318, 322, 332, 338 and 547: the regexes anchored at `^tran ` and the `startswith("tran ")`.
- Modify: `tests/test_golden_probe_inputs.py` (one Spectre deck case) and `tests/golden/` (the three ngspice decks regenerated once, and one new file)
- Test: `tests/test_spectre.py` (new)

**Interfaces:**
- Consumes: `Measure`, `Signal` and `saved_signals` (Task 1).
- Produces:
  - `@dataclass(frozen=True) class Circuit` in `deck.py`, with these fields:
    - `title: str`
    - `temperature_c: float`
    - `models: tuple[ModelInclude, ...]`
    - `includes: tuple[Path, ...]`
    - `elements: tuple[str, ...]`: the V, R, C and X lines, exactly as today
    - `nodesets: tuple[tuple[str, float], ...]`
    - `step_ps: float`
    - `tstop_s: float`
    - `measures: tuple[Measure, ...]`
    - `waveform: tuple[Signal, ...]`
    - `edge: str`, `n_stages: int`, `names: tuple[str, ...]`, `derate: float`, `end: EndSpec`
  - `build_circuit(cfg, pvt, th, catalog, route, wire, n_stages, edge, tstop_s=None, end=None, *, netlists, max_tran_ns=None) -> Circuit`. Same arguments as `build_deck`.
  - `spice_signal(s: Signal) -> str` in `deck.py`: `v(<node>)`, or `i(<name lower-cased>)` for a current. `ngspice_meas_line` uses it in place of its nested `signal_text`, and Spectre's `.probe` line uses it too.
  - `render_shared(circuit: Circuit) -> list[str]`: the lines both simulators read, in this order:
    1. `.option TEMP=<temperature_c:g>`
    2. `.lib <spice_token(path)> <section>` per model, unquoted as today
    3. `.include <spice_include(path)>` per netlist
    4. the elements
    5. the `.nodeset v(<node>)=<level:.6g>` lines
    6. `.tran <step_ps:g>p <tstop_s:.6g> 0 <step_ps:g>p`
  - `render_ngspice(circuit: Circuit, osdi: Sequence[Path]) -> str`. It writes:
    1. the title;
    2. today's first `.control` block (`num_threads`, `pre_osdi`);
    3. `render_shared`;
    4. `.control`, `run`, the `meas` lines, `set wr_singlescale`, `set wr_vecnames`, `wrdata …`, `.endc`, `.end`.

    The only change from today's text: the `tran` command has left the control block as the shared `.tran` card, and `run` stands in its place.
  - `build_deck(...) -> Deck`, unchanged in signature: `render_ngspice(build_circuit(...))` wrapped in a `Deck`.
  - `spectre.render_spectre(circuit: Circuit) -> str`. It writes:
    1. the title;
    2. `render_shared`;
    3. `.option probe`;
    4. `.probe tran <spice_signal(s) …>`, over `saved_signals(circuit.measures, circuit.waveform)`;
    5. `simulator lang=spectre`;
    6. `lhopts options precision="%.12g"`;
    7. `simulator lang=spice`;
    8. `.end`.
  - `spectre.build_spectre_deck(...) -> Deck`, same arguments as `build_deck`. It raises `ConfigError` naming `spice.osdi` when `cfg.osdi` is non-empty.

- [ ] **Step 1: Write the failing tests.** In `tests/test_spectre.py`, `_circuit(pdk)` builds the buf_4 / end load / n=3 / rise circuit, with `cfg` replaced by `osdi=()` for the Spectre side.

```python
def test_both_decks_carry_the_shared_cards_unchanged(pdk):
    circuit = _circuit(pdk)
    shared = render_shared(circuit)
    assert shared[0].startswith(".option TEMP=") and shared[-1].startswith(".tran ")
    for text in (render_ngspice(circuit, pdk.cfg.osdi), render_spectre(circuit)):
        lines = text.splitlines()
        at = lines.index(shared[0])
        assert lines[at:at + len(shared)] == shared

def test_ngspice_runs_the_shared_tran_card(pdk):
    circuit = _circuit(pdk)
    lines = render_ngspice(circuit, pdk.cfg.osdi).splitlines()
    after = lines.index(render_shared(circuit)[-1]) + 1
    assert lines[after:after + 2] == [".control", "run"]
    assert not any(line.startswith("tran ") for line in lines)

def test_spectre_adds_only_its_own_lines_after_the_shared_cards(pdk):
    circuit = _circuit(pdk)
    lines = render_spectre(circuit).splitlines()
    assert lines[0].startswith("* longhaul ")
    assert lines[1:1 + len(render_shared(circuit))] == render_shared(circuit)
    probe = " ".join(spice_signal(s) for s in saved_signals(circuit.measures, circuit.waveform))
    assert lines[1 + len(render_shared(circuit)):] == [
        ".option probe", f".probe tran {probe}", "simulator lang=spectre",
        'lhopts options precision="%.12g"', "simulator lang=spice", ".end"]
    assert "i(vsense)" in probe and "v(in)" in probe

def test_osdi_modules_are_refused_under_spectre(pdk):
    with pytest.raises(ConfigError, match=r"spice\.osdi"):
        build_spectre_deck(...)  # the same route, with pdk.cfg's own osdi
```

  In `tests/test_golden_probe_inputs.py`, add `test_the_spectre_deck_is_pinned`, which writes `spectre_buf4_end_load_n3_rise.sp` for the first `DECKS` case, with `replace(pdk.cfg, osdi=())`.

- [ ] **Step 2: Run them to verify they fail.**
Run: `uv run pytest tests/test_spectre.py -v`
Expected: FAIL with `ModuleNotFoundError: longhaul.spectre`.

- [ ] **Step 3: Split and implement** as the Interfaces block says. Mark the `spectre.py` docstring untested, as Global Constraints requires. Then update the six `tran` reads in `tests/test_deck.py`.

- [ ] **Step 4: Regenerate the goldens once, and show that only the planned change moved.** `tests/golden/` is untracked, so keep a copy to diff against.
Run:
```bash
cp -r tests/golden /tmp/golden.before
UPDATE_GOLDEN=1 uv run pytest tests/test_golden_probe_inputs.py
diff -r /tmp/golden.before tests/golden
uv run pytest tests/test_golden_probe_inputs.py tests/test_spectre.py tests/test_deck.py tests/test_measure.py -m "slow or not slow" -v
```
Expected:
- The diff shows, for each of the three ngspice decks, exactly one `.tran …` line added before `.control`, the `tran …` line removed, and `run` added, with nothing else.
- `run_settings.json` is unchanged, and `spectre_buf4_end_load_n3_rise.sp` is new.
- Every test passes, including Task 1's slow cross-check against ngspice.

Quote the diff and the new file's non-RC lines in your report.

---

### Task 4: The Spectre transient backend

**Files:**
- Modify: `src/longhaul/spectre.py` (`SpectreTransientBackend`, `spectre_identity`, `run_spectre_deck`)
- Modify: `src/longhaul/psf.py` (`Waveforms.signal` name aliases) and `tests/test_psf.py`
- Modify: `src/longhaul/ngspice.py` (`tool_version` gains `args: Sequence[str] = ("--version",)`, and its phase and error text name the arguments it ran, such as `spectre -W exited with status 2`)
- Modify: `src/longhaul/transient.py`:
  - `TransientSimBackend` gains `tool: str | None = None`, `simulator_identity` and `refresh_identity`;
  - `NgspiceTransientBackend` implements them.
- Test: `tests/test_spectre.py`

**Interfaces:**
- Consumes: `read_psf_ascii`, `write_psf_ascii` (Task 2); `build_spectre_deck`, `spice_signal` (Task 3); `evaluate`, `check_measurements` (Task 1).
- Modifies: `psf.Waveforms.signal`, which also accepts a probed signal's written name, because Spectre may name a `.probe` trace either way (its `dotprobefmt` option). For `v` it tries `<node>`, then `v(<node>)`; for `i` it tries `<name>:p`, then `i(<name>)`. Everything is still compared in lower case.
- Produces:
  - `spectre_identity(cancel=None) -> str`: the stripped output of `spectre -W`, plus `sha256=` of the PATH executable, plus `<var>=<value>` for `spectre_DEFAULTS` and `SPECTRE_DEFAULTS` when set. Spectre prepends those options to every run. It raises `ConfigError("spectre is not on the PATH")` when absent. (The reviewer added the defaults after Task 4.)
  - `run_spectre_deck(deck: Deck, workdir: Path, cancel) -> RunOutput`. It does five things:
    1. writes `<edge>.sp`, and removes any `<edge>.raw` directory an earlier attempt left. A stop-time retry runs in the same directory, and the lookup below prefers `timeSweep.tran.tran`, so a stale file could otherwise be measured in place of the new one;
    2. runs `spectre -format psfascii -raw <edge>.raw +log <edge>.spectre.log <edge>.sp` through `run_tool` with `tool="spectre"`, `log=<edge>.log` and `DECK_TIMEOUT_S`;
    3. reads `<edge>.raw/timeSweep.tran.tran` if it exists, else `<edge>.raw/timeSweep.tran`. If neither exists, it raises `SimulationFailed` listing the raw directory's files;
    4. evaluates the measures and checks them with `check_measurements`;
    5. writes `<edge>_wave_full.dat` as a `time v(in) v(<target>)` header followed by `%.9e` rows, the layout `probe._decimate_waveforms` and the GUI read.

    A non-zero exit raises `SimulationFailed` with a stderr excerpt and the log path, as ngspice does.
  - `class SpectreTransientBackend(TransientSimBackend)`:
    - `requires_tools = True`, `tool = "spectre"`, `name = "spectre"`;
    - `identity = f"spectre:{self.spectre_id}"`; `simulator_identity = self.spectre_id`;
    - `build_deck` calls `build_spectre_deck`; `run_deck` calls `run_spectre_deck`;
    - `parse_output` re-reads the PSF;
    - `refresh_identity(cancel)` re-runs `spectre_identity`.
  - `TransientSimBackend.simulator_identity -> str` (default `""`) and `refresh_identity(cancel) -> None` (default no-op). `NgspiceTransientBackend` sets `tool = "ngspice"`, `simulator_identity = self.ngspice_id`, and its `refresh_identity` runs `ngspice_identity`.

- [ ] **Step 1: Write the failing tests.** `_fake_spectre(tmp_path, monkeypatch, psf: Path, code=0)` writes an executable `spectre` script into `tmp_path / "bin"` and prepends that directory to `PATH`, keeping the real `PATH` after it so ngspice stays reachable. The script:
  - answers `-W` with `sub-version 23.1.0.063.isr8 64bit (fake)`;
  - otherwise checks that its last argument ends in `.sp` (exiting 2 if not), finds the argument after `-raw`, creates that directory and copies `psf` into it as `timeSweep.tran`;
  - prints `spectre completes with 0 errors`;
  - exits `code`.

```python
def test_a_spectre_run_measures_from_the_psf_waveforms(pdk, tmp_path, monkeypatch):
    # psf from write_psf_ascii: ideal ramps for every saved signal whose crossings
    # are known by construction (v(in) rising 0->vdd over [100 ps, 150 ps], stage k's
    # node the same ramp delayed by 10 ps * k, vsense:p a constant 1 uA). Take each
    # node's stage index k from the tr_k measure that reads it. Trace names are the
    # node names and vsense:p.
    out = SpectreTransientBackend("fake").run_deck(deck, work, None)
    assert out.values["d_1"] == pytest.approx(10e-12, rel=1e-6)
    assert out.values["i_init"] == pytest.approx(1e-6)
    assert (work / "rise_wave_full.dat").read_text().splitlines()[0].split()[0] == "time"

def test_the_newer_output_name_is_read_too(pdk, tmp_path, monkeypatch):
    # the fake script copies the PSF as timeSweep.tran.tran instead: the same values

def test_an_earlier_attempts_output_is_never_measured(pdk, tmp_path, monkeypatch):
    # work/rise.raw/timeSweep.tran.tran exists before the run, holding a PSF whose
    # stage nodes never cross; the fake writes the good PSF as timeSweep.tran:
    # the values are the good PSF's, and the stale file is gone

def test_probed_traces_may_keep_their_written_names(tmp_path):
    # tests/test_psf.py: a PSF written with traces "v(in)" and "i(vsense)" reads back
    # through Waveforms.signal(Signal("v", "in")) and Signal("i", "VSENSE")

def test_a_missing_output_file_lists_the_raw_directory(pdk, tmp_path, monkeypatch):
    # the fake script writes the PSF as other.tran: SimulationFailed naming other.tran

def test_a_missing_crossing_retries_with_a_longer_stop_time(pdk, tmp_path, monkeypatch):
    # the same PSF with every stage node held at 0 V: no crossing ever happens
    backend = SpectreTransientBackend("fake")
    with pytest.raises(MeasurementMissing, match=r"after 2 runs"):
        backend.run_with_retry(make_deck, work, None, retries=1)

def test_a_failing_spectre_names_its_log(pdk, tmp_path, monkeypatch):
    _fake_spectre(tmp_path, monkeypatch, psf, code=3)
    with pytest.raises(SimulationFailed, match=r"spectre exited with status 3.*rise\.log"):
        SpectreTransientBackend("fake").run_deck(deck, work, None)

def test_the_spectre_identity_is_its_subversion_and_hash(tmp_path, monkeypatch):
    ident = spectre_identity()
    assert ident.startswith("sub-version 23.1.0.063.isr8 64bit (fake)") and "sha256=" in ident

@pytest.mark.slow
def test_spectre_output_built_from_ngspice_waveforms_measures_like_ngspice(ctx, tmp_path, monkeypatch):
    # Run the ngspice deck with the Task 1 extra wrdata, convert all.dat with
    # write_psf_ascii (trace names: node names and vsense:p), serve it through the fake
    # spectre, and run the matching Spectre deck: every value within Task 1's tolerances
    # of ngspice's own measurements.
```

  Fill in the bodies given only as comments the same way: a fake script with the given PSF, file name or exit code, then the assertion the comment names. Give `_fake_spectre` an `out_name="timeSweep.tran"` parameter for them.

- [ ] **Step 2: Run them to verify they fail.**
Run: `uv run pytest tests/test_spectre.py -k "run or identity or retry or failing or output" -v`
Expected: FAIL with `ImportError` for `SpectreTransientBackend`.

- [ ] **Step 3: Implement it**, with the untested note in the docstrings of `run_spectre_deck` and `spectre_identity`.

- [ ] **Step 4: Run them to verify they pass**, together with the backend suite.
Run: `uv run pytest tests/test_spectre.py tests/test_backends.py tests/test_ngspice.py -m "slow or not slow" -v`
Expected: all PASS.

---

### Task 5: Select the simulator; require only the tools in use

**Files:**
- Modify: `src/longhaul/config.py` (`Config.simulator: str = "ngspice"`, parsed from `spice.simulator`; it is optional, and its allowed values are `ngspice` and `spectre`)
- Modify: `src/longhaul/tech.py`:
  - `load_tech` constructs the backend for `cfg.simulator`, with generic tool checks;
  - `needs_gds_extraction` is new;
  - `begin_run` refreshes identities through `refresh_identity`.
- Test: `tests/test_tech.py`, `tests/test_config.py`, `tests/test_cache.py`

**Interfaces:**
- Consumes: `SpectreTransientBackend`, `spectre_identity` and the `tool`/`refresh_identity` members (Task 4).
- Produces:
  - `needs_gds_extraction(cfg: Config, catalog: Catalog) -> bool` in `tech.py`: True when some catalog cell is in no `prebuilt` directory and no `prebuilt_libraries` file. It builds no views. `_check_lpe` uses it in place of its own coverage loop, and keeps building each library-only cell's view to surface errors at load.
  - `Tech.ngspice_id` stays as it is (`""` under Spectre). The Spectre version reaches the technology revision and the probe key through `transient_backend.identity`, so `cache.run_settings` gains no key.

- [ ] **Step 1: Write the failing tests.** `_tools(monkeypatch, *names)` patches `shutil.which` to know only `names`. It also patches `tech.ngspice_identity`, `tech.magic_identity` and `spectre.spectre_identity` (where `tech` imports it) to return fixed strings, so that no tool runs.

```python
def test_simulator_defaults_to_ngspice(tmp_path):
    assert load_config(CONFIG).simulator == "ngspice"
    absent = _config_copy(tmp_path, r'^simulator = "ngspice"\n', "")
    assert load_config(absent).simulator == "ngspice"

def test_an_unknown_simulator_is_refused(tmp_path):
    with pytest.raises(ConfigError, match=r"spice\.simulator must be one of ngspice, spectre"):
        load_config(config_with_key(tmp_path, "spice.simulator", "hspice"))

def test_a_spectre_config_needs_spectre_not_ngspice(tmp_path, monkeypatch):
    _tools(monkeypatch, "spectre")
    tech = load_tech(_spectre_config(tmp_path), cache_dir=tmp_path / "c",
                     wire_rc_backend=FakeWireRCBackend())
    assert tech.transient_backend.name == "spectre" and tech.ngspice_id == ""

def test_a_spectre_config_without_spectre_names_it(tmp_path, monkeypatch):
    _tools(monkeypatch)
    with pytest.raises(ConfigError, match="spectre is not on the PATH"):
        load_tech(_spectre_config(tmp_path), cache_dir=tmp_path / "c",
                  wire_rc_backend=FakeWireRCBackend())

def test_the_default_config_needs_ngspice_not_spectre(tmp_path, monkeypatch):
    _tools(monkeypatch, "ngspice")
    tech = load_tech(CONFIG, cache_dir=tmp_path / "c", wire_rc_backend=FakeWireRCBackend())
    assert tech.transient_backend.name == "ngspice"

def test_a_spectre_config_refuses_osdi_at_load(tmp_path, monkeypatch):
    _tools(monkeypatch, "spectre")
    with pytest.raises(ConfigError, match=r"spice\.osdi"):
        load_tech(_spectre_config(tmp_path, keep_osdi=True), cache_dir=tmp_path / "c",
                  wire_rc_backend=FakeWireRCBackend())

def test_begin_run_refreshes_the_spectre_identity(tmp_path, monkeypatch):
    # identity "v1" at load, "v2" after; tech.for_run().transient_backend.identity == "spectre:v2"

# tests/test_cache.py
def test_the_simulator_reaches_the_probe_key_and_the_revision(pdk, tmp_path):
    # the same route and n under ngspice and under spectre (osdi=()): different probe
    # keys and technology revisions; two spectre identities: different keys too
```

  `_spectre_config(tmp_path, keep_osdi=False)` writes a demo config copy with `simulator = "spectre"` and, unless `keep_osdi` is set, `osdi = []`.

- [ ] **Step 2: Run them to verify they fail.**
Run: `uv run pytest tests/test_tech.py tests/test_config.py tests/test_cache.py -k "simulator or spectre" -v`
Expected: FAIL, because `Config` has no field `simulator`.

- [ ] **Step 3: Implement it.**
  - `load_tech` picks the default transient backend from `cfg.simulator`.
  - It requires `backend.tool` when the backend `requires_tools`.
  - It requires `magic` when the wire backend `requires_tools` or `needs_gds_extraction(cfg, catalog)` is True.
  - It checks Spectre's OSDI rule before any tool runs.
  - `begin_run` calls `transient_backend.refresh_identity(cancel)` when the backend `requires_tools`, then sets `self.ngspice_id = getattr(self.transient_backend, "ngspice_id", "")`.
  - The existing `test_begin_run_refreshes_tool_backend_identities` and `test_load_tech_*` tests must pass unchanged.

- [ ] **Step 4: Run them to verify they pass**, together with the backend and golden tests.
Run: `uv run pytest tests/test_tech.py tests/test_config.py tests/test_cache.py tests/test_backends.py tests/test_golden_probe_inputs.py -v`
Expected: all PASS, with the golden files untouched.

---

### Task 6: Via resistance through the wire-RC backend

**Files:**
- Modify: `src/longhaul/techlef.py`:
  - `LayerStack.cut_ohms: tuple[float | None, ...] = ()`, parallel to `cuts`, filled by `read_tech_lef` from each cut layer's `cut_resistance` (the LEF `RESISTANCE` per cut, in ohms);
  - `LayerStack.cut_ohm(cut: str) -> float | None`.
- Modify: `src/longhaul/wire_rc.py`:
  - `WireRCBackend.via_cut_ohm`, a concrete default;
  - `magic_via_cut_ohm`;
  - the Magic override.
- Modify: `src/longhaul/model.py`:
  - `via_stack_ohm` takes a per-cut function;
  - `wire_model` keeps Magic's contact rules;
  - `wire_from_backend` asks the backend.
- Modify: `src/longhaul/solve.py` (the restorer down-via at about line 500 goes through `tech.via_cut_ohm`)
- Modify: `src/longhaul/tech.py` (`Tech.via_cut_ohm`; `_check_vias` at load and in `begin_run`)
- Modify: `tests/test_solve.py` (the two `via_stack_ohm` calls near line 478 move to the new signature)
- Test: `tests/test_techlef.py`, `tests/test_backends.py`, `tests/test_tech.py`

**Interfaces:**
- Produces:
  - `WireRCBackend.via_cut_ohm(self, cfg: Config, pvt: Pvt, cut_layer: str, stack: LayerStack, rules: MagicRules | None = None) -> float`. This is the resistance of one cut, in ohms. The default returns `stack.cut_ohm(cut_layer)`; when that is None, it raises `ConfigError(f"the tech LEF {cfg.lef_files[0]} gives cut layer {cut_layer} no RESISTANCE, and wire RC backend {self.name} supplies none")`. A site backend overrides this method to supply its own values, for example corner-dependent ones.
  - `wire_rc.magic_via_cut_ohm(cfg: Config, cut_layer: str, rules: MagicRules) -> float`: `rules.contact(cfg.rc_corner, cfg.magic_vias[cut_layer]) / 1000.0`, today's per-cut value. `MagicWireRCBackend.via_cut_ohm` returns it, reading the rules from `cfg.magic_tech` when `rules` is None. `AnalyticalWireRCBackend` inherits the LEF default.
  - `model.via_stack_ohm(cut_ohm: Callable[[str], float], stack: LayerStack, pin_layer: str, layer: str, cuts: int) -> float`: the sum of `cut_ohm(cut)` over `stack.vias_between(pin_layer, layer)`, divided by `cuts`.
  - `Tech.via_cut_ohm(cut: str) -> float`: `self.wire_rc_backend.via_cut_ohm(self.cfg, self.pvt, cut, self.stack, self.rules)`.
  - `tech._check_vias(cfg, pvt, stack, rules, backend) -> None`: asks the backend for every cut in `stack.cuts`. A value that is not positive and finite raises `ConfigError` naming the cut layer and `backend.name`.

- [ ] **Step 1: Write the failing tests.**

```python
# tests/test_techlef.py
def test_cut_resistance_comes_from_the_tech_lef():
    stack = read_tech_lef(DEMO_TECH_LEF)
    assert {c: stack.cut_ohm(c) for c in stack.cuts} == {
        "Via1": 20.0, "Via2": 20.0, "Via3": 20.0, "TopVia1": 4.0}

# tests/test_backends.py
def test_a_non_magic_backend_takes_via_resistance_from_the_lef(pdk):
    w = wire_from_backend(pdk.cfg, pdk.pvt, pdk.catalog, pdk.stack, None,
                          SiteWireRCBackend(), make_route(pdk))
    cuts = pdk.stack.vias_between("Metal1", make_route(pdk).layer)
    assert w.via_up_ohm == pytest.approx(sum(pdk.stack.cut_ohm(c) for c in cuts) / w.cuts)

def test_the_magic_backend_keeps_its_contact_rules(pdk):
    w = wire_from_backend(*pdk.model_args[:5], FakeWireRCBackend(), make_route(pdk))
    assert w.via_up_ohm == wire_model(*pdk.model_args, make_route(pdk), cap_fn=fake_cap).via_up_ohm

def test_a_cut_layer_without_lef_resistance_is_refused_at_load(tmp_path, monkeypatch):
    # copy the demo tech LEF with Via2's RESISTANCE line removed, point the config at it,
    # load with SiteWireRCBackend(): ConfigError naming Via2, the LEF file and "site"

def test_a_backend_can_supply_its_own_via_resistance(pdk):
    class Overlay(SiteWireRCBackend):
        def via_cut_ohm(self, cfg, pvt, cut_layer, stack, rules=None):
            return 7.0
    w = wire_from_backend(pdk.cfg, pdk.pvt, pdk.catalog, pdk.stack, None, Overlay(),
                          make_route(pdk))
    n = len(pdk.stack.vias_between("Metal1", make_route(pdk).layer))
    assert w.via_up_ohm == pytest.approx(7.0 * n / w.cuts)
```

  Add `SiteWireRCBackend` to `tests/helpers.py`. It is a plain `WireRCBackend` subclass, not a Magic one:
  - `name = "site"`, `identity = "site:test"`, `requires_tools = False`;
  - `supports_over_under_planes()` returns True;
  - `rc_per_um` returns `RCPerUm(0.05, 2e-16, 1.2e-16, 0.8e-16)` whatever the geometry;
  - it inherits the LEF via default.

- [ ] **Step 2: Run them to verify they fail.**
Run: `uv run pytest tests/test_techlef.py tests/test_backends.py tests/test_tech.py -k "cut or via" -v`
Expected: FAIL. `LayerStack` has no `cut_ohm`.

- [ ] **Step 3: Implement it.**
  - `load_tech` and `begin_run` call `_check_vias` once the wire backend exists.
  - `wire_model` passes `lambda cut: magic_via_cut_ohm(cfg, cut, rules)`, so the golden decks cannot move.
  - Update the two `via_stack_ohm` calls in `tests/test_solve.py` to `via_stack_ohm(tmp_tech.via_cut_ohm, tmp_tech.stack, …)`. Their expected values do not change, because `tmp_tech` uses the Magic backend's rules.

- [ ] **Step 4: Run them to verify they pass**, together with the model, solve and golden suites.
Run: `uv run pytest tests/test_techlef.py tests/test_backends.py tests/test_tech.py tests/test_model.py tests/test_solve.py tests/test_golden_probe_inputs.py -v`
Expected: all PASS, with the golden files untouched.

---

### Task 7: Select the wire-RC backend; Magic settings only for Magic

**Files:**
- Modify: `src/longhaul/config.py`:
  - `Config.rc_backend: str = "magic"`, from an optional `rc.backend`;
  - `magicrc`, `magic_tech`, `magic_style`, `rc_corner` and `tc_reference_c` become `| None`;
  - `magic_layers`, `magic_vias` and `tc1_ppm_per_k` may be empty;
  - all of them are required only when `rc_backend == "magic"`.
- Modify: `src/longhaul/cache.py` (`configured_file_keys` and `input_file_hashes` skip a `None` `magicrc` or `magic_tech`; `run_settings` is unchanged for the demo config)
- Modify: `src/longhaul/tech.py`:
  - `load_tech` builds the configured backend;
  - `_metadata` reads Magic rules only when `cfg.magic_tech` is set (`Tech.rules: MagicRules | None`), and runs `_check_mappings` only for the Magic backend;
  - GDS extraction refuses a missing `rc.magicrc`.
- Modify: `src/longhaul/model.py` (`wire_from_backend` checks the RC)
- Modify: `tests/helpers.py` (`site_wire_backend(cfg) -> SiteWireRCBackend`, the factory the configs below name)
- Test: `tests/test_tech.py`, `tests/test_backends.py`, `tests/test_config.py`

**Interfaces:**
- Consumes: `SiteWireRCBackend` and `_check_vias` (Task 6).
- Produces:
  - `tech.load_site_wire_backend(spec: str, cfg: Config) -> WireRCBackend`, which takes `"module:callable"`. Any of these raises a `ConfigError` naming `rc.backend` and the cause: an import failure, a missing attribute, an exception raised by the callable, or a result that is not a `WireRCBackend`.

- [ ] **Step 1: Write the failing tests.** `_site_config(tmp_path, *, simulator="ngspice", lpe_gds=False, magicrc=False)` writes a demo config copy in which:
  - `[rc]` holds only `backend = "helpers:site_wire_backend"`, plus `magicrc` when asked;
  - `[spice] simulator` is set;
  - `osdi = []` under Spectre;
  - with `lpe_gds`, `[spice.lpe]` has `prebuilt = []` and `gds` pointing at an existing empty file, so that a cell needs extraction.

```python
def test_a_site_backend_needs_no_magic_and_no_magic_keys(tmp_path, monkeypatch):
    _tools(monkeypatch, "ngspice")
    tech = load_tech(_site_config(tmp_path), cache_dir=tmp_path / "c")
    assert tech.magic_id == "" and tech.rules is None
    assert tech.wire_rc_backend.name == "site"

def test_spectre_with_a_site_backend_needs_neither_ngspice_nor_magic(tmp_path, monkeypatch):
    _tools(monkeypatch, "spectre")
    tech = load_tech(_site_config(tmp_path, simulator="spectre"), cache_dir=tmp_path / "c")
    assert (tech.transient_backend.name, tech.wire_rc_backend.name) == ("spectre", "site")

@pytest.mark.parametrize("key", ["magicrc", "magic_tech", "magic_style", "corner",
                                 "tc_reference_c", "magic_layers", "magic_vias",
                                 "tc1_ppm_per_k"])
def test_the_magic_backend_requires_each_magic_key(tmp_path, key):
    with pytest.raises(ConfigError, match=rf"rc\.{key}"):
        load_config(_config_without(tmp_path, f"rc.{key}"))

def test_gds_extraction_needs_magicrc_under_a_site_backend(tmp_path, monkeypatch):
    _tools(monkeypatch, "ngspice", "magic")
    with pytest.raises(ConfigError, match=r"rc\.magicrc"):
        load_tech(_site_config(tmp_path, lpe_gds=True), cache_dir=tmp_path / "c")

def test_gds_extraction_needs_magic_under_a_site_backend(tmp_path, monkeypatch):
    _tools(monkeypatch, "ngspice")
    with pytest.raises(ConfigError, match="magic is not on the PATH"):
        load_tech(_site_config(tmp_path, lpe_gds=True, magicrc=True), cache_dir=tmp_path / "c")

@pytest.mark.parametrize("spec", ["no_such_module:make", "helpers:no_such_name", "helpers:route"])
def test_a_bad_site_backend_names_rc_backend(tmp_path, spec):
    with pytest.raises(ConfigError, match=r"rc\.backend"):
        load_tech(_site_config(tmp_path, backend=spec), cache_dir=tmp_path / "c")

def test_an_rc_backend_that_is_neither_form_is_refused(tmp_path):
    with pytest.raises(ConfigError, match=r"rc\.backend.*magic.*module:callable"):
        load_config(config_with_key(tmp_path, "rc.backend", "analytical"))

# tests/test_backends.py
@pytest.mark.parametrize("bad", [0.0, -1.0, float("nan"), float("inf")])
def test_a_backend_that_returns_unusable_rc_is_refused(pdk, bad):
    # a SiteWireRCBackend subclass whose rc_per_um returns RCPerUm(bad, 1e-16, 1e-16, 0.0)
    with pytest.raises(ConfigError, match=r"wire RC backend .* returned"):
        wire_from_backend(pdk.cfg, pdk.pvt, pdk.catalog, pdk.stack, None, BadBackend(),
                          make_route(pdk))
```

  `_site_config` takes `backend="helpers:site_wire_backend"` as a keyword too. `_config_without(tmp_path, key)` removes that key's line, or its whole table for the three maps, from a demo config copy. The `helpers:route` case is any attribute that is not a backend factory; use whatever non-factory name `tests/helpers.py` has.

- [ ] **Step 2: Run them to verify they fail.**
Run: `uv run pytest tests/test_tech.py tests/test_backends.py tests/test_config.py -k "site or magic_key or unusable or rc_backend or gds_extraction or neither" -v`
Expected: FAIL. `rc.backend` is not read, and the Magic keys are required.

- [ ] **Step 3: Implement it.**
  - `rc.backend` accepts `"magic"` or text containing `:`. Anything else is refused, listing both forms.
  - `config.validate` checks `rc.tc_reference_c` only when it is set.
  - The `wire_from_backend` check runs on every backend, Magic included. The Magic and analytical backends pass it today, and their tests must stay green.
  - `Tech.cap` keeps assuming Magic: nothing outside the tests calls it.

- [ ] **Step 4: Run them to verify they pass**, together with the backend, cache and golden suites.
Run: `uv run pytest tests/test_tech.py tests/test_backends.py tests/test_cache.py tests/test_config.py tests/test_golden_probe_inputs.py -v`
Expected: all PASS, with the golden files untouched.

---

### Task 8: Port names match regardless of case

ngspice ignores case, and Spectre's SPICE mode lower-cases everything, but longhaul compares a netlist's ports with the catalog's exactly. A cell view whose extractor wrote `vdd` where the catalog says `VDD` is therefore refused, although both simulators would accept it. Cell names are already matched regardless of case; this task makes port names match the same way.

**Files:**
- Modify: `src/longhaul/lpe.py` (`reorder_subckt_ports`)
- Modify: `src/longhaul/lpe_library.py` (`_definition_lines`)
- Modify: `src/longhaul/tech.py` (the port check that raises "the netlist must declare the catalog's ports in the catalog's order")
- Modify: `README.md` (one sentence in the multi-cell libraries section)
- Test: `tests/test_lpe_library.py`, `tests/test_tech.py`

**Interfaces:** no new names. The behavior changes in three ways:
- A netlist port matches a catalog port when their lower-cased names are equal.
- A reordered `.subckt` header keeps the netlist's own spelling of each port.
- A catalog port that matches two netlist ports (for example `VDD` and `vdd`) is a `ConfigError` naming the cell and both spellings.

A missing port is still reported in the catalog's spelling.

- [ ] **Step 1: Write the failing tests.**

```python
# tests/test_lpe_library.py
def test_ports_match_regardless_of_case(tmp_path):
    text = _lib(tmp_path).view("BUF_X1", ("y", "a", "vdd", "vss"))
    assert ".subckt BUF_X1 Y A VDD VSS" in text  # same order: the header stays as written

def test_a_reordered_header_keeps_the_netlists_spelling(tmp_path):
    text = _lib(tmp_path).view("BUF_X1", ("a", "y", "vdd", "vss"))
    assert ".subckt BUF_X1 A Y VDD VSS" in text and "R1 A Y 10" in text

def test_ports_that_differ_only_in_case_are_refused(tmp_path):
    # SMALL with " vdd" appended to the BUF_X1 header, written the way _lib writes SMALL
    with pytest.raises(ConfigError, match=r"BUF_X1.*VDD.*vdd"):
        ...view("BUF_X1", PORTS)

# tests/test_tech.py
def test_a_netlist_whose_ports_differ_only_in_case_is_accepted(tmp_path):
    # the prebuilt-netlist setup of
    # test_a_netlist_with_other_ports_names_the_file_and_both_port_lists, with the
    # catalog's ports lower-cased in the .subckt line: the netlist is accepted
```

- [ ] **Step 2: Run them to verify they fail.**
Run: `uv run pytest tests/test_lpe_library.py tests/test_tech.py -k "case" -v`
Expected: the new tests FAIL with "missing ports" or "must declare the catalog's ports". `test_lookup_is_case_insensitive` already passes.

- [ ] **Step 3: Implement it** in the three places named under Files. A view that loaded before this change must produce the same text, so no golden file and no existing view moves.

- [ ] **Step 4: Run them to verify they pass**, together with the LPE, tech and golden suites.
Run: `uv run pytest tests/test_lpe_library.py tests/test_tech.py tests/test_golden_probe_inputs.py -v`
Expected: all PASS, with the golden files untouched.

---

### Task 9: LSF workers run Spectre requests; docs

**Files:**
- Modify: `src/longhaul/farm_worker.py`:
  - `REQUEST_VERSION = RESPONSE_VERSION = 2`;
  - each attempt carries its measures and waveform;
  - backend dispatch;
  - the response field `"simulator"` replaces `"ngspice"`.
- Modify: `src/longhaul/lsf.py` (`_prepare` serializes the measures; `_validate` compares `"simulator"`; the constructor's `ngspice_id` becomes `simulator_id`)
- Modify: `src/longhaul/execution.py` (`ProbeJob.ngspice_identity` becomes `simulator_identity`; `_lsf_executor` passes `tech.transient_backend.simulator_identity`)
- Modify: `src/longhaul/probe.py` (`ProbeJob(... simulator_identity=tech.transient_backend.simulator_identity)`)
- Modify: `src/longhaul/measure.py` (`measure_to_json(m) -> dict`, `measure_from_json(d) -> Measure`, and the same pair for `Signal`)
- Modify: `README.md`
- Test: `tests/test_farm_worker.py`, `tests/test_lsf.py`, `tests/test_measure.py`

**Interfaces:**
- Consumes: everything above.
- Produces: `farm_worker.run_request(request_path, response_path, *, backends=None) -> int`. `backends` maps a backend name to `(run_deck_fn, identity_fn)`. The default is `{"ngspice": (ngspice.run_deck, ngspice_identity), "spectre": (spectre.run_spectre_deck, spectre_identity)}`. This replaces the `run_deck_fn`/`identity_fn` keywords. Update the existing worker tests to pass `backends={"ngspice": (fake_run, fake_id)}`.

- [ ] **Step 1: Write the failing tests.**

```python
def test_measures_round_trip_through_json():
    for m in _deck_measures():  # every kind, from a real deck
        assert measure_from_json(json.loads(json.dumps(measure_to_json(m)))) == m

def test_a_spectre_request_runs_on_the_spectre_backend(tmp_path):
    # request with backend "spectre:fake" and serialized measures; backends={"spectre":
    # (fake_run, lambda: "fake")}: fake_run receives a Deck whose measures equal the
    # request's, and the response's "simulator" is "fake"

def test_an_unknown_backend_is_still_refused(tmp_path):
    # backend "hspice:x" -> exit 2, stderr names the supported backends (ngspice, spectre)

# tests/test_lsf.py
def test_a_response_from_another_simulator_build_is_refused(tmp_path):
    # executor with simulator_id "spectre-A"; response "simulator": "spectre-B" ->
    # SimulationFailed "another simulator"
```

- [ ] **Step 2: Run them to verify they fail.**
Run: `uv run pytest tests/test_farm_worker.py tests/test_lsf.py tests/test_measure.py -v`
Expected: the new tests FAIL. Then update the existing worker and LSF tests for the renamed fields and the `backends` keyword.

- [ ] **Step 3: Implement it.** The worker rebuilds `Deck(..., measures=..., waveform=...)` from each attempt. The request's `"backend"` prefix (before `:`) selects the pair from `backends`, and the response carries that pair's `identity_fn()`.

- [ ] **Step 4: Document it in the README.** Add a `### Simulators, wire RC and vias` subsection covering:
  - **Simulator:** `[spice] simulator`. `ngspice` is the default. `spectre` reads the deck in Spectre's SPICE mode: both simulators share the same SPICE cards (`.option`, `.lib`, `.include`, the elements, `.nodeset`, `.tran`); Spectre adds `.option probe`/`.probe` and one Spectre-language `options` line, and its measurements are computed in Python from the PSF waveforms. It is **not yet run against a real Spectre**. Link `docs/spectre-bringup.md` as the first-run checklist.
  - **Tool requirements:** which tool each choice requires.
  - **OSDI:** `spice.osdi` must be empty under Spectre.
  - **Wire RC:** `[rc] backend` (`magic` or `module:callable` on `PYTHONPATH`), and the site backend contract:
    - `rc_per_um` in SI units;
    - `via_cut_ohm`, optional, defaulting to the tech LEF's cut `RESISTANCE`;
    - an `identity` that changes whenever its data does;
    - `requires_tools = False`.
    
    Then the RC and via checks.
  - **Config rules:** every other `[rc]` key is Magic's and is needed only when Magic runs; GDS extraction needs `rc.magicrc` and Magic.
  - **LSF:** workers run either simulator.

- [ ] **Step 5: Run the full suite, the slow tests and ruff.**
Run: `QT_QPA_PLATFORM=offscreen uv run pytest -q`, then `uv run pytest -m slow -q`, then `uv run ruff check` and `ty check` on every touched file.
Expected: every test passes, no golden file changes (Task 3 already settled them), and neither ruff nor ty reports a new finding.

- [ ] **Step 6: Stop without committing.** Report the changed files and the test counts.

## Out of Scope

- Running against a real Spectre installation. The first real run follows `docs/spectre-bringup.md`.
- Spectre-native circuits (`simulator lang=spectre` element lines), Spectre measurement statements, and Spectre's own DSPF stitching (`spf=`).
- Selecting the analytical wire backend from config. It invents its constants, which the issue forbids.
- Renaming `Tech.ngspice_id` or the `run_settings` key `ngspice_id`.
- A cap-table or other file-format wire backend inside longhaul. Site data reaches longhaul only through a `module:callable` backend.
