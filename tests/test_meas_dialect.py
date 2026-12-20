"""The measurement dialects: ngspice's native meas and the HSPICE form."""

import pytest
from conftest import CONFIG
from helpers import FakeWireRCBackend, FixedTransientBackend

from longhaul.errors import ConfigError
from longhaul.meas_dialect import (
    HSPICE,
    NGSPICE,
    REPRESENTATIVE,
    MeasDialect,
)
from longhaul.measure import Crossing, Measure, Signal
from longhaul.tech import load_tech

V, VP, IX = Signal("v", "x"), Signal("v", "vp1"), Signal("i", "VSENSE")
NAMED = Measure("irp_1", "avg", signal=VP, start_at="irs_1", stop_at="ire_1")


def test_ngspice_renders_named_window():
    assert NGSPICE.render(NAMED) == (
        "meas tran irp_1 avg v(vp1) from=$&irs_1 to=$&ire_1")


def test_hspice_renders_named_window():
    assert HSPICE.render(NAMED) == (
        ".measure tran irp_1 avg v(vp1) from='irs_1' to='ire_1'")


def test_hspice_renders_the_other_forms():
    when = Measure("a_rise", "when",
                   targ=Crossing(V, 0.54, "rise", after_s=1e-10))
    assert HSPICE.render(when) == (
        ".measure tran a_rise when v(x)=0.54 rise=1 td=1e-10")
    trig = Measure("d", "trig_targ",
                   trig=Crossing(V, 0.5, "rise", after_s=1e-10),
                   targ=Crossing(VP, 0.81, "fall"))
    assert HSPICE.render(trig) == (
        ".measure tran d trig v(x) val=0.5 rise=1 td=1e-10 "
        "targ v(vp1) val=0.81 fall=1")
    integ = Measure("q", "integ", signal=IX, start_s=0.0, stop_at="t_settle")
    assert HSPICE.render(integ) == (
        ".measure tran q integ i(vsense) from=0 to='t_settle'")
    avg = Measure("a", "avg", signal=VP, start_s=0.0, stop_s=1e-10)
    assert HSPICE.render(avg) == ".measure tran a avg v(vp1) from=0 to=1e-10"


def test_every_dialect_renders_every_representative_shape():
    for dialect in (NGSPICE, HSPICE):
        for measure in REPRESENTATIVE:
            assert dialect.supports(measure), (dialect.name, measure)
            assert dialect.render(measure)


def test_existing_ngspice_lines_unchanged():
    # The lines today's deck builder emits, byte for byte.
    assert NGSPICE.render(Measure(
        "tr_1", "trig_targ", trig=Crossing(V, 0.2, "rise"),
        targ=Crossing(V, 0.8, "rise"))) == (
        "meas tran tr_1 trig v(x) val=0.2 rise=1 targ v(x) val=0.8 rise=1")
    assert NGSPICE.render(Measure(
        "delay", "trig_targ",
        trig=Crossing(V, 0.54, "rise", after_s=1e-10),
        targ=Crossing(VP, 0.54, "fall"))) == (
        "meas tran delay trig v(x) val=0.54 rise=1 td=100p "
        "targ v(vp1) val=0.54 fall=1")
    assert NGSPICE.render(Measure(
        "t_settle", "when",
        targ=Crossing(V, 1.0, "fall"))) == (
        "meas tran t_settle when v(x)=1 fall=1")
    assert NGSPICE.render(Measure(
        "i_init", "avg", signal=IX, start_s=0.0, stop_s=1e-10)) == (
        "meas tran i_init avg i(vsense) from=0 to=100p")
    assert NGSPICE.render(Measure(
        "q_route", "integ", signal=IX, start_s=1e-10, stop_at="t_settle")) == (
        "meas tran q_route integ i(vsense) from=100p to=$&t_settle")
    assert NGSPICE.render(Measure(
        "q_fixed", "integ", signal=IX, start_s=0.0, stop_s=2e-10)) == (
        "meas tran q_fixed integ i(vsense) from=0 to=200p")


class StubDialect(MeasDialect):
    name = "stub"

    def supports(self, measure):
        return not (measure.kind == "avg" and measure.start_at is not None)

    def render(self, measure):
        return "unused"


class StubBackend(FixedTransientBackend):
    meas_dialect = StubDialect()


def test_load_refuses_a_dialect_missing_a_shape(tmp_path):
    with pytest.raises(ConfigError, match="stub.*avg|avg.*stub"):
        load_tech(CONFIG, cache_dir=tmp_path / "c",
                  wire_rc_backend=FakeWireRCBackend(),
                  transient_backend=StubBackend())


def _signal_text(signal):
    return f"v({signal.name})" if signal.kind == "v" else f"i({signal.name.lower()})"


def _waveform_rows(path):
    rows = []
    for line in path.read_text().splitlines():
        try:
            rows.append([float(x) for x in line.split()])
        except ValueError:
            continue  # the wr_vecnames header row
    return rows


@pytest.mark.slow
def test_ngspice_native_matches_python_evaluation(pdk, tmp_path):
    """The native meas lines and the Python engine read the same run alike.

    ngspice snaps a window's ends to its own data points (a synthetic check:
    `from=2.5n to=8n` became `from=2.0n to=8.05n`), while the Python engine
    interpolates them. Crossing times therefore agree tightly, and a rail
    average over a short, steep window agrees to ngspice's grid resolution.
    """
    from dataclasses import replace

    from helpers import assert_ir_drops_match, fake_cap, route

    from longhaul.deck import build_deck
    from longhaul.measure import evaluate, saved_signals
    from longhaul.model import end_spec, wire_model
    from longhaul.ngspice import run_with_retry

    r = route(pdk, family="buf", drive=4, length_um=2000.0,
              supply_pin_ohms=10.0, end_load=True)
    wire = wire_model(*pdk.model_args, r, cap_fn=fake_cap)
    end = end_spec(pdk.cfg, pdk.catalog, r)
    cells = [pdk.catalog.get(r.vth, r.family, r.drive)]
    if end.cell is not None:
        cells.append(end.cell)
    deck = build_deck(pdk.cfg, pdk.pvt, pdk.th, pdk.catalog, r, wire, 3, "rise",
                      end=end,
                      netlists={c.name: pdk.cfg.netlists[0] for c in cells}, drive_ohms=1000.0)
    signals = saved_signals(deck.measures, deck.waveform)
    lines = deck.text.replace(
        "set wr_singlescale", "set wr_singlescale\nset numdgt=12").splitlines()
    at = next(i for i, line in enumerate(lines) if line.startswith("wrdata "))
    lines.insert(at + 1, "wrdata all.dat " + " ".join(_signal_text(s) for s in signals))
    deck = replace(deck, text="\n".join(lines) + "\n")

    used, out = run_with_retry(lambda _: deck, tmp_path, None, retries=0)
    rows = _waveform_rows(tmp_path / "all.dat")
    times = [row[0] for row in rows]
    columns = {s: [row[i + 1] for row in rows] for i, s in enumerate(signals)}
    mine = evaluate(used.measures, times, columns)
    ir_names = [n for n in used.names
                if n.startswith(("irs_", "ire_", "irp_", "irg_"))]
    assert ir_names
    for name in ir_names:
        if name.startswith(("irs_", "ire_")):
            assert mine[name] == pytest.approx(out.values[name], rel=1e-5), name
        else:
            assert mine[name] == pytest.approx(out.values[name], rel=0.0,
                                               abs=5e-4), name
    assert_ir_drops_match(mine, out.values, pdk.pvt.voltage)
