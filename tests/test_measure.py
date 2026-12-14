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


def test_crossing_after_skips_earlier_crossings():
    time = [0.0, 1e-9, 2e-9, 3e-9, 4e-9]
    vals = [0.0, 1.0, 0.0, 1.0, 0.0]  # rises cross 0.5 at 0.5 ns and 2.5 ns
    after = Measure("t", "when", targ=Crossing(V, 0.5, "rise", after_s=2e-9))
    assert evaluate([after], time, {V: vals})["t"] == pytest.approx(2.5e-9)
    # A window starting mid-segment but before the crossing time still takes it.
    straddle = Measure("t", "when", targ=Crossing(V, 0.5, "rise", after_s=2.4e-9))
    assert evaluate([straddle], time, {V: vals})["t"] == pytest.approx(2.5e-9)
    # A window starting after the crossing time leaves the measure out.
    late = Measure("t", "when", targ=Crossing(V, 0.5, "rise", after_s=2.6e-9))
    assert evaluate([late], time, {V: vals}) == {}


def test_fixed_stop_integral():
    time = [0.0, 1.0, 2.0, 3.0]
    m = Measure("q", "integ", signal=I, start_s=1.0, stop_s=3.0)
    assert evaluate([m], time, {I: [2.0, 2.0, 2.0, 2.0]})["q"] == pytest.approx(4.0)


def test_optional_names_may_be_missing():
    assert check_measurements({"a": 1.0}, ("a", "b"), optional=("b",)) == {"a": 1.0}
    assert check_measurements({"a": 1.0, "b": float("inf")}, ("a", "b"),
                              optional=("b",)) == {"a": 1.0}
    with pytest.raises(MeasurementMissing, match="a"):
        check_measurements({}, ("a", "b"), optional=("b",))


def test_measure_json_round_trips_after_s():
    m = Measure("t", "when", targ=Crossing(V, 0.5, "rise", after_s=2e-9))
    assert measure_from_json(json.loads(json.dumps(measure_to_json(m)))) == m
    old = {"name": "t", "kind": "when", "trig": None,
           "targ": {"signal": {"kind": "v", "name": "x"}, "level": 0.5, "edge": "rise"},
           "signal": None, "start_s": 0.0, "stop_s": None, "stop_at": None}
    targ = measure_from_json(old).targ
    assert targ is not None and targ.after_s == 0.0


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
        # ngspice snaps a window's ends to its data points; a rail average over a
        # short, steep window therefore differs from the interpolated Python one.
        # The ground rail can sit near 0 V, so its comparison needs a floor.
        rail = name.startswith(("irp_", "irg_"))
        rel = (2e-2 if rail else 1e-2 if name in ("i_init", "q_route") else 1e-3)
        assert mine[name] == pytest.approx(out.values[name], rel=rel,
                                           abs=2e-5 if rail else 0.0), name


@pytest.mark.slow
@pytest.mark.parametrize(("changes", "kind", "n"), [
    ({"family": "buf", "drive": 4, "length_um": 2000.0, "supply_pin_ohms": 10.0}, None, 3),
    ({"family": "inv", "drive": 4, "length_um": 2000.0, "supply_pin_ohms": 10.0}, "restorer", 2),
])
def test_the_python_engine_agrees_with_ngspice_meas_on_the_cycle_deck(pdk, tmp_path,
                                                                      changes, kind, n):
    from dataclasses import replace

    from longhaul.ngspice import run_with_retry
    from longhaul.sides import Aggressor, SideRoutes

    if kind is None:
        sides = SideRoutes(active=True, period_ns=20.0,
                           left=Aggressor("opposite", stagger=0.25),
                           right=Aggressor("shield"))
    else:
        sides = SideRoutes(active=True, period_ns=20.0,
                           left=Aggressor("same", phase_deg=90.0),
                           right=Aggressor("static0"))
    r = route(pdk, **{**changes, "sides": sides})
    deck = _deck(pdk, r, n, "cycle", kind)
    assert deck.edge == "cycle"
    signals = saved_signals(deck.measures, deck.waveform)
    lines = deck.text.replace("set wr_singlescale", "set wr_singlescale\nset numdgt=12").splitlines()
    at = next(i for i, line in enumerate(lines) if line.startswith("wrdata "))
    lines.insert(at + 1, "wrdata all.dat " + " ".join(_signal_text(s) for s in signals))
    deck = replace(deck, text="\n".join(lines) + "\n")

    # Same splice caveat as the lumped test: one text, no stop-time rebuild.
    used, out = run_with_retry(lambda _: deck, tmp_path, None, retries=0)
    rows = _all_waveform_rows(tmp_path / "all.dat")
    times = [row[0] for row in rows]
    columns = {signal: [row[i + 1] for row in rows] for i, signal in enumerate(signals)}
    mine = evaluate(used.measures, times, columns)
    assert set(mine) == set(out.values)
    for name in used.names:
        if name not in out.values:
            continue
        rail = name.startswith(("irp_", "irg_"))
        rel = (2e-2 if rail
               else 1e-2 if name in ("i_init", "q_rise", "q_fall") else 1e-3)
        assert mine[name] == pytest.approx(out.values[name], rel=rel,
                                           abs=2e-5 if rail else 0.0), name


def test_avg_window_by_name():
    time = [0.0, 1.0, 2.0, 3.0, 4.0]
    values = [0.0, 1.0, 2.0, 3.0, 4.0]
    t0 = Measure("t0", "when", targ=Crossing(V, 1.0, "rise"))
    t1 = Measure("t1", "when", targ=Crossing(V, 3.0, "rise"))
    named = Measure("a", "avg", signal=V, start_at="t0", stop_at="t1")
    fixed = Measure("a", "avg", signal=V, start_s=1.0, stop_s=3.0)
    assert (evaluate([t0, t1, named], time, {V: values})["a"]
            == pytest.approx(evaluate([t0, t1, fixed], time, {V: values})["a"],
                             abs=0, rel=1e-12))


def test_avg_window_missing_reference_is_omitted():
    m = Measure("a", "avg", signal=V, start_at="missing", stop_at="t1")
    assert evaluate([m], T, UP) == {}


def test_window_stop_not_after_start_is_omitted():
    t0 = Measure("t0", "when", targ=Crossing(V, 0.75, "rise"))
    t1 = Measure("t1", "when", targ=Crossing(V, 0.25, "rise"))
    m = Measure("a", "avg", signal=V, start_at="t0", stop_at="t1")
    assert "a" not in evaluate([t0, t1, m], T, UP)


def test_measure_names_portable():
    from longhaul.measure import check_measure_names

    for bad in ("Delay", "1x", "a" * 33):
        with pytest.raises(ValueError, match="portable"):
            check_measure_names([Measure(bad, "when", targ=Crossing(V, 0.5, "rise"))])
    check_measure_names([Measure("irs_12_rise", "when", targ=Crossing(V, 0.5, "rise"))])
    with pytest.raises(ValueError, match="case"):
        check_measure_names([Measure("a", "when", targ=Crossing(V, 0.5, "rise")),
                            Measure("A", "when", targ=Crossing(V, 0.5, "rise"))])
    with pytest.raises(ValueError, match="earlier"):
        check_measure_names([
            Measure("a", "avg", signal=V, start_at="b", stop_at="b"),
            Measure("b", "when", targ=Crossing(V, 0.5, "rise"))])
