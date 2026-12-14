"""Measure rendering dialects: native `.meas` syntax for a simulator.

A backend that measures natively declares a `MeasDialect`; its `render` turns
a simulator-neutral `Measure` into one line of that simulator's language.
`check_dialect` proves at load time that a dialect renders every shape the deck
builders emit, so an unsupported measure is never refused mid-run.
"""

from abc import ABC, abstractmethod

from longhaul.errors import ConfigError
from longhaul.measure import Crossing, Measure, Signal


def _spice_signal(signal: Signal) -> str:
    """The SPICE spelling of a signal: `v(<node>)`, or `i(<name lower-cased>)`."""
    return f"v({signal.name})" if signal.kind == "v" else f"i({signal.name.lower()})"


def _picoseconds(seconds: float) -> str:
    return "0" if seconds == 0 else f"{seconds * 1e12:g}p"


def _seconds(seconds: float) -> str:
    return "0" if seconds == 0 else f"{seconds:.9g}"


class MeasDialect(ABC):
    """One simulator's native measurement syntax."""

    name: str

    @abstractmethod
    def supports(self, measure: Measure) -> bool:
        """Whether this dialect can render `measure`."""

    @abstractmethod
    def render(self, measure: Measure) -> str:
        """The simulator line for `measure`; ValueError when it cannot be rendered."""


class NgspiceDialect(MeasDialect):
    """ngspice `meas tran` lines, including windows by `$&<measure>` name."""

    name = "ngspice"

    def supports(self, measure: Measure) -> bool:
        try:
            self.render(measure)
        except ValueError:
            return False
        return True

    def render(self, measure: Measure) -> str:
        def crossing_text(crossing: Crossing) -> str:
            td = f" td={_picoseconds(crossing.after_s)}" if crossing.after_s else ""
            return (f"{_spice_signal(crossing.signal)} val={crossing.level:.6g} "
                    f"{crossing.edge}=1{td}")

        trig, targ, signal = measure.trig, measure.targ, measure.signal
        if measure.kind == "trig_targ" and trig is not None and targ is not None:
            return (f"meas tran {measure.name} trig {crossing_text(trig)} "
                    f"targ {crossing_text(targ)}")
        if measure.kind == "when" and targ is not None:
            td = f" td={_picoseconds(targ.after_s)}" if targ.after_s else ""
            return (f"meas tran {measure.name} when {_spice_signal(targ.signal)}="
                    f"{targ.level:.6g} {targ.edge}=1{td}")
        if measure.kind == "avg" and signal is not None:
            if measure.start_at is not None and measure.stop_at is not None:
                return (f"meas tran {measure.name} avg {_spice_signal(signal)} "
                        f"from=$&{measure.start_at} to=$&{measure.stop_at}")
            if measure.stop_s is not None:
                return (f"meas tran {measure.name} avg {_spice_signal(signal)} "
                        f"from={_picoseconds(measure.start_s)} "
                        f"to={_picoseconds(measure.stop_s)}")
        if measure.kind == "integ" and signal is not None and measure.stop_at is not None:
            return (f"meas tran {measure.name} integ {_spice_signal(signal)} "
                    f"from={_picoseconds(measure.start_s)} to=$&{measure.stop_at}")
        if measure.kind == "integ" and signal is not None and measure.stop_s is not None:
            return (f"meas tran {measure.name} integ {_spice_signal(signal)} "
                    f"from={_picoseconds(measure.start_s)} "
                    f"to={_picoseconds(measure.stop_s)}")
        raise ValueError(f"measure {measure.name}: kind {measure.kind!r} is unknown "
                         f"or lacks the fields it needs")


class HspiceDialect(MeasDialect):
    """HSPICE `.measure` lines: pg-grid-netlist-gen's syntax.

    Windows by name are quoted (`from='a' to='b'`), fixed windows are in
    seconds. Spectre or HSPICE may opt into this dialect once a real run
    validates its measurement output.
    """

    name = "hspice"

    def supports(self, measure: Measure) -> bool:
        try:
            self.render(measure)
        except ValueError:
            return False
        return True

    def render(self, measure: Measure) -> str:
        def crossing_text(crossing: Crossing, keyword: str) -> str:
            td = (f" td={_seconds(crossing.after_s)}" if crossing.after_s else "")
            return (f"{keyword} {_spice_signal(crossing.signal)} "
                    f"val={crossing.level:.6g} {crossing.edge}=1{td}")

        def window_text(start_at: str | None, stop_at: str | None,
                        start_s: float, stop_s: float | None) -> tuple[str, str] | None:
            start = f"'{start_at}'" if start_at is not None else _seconds(start_s)
            if stop_at is not None:
                stop = f"'{stop_at}'"
            elif stop_s is not None:
                stop = _seconds(stop_s)
            else:
                return None
            return start, stop

        trig, targ, signal = measure.trig, measure.targ, measure.signal
        if measure.kind == "trig_targ" and trig is not None and targ is not None:
            return (f".measure tran {measure.name} "
                    f"{crossing_text(trig, 'trig')} {crossing_text(targ, 'targ')}")
        if measure.kind == "when" and targ is not None:
            td = f" td={_seconds(targ.after_s)}" if targ.after_s else ""
            return (f".measure tran {measure.name} when "
                    f"{_spice_signal(targ.signal)}={targ.level:.6g} "
                    f"{targ.edge}=1{td}")
        if measure.kind in ("avg", "integ") and signal is not None:
            window = window_text(measure.start_at, measure.stop_at,
                                 measure.start_s, measure.stop_s)
            if window is not None:
                start, stop = window
                return (f".measure tran {measure.name} {measure.kind} "
                        f"{_spice_signal(signal)} from={start} to={stop}")
        raise ValueError(f"measure {measure.name}: kind {measure.kind!r} is unknown "
                         f"or lacks the fields it needs")


NGSPICE = NgspiceDialect()
HSPICE = HspiceDialect()

_V = Signal("v", "x")
_VO = Signal("v", "o1")
_I = Signal("i", "VSENSE")
# One of every shape the lumped and active deck builders emit.
REPRESENTATIVE: tuple[Measure, ...] = (
    Measure("tr_1", "trig_targ", trig=Crossing(_V, 0.2, "rise"),
            targ=Crossing(_V, 0.8, "rise")),
    Measure("delay", "trig_targ", trig=Crossing(_V, 0.54, "rise", after_s=1e-10),
            targ=Crossing(_VO, 0.54, "fall")),
    Measure("a_rise", "when", targ=Crossing(_V, 0.54, "rise", after_s=1e-10)),
    Measure("t_settle", "when", targ=Crossing(_VO, 0.99, "rise")),
    Measure("i_init", "avg", signal=_I, start_s=0.0, stop_s=1e-10),
    Measure("irp_1", "avg", signal=_VO, start_at="irs_1", stop_at="ire_1"),
    Measure("q_route", "integ", signal=_I, start_s=1e-10, stop_at="t_settle"),
    Measure("q_fixed", "integ", signal=_I, start_s=0.0, stop_s=2e-10),
)


def check_dialect(dialect: MeasDialect) -> None:
    """Refuse a dialect that cannot render a shape the decks emit."""
    for measure in REPRESENTATIVE:
        if not dialect.supports(measure):
            raise ConfigError(
                f"the {dialect.name} measurement dialect cannot render the "
                f"{measure.kind} shape of measure {measure.name!r}")
