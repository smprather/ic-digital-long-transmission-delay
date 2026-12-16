"""Logging for longhaul: one logger, and helpers to set its level and files.

The library logs under `longhaul` and never prints, so a caller chooses where the
output goes. The levels are chosen so a stuck run can be diagnosed:

  WARNING  something the user must know (a discarded polarity fix, a failed probe)
  INFO     per phase: one line per candidate, per wave, per mark
  DEBUG    per probe: its N, limit, cache hit, seconds and probe count
  VERBOSE  per deck: simulator start/finish, retries, stop-time growth, cancel

Set `LONGHAUL_LOG=INFO` (or `DEBUG` / `VERBOSE`) to adjust the console
level. A run's log file always records VERBOSE, whatever the console shows:
the logger's level drops to VERBOSE and each handler filters for itself.
"""

import contextvars
import logging
import os
import sys
import uuid
from collections.abc import Callable, Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, cast

LOGGER_NAME = "longhaul"
VERBOSE = 5  # below DEBUG: deck-level chatter

logging.addLevelName(VERBOSE, "VERBOSE")


class _LonghaulLogger(logging.Logger):
    def verbose(self, message: object, *args: object, **kwargs: Any) -> None:
        if self.isEnabledFor(VERBOSE):
            self._log(VERBOSE, message, args, **kwargs)


def logger(name: str | None = None) -> _LonghaulLogger:
    """The package logger, or one of its children."""
    return cast(
        _LonghaulLogger,
        logging.getLogger(LOGGER_NAME if name is None else f"{LOGGER_NAME}.{name}"),
    )


def _verbose(self, message, *args, **kwargs) -> None:
    if self.isEnabledFor(VERBOSE):
        self._log(VERBOSE, message, args, **kwargs)


cast(Any, logging.Logger).verbose = _verbose


def _formatter() -> logging.Formatter:
    return logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s",
                             datefmt="%H:%M:%S")


# The stack of active study tags, per execution context. A study's file
# handler is filtered to its tag, so concurrent studies (each in its own
# thread or context) each file only their own records.
_study_tags: contextvars.ContextVar[tuple[str, ...]] = contextvars.ContextVar(
    "longhaul_study_tags", default=())


def current_study_tags() -> tuple[str, ...]:
    """The study tags active in this execution context, outermost first."""
    return _study_tags.get()


class _DetachableFileHandler(logging.FileHandler):
    """A FileHandler that stays closed once detached.

    Stdlib FileHandler(mode="a") re-opens its file on the next emit after
    close(), leaking an FD and resurrecting a log a cancelling study just
    detached while its worker threads were still running. Once closed
    here, emit() is a no-op: a record raced in by a dying thread goes
    nowhere instead of reopening the file.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._detached = False

    def close(self) -> None:
        self.acquire()
        try:
            self._detached = True
            super().close()
        finally:
            self.release()

    def emit(self, record: logging.LogRecord) -> None:
        self.acquire()
        try:
            if self._detached:
                return
            super().emit(record)
        finally:
            self.release()


class _StudyTagFilter(logging.Filter):
    """Pass only records emitted while this handler's tag is active."""

    def __init__(self, tag: str) -> None:
        super().__init__()
        self.tag = tag

    def filter(self, record: logging.LogRecord) -> bool:
        return self.tag in _study_tags.get()


def attach_file_log(log_path: Path, *, scoped: bool = True,
                    tag: str | None = None) -> tuple[logging.Handler, Callable[[], None]]:
    """Additively attach a VERBOSE file handler for one study log.

    Never removes or replaces existing handlers (the session handler and
    other studies' handlers stay). When `scoped`, the handler carries a
    `study_tag` attribute and records only pass while that tag is active
    (see `study_log_context` / `run_log_context`). Returns the handler and
    a detach callable that removes and closes only this handler.
    """
    log = logger()
    path = Path(log_path)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handler: logging.Handler = _DetachableFileHandler(path, mode="a",
                                                          encoding="utf-8")
    except OSError:
        handler = logging.NullHandler()  # an unwritable log must not break the run
    else:
        handler.setLevel(VERBOSE)
        handler.setFormatter(_formatter())
    study_tag: str | None = None
    if scoped:
        study_tag = tag or uuid.uuid4().hex
        handler.addFilter(_StudyTagFilter(study_tag))
    cast(Any, handler).study_tag = study_tag
    if log.level == logging.NOTSET or log.level > VERBOSE:
        log.setLevel(VERBOSE)
    log.addHandler(handler)

    detached = False

    def detach() -> None:
        nonlocal detached
        if detached:
            return
        detached = True
        log.removeHandler(handler)
        try:
            handler.close()
        except OSError:
            pass

    return handler, detach


@contextmanager
def study_log_context(log_path: Path) -> Generator[str]:
    """File one study's records to `log_path` for the duration of the block.

    Yields the study tag. On exit the tag is popped and only this study's
    handler is detached; the session handler and other studies are
    untouched. Worker threads can re-enter the tag with `run_log_context`.
    """
    handler, detach = attach_file_log(log_path, scoped=True)
    tag = str(cast(Any, handler).study_tag)
    token = _study_tags.set(current_study_tags() + (tag,))
    try:
        yield tag
    finally:
        _study_tags.reset(token)
        detach()


@contextmanager
def run_log_context(tag: str) -> Generator[str]:
    """Mark this execution context with a study `tag` (for worker threads
    spawned inside a study, which do not inherit the context)."""
    token = _study_tags.set(current_study_tags() + (tag,))
    try:
        yield tag
    finally:
        _study_tags.reset(token)


def log_tail(path: Path, lines: int = 20) -> str:
    """The last `lines` lines of a log file, or "" when it cannot be read.

    Reads backwards from EOF in 64 KiB chunks and decodes the assembled
    tail once, so memory is O(tail size) however large the VERBOSE log is
    (and a multi-byte character split across a chunk boundary survives).
    """
    if lines <= 0:
        return ""
    try:
        target = Path(path)
        position = target.stat().st_size
        chunks: list[bytes] = []
        newlines = 0
        with target.open("rb") as handle:
            while position > 0 and newlines <= lines:
                step = min(65536, position)
                position -= step
                handle.seek(position)
                chunk = handle.read(step)
                chunks.append(chunk)
                newlines += chunk.count(b"\n")
    except OSError:
        return ""
    text = b"".join(reversed(chunks)).decode(encoding="utf-8", errors="replace")
    if not text:
        return ""
    # Split strictly on "\n": splitlines() also breaks on \r, \x0b, \x0c and
    # Unicode line separators, which would return too few actual log lines.
    parts = text.split("\n")
    if parts and parts[-1] == "":
        tail_lines = [part + "\n" for part in parts[:-1]]
    else:
        tail_lines = [part + "\n" for part in parts[:-1]] + [parts[-1]]
    return "".join(tail_lines[-lines:])


class _StderrHandler(logging.StreamHandler):
    """StreamHandler following current sys.stderr so test capture swaps stay safe."""

    @property
    def stream(self):
        return sys.stderr

    @stream.setter
    def stream(self, _value) -> None:
        pass


def configure(verbosity: str | None = None, stream=None, log_dir=None,
              name: str = "longhaul.log", debug: bool = False) -> Path | None:
    """Set the package logger's level and its handlers.

    The console handler's level is `verbosity`, else `LONGHAUL_LOG`, else
    WARNING; it validates against WARNING/INFO/DEBUG/VERBOSE. When
    `log_dir` is given, a VERBOSE file handler appends to
    `<log_dir>/<name>` and the logger's own level drops to VERBOSE so the
    file always records everything while the console stays at its level.
    `debug` is accepted for compatibility and ignored: nothing is ever
    written to a fixed temp-directory log.

    Returns the file path written, or None when no file handler was installed.
    """
    del debug  # never create a temp-directory debug log
    level_name = (verbosity or os.environ.get("LONGHAUL_LOG") or "warning").strip().upper()
    levels = {"WARNING": logging.WARNING, "INFO": logging.INFO, "DEBUG": logging.DEBUG,
              "VERBOSE": VERBOSE}
    if level_name not in levels:
        raise ValueError(f"unknown verbosity {level_name!r}; "
                         f"choose one of {', '.join(sorted(levels))}")
    console_level = levels[level_name]
    formatter = _formatter()
    handler: logging.StreamHandler = (
        logging.StreamHandler(stream) if stream is not None else _StderrHandler()
    )
    handler.setLevel(console_level)
    handler.setFormatter(formatter)
    handlers: list[logging.Handler] = [handler]

    path = None
    if log_dir is not None:
        try:
            directory = Path(log_dir)
            directory.mkdir(parents=True, exist_ok=True)
            path = directory / name
            file_handler = _DetachableFileHandler(path, mode="a", encoding="utf-8")
        except OSError:
            path = None  # a read-only log location must not break the run
        else:
            file_handler.setLevel(VERBOSE)
            file_handler.setFormatter(formatter)
            handlers.append(file_handler)
        log_level = VERBOSE
    else:
        log_level = console_level

    log = logger()
    for existing in list(log.handlers):
        if isinstance(existing, logging.FileHandler):
            existing.close()
    log.setLevel(log_level)
    log.handlers[:] = handlers
    log.propagate = False
    return path
