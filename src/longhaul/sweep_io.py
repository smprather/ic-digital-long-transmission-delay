"""A sweep run's output directory: its name, its provenance and its points CSV."""

import csv
import hashlib
import json
import re
import shutil
from dataclasses import fields, replace
from datetime import datetime
from pathlib import Path
from typing import Self

import longhaul
from longhaul import outputs
from longhaul.cache import run_fingerprint, run_settings
from longhaul.model import ROUTE_SCALAR_FIELDS, RouteInputs
from longhaul.sweep import PointResult, SweepPlan, curve_label
from longhaul.sweep_spec import Provenance, SweepSpec, dump_sweep

# The provenance setting that holds the fingerprint of the resolved run inputs.
FINGERPRINT_KEY = "run_fingerprint"


def safe_name(name: str) -> str:
    """`name` as a file-name part: unsafe runs become one `-`, edges are trimmed."""
    return re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip("-.") or "sweep"


def new_sweep_dir(root: Path, name: str, now: datetime | None = None) -> Path:
    """Create and return a fresh timestamped directory under `root`."""
    now = now or datetime.now()
    base = f"{now:%Y%m%d-%H%M%S}-{safe_name(name)}"
    path, n = Path(root) / base, 1
    while True:
        try:
            path.mkdir(parents=True)
            return path
        except FileExistsError:
            n += 1
            path = Path(root) / f"{base}-{n}"


def settings_digests(settings: dict) -> dict[str, str]:
    """A short digest per top-level setting, the config path excepted."""
    return {k: hashlib.sha256(json.dumps(v, sort_keys=True).encode()).hexdigest()[:16]
            for k, v in settings.items() if k != "config"}


def provenance_settings(tech, *, sigma: float | None = None) -> dict[str, str]:
    """What a study records: the digests of the probe-identity settings, the
    effective variation multiplier, and the fingerprint of the resolved run inputs."""
    effective = tech.cfg.variation_sigma if sigma is None else sigma
    return {**settings_digests(run_settings(tech)),
            "variation_sigma": f"{effective:g}",
            FINGERPRINT_KEY: run_fingerprint(tech, sigma=sigma)}


def changed_settings(recorded: dict, current: dict) -> list[str]:
    return sorted(k for k in recorded.keys() | current.keys()
                  if recorded.get(k) != current.get(k) or (k in recorded) != (k in current))


def lacks_fingerprint(recorded: dict) -> bool:
    """True for a study recorded before run fingerprints existed."""
    return FINGERPRINT_KEY not in recorded


def replay_report(recorded: dict, tech, *, sigma: float | None = None) -> tuple[list[str], bool]:
    """The recorded settings that no longer match, and whether the record predates
    run fingerprints. A missing fingerprint is not a changed setting - it cannot be
    compared - so the caller reports it as its own diagnostic."""
    changed = changed_settings(recorded, provenance_settings(tech, sigma=sigma))
    pre_fingerprint = lacks_fingerprint(recorded)
    if pre_fingerprint:
        changed = [k for k in changed if k != FINGERPRINT_KEY]
    return changed, pre_fingerprint


def replay_changes(spec: SweepSpec, tech) -> list[str]:
    """The settings that differ from the ones this sweep was recorded with."""
    if spec.provenance is None:
        return []
    return replay_report(spec.provenance.settings, tech, sigma=spec.fixed.get("sigma"))[0]


def write_sweep_toml(directory: Path, plan: SweepPlan, tech, sweep_id: str,
                     *, sigma: float | None = None) -> Path:
    if sigma is None:
        sigma = plan.spec.fixed.get("sigma")
    prov = Provenance(
        config=str(Path(tech.cfg.path).resolve()), version=longhaul.__version__,
        sweep_id=sweep_id, settings=provenance_settings(tech, sigma=sigma),
        x_values=plan.x_values, curves=tuple(map(curve_label, plan.curves)),
        skipped=plan.skipped)
    path = Path(directory) / "sweep.toml"
    path.write_text(dump_sweep(replace(plan.spec, provenance=prov)))
    return path


RUN_FILES = ("points.csv", "sweep.toml")


def copy_run_files(run_directory: Path, destination: Path) -> list[Path]:
    """Copy the files a run recorded, so an export carries that run's own inputs,
    provenance and points. A file the run never wrote is left out, not invented."""
    copied = []
    for name in RUN_FILES:
        source = Path(run_directory) / name
        if source.is_file():
            shutil.copy(source, Path(destination) / name)
            copied.append(Path(destination) / name)
    return copied


CSV_COLUMNS = (
    ("sweep_id", "curve", "x")
    + ROUTE_SCALAR_FIELDS
    + ("max_tran_ns", "sigma_multiplier", "status")
    + outputs.names()
    + ("best_n", "best_worst_tran_s", "simulated", "cached", "seconds", "error", "probe_keys"))


def _cell(value) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


class PointsCsv:
    """points.csv, written row by row and flushed so a Ctrl-C keeps what was solved."""

    def __init__(self, path: Path):
        self._file = open(path, "w", newline="")  # noqa: SIM115  kept open between writes
        self._writer = csv.writer(self._file)
        self._writer.writerow(CSV_COLUMNS)
        self._file.flush()

    def write(self, point: PointResult, sweep_id: str) -> None:
        res = point.result
        row = {"sweep_id": sweep_id, "curve": curve_label(point.point.curve),
               "x": point.point.x, "max_tran_ns": point.point.max_tran_ns,
               "status": point.status, "error": point.error}
        row.update({f.name: getattr(point.route, f.name) for f in fields(RouteInputs)})
        if res is not None:
            row.update(outputs.values(res))
            row.update(sigma_multiplier=res.sigma_multiplier,
                       best_n=res.best_n, best_worst_tran_s=res.best_worst_tran_s,
                       simulated=res.simulated, cached=res.cached, seconds=res.seconds,
                       error=res.error or point.error,
                       probe_keys=";".join(k["key"] for k in res.probe_keys))
        self._writer.writerow(_cell(row.get(c)) for c in CSV_COLUMNS)
        self._file.flush()

    def close(self) -> None:
        self._file.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc) -> None:
        self.close()
