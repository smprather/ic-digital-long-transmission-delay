"""Run one LSF probe request on a worker host.

The executor writes a versioned request beside its staged inputs; this worker
runs both edges with the same stop-time retry the local path uses, copies the
artifacts back, and atomically publishes one response. It never reads the
submitter's live objects or environment.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from longhaul.deck import Deck
from longhaul.errors import MeasurementMissing, SimulationFailed
from longhaul.ngspice import ngspice_identity, run_deck

REQUEST_VERSION = 1
RESPONSE_VERSION = 1
# The worker runs ngspice decks; a request from another backend is refused rather
# than silently executed with the wrong simulator.
_WORKER_BACKENDS = ("ngspice",)


def _deck(edge: str, attempt: dict) -> Deck:
    return Deck(text=attempt["text"], edge=edge, n_stages=attempt["n_stages"],
                tstop_s=attempt["tstop_s"], names=tuple(attempt["names"]),
                derate=attempt["derate"], tran_step_ps=attempt["tran_step_ps"])


def _copy(source: Path, destination: Path) -> None:
    if source.is_file():
        shutil.copy2(source, destination)


def _run_edge(item: dict, scratch: Path, result_dir: Path, run_deck_fn) -> dict:
    """Run one edge's attempts in order, keeping the first that measures fully."""
    edge = item["edge"]
    for index, attempt in enumerate(item["attempts"]):
        deck = _deck(edge, attempt)
        digest = hashlib.sha256(deck.text.encode()).hexdigest()
        if digest != attempt["sha256"]:
            raise SimulationFailed(f"{edge}: the deck text does not match its digest")
        try:
            output = run_deck_fn(deck, scratch, None)
        except MeasurementMissing:
            # Keep the failed attempt's log, then retry with a longer stop time.
            _copy(scratch / f"{edge}.log", result_dir / f"{edge}.attempt{index}.log")
            continue
        _copy(scratch / f"{edge}.sp", result_dir / f"{edge}.sp")
        _copy(scratch / f"{edge}.log", result_dir / f"{edge}.log")
        _copy(scratch / f"{edge}_wave_full.dat",
              result_dir / f"{edge}_wave_full.dat")
        return {"attempt": index, "tstop_s": deck.tstop_s,
                "deck_sha256": digest, "values": output.values,
                # Every failed attempt ran a deck too.
                "runs": index + output.runs, "seconds": output.seconds}
    raise SimulationFailed(f"{edge}: every attempt missed a measurement")


def run_request(request_path: Path, response_path: Path, *,
                run_deck_fn=run_deck, identity_fn=ngspice_identity) -> int:
    """Run one request and write its response; returns a process exit code.

    The response carries this host's own simulator identity, never the one the
    request hoped for, so the coordinator can refuse a mismatched worker.
    """
    try:
        request = json.loads(request_path.read_text())
    except (OSError, ValueError) as error:
        print(f"longhaul farm worker: cannot read {request_path}: {error}",
              file=sys.stderr)
        return 2
    if not isinstance(request, dict) or request.get("version") != REQUEST_VERSION:
        print("longhaul farm worker: unknown request version", file=sys.stderr)
        return 2
    if str(request.get("backend", "")).split(":", 1)[0] not in _WORKER_BACKENDS:
        print(f"longhaul farm worker: unsupported backend {request.get('backend')!r}; "
              f"this worker runs {', '.join(_WORKER_BACKENDS)}", file=sys.stderr)
        return 2
    result_dir = request_path.parent / "result"
    result_dir.mkdir(exist_ok=True)
    scratch = Path(tempfile.mkdtemp(prefix="longhaul-probe-"))
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = {item["edge"]: pool.submit(
                _run_edge, item, scratch, result_dir, run_deck_fn)
                for item in request["edges"]}
        edges = {edge: future.result() for edge, future in futures.items()}
        # This host's own identity, computed here and not echoed from the request.
        identity = identity_fn()
    except BaseException as error:  # noqa: BLE001 - reported to the coordinator
        print(f"longhaul farm worker: {error}", file=sys.stderr)
        return 1
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    response = {"version": RESPONSE_VERSION, "key": request["key"],
                "backend": request["backend"], "ngspice": identity, "edges": edges}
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
