"""Spectre decks and the Spectre transient backend"""

import os
from dataclasses import replace

import pytest
from helpers import assert_ir_drops_match, fake_cap, fake_tech, route

from longhaul.deck import (
    AccuracyMode,
    build_circuit,
    render_ngspice,
    render_shared,
    spice_signal,
)
from longhaul.errors import ConfigError, SimulationFailed
from longhaul.measure import saved_signals
from longhaul.model import end_spec, wire_model
from longhaul.ngspice import RunOutput
from longhaul.psf import write_psf_ascii
from longhaul.spectre import (
    SpectreTransientBackend,
    build_spectre_deck,
    render_spectre,
    spectre_identity,
)
from longhaul.transient import NgspiceTransientBackend


def _circuit(pdk):
    cfg = replace(pdk.cfg, osdi=())
    r = route(pdk, family="buf", drive=4)
    wire = wire_model(*pdk.model_args, r, cap_fn=fake_cap)
    end = end_spec(cfg, pdk.catalog, r)
    cells = [pdk.catalog.get(r.vth, r.family, r.drive)]
    if end.cell is not None:
        cells.append(end.cell)
    return build_circuit(cfg, pdk.pvt, pdk.th, pdk.catalog, r, wire, 3, "rise", end=end,
                         netlists={c.name: cfg.netlists[0] for c in cells},
                         drive_ohms=1000.0)


def test_both_decks_carry_the_shared_cards_unchanged(pdk):
    circuit = _circuit(pdk)
    shared = render_shared(circuit)
    header = list(circuit.header)
    assert shared[:len(header)] == header
    cards = shared[len(header):]
    assert cards[0].startswith("* Temperature and transistor models:")
    assert cards[1].startswith(".option TEMP=") and cards[-1].startswith(".tran ")
    for text in (render_ngspice(circuit, pdk.cfg.osdi), render_spectre(circuit)):
        lines = text.splitlines()
        assert lines[1:1 + len(header)] == header
        at = lines.index(cards[0])
        assert lines[at:at + len(cards)] == cards


def test_ngspice_runs_the_shared_tran_card(pdk):
    circuit = _circuit(pdk)
    lines = render_ngspice(circuit, pdk.cfg.osdi).splitlines()
    after = lines.index(render_shared(circuit)[-1]) + 1
    assert lines[after:after + 2] == [".control", "run"]
    assert not any(line.startswith("tran ") for line in lines)


def test_ngspice_search_applies_its_preset_after_configured_options(pdk):
    circuit = replace(_circuit(pdk), waveform=(), deck_lines=(".options reltol=1e-6",))
    deck = NgspiceTransientBackend("fake").build_search_deck(
        pdk.cfg, circuit, max_tran_ns=0.5, accuracy=AccuracyMode.VERY_LOW)
    text = deck.text
    assert deck.accuracy == AccuracyMode.VERY_LOW and deck.tran_step_ps == 40
    assert text.index(".options reltol=1e-6") < text.index(".options reltol=0.01")
    assert text.index("\noption reltol=0.01") < text.index("\nrun\n")
    assert "wrdata" not in text


def test_search_refuses_a_backend_without_the_requested_mode(pdk, monkeypatch):
    backend = NgspiceTransientBackend("fake")
    monkeypatch.setattr(backend, "search_accuracy_modes", frozenset())
    with pytest.raises(ConfigError, match="does not support search accuracy 'very_low'"):
        backend.build_search_deck(pdk.cfg, _circuit(pdk), max_tran_ns=0.5,
                                  accuracy=AccuracyMode.VERY_LOW)


@pytest.mark.parametrize(("configured", "search_args", "analysis_option"), [
    (("+mt=4",), ("+mt=4",), "errpreset=liberal reltol=0.01"),
    (("++aps=conservative", "+mt=4"), ("+mt=4", "++aps=liberal"), "errpreset=liberal"),
    (("+preset=cx", "+mt=4", "-preset_override=reltol"),
     ("+mt=4", "+preset=vx", "+postlpreset=vx", "-preset_override=maxstep"), ""),
])
def test_spectre_search_applies_its_preset_only_to_search_decks(
        pdk, tmp_path, monkeypatch, configured, search_args, analysis_option):
    from longhaul.deck import deck_from_circuit

    monkeypatch.delenv("spectre_DEFAULTS", raising=False)
    monkeypatch.delenv("SPECTRE_DEFAULTS", raising=False)
    calls = []

    def fake_run(_deck, _path, _cancel, simulator_args=()):
        calls.append(simulator_args)
        return RunOutput({}, "", 0.0)

    monkeypatch.setattr("longhaul.spectre.run_spectre_deck", fake_run)
    cfg = replace(pdk.cfg, osdi=())
    circuit = replace(_circuit(pdk), waveform=())
    backend = SpectreTransientBackend("fake", simulator_args=configured)
    coarse = backend.build_search_deck(cfg, circuit, max_tran_ns=0.5,
                                       accuracy=AccuracyMode.VERY_LOW)
    assert coarse.accuracy == AccuracyMode.VERY_LOW and coarse.tran_step_ps == 50
    analysis = next(line for line in coarse.text.splitlines() if line.startswith("timeSweep tran"))
    assert "maxstep=50p" in analysis
    if analysis_option:
        assert analysis_option in analysis
    else:
        assert "errpreset" not in analysis
    assert "\n.tran " not in coarse.text
    fine = deck_from_circuit(circuit, render_spectre(circuit))
    backend.run_deck(coarse, tmp_path, None)
    backend.run_deck(fine, tmp_path, None)
    assert calls == [search_args, configured]
    # A farm request carries the same options (the worker never sees the tag).
    assert backend.args_for_deck(coarse) == search_args
    assert backend.args_for_deck(fine) == configured


def test_spectre_adds_only_its_own_lines_after_the_shared_cards(pdk):
    circuit = _circuit(pdk)
    lines = render_spectre(circuit).splitlines()
    assert lines[0].startswith("* longhaul ")
    assert lines[1:1 + len(render_shared(circuit))] == render_shared(circuit)
    probe = " ".join(spice_signal(s) for s in saved_signals(circuit.measures, circuit.waveform))
    from longhaul.meas_dialect import NGSPICE

    tail = [
        "* Saved signals: every node and current a measurement or the waveform reads.",
        ".option probe", f".probe tran {probe}",
        "* Measurements: longhaul evaluates these in Python from the saved waveforms (PSF);",
        "* they are listed here in ngspice meas syntax for reference only:"]
    notes = dict(circuit.measure_notes)
    for measure in circuit.measures:
        tail += list(notes.get(measure.name, ()))
        tail.append("*   " + NGSPICE.render(measure))
    tail += ["* Print 12 significant digits, so the Python measurements match ngspice's.",
             "simulator lang=spectre", 'lhopts options precision="%.12g"',
             "simulator lang=spice", ".end"]
    assert lines[1 + len(render_shared(circuit)):] == tail
    assert "i(vsense)" in probe and "v(in)" in probe


def test_osdi_modules_are_refused_under_spectre(pdk):
    cfg = pdk.cfg  # its own osdi
    r = route(pdk, family="buf", drive=4)
    wire = wire_model(*pdk.model_args, r, cap_fn=fake_cap)
    end = end_spec(cfg, pdk.catalog, r)
    cells = [pdk.catalog.get(r.vth, r.family, r.drive), end.cell]
    with pytest.raises(ConfigError, match=r"spice\.osdi"):
        build_spectre_deck(cfg, pdk.pvt, pdk.th, pdk.catalog, r, wire, 3, "rise", end=end,
                           netlists={c.name: cfg.netlists[0] for c in cells if c is not None},
                           drive_ohms=1000.0)


_FAKE_SPECTRE = """#!/bin/sh
for a in "$@"; do
  if [ "$a" = "-W" ]; then
    {diagnostics}
    echo "{banner}" {banner_to}; exit 0
  fi
done
{pause}last=""; raw=""; prev=""
for a in "$@"; do
  if [ "$prev" = "-raw" ]; then raw="$a"; fi
  prev="$a"; last="$a"
done
case "$last" in *.sp) ;; *) exit 2 ;; esac
mkdir -p "$raw"
cp "{psf}" "$raw/{out_name}"
echo "spectre completes with 0 errors"
exit {code}
"""


def _fake_spectre(tmp_path, monkeypatch, psf, code=0, out_name="timeSweep.tran",
                  banner="sub-version 23.1.0.063.isr8 64bit (fake)", banner_to="",
                  pause="", diagnostics=""):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    script = bin_dir / "spectre"
    script.write_text(_FAKE_SPECTRE.format(psf=psf, out_name=out_name, code=code,
                                           banner=banner, banner_to=banner_to,
                                           pause=pause, diagnostics=diagnostics))
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    return script


def _spectre_deck(pdk, r=None):
    cfg = replace(pdk.cfg, osdi=())
    r = r or route(pdk, family="buf", drive=4)
    wire = wire_model(*pdk.model_args, r, cap_fn=fake_cap)
    end = end_spec(cfg, pdk.catalog, r)
    cells = [pdk.catalog.get(r.vth, r.family, r.drive)]
    if end.cell is not None:
        cells.append(end.cell)
    return build_spectre_deck(cfg, pdk.pvt, pdk.th, pdk.catalog, r, wire, 3, "cycle", end=end,
                              netlists={c.name: cfg.netlists[0] for c in cells},
                              drive_ohms=1000.0)


def test_spectre_deck_timeout_names_the_key_and_zero_disables(
        pdk, tmp_path, monkeypatch):
    deck = _spectre_deck(pdk)
    _fake_spectre(tmp_path, monkeypatch, tmp_path / "missing.tran",
                  pause="sleep 30\n")
    work = tmp_path / "timeout"
    with pytest.raises(
            SimulationFailed,
            match=r"timed out after 0\.01 min \(spice\.deck_timeout_min; 0 = no limit\)"
    ) as error:
        SpectreTransientBackend("fake", deck_timeout_min=0.01).run_deck(
            deck, work, None)
    assert "spectre" in str(error.value) and "cycle deck" in str(error.value)
    assert work / "cycle.log" in error.value.log_paths

    psf = _ideal_psf(pdk, tmp_path, deck=deck)
    _fake_spectre(tmp_path, monkeypatch, psf, pause="sleep 0.25\n")
    with pytest.raises(SimulationFailed, match=r"spice\.deck_timeout_min"):
        SpectreTransientBackend("fake", deck_timeout_min=0.001).run_deck(
            deck, tmp_path / "tiny", None)
    out = SpectreTransientBackend("fake", deck_timeout_min=0).run_deck(
        deck, tmp_path / "none", None)
    assert out.values["at1_rise"] - out.values["a_rise"] == pytest.approx(
        10e-12, rel=1e-6)


def test_spectre_backend_passes_the_configured_deck_timeout(tmp_path, monkeypatch):
    from longhaul import spectre as spectre_mod

    seen = []

    def fake_run(_deck, _path, _cancel, simulator_args=(), deck_timeout_min=10.0):
        seen.append(deck_timeout_min)
        return RunOutput({}, "", 0.0)

    from longhaul.deck import Deck

    monkeypatch.setattr(spectre_mod, "run_spectre_deck", fake_run)
    deck = Deck("* x\n", "cycle", 1, 1e-9, (), 1.0)
    SpectreTransientBackend("fake", deck_timeout_min=0).run_deck(deck, tmp_path, None)
    assert seen == [0.0]


def _ideal_psf(pdk, tmp_path, held=False, deck=None):
    """Ideal cycle ramps: in rises at 0.1 and 20.1 ns and falls at 10.1 and
    30.1 ns, each over 50 ps, stage k delayed 10k ps on every edge."""
    vdd = pdk.pvt.voltage
    times = [i * 1e-12 for i in range(41001)]

    def level(t, delay_ps):
        edges = [(base + delay_ps * 1e-12, edge) for base, edge in
                 ((0.1e-9, "rise"), (10.1e-9, "fall"), (20.1e-9, "rise"), (30.1e-9, "fall"))]
        value = 0.0
        for start, edge in edges:
            if t <= start:
                break
            frac = min(1.0, (t - start) / 50e-12)
            value = vdd * frac if edge == "rise" else vdd * (1 - frac)
        return value

    def both(delay_ps):
        return [level(t, delay_ps) for t in times]

    traces = {"in": both(0), "p1": both(10), "p2": both(20), "p3": both(30),
              "eo": both(40), "vsense:p": [1e-6] * len(times)}
    # The IR measures read each cell's own output pin and its two rail nodes;
    # the cycle deck's waveform also carries the neighbor runs.
    for k in (1, 2, 3):
        traces[f"o{k}"] = both(10 * k)
        traces[f"vp{k}"] = [vdd - 0.01 * k] * len(times)
        traces[f"vg{k}"] = [0.005 * k] * len(times)
    for name in ("lsrc", "lw3", "rsrc", "rw3"):
        traces[name] = both(10)
    if deck is not None:
        for signal in deck.waveform:
            traces.setdefault(signal.name, both(10))
    if held:
        held_names = ["p1", "p2", "p3", "eo", "o1", "o2", "o3", "lsrc", "lw3",
                      "rsrc", "rw3"]
        if deck is not None:
            held_names += [s.name for s in deck.waveform]
        for name in held_names:
            traces[name] = [0.0] * len(times)
    path = tmp_path / "ideal.tran"
    write_psf_ascii(path, times, traces)
    return path


def _run_ideal(pdk, tmp_path, monkeypatch, out_name="timeSweep.tran", held=False):
    deck = _spectre_deck(pdk)
    _fake_spectre(tmp_path, monkeypatch, _ideal_psf(pdk, tmp_path, held, deck),
                  out_name=out_name)
    work = tmp_path / "work"
    out = SpectreTransientBackend("fake").run_deck(deck, work, None)
    return out, work


def test_a_spectre_probe_log_file_never_names_ngspice(pdk, tmp_path, monkeypatch):
    # A Spectre run's log (the study file every logger writes to) must not
    # mention ngspice anywhere: not in probe/solve lines, not in the tool
    # runner's verbose lines, not in logger names. The serialized
    # `ngspice_runs` field is a record schema, not logging, and stays.
    from longhaul.logging_setup import study_log_context
    from longhaul.probe import simulate
    from longhaul.sides import SideRoutes

    r = route(pdk, family="buf", drive=4, sides=SideRoutes(period_ns=20.0))
    _fake_spectre(tmp_path, monkeypatch,
                  _ideal_psf(pdk, tmp_path, deck=_spectre_deck(pdk, r)))
    tech = fake_tech(pdk, tmp_path / "cache")
    tech.cfg = replace(pdk.cfg, osdi=(), simulator="spectre")
    tech.transient_backend = SpectreTransientBackend("fake")
    log_path = tmp_path / "study.log"
    with study_log_context(log_path):
        result = simulate(tech, r, 3)
    assert result.infeasible is None
    text = log_path.read_text()
    assert text  # the run really logged
    assert "spectre" in text.lower()  # through the Spectre path, not a stub
    assert "ngspice" not in text.lower()


def test_a_spectre_run_measures_from_the_psf_waveforms(pdk, tmp_path, monkeypatch):
    out, work = _run_ideal(pdk, tmp_path, monkeypatch)
    assert out.values["at1_rise"] - out.values["a_rise"] == pytest.approx(10e-12, rel=1e-6)
    assert out.values["i_init"] == pytest.approx(1e-6)
    assert (work / "cycle_wave_full.dat").read_text().splitlines()[0].split()[0] == "time"


def test_spectre_wave_file_has_every_waveform_signal(pdk, tmp_path, monkeypatch):
    from longhaul.measure import Signal

    base = _spectre_deck(pdk)
    _fake_spectre(tmp_path, monkeypatch, _ideal_psf(pdk, tmp_path, deck=base))
    deck = replace(base, waveform=base.waveform + (Signal("v", "p2"),))
    work = tmp_path / "work"
    SpectreTransientBackend("fake").run_deck(deck, work, None)
    lines = (work / "cycle_wave_full.dat").read_text().splitlines()
    assert lines[0].split() == ["time"] + [f"{s.kind}({s.name})" for s in deck.waveform]
    assert all(len(line.split()) == len(deck.waveform) + 1 for line in lines[1:])


def test_the_newer_output_name_is_read_too(pdk, tmp_path, monkeypatch):
    out, _work = _run_ideal(pdk, tmp_path, monkeypatch, out_name="timeSweep.tran.tran")
    assert out.values["at1_rise"] - out.values["a_rise"] == pytest.approx(10e-12, rel=1e-6)
    assert out.values["i_init"] == pytest.approx(1e-6)


def test_an_earlier_attempts_output_is_never_measured(pdk, tmp_path, monkeypatch):
    work = tmp_path / "work"
    stale = work / "cycle.raw" / "timeSweep.tran.tran"
    stale.parent.mkdir(parents=True)
    write_psf_ascii(stale, [0.0, 1e-12], {"in": [0.0, 1.0], "p1": [0.0, 0.0],
                                          "p2": [0.0, 0.0], "p3": [0.0, 0.0],
                                          "eo": [0.0, 0.0], "vsense:p": [0.0, 0.0],
                                          "o1": [0.0, 0.0], "o2": [0.0, 0.0],
                                          "o3": [0.0, 0.0]})
    out, _work = _run_ideal(pdk, tmp_path, monkeypatch)
    assert out.values["at1_rise"] - out.values["a_rise"] == pytest.approx(10e-12, rel=1e-6)
    assert not stale.exists()


def test_a_missing_output_file_lists_the_raw_directory(pdk, tmp_path, monkeypatch):
    with pytest.raises(SimulationFailed, match="other.tran"):
        _run_ideal(pdk, tmp_path, monkeypatch, out_name="other.tran")


def test_a_missing_optional_crossing_is_omitted_not_retried(pdk, tmp_path, monkeypatch):
    deck = _spectre_deck(pdk)
    _fake_spectre(tmp_path, monkeypatch, _ideal_psf(pdk, tmp_path, held=True, deck=deck))
    backend = SpectreTransientBackend("fake")
    _used, out = backend.run_with_retry(
        lambda t: replace(deck, tstop_s=t) if t else deck,
        tmp_path / "work", None, retries=1)
    # Cycle crossings are optional: a held stage omits them in one run.
    assert "at1_rise" not in out.values and out.runs == 1


def test_a_failing_spectre_names_its_log(pdk, tmp_path, monkeypatch):
    _fake_spectre(tmp_path, monkeypatch,
                   _ideal_psf(pdk, tmp_path, deck=_spectre_deck(pdk)), code=3)
    with pytest.raises(SimulationFailed, match=r"spectre exited with status 3.*cycle\.log"):
        SpectreTransientBackend("fake").run_deck(_spectre_deck(pdk), tmp_path / "work", None)


def test_the_spectre_identity_is_its_subversion_and_hash(tmp_path, monkeypatch):
    _fake_spectre(tmp_path, monkeypatch, _ideal_psf(_PdkStub, tmp_path))
    ident = spectre_identity()
    assert ident.startswith("sub-version 23.1.0.063.isr8 64bit (fake)") and "sha256=" in ident


def test_the_spectre_identity_takes_the_subversion_from_stderr(tmp_path, monkeypatch):
    # Spectre 24.1.0.078: `spectre -W` exits 0, prints nothing on stdout and the
    # banner on stderr.
    _fake_spectre(tmp_path, monkeypatch, _ideal_psf(_PdkStub, tmp_path),
                  banner="sub-version 24.1.0.078", banner_to=">&2")
    assert spectre_identity().startswith("sub-version 24.1.0.078 sha256=")


def test_spectre_identity_ignores_host_local_warnings_before_the_banner(
        tmp_path, monkeypatch):
    # cdnsEnvCheck can print host-local warnings on stdout before `-W`'s
    # sub-version line; they must not change the identity.
    _fake_spectre(tmp_path, monkeypatch, _ideal_psf(_PdkStub, tmp_path),
                  diagnostics='echo "cdnsEnvCheck: warning from this host"')
    monkeypatch.setenv("SPECTRE_DEFAULTS", "+aps")
    ident = spectre_identity()
    assert ident.startswith("sub-version 23.1.0.063.isr8 64bit (fake) sha256=")
    assert "cdnsEnvCheck" not in ident
    assert ident.endswith("SPECTRE_DEFAULTS=+aps")


def test_spectre_identity_finds_a_stderr_banner_beside_stdout_diagnostics(
        tmp_path, monkeypatch):
    _fake_spectre(tmp_path, monkeypatch, _ideal_psf(_PdkStub, tmp_path),
                  diagnostics='echo "cdnsEnvCheck: warning from this host"',
                  banner="sub-version 24.1.0.078", banner_to=">&2")
    ident = spectre_identity()
    assert ident.startswith("sub-version 24.1.0.078 sha256=")
    assert "cdnsEnvCheck" not in ident


@pytest.mark.parametrize("var", ["spectre_DEFAULTS", "SPECTRE_DEFAULTS"])
def test_site_default_options_are_part_of_the_spectre_identity(tmp_path, monkeypatch, var):
    # Spectre prepends these options to every run, so they can change any result.
    _fake_spectre(tmp_path, monkeypatch, _ideal_psf(_PdkStub, tmp_path))
    for name in ("spectre_DEFAULTS", "SPECTRE_DEFAULTS"):
        monkeypatch.delenv(name, raising=False)
    plain = spectre_identity()
    monkeypatch.setenv(var, "+aps")
    with_defaults = spectre_identity()
    assert with_defaults != plain and with_defaults.endswith(f"{var}=+aps")


class _PdkStub:
    class pvt:
        voltage = 1.08


@pytest.mark.slow
def test_spectre_output_built_from_ngspice_waveforms_measures_like_ngspice(pdk, tmp_path,
                                                                           monkeypatch):
    from longhaul.deck import build_deck
    from longhaul.ngspice import run_with_retry as ng_run_with_retry

    cfg = pdk.cfg
    r = route(pdk, length_um=2000.0, family="buf", drive=4, supply_pin_ohms=10.0,
              end_load=True)
    wire = wire_model(*pdk.model_args, r, cap_fn=fake_cap)
    end = end_spec(cfg, pdk.catalog, r)
    cells = [pdk.catalog.get(r.vth, r.family, r.drive)]
    if end.cell is not None:
        cells.append(end.cell)
    netlists = {c.name: cfg.netlists[0] for c in cells}
    ng_deck = build_deck(cfg, pdk.pvt, pdk.th, pdk.catalog, r, wire, 3, "cycle", end=end,
                         netlists=netlists, drive_ohms=1000.0)
    signals = saved_signals(ng_deck.measures, ng_deck.waveform)
    lines = ng_deck.text.replace("set wr_singlescale",
                                 "set wr_singlescale\nset numdgt=12").splitlines()
    at = next(i for i, line in enumerate(lines) if line.startswith("wrdata "))
    lines.insert(at + 1, "wrdata all.dat " + " ".join(spice_signal(s) for s in signals))
    ng_deck = replace(ng_deck, text="\n".join(lines) + "\n")

    ng_work = tmp_path / "ng"
    ng_work.mkdir()
    # The extra wrdata is spliced into this one text, so a longer stop time would
    # need a rebuilt deck: a missing measurement must fail here, not rerun the same text.
    _used, ng_out = ng_run_with_retry(lambda _: ng_deck, ng_work, None, retries=0)
    rows = []
    for line in (ng_work / "all.dat").read_text().splitlines():
        try:
            rows.append([float(part) for part in line.split()])
        except ValueError:
            continue
    times = [row[0] for row in rows]
    traces = {}
    for i, signal in enumerate(signals):
        name = signal.name if signal.kind == "v" else f"{signal.name.lower()}:p"
        traces[name] = [row[i + 1] for row in rows]
    psf_path = tmp_path / "ng.tran"
    write_psf_ascii(psf_path, times, traces)
    _fake_spectre(tmp_path, monkeypatch, psf_path)

    sp_deck = _spectre_deck(pdk, r)
    sp_out = SpectreTransientBackend("fake").run_deck(sp_deck, tmp_path / "sp", None)
    for name in ng_out.values:
        # ngspice snaps a window's ends to its data points; the evaluating
        # backend interpolates them. The ground rail can sit near 0 V.
        rail = name.startswith(("irp_", "irg_"))
        rel = 0.0 if rail else 1e-2 if name in ("i_init", "q_rise", "q_fall") else 1e-3
        assert sp_out.values[name] == pytest.approx(
            ng_out.values[name], rel=rel, abs=5e-4 if rail else 0.0), name
    assert_ir_drops_match(sp_out.values, ng_out.values, pdk.pvt.voltage)


@pytest.mark.slow
def test_spectre_measures_an_active_cycle_like_ngspice(pdk, tmp_path, monkeypatch):
    from longhaul.deck import build_deck
    from longhaul.ngspice import run_with_retry as ng_run_with_retry
    from longhaul.sides import SideRoutes

    cfg = pdk.cfg
    sides = SideRoutes(period_ns=20.0, mode="opposite", stagger=0.25)
    r = route(pdk, length_um=2000.0, family="buf", drive=4, supply_pin_ohms=10.0,
              sides=sides)
    wire = wire_model(*pdk.model_args, r, cap_fn=fake_cap)
    end = end_spec(cfg, pdk.catalog, r)
    cells = [pdk.catalog.get(r.vth, r.family, r.drive)]
    if end.cell is not None:
        cells.append(end.cell)
    netlists = {c.name: cfg.netlists[0] for c in cells}
    ng_deck = build_deck(cfg, pdk.pvt, pdk.th, pdk.catalog, r, wire, 3, "cycle", end=end,
                         netlists=netlists, drive_ohms=1000.0)
    assert ng_deck.edge == "cycle"
    signals = saved_signals(ng_deck.measures, ng_deck.waveform)
    lines = ng_deck.text.replace("set wr_singlescale",
                                 "set wr_singlescale\nset numdgt=12").splitlines()
    at = next(i for i, line in enumerate(lines) if line.startswith("wrdata "))
    lines.insert(at + 1, "wrdata all.dat " + " ".join(spice_signal(s) for s in signals))
    ng_deck = replace(ng_deck, text="\n".join(lines) + "\n")

    ng_work = tmp_path / "ng"
    ng_work.mkdir()
    _used, ng_out = ng_run_with_retry(lambda _: ng_deck, ng_work, None, retries=0)
    rows = []
    for line in (ng_work / "all.dat").read_text().splitlines():
        try:
            rows.append([float(part) for part in line.split()])
        except ValueError:
            continue
    times = [row[0] for row in rows]
    traces = {}
    for i, signal in enumerate(signals):
        name = signal.name if signal.kind == "v" else f"{signal.name.lower()}:p"
        traces[name] = [row[i + 1] for row in rows]
    psf_path = tmp_path / "ng.tran"
    write_psf_ascii(psf_path, times, traces)
    _fake_spectre(tmp_path, monkeypatch, psf_path)

    sp_cfg = replace(cfg, osdi=())
    sp_deck = build_spectre_deck(sp_cfg, pdk.pvt, pdk.th, pdk.catalog, r, wire, 3,
                                 "cycle", end=end, netlists=netlists, drive_ohms=1000.0)
    sp_out = SpectreTransientBackend("fake").run_deck(sp_deck, tmp_path / "sp", None)
    assert set(sp_out.values) == set(ng_out.values)
    for name in ng_out.values:
        rail = name.startswith(("irp_", "irg_"))
        rel = (0.0 if rail
               else 1e-2 if name in ("i_init", "q_rise", "q_fall") else 1e-3)
        assert sp_out.values[name] == pytest.approx(
            ng_out.values[name], rel=rel, abs=5e-4 if rail else 0.0), name
    assert_ir_drops_match(sp_out.values, ng_out.values, pdk.pvt.voltage)


# --- deck comments ------------------------------------------------------------


def test_a_spectre_deck_lists_every_measurement_as_a_comment(pdk):
    from longhaul.meas_dialect import NGSPICE

    circuit = _circuit(pdk)
    lines = render_spectre(circuit).splitlines()
    assert "* Saved signals: every node and current a measurement or the waveform " \
           "reads." in lines
    assert "* Measurements: longhaul evaluates these in Python from the saved " \
           "waveforms (PSF);" in lines
    assert "* they are listed here in ngspice meas syntax for reference only:" in lines
    assert "* Print 12 significant digits, so the Python measurements match ngspice's." \
        in lines
    for measure in circuit.measures:
        expected = "*   " + NGSPICE.render(measure)
        assert expected.startswith("*   meas tran ")
        assert lines.count(expected) == 1, measure.name
    assert any(line.startswith("* a_<edge>: in at 50%") for line in lines)
    assert any(line.startswith("* q_rise/q_fall: route supply charge") for line in lines)
    assert any(line.startswith("* IR self-drop of cell k:") for line in lines)
    probe = next(i for i, line in enumerate(lines) if line.startswith(".option probe"))
    assert lines.index("* Saved signals: every node and current a measurement or the "
                       "waveform reads.") == probe - 1
    precision = lines.index("* Print 12 significant digits, so the Python measurements "
                            "match ngspice's.")
    assert lines[precision + 1] == "simulator lang=spectre"
    measurements = next(i for i, line in enumerate(lines)
                        if line.startswith("* Measurements: longhaul"))
    assert measurements < min(i for i, line in enumerate(lines)
                              if line.startswith("*   meas tran "))


def test_spectre_comments_stay_in_spice_language(pdk):
    circuit = _circuit(pdk)
    lines = render_spectre(circuit).splitlines()
    at = lines.index("simulator lang=spectre")
    assert not any(line.startswith("*") for line in lines[at:])
    assert all(line.isascii() and len(line) <= 100
               for line in lines if line.startswith("*"))
    assert lines[at:] == ["simulator lang=spectre",
                          'lhopts options precision="%.12g"',
                          "simulator lang=spice", ".end"]


def test_spectre_retry_snapshots_attempt_files(tmp_path):
    """The shared TransientSimBackend.run_with_retry snapshots each failed
    attempt (deck, longhaul log and Spectre's own log) before overwriting."""
    from longhaul.deck import Deck
    from longhaul.errors import MeasurementMissing
    from longhaul.transient import SimulationOutput

    class Flaky(SpectreTransientBackend):
        def run_deck(self, deck, work_dir, cancel, *, deck_timeout_min=None):
            (work_dir / f"{deck.edge}.sp").write_text(f"deck {deck.tstop_s}")
            (work_dir / f"{deck.edge}.log").write_text(f"log {deck.tstop_s}")
            (work_dir / f"{deck.edge}.spectre.log").write_text(
                f"spectre {deck.tstop_s}")
            if deck.tstop_s < 2e-9:
                raise MeasurementMissing("short")
            return SimulationOutput({"delay": 1e-10}, "ok", 0.0)

    def make_deck(tstop_s):
        return Deck("* x\n", "cycle", 1, tstop_s or 1e-9, ("delay",), 1.0)

    deck, out = Flaky("fake").run_with_retry(make_deck, tmp_path, None, retries=2)

    assert deck.tstop_s == pytest.approx(2e-9) and out.runs == 2
    assert (tmp_path / "cycle.attempt0.sp").read_text() == "deck 1e-09"
    assert (tmp_path / "cycle.attempt0.log").read_text() == "log 1e-09"
    assert (tmp_path / "cycle.attempt0.spectre.log").read_text() == "spectre 1e-09"


def test_spectre_deck_inserts_user_deck_lines_and_restores_spice_lang(pdk):
    r = route(pdk)
    wire = wire_model(*pdk.model_args, r, cap_fn=fake_cap)
    end = end_spec(pdk.cfg, pdk.catalog, r)
    netlists = {c.name: pdk.cfg.netlists[0] for c in (
        pdk.catalog.get(r.vth, r.family, r.drive), end.cell) if c is not None}

    spice_only = replace(pdk.cfg, osdi=(), deck_lines=(".option reltol=1e-4",))
    lines = build_spectre_deck(
        spice_only, pdk.pvt, pdk.th, pdk.catalog, r, wire, 2, "cycle",
        end=end, netlists=netlists, drive_ohms=1000.0).text.splitlines()
    at = lines.index("* User-configured deck lines (spice.deck_lines).")
    assert lines[at - 1] == "simulator lang=spice"
    assert lines[at + 1:] == [".option reltol=1e-4", ".end"]

    switched = replace(pdk.cfg, osdi=(), deck_lines=(
        "simulator lang=spectre",
        "useropts options errpreset=conservative",
    ))
    lines2 = build_spectre_deck(
        switched, pdk.pvt, pdk.th, pdk.catalog, r, wire, 2, "cycle",
        end=end, netlists=netlists, drive_ohms=1000.0).text.splitlines()
    at2 = lines2.index("* User-configured deck lines (spice.deck_lines).")
    assert lines2[at2 + 1:] == [
        "simulator lang=spectre",
        "useropts options errpreset=conservative",
        "simulator lang=spice",
        ".end",
    ]


def test_a_spectre_probe_job_reports_the_backend_it_runs(pdk, tmp_path):
    from longhaul.probe import probe_job

    configured = ("+aps=moderate", "-mt")
    tech = fake_tech(pdk, tmp_path)
    tech.cfg = replace(pdk.cfg, simulator="spectre", osdi=(),
                       simulator_args=configured)
    backend = SpectreTransientBackend("sp-1", simulator_args=configured)
    tech.transient_backend = backend
    job = probe_job(tech, route(pdk, family="buf", drive=4), 2)
    assert job.simulator_args == configured
    assert job.backend_identity == backend.identity
    assert job.simulator_identity == "sp-1"


def test_spectre_identity_for_args_folds_in_replacement_options():
    configured = SpectreTransientBackend("sp-1", simulator_args=("+aps=moderate", "-mt"))
    coarse_args = ("-mt", "+aps=liberal")
    coarse = SpectreTransientBackend("sp-1", simulator_args=coarse_args)
    assert configured.identity_for_args(configured.simulator_args) == configured.identity
    assert configured.identity_for_args(coarse_args) == coarse.identity
    assert configured.identity_for_args(coarse_args) != configured.identity
    assert configured.identity_for_args(()) == SpectreTransientBackend("sp-1").identity


def test_spectre_backend_passes_simulator_args_and_keys_identity(tmp_path, monkeypatch):
    from pathlib import Path

    from longhaul import spectre as spectre_mod
    from longhaul.deck import Deck
    from longhaul.measure import Signal
    from longhaul.ngspice import ToolOutput

    plain = SpectreTransientBackend("sp-1")
    tuned = SpectreTransientBackend("sp-1", simulator_args=("+aps", "+mt=4"))
    assert plain.identity == "spectre:sp-1"
    assert tuned.identity != plain.identity
    assert tuned.identity.startswith("spectre:sp-1:")
    assert tuned.simulator_identity == "sp-1"

    seen = []

    def fake_run_tool(argv, *, cwd, **kwargs):
        seen.append(list(argv))
        raw = Path(cwd) / "cycle.raw"
        raw.mkdir(exist_ok=True)
        write_psf_ascii(raw / "timeSweep.tran", [0.0, 1e-9], {"in": [0.0, 1.0]})
        return ToolOutput(0, "ok\n", "", 0.01)

    monkeypatch.setattr(spectre_mod, "run_tool", fake_run_tool)
    deck = Deck("* test\n", "cycle", 1, 1e-9, (), 1.0, waveform=(Signal("v", "in"),))
    tuned.run_deck(deck, tmp_path, None)
    assert seen == [[
        "spectre", "-format", "psfascii", "-raw", "cycle.raw",
        "+log", "cycle.spectre.log", "+aps", "+mt=4", "cycle.sp",
    ]]
