"""Simulator-neutral measurements: the Python engine against ngspice meas."""

import json

import pytest
from helpers import fake_cap, route

from longhaul.deck import build_deck
from longhaul.errors import MeasurementMissing, SimulationFailed
from longhaul.measure import (
    Crossing,
    Measure,
    Signal,
    check_measurements,
    evaluate,
    measure_from_json,
    measure_to_json,
    saved_signals,
    signal_from_json,
    signal_to_json,
)
from longhaul.model import end_spec, wire_model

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


def test_measures_round_trip_through_json(pdk):
    deck = _deck(pdk, route(pdk, family="buf", drive=4, length_um=2000.0,
                            supply_pin_ohms=10.0, end_load=True), 3, "rise")
    assert {"trig_targ", "when", "avg", "integ"} <= {m.kind for m in deck.measures}
    assert any(m.stop_at for m in deck.measures)
    for m in deck.measures:
        assert measure_from_json(json.loads(json.dumps(measure_to_json(m)))) == m
    for s in saved_signals(deck.measures, deck.waveform):
        assert signal_from_json(json.loads(json.dumps(signal_to_json(s)))) == s


def test_check_measurements_keeps_todays_rules():
    with pytest.raises(MeasurementMissing, match="delay"):
        check_measurements({"tr_1": 1e-12}, ["delay", "tr_1"])
    with pytest.raises(SimulationFailed, match="tr_1"):
        check_measurements({"tr_1": 0.0}, ["tr_1"])


def _deck(pdk, route, n, edge, kind=None):
    cfg = pdk.cfg
    wire = wire_model(*pdk.model_args, route, cap_fn=fake_cap)
    end = end_spec(cfg, pdk.catalog, route, kind)
    cells = [pdk.catalog.get(route.vth, route.family, route.drive)]
    if end.cell is not None:
        cells.append(end.cell)
    return build_deck(cfg, pdk.pvt, pdk.th, pdk.catalog, route, wire, n, edge, end=end,
                      netlists={c.name: cfg.netlists[0] for c in cells})


def _signal_text(signal):
    return f"v({signal.name})" if signal.kind == "v" else f"i({signal.name.lower()})"


def _all_waveform_rows(path):
    rows = []
    for line in path.read_text().splitlines():
        parts = line.split()
        try:
            rows.append([float(part) for part in parts])
        except ValueError:
            continue  # a wr_vecnames header row
    return rows


@pytest.mark.slow
@pytest.mark.parametrize(("changes", "kind", "n", "edge"), [
    ({"family": "buf", "drive": 4, "length_um": 2000.0, "supply_pin_ohms": 10.0,
      "end_load": True}, None, 3, "rise"),
    ({"family": "inv", "drive": 4, "length_um": 2000.0, "supply_pin_ohms": 10.0}, "restorer",
     2, "fall"),
])
def test_the_python_engine_agrees_with_ngspice_meas(pdk, tmp_path, changes, kind, n, edge):
    from dataclasses import replace

    from longhaul.ngspice import run_with_retry

    deck = _deck(pdk, route(pdk, **changes), n, edge, kind)
    signals = saved_signals(deck.measures, deck.waveform)
    lines = deck.text.replace("set wr_singlescale", "set wr_singlescale\nset numdgt=12").splitlines()
    at = next(i for i, line in enumerate(lines) if line.startswith("wrdata "))
    lines.insert(at + 1, "wrdata all.dat " + " ".join(_signal_text(s) for s in signals))
    deck = replace(deck, text="\n".join(lines) + "\n")

    # The extra wrdata is spliced into this one text, so a longer stop time would
    # need a rebuilt deck: a missing measurement must fail here, not rerun the same text.
    used, out = run_with_retry(lambda _: deck, tmp_path, None, retries=0)
    rows = _all_waveform_rows(tmp_path / "all.dat")
    times = [row[0] for row in rows]
    columns = {signal: [row[i + 1] for row in rows] for i, signal in enumerate(signals)}
    mine = evaluate(used.measures, times, columns)
    for name in used.names:
        rel = 1e-2 if name in ("i_init", "q_route") else 1e-3
        assert mine[name] == pytest.approx(out.values[name], rel=rel, abs=0.0), name
