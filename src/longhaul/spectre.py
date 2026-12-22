"""Spectre decks: the shared SPICE cards plus Spectre's probe and options lines.

Everything after the shared cards is SPICE-mode too (`.option probe` and
`.probe tran` select the saved signals); only the `lhopts` line needs
Spectre language, so language mode switches there and back. No deck from
this module has yet been run against a real Spectre installation; see
`docs/spectre-bringup.md` for the first-run checklist.
"""

import hashlib
import json
import os
import re
import shlex
import shutil
from collections.abc import Mapping, Sequence
from dataclasses import replace
from pathlib import Path

from longhaul.catalog import Catalog
from longhaul.config import DEFAULT_DECK_TIMEOUT_MIN, Config
from longhaul.deck import (
    AccuracyMode,
    Circuit,
    Deck,
    build_circuit,
    deck_from_circuit,
    render_shared,
    spice_signal,
    transient_stop_token,
)
from longhaul.errors import Cancelled, ConfigError, SimulationFailed
from longhaul.liberty import Pvt, Thresholds
from longhaul.logging_setup import logger
from longhaul.meas_dialect import NGSPICE
from longhaul.measure import check_measurements, evaluate, saved_signals
from longhaul.model import EndSpec, RouteInputs, WireModel
from longhaul.ngspice import (
    CancelToken,
    RunOutput,
    raise_if_cancelled,
    run_tool,
    stderr_excerpt,
    tool_version,
)
from longhaul.psf import Waveforms, read_psf_ascii
from longhaul.transient import SimulationOutput, TransientSimBackend


def render_spectre(circuit: Circuit, *, search_analysis: str | None = None) -> str:
    """The Spectre deck text for a circuit: shared cards, probe, options, `.end`."""
    probe = " ".join(spice_signal(s) for s in saved_signals(circuit.measures,
                                                            circuit.waveform))
    lines = [circuit.title, *render_shared(circuit, transient=search_analysis is None),
             ("* Saved signals: every node and current a measurement or the waveform "
              "reads."),
             ".option probe",
             f".probe tran {probe}",
             ("* Measurements: longhaul evaluates these in Python from the saved "
              "waveforms (PSF);"),
             "* they are listed here in ngspice meas syntax for reference only:"]
    note_map = dict(circuit.measure_notes)
    for measure in circuit.measures:
        lines += list(note_map.get(measure.name, ()))
        lines.append("*   " + NGSPICE.render(measure))
    lines += [("* Print 12 significant digits, so the Python measurements match "
               "ngspice's."),
              "simulator lang=spectre",
              'lhopts options precision="%.12g"',
              "simulator lang=spice"]
    if circuit.deck_lines:
        lines.append("* User-configured deck lines (spice.deck_lines).")
        lines += list(circuit.deck_lines)
        # If the user switched language mode (e.g. `simulator lang=spectre`)
        # without switching back, return to SPICE mode before `.end`.
        lang = "spice"
        for line in circuit.deck_lines:
            match = re.match(r"^\s*simulator\s+lang\s*=\s*(\S+)", line, re.IGNORECASE)
            if match:
                lang = match.group(1).lower()
        if lang != "spice":
            lines.append("simulator lang=spice")
    if search_analysis is not None:
        lines += ["simulator lang=spectre", search_analysis, "simulator lang=spice"]
    lines.append(".end")
    return "\n".join(lines) + "\n"


def refuse_osdi(cfg: Config) -> None:
    """Refuse OSDI modules: they load only through ngspice's pre_osdi."""
    if cfg.osdi:
        raise ConfigError(
            "spice.osdi must be empty under Spectre: OSDI modules load only "
            "through ngspice's pre_osdi")


def build_spectre_deck(cfg: Config, pvt: Pvt, th: Thresholds, catalog: Catalog,
                       route: RouteInputs, wire: WireModel, n_stages: int, edge: str,
                       tstop_s: float | None = None,
                       end: EndSpec | None = None,
                       *, netlists: Mapping[str, Path],
                       max_tran_ns: float | None = None,
                       drive_ohms: float,
                       coarse_tran_s: Mapping[int, float] | None = None) -> Deck:
    """The Spectre deck for a route, from the same circuit `build_deck` builds.

    OSDI modules are ngspice's, so a config that lists any is refused rather
    than silently dropped.
    """
    refuse_osdi(cfg)
    circuit = build_circuit(cfg, pvt, th, catalog, route, wire, n_stages, edge, tstop_s,
                            end=end, netlists=netlists, max_tran_ns=max_tran_ns,
                            drive_ohms=drive_ohms, coarse_tran_s=coarse_tran_s)
    return deck_from_circuit(circuit, render_spectre(circuit))


def spectre_identity(cancel: CancelToken | None = None) -> str:
    """Spectre's version banner, executable SHA-256 and site defaults.

    Spectre prepends default command-line options to every run from `%S_DEFAULTS`
    (`%S` being the name it runs as, here `spectre`) or else `SPECTRE_DEFAULTS`.
    Those options (`+aps`, `+param` limits, ...) can change results, so they belong
    to the identity as ngspice's spinit does.

    Not yet confirmed against a real Spectre installation; see
    `docs/spectre-bringup.md`.
    """
    exe = shutil.which("spectre")
    if exe is None:
        raise ConfigError("spectre is not on the PATH")
    # cdnsEnvCheck can print host-local diagnostics before the version banner.
    version = tool_version(exe, "spectre", cancel=cancel, args=("-W",),
                           banner=re.compile(r"sub-version[ \t]+\S"))
    digest = hashlib.sha256(Path(exe).read_bytes()).hexdigest()
    parts = [version, f"sha256={digest}"]
    parts += [f"{var}={os.environ[var]}" for var in ("spectre_DEFAULTS", "SPECTRE_DEFAULTS")
              if var in os.environ]
    return " ".join(parts)


def _psf_file(workdir: Path, edge: str, log: Path) -> Path:
    """The PSF output of a run: newer Spectre's `.tran.tran` wins over `.tran`."""
    raw_dir = workdir / f"{edge}.raw"
    for name in ("timeSweep.tran.tran", "timeSweep.tran"):
        candidate = raw_dir / name
        if candidate.is_file():
            return candidate
    found = ", ".join(sorted(p.name for p in raw_dir.iterdir())) if raw_dir.is_dir() else ""
    raise SimulationFailed(
        f"spectre left no timeSweep.tran output in {raw_dir} "
        f"(found: {found or 'nothing'}); log {log}", [log])


def _values(deck: Deck, waveforms: Waveforms) -> dict[str, float]:
    signals = {s: waveforms.signal(s) for s in saved_signals(deck.measures, deck.waveform)}
    return check_measurements(evaluate(deck.measures, waveforms.time, signals),
                              deck.names, deck.optional)


def run_spectre_deck(deck: Deck, workdir: Path, cancel: CancelToken | None = None,
                     simulator_args: Sequence[str] = (),
                     deck_timeout_min: float = DEFAULT_DECK_TIMEOUT_MIN) -> RunOutput:
    """Run `spectre -format psfascii` on a deck and measure the PSF waveforms.

    `deck_timeout_min` is the per-deck timeout in minutes; 0 means no timeout.
    Not yet run against a real Spectre installation; see `docs/spectre-bringup.md`.
    """
    workdir = Path(workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    sp = workdir / f"{deck.edge}.sp"
    log = workdir / f"{deck.edge}.log"
    sp.write_text(deck.text)
    raw_dir = workdir / f"{deck.edge}.raw"
    if raw_dir.exists():
        shutil.rmtree(raw_dir)  # a retry must never measure an earlier attempt's output
    raise_if_cancelled(cancel)
    extra = tuple(simulator_args)
    log_it = logger("spectre")
    log_it.verbose("%s: spectre start, tstop %.4g ns, step %s ps%s",
                   deck.edge, deck.tstop_s * 1e9,
                   "auto" if deck.tran_step_ps is None else f"{deck.tran_step_ps:.3g}",
                   f", args {shlex.join(extra)}" if extra else "")
    phase = f"the {deck.edge} deck"
    timeout_s = deck_timeout_min * 60.0 if deck_timeout_min > 0 else None
    timeout_label = (f"{deck_timeout_min:g} min (spice.deck_timeout_min; 0 = no limit)"
                     if timeout_s is not None else None)
    try:
        out = run_tool(
            ["spectre", "-format", "psfascii", "-raw", f"{deck.edge}.raw",
             "+log", f"{deck.edge}.spectre.log", *extra, sp.name],
            cwd=workdir, timeout_s=timeout_s, timeout_label=timeout_label,
            cancel=cancel, tool="spectre", phase=phase, log=log)
    except SimulationFailed as e:
        if isinstance(e, Cancelled):
            raise
        raise type(e)(str(e), [log]) from None
    log_it.verbose("%s: spectre exit %d in %.2f s", deck.edge, out.code, out.seconds)
    if out.code != 0:
        excerpt = stderr_excerpt(out.stderr or out.stdout)
        raise SimulationFailed(
            f"spectre exited with status {out.code} in {phase}; log {log}"
            + (f"; stderr: {excerpt}" if excerpt else ""), [log])
    try:
        waveforms = read_psf_ascii(_psf_file(workdir, deck.edge, log))
        values = _values(deck, waveforms)
    except SimulationFailed as e:
        raise type(e)(str(e), [log]) from None
    if deck.waveform:
        columns = [waveforms.signal(s) for s in deck.waveform]
        rows = "\n".join(f"{t:.9e} " + " ".join(f"{values[i]:.9e}" for values in columns)
                         for i, t in enumerate(waveforms.time))
        header = "time " + " ".join(spice_signal(s) for s in deck.waveform)
        (workdir / f"{deck.edge}_wave_full.dat").write_text(f"{header}\n{rows}\n")
    return RunOutput(values, out.stdout + out.stderr, out.seconds)


class SpectreTransientBackend(TransientSimBackend):
    """The Spectre transient backend: PSF ASCII in, Python-evaluated measures out."""

    requires_tools = True
    tool = "spectre"
    search_accuracy_modes = frozenset({AccuracyMode.VERY_LOW})

    def __init__(self, spectre_id: str, simulator_args: Sequence[str] = (),
                 deck_timeout_min: float = DEFAULT_DECK_TIMEOUT_MIN) -> None:
        self.spectre_id = spectre_id
        self.simulator_args = tuple(simulator_args)
        self.deck_timeout_min = float(deck_timeout_min)

    @property
    def name(self) -> str:
        return "spectre"

    @property
    def identity(self) -> str:
        base = f"spectre:{self.spectre_id}"
        if self.simulator_args:
            return f"{base}:args={json.dumps(list(self.simulator_args))}"
        return base

    def identity_for_args(self, simulator_args: Sequence[str]) -> str:
        args = tuple(simulator_args)
        if args == self.simulator_args:
            return self.identity
        base = f"spectre:{self.spectre_id}"
        if args:
            return f"{base}:args={json.dumps(list(args))}"
        return base

    @property
    def simulator_identity(self) -> str:
        return self.spectre_id

    def refresh_identity(self, cancel: CancelToken | None = None) -> None:
        self.spectre_id = spectre_identity(cancel)

    def build_deck(
        self,
        cfg: Config,
        pvt: Pvt,
        th: Thresholds,
        catalog: Catalog,
        route: RouteInputs,
        wire: WireModel,
        n_stages: int,
        edge: str,
        tstop_s: float | None,
        end: EndSpec | None,
        netlists: Mapping[str, Path] | None,
        max_tran_ns: float | None = None,
        *,
        drive_ohms: float,
        coarse_tran_s: Mapping[int, float] | None = None,
    ) -> Deck:
        return build_spectre_deck(cfg, pvt, th, catalog, route, wire, n_stages, edge, tstop_s,
                                  end=end, netlists=netlists or {},
                                  max_tran_ns=max_tran_ns, drive_ohms=drive_ohms,
                                  coarse_tran_s=coarse_tran_s)

    def _mode_switch(self) -> str | None:
        defaults = os.environ.get("spectre_DEFAULTS") or os.environ.get("SPECTRE_DEFAULTS", "")
        modes = ("+preset", "+fx", "+aps", "++aps")
        return next((switch for arg in reversed((*shlex.split(defaults), *self.simulator_args))
                     if (switch := arg.partition("=")[0]) in modes), None)

    def build_search_deck(self, cfg: Config, circuit: Circuit, *,
                          max_tran_ns: float, accuracy: AccuracyMode) -> Deck:
        self.require_search_accuracy(accuracy)
        refuse_osdi(cfg)
        circuit = replace(circuit, step_ps=min(50.0, max_tran_ns * 1000 / 10))
        analysis = f"timeSweep tran stop={transient_stop_token(circuit)} maxstep={circuit.step_ps:g}p"
        if self._mode_switch() not in ("+preset", "+fx"):
            analysis += " errpreset=liberal reltol=0.01"
        return deck_from_circuit(circuit, render_spectre(circuit, search_analysis=analysis),
                                 accuracy=accuracy)

    def _search_args(self) -> tuple[str, ...]:
        mode = self._mode_switch()
        if mode in ("+preset", "+fx"):
            replaced = ("+preset", "-preset_override", "+postlpreset")
            args = tuple(arg for arg in self.simulator_args if arg.partition("=")[0] not in replaced)
            return (*args, "+preset=vx", "+postlpreset=vx", "-preset_override=maxstep")
        if mode in ("+aps", "++aps"):
            args = tuple(arg for arg in self.simulator_args
                         if arg.partition("=")[0] not in ("+aps", "++aps"))
            return (*args, f"{mode}=liberal")
        return self.simulator_args

    def args_for_deck(self, deck: Deck) -> tuple[str, ...]:
        return self._search_args() if deck.accuracy == AccuracyMode.VERY_LOW else self.simulator_args

    def run_deck(
        self,
        deck: Deck,
        work_dir: Path,
        cancel: CancelToken | None,
        *,
        deck_timeout_min: float | None = None,
    ) -> SimulationOutput:
        import inspect

        args = self.args_for_deck(deck)
        timeout = self.deck_timeout_min if deck_timeout_min is None else deck_timeout_min
        try:
            parameters = inspect.signature(run_spectre_deck).parameters
        except (TypeError, ValueError):
            parameters = {}
        accepts_timeout = (
            "deck_timeout_min" in parameters
            or any(p.kind is inspect.Parameter.VAR_KEYWORD
                   for p in parameters.values()))
        kwargs: dict = {}
        if args:
            kwargs["simulator_args"] = args
        if accepts_timeout:
            kwargs["deck_timeout_min"] = timeout
        out = run_spectre_deck(deck, work_dir, cancel, **kwargs)
        return SimulationOutput(out.values, out.stdout, out.seconds, out.runs)

    def parse_output(self, work_dir: Path, deck: Deck) -> SimulationOutput:
        log = work_dir / f"{deck.edge}.log"
        waveforms = read_psf_ascii(_psf_file(work_dir, deck.edge, log))
        text = log.read_text(errors="replace") if log.is_file() else ""
        return SimulationOutput(_values(deck, waveforms), text)
