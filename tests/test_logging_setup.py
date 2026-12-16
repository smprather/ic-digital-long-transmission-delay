import io
import logging
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest

from longhaul import logging_setup
from longhaul.logging_setup import (
    VERBOSE,
    attach_file_log,
    configure,
    current_study_tags,
    log_tail,
    logger,
    run_log_context,
    study_log_context,
)


@pytest.fixture(autouse=True)
def _restore_logger():
    log = logger()
    saved_handlers = list(log.handlers)
    saved_level = log.level
    saved_propagate = log.propagate
    yield
    for handler in list(log.handlers):
        if handler not in saved_handlers:
            log.removeHandler(handler)
            handler.close()
    log.handlers[:] = saved_handlers
    log.setLevel(saved_level)
    log.propagate = saved_propagate


def _handlers_by_type(log):
    streams = [h for h in log.handlers
               if isinstance(h, logging.StreamHandler)
               and not isinstance(h, logging.FileHandler)]
    files = [h for h in log.handlers if isinstance(h, logging.FileHandler)]
    return streams, files


def test_configure_file_is_verbose_while_console_defaults_to_warning(
        tmp_path, monkeypatch):
    monkeypatch.delenv("LONGHAUL_LOG", raising=False)
    stream = io.StringIO()

    path = configure(stream=stream, log_dir=tmp_path / "logs")

    log = logger()
    streams, files = _handlers_by_type(log)
    assert path == tmp_path / "logs" / "longhaul.log"
    assert [h.level for h in streams] == [logging.WARNING]
    assert [h.level for h in files] == [VERBOSE]
    assert log.level == VERBOSE

    log.log(VERBOSE, "deck-level detail")
    log.warning("something failed")
    console = stream.getvalue()
    assert "deck-level detail" not in console
    assert "something failed" in console
    text = path.read_text()
    assert "deck-level detail" in text
    assert "something failed" in text


def test_configure_longhaul_log_env_sets_console_only(tmp_path, monkeypatch):
    monkeypatch.setenv("LONGHAUL_LOG", "debug")
    stream = io.StringIO()

    configure(stream=stream, log_dir=tmp_path / "logs")

    log = logger()
    streams, files = _handlers_by_type(log)
    assert [h.level for h in streams] == [logging.DEBUG]
    assert [h.level for h in files] == [VERBOSE]
    assert log.level == VERBOSE


def test_configure_verbosity_argument_beats_the_env(tmp_path, monkeypatch):
    monkeypatch.setenv("LONGHAUL_LOG", "warning")
    stream = io.StringIO()

    configure(verbosity="verbose", stream=stream)

    log = logger()
    streams, files = _handlers_by_type(log)
    assert [h.level for h in streams] == [VERBOSE]
    assert files == []
    assert log.level == VERBOSE


def test_configure_debug_true_never_creates_the_tmp_log_dir(tmp_path):
    stream = io.StringIO()

    assert not hasattr(logging_setup, "DEBUG_LOG_DIR")
    path = configure(stream=stream, debug=True)

    assert path is None
    _streams, files = _handlers_by_type(logger())
    assert files == []
    assert not (Path(tempfile.gettempdir()) / "longhaul-logs").exists() or not files


def test_configure_rejects_an_unknown_verbosity():
    with pytest.raises(ValueError, match="unknown verbosity"):
        configure(verbosity="shouty", stream=io.StringIO())


def test_attach_file_log_is_scoped_additive_and_detaches_cleanly(tmp_path):
    session = tmp_path / "session.log"
    configure(stream=io.StringIO(), log_dir=session.parent, name=session.name)
    session_handlers = list(logger().handlers)

    handler, detach = attach_file_log(tmp_path / "study.log")
    assert handler in logger().handlers
    assert handler.level == VERBOSE
    assert handler.study_tag

    with run_log_context(handler.study_tag):
        assert current_study_tags() == (handler.study_tag,)
        logger().log(VERBOSE, "scoped detail")
    logger().warning("unscoped warning")

    detach()
    assert handler not in logger().handlers
    assert list(logger().handlers) == session_handlers

    text = (tmp_path / "study.log").read_text()
    assert "scoped detail" in text
    assert "unscoped warning" not in text
    assert "scoped detail" in session.read_text()


def test_study_log_context_yields_its_tag_and_restores_the_stack(tmp_path):
    configure(stream=io.StringIO())

    with study_log_context(tmp_path / "a.log") as tag:
        assert current_study_tags() == (tag,)
        logger().warning("inside the study")
    assert current_study_tags() == ()

    assert "inside the study" in (tmp_path / "a.log").read_text()


def test_two_concurrent_study_logs_do_not_clobber_each_other(tmp_path):
    session_dir = tmp_path / "session"
    configure(stream=io.StringIO(), log_dir=session_dir)
    session_handlers = list(logger().handlers)
    barrier = Barrier(2)

    def work(name, message):
        with study_log_context(tmp_path / f"{name}.log"):
            barrier.wait(timeout=10)
            logger().log(VERBOSE, message)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(work, "one", "only-in-one"),
                   pool.submit(work, "two", "only-in-two")]
        for future in futures:
            future.result(timeout=30)

    one = (tmp_path / "one.log").read_text()
    two = (tmp_path / "two.log").read_text()
    session = (session_dir / "longhaul.log").read_text()
    assert "only-in-one" in one and "only-in-two" not in one
    assert "only-in-two" in two and "only-in-one" not in two
    assert "only-in-one" in session and "only-in-two" in session
    assert list(logger().handlers) == session_handlers


def test_a_detached_handler_never_reopens_its_file(tmp_path):
    configure(stream=io.StringIO())
    handler, detach = attach_file_log(tmp_path / "study.log", scoped=False)
    logger().warning("before detach")
    before = (tmp_path / "study.log").read_text()
    assert "before detach" in before

    detach()
    record = logging.LogRecord("longhaul", logging.WARNING, __file__, 1,
                               "after detach", (), None)
    handler.emit(record)

    assert handler.stream is None
    assert (tmp_path / "study.log").read_text() == before


def test_configure_file_handler_is_detachable_too(tmp_path):
    configure(stream=io.StringIO(), log_dir=tmp_path / "logs")
    _streams, files = _handlers_by_type(logger())
    assert len(files) == 1
    handler = files[0]
    handler.close()
    record = logging.LogRecord("longhaul", logging.WARNING, __file__, 1,
                               "after close", (), None)
    handler.emit(record)
    assert handler.stream is None
    assert "after close" not in (tmp_path / "logs" / "longhaul.log").read_text()


def test_log_tail_reads_last_lines_and_tolerates_missing_files(tmp_path):
    path = tmp_path / "x.log"
    path.write_text("one\ntwo\nthree\n")

    assert log_tail(path, 2) == "two\nthree\n"
    assert log_tail(path) == "one\ntwo\nthree\n"
    assert log_tail(tmp_path / "missing.log") == ""
    assert log_tail(path, 0) == ""


def test_log_tail_bounds_reads_on_a_large_file_with_utf8(tmp_path):
    import tracemalloc

    path = tmp_path / "big.log"
    lines = [f"line {i} " + "x" * 100 for i in range(3000)]
    lines[-1] = "last café line"
    lines[-2] = "second-to-last ☃ snowman"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    assert path.stat().st_size > 128 * 1024

    tracemalloc.start()
    try:
        tail = log_tail(path, 2)
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert tail == "second-to-last ☃ snowman\nlast café line\n"
    assert peak < 1024 * 1024


def test_log_tail_splits_strictly_on_newlines(tmp_path):
    path = tmp_path / "mixed.log"
    path.write_text("a\x0cb\nc\rd\ne\x0bf\nlast-no-newline", encoding="utf-8")

    assert log_tail(path, 1) == "last-no-newline"
    assert log_tail(path, 2) == "e\x0bf\nlast-no-newline"
    assert log_tail(path, 3) == "c\rd\ne\x0bf\nlast-no-newline"
    assert log_tail(path, 99) == "a\x0cb\nc\rd\ne\x0bf\nlast-no-newline"

    trailing = tmp_path / "trailing.log"
    trailing.write_text("a\x0cb\nc\nd\n", encoding="utf-8")
    assert log_tail(trailing, 2) == "c\nd\n"
    assert log_tail(trailing, 3) == "a\x0cb\nc\nd\n"
    assert log_tail(trailing, 1) == "d\n"


def test_a_simulator_run_log_names_no_other_simulator(tmp_path, monkeypatch):
    """A spectre run's log must not mention ngspice anywhere."""
    from longhaul import spectre
    from longhaul.deck import Deck
    from longhaul.errors import SimulationFailed
    from longhaul.ngspice import ToolOutput

    log_dir = tmp_path / "logs"
    configure(stream=io.StringIO(), log_dir=log_dir)

    def fake_run_tool(argv, **kwargs):
        assert argv[0] == "spectre"
        return ToolOutput(1, "", "spectre exploded", 0.01)

    monkeypatch.setattr(spectre, "run_tool", fake_run_tool)
    deck = Deck(text="* x\n", edge="cycle", n_stages=1, tstop_s=1e-9,
                names=("delay",), derate=1.0)
    with pytest.raises(SimulationFailed, match="spectre exited"):
        spectre.run_spectre_deck(deck, tmp_path / "work")

    text = (log_dir / "longhaul.log").read_text()
    assert "spectre start" in text
    assert "spectre exit 1" in text
    assert "ngspice" not in text.lower()


def test_log_tail_handles_crlf_and_short_files(tmp_path):
    crlf = tmp_path / "crlf.log"
    crlf.write_bytes("one\r\ncafé\r\nthree\r\n".encode())

    assert log_tail(crlf, 2) == "café\r\nthree\r\n"
    assert log_tail(crlf, 99) == "one\r\ncafé\r\nthree\r\n"
    empty = tmp_path / "empty.log"
    empty.write_text("")
    assert log_tail(empty) == ""
