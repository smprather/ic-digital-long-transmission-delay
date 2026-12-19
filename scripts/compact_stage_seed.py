"""Single-route ngspice prototype used by benchmark_stage_seed.py."""

import math
from dataclasses import replace

from longhaul.config import resolve_models, spice_token
from longhaul.deck import (
    QUIET_S,
    Circuit,
    _slew_pcts,
    deck_from_circuit,
    initial_level,
    max_tran_ramp_seconds,
    measured_arrivals,
    ngspice_meas_line,
    port_nodes,
    render_shared,
)
from longhaul.errors import ConfigError, SimulationFailed
from longhaul.lpe_library import find_cell, read_library, write_view
from longhaul.measure import Crossing, Measure, Signal
from longhaul.model import applied_vdd, end_spec
from longhaul.ngspice import run_deck
from longhaul.reduce import ReduceSettings, reduce_netlist
from longhaul.stage_seed import StageSeed, stage_seed


def compact_view(cfg, cell, workdir):
    """Use the schematic view and the existing parallel-FET merger."""
    if cfg.reduce_binary is None:
        raise ConfigError("the compact seed needs the parallel-FET reducer")
    library = find_cell([read_library(path) for path in cfg.netlists], cell.name)
    if library is None:
        raise ConfigError(f"no schematic view for {cell.name}")
    source = write_view(library, cell.name, cell.subckt_ports, workdir)
    # The reducer enables device merging by default for lump, including in
    # Longhaul releases that do not expose a separate configuration flag.
    settings = ReduceSettings("lump", 1e-14, 0, 0.0, False)
    # Accept transistor-only schematic views. The model includes supply the MOS wrappers.
    for line in source.read_text().splitlines():
        card = line.lstrip().lower()
        if card and card[0] not in "*.mx+":
            raise ConfigError(f"{cell.name}: compact seed requires a transistor-only view")
    return reduce_netlist(cfg.reduce_binary, "lump", settings, source,
                          workdir / "cell.spice", log=workdir / "reduce.log")


def compact_deck(tech, cell, route, wire, netlist, n, limit_ns):
    cfg, pvt, th = tech.cfg, tech.pvt, tech.th
    end = end_spec(cfg, tech.catalog, route)
    vdd = applied_vdd(pvt.voltage, route.vdd_boost_pct)
    half = route.sides.period_ns * 0.5e-9
    rise = QUIET_S
    fall = rise + half
    ramp_r = max_tran_ramp_seconds(th, "rise", limit_ns)
    ramp_f = max_tran_ramp_seconds(th, "fall", limit_ns)
    step_ps = min(25.0, limit_ns * 1e3 / 16)
    elements = [
        f"Vdd vdd 0 {vdd:.9g}",
        (f"Vin in 0 PWL(0 0 {rise:.9g} 0 {rise + ramp_r:.9g} {vdd:.9g} "
         f"{fall:.9g} {vdd:.9g} {fall + ramp_f:.9g} 0)"),
    ]
    stage_um = route.length_um / n
    half_cap = wire.c_ground_f_per_um * stage_um / 2
    ends = tuple(f"w{k}" for k in range(1, n + 1))
    drive_nodes = tuple(f"d{k}" for k in range(1, n + 1))
    for k, (inp, out, tail) in enumerate(zip(("in", *ends[:-1]), drive_nodes, ends), 1):
        ports = " ".join(port_nodes(cell, inp, out, "vdd", "0"))
        # The final receiver is represented by its input capacitance.
        end_cap = end.cell.input_cap_f if k == n and end.cell is not None else 0.0
        elements += [f"X{k} {ports} {cell.name}",
                     f"R{k} {out} {tail} {wire.r_ohm_per_um * stage_um:.9g}",
                     f"Ca{k} {out} 0 {half_cap:.9g}",
                     f"Cb{k} {tail} 0 {half_cap + end_cap:.9g}"]

    measures = []
    for edge, start in (("rise", rise), ("fall", fall)):
        for k, (node, arrival) in enumerate(zip(ends, measured_arrivals(cell, n, edge)), 1):
            levels = _slew_pcts(th, arrival)
            if arrival == "fall":
                levels = levels[::-1]
            for suffix, pct in zip(("a", "b"), levels):
                crossing = Crossing(Signal("v", node), pct / 100 * vdd, arrival, after_s=start)
                measures.append(Measure(f"{edge}{k}{suffix}", "when", targ=crossing))

    circuit = Circuit(
        title=f"Compact seed: {cell.name}, N={n}", temperature_c=pvt.temperature,
        models=resolve_models(cfg.models, pvt.corner, [cell.vth]), includes=(netlist,),
        elements=tuple(elements), nodesets=tuple(
            (node, initial_level(edge, vdd))
            for node, edge in zip(drive_nodes, measured_arrivals(cell, n, "rise"))),
        step_ps=step_ps, tstop_s=fall + half, measures=tuple(measures), waveform=(),
        edge=f"n{n}", n_stages=n, names=tuple(m.name for m in measures),
        derate=th.slew_derate, end=end, optional=tuple(m.name for m in measures),
    )
    # Save only the signals needed for slew and omit waveform output.
    lines = [circuit.title, ".control", "set num_threads=1",
             *(f"pre_osdi {spice_token(path)}" for path in cfg.osdi), ".endc",
             *render_shared(circuit), *cfg.deck_lines, ".control",
             "save " + " ".join(f"v({node})" for node in ends), "run",
             *(ngspice_meas_line(m) for m in measures), ".endc", ".end"]
    return deck_from_circuit(circuit, "\n".join(lines) + "\n"), (rise, fall, fall + half)


def worst_slew(values, n, windows, derate):
    worst = 0.0
    for edge, low, high in zip(("rise", "fall"), windows, windows[1:]):
        for k in range(1, n + 1):
            a = values.get(f"{edge}{k}a", 0.0)
            b = values.get(f"{edge}{k}b", 0.0)
            if not low <= a < b <= high:
                return math.inf
            worst = max(worst, (b - a) / derate)
    return worst


class CompactSeed:
    def __init__(self, tech, directory):
        self.tech = tech
        self.directory = directory
        self.probes = []
        self.fallback = None

    def __call__(self, cell, wire, route, limit_ns, max_stages):
        self.directory.mkdir(parents=True, exist_ok=True)
        try:
            netlist = compact_view(self.tech.cfg, cell, self.directory)
            ground_only = replace(wire, c_couple_f_per_um=0.0,
                                  c_f_per_um=wire.c_ground_f_per_um)
            candidate = stage_seed(cell, ground_only, route, limit_ns, max_stages).n
            lo, hi = 0, max_stages + 1
            limit_s = limit_ns * 1e-9
            while hi - lo > 1:
                deck, windows = compact_deck(self.tech, cell, route, wire, netlist,
                                             candidate, limit_ns)
                self.probes.append(candidate)
                output = run_deck(deck, self.directory, None, self.tech.cfg.simulator_args)
                slew = worst_slew(output.values, candidate, windows, deck.derate)
                if slew <= limit_s:
                    hi = candidate
                    # Aim below the pass while there is a gap in the bracket.
                    scaled = min(hi - 1, math.ceil(candidate * slew / limit_s))
                else:
                    lo = candidate
                    scaled = (math.ceil(candidate * slew / limit_s) if math.isfinite(slew)
                              else candidate * 2)
                if hi - lo > 1:
                    if hi == max_stages + 1:
                        candidate = min(max_stages, max(lo + 1, scaled))
                    else:
                        candidate = scaled if lo < scaled < hi else (lo + hi) // 2
            if hi <= max_stages:
                return StageSeed(hi, None, None, f"starting at N={hi}: compact SPICE seed")
            self.fallback = "no passing compact count"
        except (ConfigError, OSError, SimulationFailed) as error:
            self.fallback = str(error)
        return None
