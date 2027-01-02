"""Expand `--cache-from` patterns and attach other runs' read-only probe caches."""

import glob
import json
import os
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

SKIP_REASONS = ("this run", "not a run", "empty cache", "other version")


@dataclass(frozen=True)
class AttachedRun:
    run_dir: Path
    cache_dir: Path
    probes: int          # probes recorded under this config's settings
    other: int           # probes recorded under other same-version settings


@dataclass(frozen=True)
class CacheFromReport:
    patterns: tuple[str, ...]
    matched: int                                  # distinct dirs the patterns matched
    attached: tuple[AttachedRun, ...]             # lookup order
    skipped: tuple[tuple[Path, str], ...]         # (dir, reason in SKIP_REASONS)
    empty_patterns: tuple[str, ...]               # patterns that matched nothing

    def summary(self) -> str:
        shown = ", ".join(f"'{pattern}'" for pattern in self.patterns)
        probes = sum(run.probes for run in self.attached)
        text = (f"cache-from {shown}: {self.matched} runs, "
                f"{len(self.attached)} attached "
                f"({probes} cached results for this config)")
        counts = Counter(reason for _run_dir, reason in self.skipped)
        order = tuple(reversed(SKIP_REASONS))
        parts = [f"{counts[reason]} {reason}"
                 for reason in order if counts[reason] > 0]
        if parts:
            text += "; skipped " + ", ".join(parts)
        return text

    def warning(self) -> str | None:
        parts = [f"cache-from: no run matched '{pattern}'"
                 for pattern in self.empty_patterns]
        if not self.attached:
            parts.append("cache-from: no usable run; everything will be simulated")
        return "; ".join(parts) if parts else None

    def details(self) -> str:
        lines = []
        for run in self.attached:
            extra = f", {run.other} other settings" if run.other else ""
            lines.append(
                f"{run.run_dir}: {run.probes} cached results for this config{extra}")
        for run_dir, reason in self.skipped:
            lines.append(f"{run_dir}: skipped ({reason})")
        return "\n".join(lines)


def classify(run_dir: Path, ours: dict) -> AttachedRun | str:
    """Classify one run directory against this config's `run_settings`."""
    run_dir = Path(run_dir).resolve()
    cache_dir = run_dir / "cache"
    if not cache_dir.is_dir():
        return "not a run"
    journal = cache_dir / "probes.jsonl"
    try:
        text = journal.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return "empty cache"
    if not text.strip():
        return "empty cache"
    ours_settings = {key: value for key, value in ours.items() if key != "config"}
    saw_record = False
    saw_same_version = False
    probes = other = 0
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            document = json.loads(line)
        except ValueError:
            continue
        if not isinstance(document, dict):
            continue
        settings = document.get("settings")
        if not isinstance(settings, dict):
            continue
        saw_record = True
        candidate = {key: value for key, value in settings.items()
                     if key != "config"}
        if candidate.get("version") != ours_settings.get("version"):
            continue
        saw_same_version = True
        if candidate == ours_settings:
            probes += 1
        else:
            other += 1
    if not saw_record:
        return "empty cache"
    if not saw_same_version:
        return "other version"
    return AttachedRun(run_dir=run_dir, cache_dir=cache_dir,
                       probes=probes, other=other)


def _matched_dirs(pattern: str) -> list[str]:
    expanded = os.path.expanduser(pattern)
    if glob.has_magic(expanded):
        return sorted(glob.glob(expanded))
    return [expanded] if os.path.exists(expanded) else []


def resolve_cache_from(patterns: Sequence[str], ours: dict, *,
                       own_run_dir: Path | None) -> CacheFromReport:
    """Expand the patterns, classify every matched run and order attached runs."""
    patterns = tuple(patterns)
    own = Path(own_run_dir).resolve() if own_run_dir is not None else None
    matched: dict[Path, Path] = {}
    empty_patterns: list[str] = []
    for pattern in patterns:
        matches = _matched_dirs(pattern)
        if not matches:
            empty_patterns.append(pattern)
            continue
        for raw in matches:
            path = Path(raw)
            if path.name == "cache" and path.is_dir():
                path = path.parent
            resolved = path.resolve()
            matched.setdefault(resolved, resolved)
    attached: list[AttachedRun] = []
    skipped: list[tuple[Path, str]] = []
    for run_dir in matched:
        if own is not None and run_dir == own:
            skipped.append((run_dir, "this run"))
            continue
        result = classify(run_dir, ours)
        if isinstance(result, AttachedRun):
            attached.append(result)
        else:
            skipped.append((run_dir, result))

    def journal_mtime(run: AttachedRun) -> int:
        try:
            return (run.cache_dir / "probes.jsonl").stat().st_mtime_ns
        except OSError:
            return 0

    attached.sort(key=journal_mtime, reverse=True)
    return CacheFromReport(patterns=patterns, matched=len(matched),
                           attached=tuple(attached), skipped=tuple(skipped),
                           empty_patterns=tuple(empty_patterns))


def attach(tech, report: CacheFromReport) -> None:
    """Point `tech` at the report's attached caches (read-only)."""
    tech.cache_from = tuple(run.cache_dir for run in report.attached)


def cache_dirs(tech) -> tuple[Path, ...]:
    """The tech's own cache followed by every attached cache."""
    return (tech.cache_dir, *getattr(tech, "cache_from", ()))
