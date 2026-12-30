"""No-longer-used keys in Solve/Sweep/Optimize study files.

One registry drives both the loader warnings and `longhaul check --update`, so
an obsolete key cannot warn without also being removable.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from longhaul.logging_setup import logger

STUDY_FLAGS = {"solve": "--solve", "sweep": "--sweep", "optimize": "--opt"}
_LEGACY_SEARCH_REASON = (
    "the search restarts until the domain is exhausted; "
    "use optimize.max_minutes for a time limit")


@dataclass(frozen=True)
class StudyObsoleteKey:
    kind: str
    key: str  # dotted, e.g. "optimize.budget_sims"
    reason: str


OBSOLETE_STUDY_KEYS: tuple[StudyObsoleteKey, ...] = (
    StudyObsoleteKey(
        "optimize", "optimize.budget_sims",
        "the search restarts until the domain is exhausted, cancelled, or "
        "max_minutes elapses"),
    StudyObsoleteKey("optimize", "optimize.tol", _LEGACY_SEARCH_REASON),
    StudyObsoleteKey("optimize", "optimize.restarts", _LEGACY_SEARCH_REASON),
    StudyObsoleteKey("optimize", "search.tol", _LEGACY_SEARCH_REASON),
    StudyObsoleteKey("optimize", "search.restarts", _LEGACY_SEARCH_REASON),
    StudyObsoleteKey("optimize", "lock.end_load", "the end load is always enabled"),
    StudyObsoleteKey("solve", "solve.end_load", "the end load is always enabled"),
    StudyObsoleteKey("sweep", "sweep.fixed.end_load", "the end load is always enabled"),
    StudyObsoleteKey(
        "optimize", "lock.decap_neighbors",
        "decaps are always placed on all stage drivers"),
    StudyObsoleteKey(
        "solve", "solve.decap_neighbors",
        "decaps are always placed on all stage drivers"),
    StudyObsoleteKey(
        "sweep", "sweep.fixed.decap_neighbors",
        "decaps are always placed on all stage drivers"),
)


def study_obsolete_keys(kind: str) -> tuple[StudyObsoleteKey, ...]:
    """The obsolete keys registered for one study file kind, in registry order."""
    return tuple(entry for entry in OBSOLETE_STUDY_KEYS if entry.kind == kind)


def _has_key(root: Mapping[str, Any], key: str) -> bool:
    node: Any = root
    for part in key.split("."):
        if not isinstance(node, Mapping) or part not in node:
            return False
        node = node[part]
    return True


def present_study_obsolete_keys(
        kind: str, root: Mapping[str, Any]) -> tuple[StudyObsoleteKey, ...]:
    """The obsolete keys `root` still carries for `kind`, in registry order."""
    return tuple(entry for entry in study_obsolete_keys(kind)
                 if _has_key(root, entry.key))


def study_remedy(kind: str, path: Path | str | None = None,
                 action: str = "remove it") -> str:
    """The `check --update` command that fixes a study-file notice."""
    flag = STUDY_FLAGS.get(kind, f"--{kind}")
    target = str(path) if path is not None else "<file>"
    return f"run longhaul check --update {flag} {target} to {action}"


def warn_obsolete_study_keys(kind: str, doc: Mapping[str, Any],
                             path: Path | str | None = None) -> None:
    """Log one warning per obsolete table/reason group in a study document."""
    groups: dict[tuple[str, str], list[StudyObsoleteKey]] = {}
    order: list[tuple[str, str]] = []
    for entry in present_study_obsolete_keys(kind, doc):
        table, _leaf = entry.key.rsplit(".", 1)
        key = (table, entry.reason)
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(entry)
    remedy = study_remedy(kind, path)
    for table, reason in order:
        entries = groups[(table, reason)]
        leaves = "/".join(entry.key.rsplit(".", 1)[1] for entry in entries)
        verb = "are" if len(entries) > 1 else "is"
        logger(kind).warning(
            "%s.%s %s no longer used: %s; %s",
            table, leaves, verb, reason, remedy)
