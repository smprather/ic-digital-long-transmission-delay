"""Logging for longhaul: one logger, and a helper to set its level from a flag.

The library logs under `longhaul` and never prints, so a caller chooses where the
output goes. The levels are chosen so a stuck run can be diagnosed:

  WARNING  something the user must know (a discarded polarity fix, a failed probe)
  INFO     per phase: one line per candidate, per wave, per mark
  DEBUG    per probe: its N, limit, cache hit, seconds and probe count
  VERBOSE  per deck: ngspice start/finish, retries, stop-time growth, cancel

Use `--verbose` (INFO) and `--debug` (DEBUG) on any command; `LONGHAUL_LOG=VERBOSE`
sets the last level.
"""

import logging
import os
import sys
import tempfile
from pathlib import Path

LOGGER_NAME = "longhaul"
# A debug run always logs here, so whoever is debugging knows where to look without
# being told the run directory. Per-run copies still go into the run directory.
DEBUG_LOG_DIR = Path(tempfile.gettempdir()) / "longhaul-logs"
VERBOSE = 5  # below DEBUG: deck-level chatter

logging.addLevelName(VERBOSE, "VERBOSE")


def logger(name: str | None = None) -> logging.Logger:
    """The package logger, or one of its children."""
    return logging.getLogger(LOGGER_NAME if name is None else f"{LOGGER_NAME}.{name}")


def _verbose(self, message, *args, **kwargs) -> None:
    if self.isEnabledFor(VERBOSE):
        self._log(VERBOSE, message, args, **kwargs)


logging.Logger.verbose = _verbose  # type: ignore[attr-defined]


def configure(verbosity: str | None = None, stream=None, log_dir=None,
              name: str = "longhaul.log", debug: bool = False) -> Path | None:
    """Set the package logger's level and its handlers.

    `verbosity` is "warning", "info", "debug" or "verbose"; None falls back to
    `LONGHAUL_LOG`, then "warning". Messages always go to `stream` (stderr by
    default) and are also appended to `<log_dir>/<name>` when `log_dir` is given.
    `debug` adds the fixed DEBUG_LOG_DIR copy.

    Returns the last path written, or None when no file handler was installed.
    """
    level_name = (verbosity or os.environ.get("LONGHAUL_LOG") or "warning").strip().upper()
    levels = {"WARNING": logging.WARNING, "INFO": logging.INFO, "DEBUG": logging.DEBUG,
              "VERBOSE": VERBOSE}
    if level_name not in levels:
        raise ValueError(f"unknown verbosity {level_name!r}; "
                         f"choose one of {', '.join(sorted(levels))}")
    log = logger()
    log.setLevel(levels[level_name])
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s",
                                  datefmt="%H:%M:%S")
    handler = logging.StreamHandler(stream or sys.stderr)
    handler.setFormatter(formatter)
    handlers = [handler]

    targets: list[tuple[Path, str]] = []
    if debug:
        targets.append((DEBUG_LOG_DIR, "longhaul.log"))
    if log_dir is not None:
        targets.append((Path(log_dir), name))

    path = None
    for directory, file_name in targets:
        try:
            directory.mkdir(parents=True, exist_ok=True)
            path = directory / file_name
            file_handler = logging.FileHandler(path, mode="a", encoding="utf-8")
        except OSError:
            continue  # a read-only log location must not break the run
        file_handler.setFormatter(formatter)
        handlers.append(file_handler)

    log.handlers[:] = handlers
    log.propagate = False
    return path
