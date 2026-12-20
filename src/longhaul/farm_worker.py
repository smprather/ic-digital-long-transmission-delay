"""Run one LSF probe request on a worker host.

The executor writes a versioned request beside its staged inputs; this worker
runs both edges with the same stop-time retry the local path uses, copies the
artifacts back, and atomically publishes one response. It never reads the
submitter's live objects or environment.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import math
import os
import shutil
import socket
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from longhaul.config import DEFAULT_DECK_TIMEOUT_MIN
from longhaul.deck import Deck
from longhaul.errors import MeasurementMissing, SimulationFailed
from longhaul.measure import measure_from_json, signal_from_json
from longhaul.ngspice import ngspice_identity, run_deck
from longhaul.spectre import run_spectre_deck, spectre_identity

REQUEST_VERSION = 3
RESPONSE_VERSION = 3

# Pilot timing. The protocol is shared by the session (pilot.py) and the
# worker host (farm_pilot.py), so both read these constants.
PILOT_HEARTBEAT_S = 5.0
# A peer whose heartbeat counter/message does not advance for this long is
# dead: the pilot kills its simulation, the session requeues the request.
HEARTBEAT_TIMEOUT_S = 60.0
SESSION_HEARTBEAT_STALE_S = HEARTBEAT_TIMEOUT_S
PILOT_STALE_S = HEARTBEAT_TIMEOUT_S
PILOT_LIFETIME_CAP_S = 12 * 3600.0  # pilot wall limit floor: at least 12 h


def _deck(edge: str, attempt: dict) -> Deck:
    return Deck(text=attempt["text"], edge=edge, n_stages=attempt["n_stages"],
                tstop_s=attempt["tstop_s"], names=tuple(attempt["names"]),
                derate=attempt["derate"], tran_step_ps=attempt["tran_step_ps"],
                measures=tuple(measure_from_json(m) for m in attempt["measures"]),
                waveform=tuple(signal_from_json(s) for s in attempt["waveform"]),
                optional=tuple(attempt.get("optional", ())))


def _copy(source: Path, destination: Path) -> None:
    if source.is_file():
        shutil.copy2(source, destination)


def _accepts_keyword(fn, keyword: str) -> bool:
    try:
        parameters = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    named = parameters.get(keyword)
    if named is not None and named.kind is not inspect.Parameter.POSITIONAL_ONLY:
        return True
    return any(parameter.kind is inspect.Parameter.VAR_KEYWORD
               for parameter in parameters.values())


def _run_edge(item: dict, scratch: Path, result_dir: Path, run_deck_fn,
              simulator_args: tuple[str, ...] = (),
              deck_timeout_min: float | None = None,
              cancel=None) -> dict:
    """Run one edge's attempts in order, keeping the first that measures fully."""
    edge = item["edge"]
    for index, attempt in enumerate(item["attempts"]):
        deck = _deck(edge, attempt)
        digest = hashlib.sha256(deck.text.encode()).hexdigest()
        if digest != attempt["sha256"]:
            raise SimulationFailed(f"{edge}: the deck text does not match its digest")
        try:
            kwargs = {}
            if simulator_args:
                kwargs["simulator_args"] = simulator_args
            if (deck_timeout_min is not None
                    and _accepts_keyword(run_deck_fn, "deck_timeout_min")):
                kwargs["deck_timeout_min"] = deck_timeout_min
            output = run_deck_fn(deck, scratch, cancel, **kwargs)
        except MeasurementMissing:
            # Keep the failed attempt's deck and logs, then retry longer.
            for suffix in ("sp", "log", "spectre.log"):
                _copy(scratch / f"{edge}.{suffix}",
                      result_dir / f"{edge}.attempt{index}.{suffix}")
            continue
        except BaseException:
            # The scratch directory is deleted with the request: keep what the
            # failed run left, under names a later attempt cannot overwrite.
            for suffix in ("sp", "log", "spectre.log"):
                _copy(scratch / f"{edge}.{suffix}", result_dir / f"{edge}.failed.{suffix}")
            raise
        _copy(scratch / f"{edge}.sp", result_dir / f"{edge}.sp")
        _copy(scratch / f"{edge}.log", result_dir / f"{edge}.log")
        _copy(scratch / f"{edge}.spectre.log", result_dir / f"{edge}.spectre.log")
        _copy(scratch / f"{edge}_wave_full.dat",
              result_dir / f"{edge}_wave_full.dat")
        return {"attempt": index, "tstop_s": deck.tstop_s,
                "deck_sha256": digest, "values": output.values,
                # Every failed attempt ran a deck too.
                "runs": index + output.runs, "seconds": output.seconds}
    # Every attempt missed a measurement: keep the last attempt's deck and
    # logs as the failed artifacts before giving up.
    for suffix in ("sp", "log", "spectre.log"):
        _copy(scratch / f"{edge}.{suffix}", result_dir / f"{edge}.failed.{suffix}")
    raise SimulationFailed(f"{edge}: every attempt missed a measurement")


def run_request(request_path: Path, response_path: Path, *, backends=None,
                cancel=None) -> int:
    """Run one request and write its response; returns a process exit code.

    `backends` maps a backend name to its `(run_deck_fn, identity_fn)` pair;
    the request's `"backend"` prefix (before `:`) selects the pair, so a
    request for a simulator this worker does not run is refused rather than
    silently executed with the wrong one. The response carries this host's
    own simulator identity, never the one the request hoped for, so the
    coordinator can refuse a mismatched worker.
    """
    if backends is None:
        backends = {"ngspice": (run_deck, ngspice_identity),
                    "spectre": (run_spectre_deck, spectre_identity)}
    try:
        request = json.loads(request_path.read_text())
    except (OSError, ValueError) as error:
        print(f"longhaul farm worker: cannot read {request_path}: {error}",
              file=sys.stderr)
        return 2
    if not isinstance(request, dict) or request.get("version") != REQUEST_VERSION:
        print("longhaul farm worker: unknown request version", file=sys.stderr)
        return 2
    prefix = str(request.get("backend", "")).split(":", 1)[0]
    if prefix not in backends:
        print(f"longhaul farm worker: unsupported backend {request.get('backend')!r}; "
              f"this worker runs {', '.join(backends)}", file=sys.stderr)
        return 2
    raw_args = request.get("simulator_args", ())
    if not isinstance(raw_args, list | tuple) or not all(isinstance(a, str) for a in raw_args):
        print("longhaul farm worker: invalid simulator_args in request", file=sys.stderr)
        return 2
    sim_args = tuple(raw_args)
    raw_timeout = request.get("deck_timeout_min", DEFAULT_DECK_TIMEOUT_MIN)
    if (isinstance(raw_timeout, bool)
            or not isinstance(raw_timeout, (int, float))
            or not (math.isfinite(float(raw_timeout)) and float(raw_timeout) >= 0)):
        print("longhaul farm worker: invalid deck_timeout_min in request", file=sys.stderr)
        return 2
    deck_timeout_min = float(raw_timeout)
    run_deck_fn, identity_fn = backends[prefix]
    result_dir = request_path.parent / "result"
    result_dir.mkdir(exist_ok=True)
    # Scratch inside the shared job directory: never the execution host's /tmp.
    scratch = request_path.parent / "scratch"
    scratch.mkdir(parents=True, exist_ok=True)
    try:
        with ThreadPoolExecutor(max_workers=len(request["edges"]) or 1) as pool:
            futures = {item["edge"]: pool.submit(
                _run_edge, item, scratch, result_dir, run_deck_fn, sim_args,
                deck_timeout_min, cancel)
                for item in request["edges"]}
        edges = {edge: future.result() for edge, future in futures.items()}
        # This host's own identity, computed here and not echoed from the request.
        identity = identity_fn()
    except BaseException as error:  # noqa: BLE001 - reported to the coordinator
        print(f"longhaul farm worker: {error}", file=sys.stderr)
        if any(result_dir.glob("*.failed.*")):
            # The error names the scratch copies, which are about to go.
            print(f"longhaul farm worker: the failed deck and logs are kept in {result_dir}",
                  file=sys.stderr)
        return 1
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    response = {"version": RESPONSE_VERSION, "key": request["key"], "host": socket.gethostname(),
                "backend": request["backend"], "simulator": identity, "edges": edges}
    tmp = response_path.with_name(f".{response_path.name}.tmp")
    tmp.write_text(json.dumps(response))
    os.replace(tmp, response_path)
    return 0


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 2:
        print("usage: python -m longhaul.farm_worker REQUEST RESPONSE",
              file=sys.stderr)
        return 2
    return run_request(Path(args[0]), Path(args[1]))


if __name__ == "__main__":
    raise SystemExit(main())
