"""The LSF scheduler client and the LSF executor."""

import json
import threading
import time
from pathlib import Path
from typing import Any, cast

import pytest

from longhaul.config import LsfSettings
from longhaul.deck import Deck
from longhaul.errors import Cancelled, SimulationFailed
from longhaul.execution import ProbeJob
from longhaul.lsf import (
    JobSpec,
    LsfExecutor,
    LsfScheduler,
    Scheduler,
    _BatchStatusPoller,
    parse_exit_reason,
)
from longhaul.ngspice import CancelToken, RunOutput, ToolOutput


def spec(**changes) -> JobSpec:
    base: dict[str, Any] = {
        "name": "longhaul-abc-1", "command": ("/bin/sh", "/shared/j/job.sh"),
        "queue": "batch", "project": "proj", "slots": 2, "memory_mb": 1024,
        "memory_limit_mb": 2048, "wall_minutes": 15,
        "log_path": Path("/shared/j/scheduler.log"), "cwd": Path("/shared/j")}
    base.update(changes)
    return JobSpec(**base)


class Runner:
    """A recording stand-in for run_tool, answering scripted outputs."""

    def __init__(self, *outputs):
        self.outputs = list(outputs)
        self.calls = []
        self.kwargs = []

    def __call__(self, argv, **kwargs):
        self.calls.append(list(argv))
        self.kwargs.append(kwargs)
        return self.outputs.pop(0)


def test_submit_arguments_and_job_id():
    runner = Runner(ToolOutput(0, "Job <123> is submitted to queue <batch>.\n", "", 0.1))
    assert LsfScheduler(runner).submit(spec()) == "123"
    assert runner.calls == [[
        "bsub", "-q", "batch", "-P", "proj", "-J", "longhaul-abc-1", "-n", "2",
        "-R", "span[hosts=1] rusage[mem=1024M]", "-M", "2048M", "-W", "15",
        "-oo", "/shared/j/scheduler.log",
        "/bin/sh", "/shared/j/job.sh"]]


def test_submit_omits_unset_project_and_memory_limit():
    runner = Runner(ToolOutput(0, "Job <7> is submitted to queue <q>.\n", "", 0.1))
    LsfScheduler(runner).submit(spec(project=None, memory_limit_mb=None))
    assert runner.calls[0] == [
        "bsub", "-q", "batch", "-J", "longhaul-abc-1", "-n", "2",
        "-R", "span[hosts=1] rusage[mem=1024M]", "-W", "15",
        "-oo", "/shared/j/scheduler.log",
        "/bin/sh", "/shared/j/job.sh"]


def test_select_goes_first_in_the_resource_string():
    runner = Runner(ToolOutput(0, "Job <7> is submitted.\n", "", 0.1))
    LsfScheduler(runner).submit(spec(select="type==X86_64"))
    assert runner.calls[0] == [
        "bsub", "-q", "batch", "-P", "proj", "-J", "longhaul-abc-1", "-n", "2",
        "-R", "select[type==X86_64] span[hosts=1] rusage[mem=1024M]", "-M", "2048M",
        "-W", "15", "-oo", "/shared/j/scheduler.log",
        "/bin/sh", "/shared/j/job.sh"]


def test_submit_disables_mail_and_logs_verbosely(caplog):
    import os

    runner = Runner(ToolOutput(0, "Job <123> is submitted to queue <batch>.\n", "", 0.1))
    with caplog.at_level(5, logger="longhaul.lsf"):
        assert LsfScheduler(runner).submit(spec()) == "123"

    env = runner.kwargs[0].get("env") or {}
    assert env.get("LSB_JOB_REPORT_MAIL") == "N"
    assert env.get("PATH") == os.environ["PATH"]
    messages = [r.getMessage() for r in caplog.records if r.levelno == 5]
    assert any("bsub" in m and "exit 0" in m for m in messages)


def test_submit_env_values_go_to_the_bsub_process_and_never_argv():
    runner = Runner(ToolOutput(0, "Job <123> is submitted.\n", "", 0.1))
    secret = "0123456789abcdef" * 4
    LsfScheduler(runner).submit(spec(env=(("LONGHAUL_PILOT_SECRET", secret),)))
    assert runner.kwargs[0]["env"]["LONGHAUL_PILOT_SECRET"] == secret
    assert all(secret not in argument for argument in runner.calls[0])


def test_no_select_keeps_todays_resource_string():
    from longhaul.lsf import submit_argv

    argv = submit_argv(spec())
    assert argv[argv.index("-R") + 1] == "span[hosts=1] rusage[mem=1024M]"


def test_absolute_inputs_rewrites_without_copying(tmp_path):
    from longhaul.lsf import absolute_inputs

    base = tmp_path / "base"
    base.mkdir()
    text = ('.include sub/rel.lib\n.lib "sub/quoted.lib" TT\n'
            "pre_osdi /abs/mod.osdi\n.include /abs/already.lib\n")
    out = absolute_inputs(text, base)
    assert f".include {base}/sub/rel.lib" in out
    assert f'.lib "{base}/sub/quoted.lib" TT' in out
    assert "pre_osdi /abs/mod.osdi" in out
    assert ".include /abs/already.lib" in out
    assert [p for p in tmp_path.rglob("*") if p.is_file()] == []


def test_a_single_slot_job_asks_for_no_host_span():
    runner = Runner(ToolOutput(0, "Job <7> is submitted.\n", "", 0.1))
    LsfScheduler(runner).submit(spec(slots=1))
    assert "span[hosts=1] rusage[mem=1024M]" not in runner.calls[0]
    assert "rusage[mem=1024M]" in runner.calls[0]


def test_a_rejected_submission_names_bsub():
    runner = Runner(ToolOutput(255, "", "Bad queue <batch>\n", 0.1))
    with pytest.raises(SimulationFailed, match="bsub"):
        LsfScheduler(runner).submit(spec())


@pytest.mark.parametrize("word, status", [
    ("PEND", "pending"), ("RUN", "running"), ("DONE", "done"), ("EXIT", "failed"),
    ("UNKWN", "unknown"), ("PSUSP", "unknown"),
])
def test_status_words(word, status):
    runner = Runner(ToolOutput(
        0, f"JOBID STAT JOB_NAME\n123 {word} longhaul-abc-1\n", "", 0.1))
    assert LsfScheduler(runner).status("123") == (status, "longhaul-abc-1")
    assert runner.calls == [["bjobs", "-a", "-o", "JOBID STAT JOB_NAME", "123"]]


@pytest.mark.parametrize("code", [0, 255])
def test_status_falls_back_to_the_plain_table_without_fields(code):
    runner = Runner(ToolOutput(code, "no fields here\n", "", 0.1),
                    ToolOutput(0, "JOBID USER STAT QUEUE\n123 mylesp RUN normal\n", "", 0.1))
    assert LsfScheduler(runner).status("123") == ("running", "")
    assert runner.calls[1] == ["bjobs", "-a", "123"]


def test_status_accepts_gone_from_plain_fallback():
    runner = Runner(ToolOutput(255, "", "invalid -o", 0.1),
                    ToolOutput(255, "", "Job <123> is not found", 0.1))
    assert LsfScheduler(runner).status("123") == ("gone", "")


def test_pending_reason_preserves_cancellation():
    def cancelled(*args, **kwargs):
        raise Cancelled("cancelled")
    with pytest.raises(Cancelled):
        LsfScheduler(cancelled).pending_reason("123")


def test_parse_status_short_row_has_no_name_column():
    from longhaul.lsf import parse_status

    assert parse_status("123 mylesp RUN\n", "123") == ("running", "")


def test_pending_reason_parses_bjobs():
    runner = Runner(ToolOutput(0, "No eligible hosts\n", "", 0.1))
    assert LsfScheduler(runner).pending_reason("123") == "No eligible hosts"
    assert runner.calls == [["bjobs", "-o", "pend_reason", "-noheader", "123"]]


def test_pending_reason_falls_back_without_noheader():
    # A scheduler that rejects -noheader still answers the headed form;
    # the PEND_REASON header line is not the reason.
    runner = Runner(ToolOutput(255, "", "Option <-noheader> is not supported.\n", 0.1),
                    ToolOutput(0, "PEND_REASON\nNo eligible hosts\n", "", 0.1))
    assert LsfScheduler(runner).pending_reason("123") == "No eligible hosts"
    assert runner.calls[1] == ["bjobs", "-o", "pend_reason", "123"]


def test_pending_reason_none_on_failure():
    runner = Runner(ToolOutput(255, "", "Job <123> is not found\n", 0.1),
                    ToolOutput(255, "", "Job <123> is not found\n", 0.1))
    assert LsfScheduler(runner).pending_reason("123") is None
    runner = Runner(ToolOutput(0, "\n", "", 0.1))
    assert LsfScheduler(runner).pending_reason("123") is None


def test_a_missing_job_is_gone():
    runner = Runner(ToolOutput(255, "", "Job <123> is not found\n", 0.1))
    assert LsfScheduler(runner).status("123") == ("gone", "")


def test_the_emulators_no_job_found_is_gone():
    runner = Runner(ToolOutput(0, "No job found\n", "", 0.1),
                    ToolOutput(0, "No job found\n", "", 0.1))
    assert LsfScheduler(runner).status("123") == ("gone", "")
    assert LsfScheduler(runner).find("longhaul-abc-1") is None


def test_no_matching_job_found_is_gone_too():
    # Some LSF versions word a failed -J lookup this way.
    runner = Runner(ToolOutput(1, "No matching job found\n", "", 0.1))
    assert LsfScheduler(runner).find("longhaul-abc-1") is None


def test_cancel_calls_bkill():
    runner = Runner(ToolOutput(0, "", "", 0.1))
    LsfScheduler(runner).cancel("123")
    assert runner.calls == [["bkill", "123"]]


def test_cancel_many_batches_one_bkill_call():
    runner = Runner(ToolOutput(0, "", "", 0.1))
    LsfScheduler(runner).cancel_many(["1", "2", "3"])
    assert runner.calls == [["bkill", "1", "2", "3"]]
    assert runner.kwargs[0]["timeout_s"] == 15.0
    assert "cancel" not in runner.kwargs[0]


def test_cancel_many_chunks_more_than_200_ids():
    ids = [str(i) for i in range(1, 202)]
    runner = Runner(ToolOutput(0, "", "", 0.1), ToolOutput(0, "", "", 0.1))
    LsfScheduler(runner).cancel_many(ids)
    assert len(runner.calls) == 2
    assert runner.calls[0] == ["bkill", *ids[:200]]
    assert runner.calls[1] == ["bkill", "201"]


def test_find_by_name():
    runner = Runner(ToolOutput(
        0, "JOBID USER STAT QUEUE FROM_HOST EXEC_HOST JOB_NAME SUBMIT_TIME\n"
           "123 mylesp RUN normal host1 host2 longhaul-abc-1 now\n", "", 0.1))
    assert LsfScheduler(runner).find("longhaul-abc-1") == "123"
    assert runner.calls == [["bjobs", "-a", "-J", "longhaul-abc-1"]]


def test_find_returns_none_when_absent():
    runner = Runner(ToolOutput(255, "", "Job <longhaul-abc-1> is not found\n", 0.1))
    assert LsfScheduler(runner).find("longhaul-abc-1") is None


def test_statuses_batches_one_bjobs_call_and_parses_every_row():
    runner = Runner(ToolOutput(
        0, "JOBID STAT JOB_NAME\n1 RUN longhaul-a\n2 PEND longhaul-b\n", "", 0.1))
    got = LsfScheduler(runner).statuses(["1", "2"])
    assert got == {"1": ("running", "longhaul-a"),
                   "2": ("pending", "longhaul-b")}
    assert runner.calls == [[
        "bjobs", "-a", "-o", "JOBID STAT JOB_NAME", "1", "2"]]


def test_statuses_chunks_more_than_200_ids():
    ids = [str(i) for i in range(1, 202)]
    rows = "JOBID STAT JOB_NAME\n" + "\n".join(
        f"{i} RUN longhaul-{i}" for i in ids)
    runner = Runner(ToolOutput(0, rows, "", 0.1), ToolOutput(0, rows, "", 0.1))
    got = LsfScheduler(runner).statuses(ids)
    assert len(got) == 201 and got["201"] == ("running", "longhaul-201")
    assert len(runner.calls) == 2
    assert len(runner.calls[0]) == 4 + 200
    assert runner.calls[0][-1] == "200"
    assert runner.calls[1][4:] == ["201"]


def test_statuses_reports_a_missing_id_as_gone_without_a_second_call():
    runner = Runner(ToolOutput(
        0, "JOBID STAT JOB_NAME\n1 RUN longhaul-a\n",
        "Job <2> is not found\n", 0.1))
    got = LsfScheduler(runner).statuses(["1", "2"])
    assert got["1"] == ("running", "longhaul-a")
    assert got["2"] == ("gone", "")
    assert len(runner.calls) == 1


def test_status_details_reads_the_exit_code_column():
    runner = Runner(ToolOutput(
        0, "JOBID STAT JOB_NAME EXIT_CODE\n"
           "1 EXIT longhaul-a 127\n2 RUN longhaul-b -\n", "", 0.1))
    got = LsfScheduler(runner).status_details(["1", "2"])
    assert got == {"1": ("failed", "longhaul-a", 127),
                   "2": ("running", "longhaul-b", None)}
    assert runner.calls == [[
        "bjobs", "-a", "-o", "JOBID STAT JOB_NAME EXIT_CODE", "1", "2"]]


def test_exit_reason_reads_the_bjobs_long_kill_line():
    runner = Runner(ToolOutput(
        0, "Job <2>, User <u>, Project <default>, Status <EXIT>, Queue <normal>\n"
           "  Mon Dec 21 02:14:03: Killed: pending time limit reached.\n",
        "", 0.1))
    assert LsfScheduler(runner).exit_reason("2") == "pending time limit reached"
    assert runner.calls == [["bjobs", "-a", "-l", "2"]]


def test_exit_reason_reads_the_real_lsf_termination_line():
    text = ("Job <7>, User <u>, Project <default>, Status <EXIT>\n"
            "  Mon Dec 21 02:14:03: Exited with exit code 1.\n"
            "  Mon Dec 21 02:14:03: Completed <exit>; TERM_PEND_TIME_LIMIT: "
            "job killed after reaching the pending time limit.\n")
    assert parse_exit_reason(text) == (
        "TERM_PEND_TIME_LIMIT: job killed after reaching the pending time limit")
    assert parse_exit_reason("Killed by TERM_ADMIN.") == "TERM_ADMIN"
    assert parse_exit_reason("Job <7>, Status <DONE>\n") is None


def test_scheduler_calls_are_logged_at_debug_with_id_counts(caplog):
    import logging

    runner = Runner(ToolOutput(0, "Job <5> is submitted.\n", "", 0.1),
                    ToolOutput(0, "JOBID STAT JOB_NAME\n1 RUN x\n2 RUN y\n", "", 0.1))
    scheduler = LsfScheduler(runner)
    with caplog.at_level(logging.DEBUG, logger="longhaul.lsf"):
        assert scheduler.submit(spec()) == "5"
        scheduler.statuses(["1", "2"])
    messages = [record.getMessage() for record in caplog.records]
    assert any("scheduler call: bsub (0 id(s))" in message for message in messages)
    assert any("scheduler call: bjobs (2 id(s))" in message for message in messages)
    assert "bsub" in scheduler.calls_text() and "bjobs" in scheduler.calls_text()


def test_supports_pending_limit_probes_bsub_help():
    runner = Runner(ToolOutput(
        0, "usage: bsub [options]\n  -ptl minutes  pending time limit\n", "", 0.1))
    scheduler = LsfScheduler(runner)
    assert scheduler.supports_pending_limit() is True
    assert runner.calls == [["bsub", "-h", "all"]]
    # Cached: probing again issues no second command.
    assert scheduler.supports_pending_limit() is True
    assert len(runner.calls) == 1
    unsupported = Runner(ToolOutput(0, "usage: bsub [options]\n", "", 0.1))
    assert LsfScheduler(unsupported).supports_pending_limit() is False


def test_pending_limit_adds_ptl_to_bsub_argv():
    from longhaul.lsf import submit_argv

    argv = submit_argv(spec(pending_limit_min=12.5))
    assert argv[argv.index("-ptl") + 1] == "12.5"
    assert "-ptl" not in submit_argv(spec())


def test_closing_batch_status_poller_wakes_a_queued_waiter():
    class Scheduler:
        def statuses(self, job_ids):
            return {job_id: ("running", "") for job_id in job_ids}

    poller = _BatchStatusPoller(Scheduler(), 3600.0, time.monotonic, time.sleep)
    assert poller.status("first") == ("running", "")
    errors = []

    def wait():
        try:
            poller.status("second")
        except BaseException as error:  # noqa: BLE001 - asserted below
            errors.append(error)

    thread = threading.Thread(target=wait, daemon=True)
    thread.start()
    time.sleep(0.05)
    poller.close()
    thread.join(1.0)
    assert not thread.is_alive()
    assert len(errors) == 1 and isinstance(errors[0], RuntimeError)


def test_closing_batch_status_poller_fails_an_in_flight_poll():
    class Scheduler:
        def __init__(self):
            self.started = threading.Event()
            self.release = threading.Event()

        def statuses(self, job_ids):
            self.started.set()
            self.release.wait(2.0)
            return {job_id: ("running", "") for job_id in job_ids}

    scheduler = Scheduler()
    poller = _BatchStatusPoller(scheduler, 0.01, time.monotonic, time.sleep)
    errors = []

    def wait():
        try:
            poller.status("job")
        except BaseException as error:  # noqa: BLE001 - asserted below
            errors.append(error)

    thread = threading.Thread(target=wait, daemon=True)
    thread.start()
    assert scheduler.started.wait(1.0)
    poller.close()
    scheduler.release.set()
    thread.join(1.0)
    assert not thread.is_alive()
    assert len(errors) == 1 and isinstance(errors[0], RuntimeError)


def test_batch_status_wait_respects_the_deadline():
    class Scheduler:
        def statuses(self, job_ids):
            return {job_id: ("pending", "") for job_id in job_ids}

    poller = _BatchStatusPoller(Scheduler(), 1.0, time.monotonic, time.sleep)
    assert poller.status("first") == ("pending", "")
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        poller.status("second", deadline=started + 0.05)
    assert time.monotonic() - started < 0.5
    poller.close()


def test_executor_batches_concurrent_job_statuses(tmp_path):
    class BatchingScheduler:
        def __init__(self):
            self.lock = threading.Lock()
            self.next_id = 1
            self.names = {}
            self.submitted = []
            self.batch_calls = []
            self.seen = set()

        def submit(self, spec_):
            with self.lock:
                job_id = str(self.next_id)
                self.next_id += 1
                self.names[job_id] = spec_.name
                self.submitted.append(job_id)
                return job_id

        def statuses(self, job_ids):
            with self.lock:
                self.batch_calls.append(list(job_ids))
                self.seen.update(job_ids)
                done = len(self.seen) >= 3
                return {job_id: ("done" if done else "pending",
                                 self.names.get(job_id, "")) for job_id in job_ids}

        def status(self, job_id):
            raise AssertionError("the executor must batch through statuses()")

        def cancel(self, job_id):
            pass

        def find(self, name):
            return None

    errors = []

    class RespondingScheduler(BatchingScheduler):
        def submit(self, spec_):
            job_id = super().submit(spec_)
            directory = Path(spec_.cwd)
            write_response(directory)
            return job_id

    sched = RespondingScheduler()
    ex = LsfExecutor(settings(tmp_path, max_jobs=3, poll_interval_s=0.02),
                     simulator_id="ngspice-test", backend_identity="ngspice:test",
                     scheduler=cast(Scheduler, sched), study_id="batch")
    threads = []
    for index in range(3):
        def run(i=index):
            try:
                ex.run_probe(probe_job(key=f"k{i}"), work_dir(tmp_path, f"w{i}"))
            except BaseException as error:  # noqa: BLE001
                errors.append(error)
        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        threads.append(thread)
    for thread in threads:
        thread.join(10)
        assert not thread.is_alive()
    ex.close()
    assert not errors
    assert sched.batch_calls
    assert any(len(call) >= 2 for call in sched.batch_calls)
    assert len(sched.batch_calls) <= 5


def test_stage_inputs_copies_the_include_tree_and_osdi_modules(tmp_path):
    from longhaul.lsf import stage_inputs

    pdk = tmp_path / "pdk"
    pdk.mkdir()
    extra = pdk / "extra.inc"
    extra.write_text("* extra\n")
    model = pdk / "models.lib"
    model.write_text(f".include {extra}\n")
    osdi = pdk / "device.osdi"
    osdi.write_bytes(b"\x00\x01include\x02")
    staging = tmp_path / "staging"

    text = stage_inputs(f".lib {model} mos_tt\npre_osdi {osdi}\n", staging)

    staged_model = staging / str(model).lstrip("/")
    staged_extra = staging / str(extra).lstrip("/")
    staged_osdi = staging / str(osdi).lstrip("/")
    assert f".lib {staged_model} mos_tt" in text
    assert f"pre_osdi {staged_osdi}" in text
    # The model's own include now points at the staged copy too.
    assert f".include {staged_extra}" in staged_model.read_text()
    # An OSDI module is copied byte for byte, never rewritten as text.
    assert staged_osdi.read_bytes() == osdi.read_bytes()


def test_stage_inputs_stages_a_read_only_include_tree(tmp_path):
    """#18: a locked PDK (0444 files) stages, rewrites and cleans up."""
    import shutil
    import stat

    from longhaul.lsf import stage_inputs

    pdk = tmp_path / "pdk"
    pdk.mkdir()
    extra = pdk / "extra.inc"
    extra.write_text("* extra\n")
    model = pdk / "models.lib"
    model.write_text(f".include {extra}\n")
    for path in (extra, model):
        path.chmod(0o444)
    staging = tmp_path / "staging"

    stage_inputs(f".lib {model} mos_tt\n", staging)

    staged_model = staging / str(model).lstrip("/")
    staged_extra = staging / str(extra).lstrip("/")
    assert f".include {staged_extra}" in staged_model.read_text()
    for staged in (staged_model, staged_extra):
        assert staged.stat().st_mode & stat.S_IWUSR
    # The sources keep their own modes.
    assert not model.stat().st_mode & stat.S_IWUSR
    shutil.rmtree(staging)


def test_stage_inputs_stages_every_model_section_file(tmp_path):
    from longhaul.lsf import stage_inputs

    corner = tmp_path / "corner.lib"
    corner.write_text(".lib Corner_SS\n.param longhaul_corner=1\n.endl Corner_SS\n")
    devices = tmp_path / "devices.lib"
    devices.write_text(".lib LVT_Devices\n.endl LVT_Devices\n")
    staging = tmp_path / "staging"

    text = stage_inputs(f".lib {corner} Corner_SS\n.lib {devices} LVT_Devices\n", staging)

    staged_corner = staging / str(corner).lstrip("/")
    staged_devices = staging / str(devices).lstrip("/")
    assert staged_corner.is_file() and staged_devices.is_file()
    # Each line points into staging and still ends with its exact section name.
    assert f".lib {staged_corner} Corner_SS" in text
    assert f".lib {staged_devices} LVT_Devices" in text


def test_stage_inputs_resolves_a_relative_include_beside_its_file(tmp_path):
    from longhaul.lsf import stage_inputs

    pdk = tmp_path / "pdk"
    (pdk / "nested").mkdir(parents=True)
    (pdk / "nested" / "extra.inc").write_text("* extra\n")
    model = pdk / "models.lib"
    model.write_text(".include nested/extra.inc\n")
    staging = tmp_path / "staging"

    stage_inputs(f".lib {model} mos_tt\n", staging, base=tmp_path / "elsewhere")

    staged_model = staging / str(model).lstrip("/")
    staged_extra = staging / str(pdk / "nested" / "extra.inc").lstrip("/")
    # The include resolves beside the model, not beside the deck or the launch dir.
    assert f".include {staged_extra}" in staged_model.read_text()
    assert staged_extra.is_file()


def test_stage_inputs_never_escapes_the_staging_root(tmp_path):
    from longhaul.lsf import stage_inputs

    pdk = tmp_path / "pdk"
    pdk.mkdir()
    (tmp_path / "secret.inc").write_text("* secret\n")
    model = pdk / "models.lib"
    model.write_text(".include ../secret.inc\n")
    staging = tmp_path / "staging"

    stage_inputs(f".lib {model} mos_tt\n", staging)

    staged_model = staging / str(model).lstrip("/")
    staged_secret = staging / str(tmp_path / "secret.inc").lstrip("/")
    assert f".include {staged_secret}" in staged_model.read_text()
    for staged in staging.rglob("*"):
        assert staging.resolve() in staged.resolve().parents


def test_staging_rewrites_includes_inside_subckts_and_quoted_names(tmp_path):
    from longhaul.lsf import stage_inputs

    pdk = tmp_path / "pdk"
    pdk.mkdir()
    inside = pdk / "inside.inc"
    inside.write_text("* inside\n")
    quoted = pdk / "quoted.inc"
    quoted.write_text("* quoted\n")
    model = pdk / "models.lib"
    model.write_text(
        ".subckt cell1 Y A\n"
        ".include\n"
        '+ "inside.inc"\n'
        ".include 'quoted.inc'\n"
        "R1 A Y 10\n"
        ".ends cell1\n")
    staging = tmp_path / "staging"

    stage_inputs(f".lib {model} mos_tt\n", staging)

    staged_model = staging / str(model).lstrip("/")
    staged_inside = staging / str(inside).lstrip("/")
    staged_quoted = staging / str(quoted).lstrip("/")
    text = staged_model.read_text()
    assert f'.include\n+ "{staged_inside}"' in text
    assert f".include '{staged_quoted}'" in text
    assert staged_inside.is_file() and staged_quoted.is_file()


def test_staging_keeps_every_other_byte(tmp_path):
    from longhaul.lsf import stage_inputs

    pdk = tmp_path / "pdk"
    pdk.mkdir()
    extra = pdk / "extra.inc"
    extra.write_bytes(b"* extra\r\n")
    model = pdk / "models.lib"
    original = (
        b".lib Corner_SS\r\n"
        b"* caf\xe9 comment\r\n"
        b'.include "extra.inc"\r\n'
        b".param x = 1 ; caf\xe9\r\n"
        b".endl Corner_SS\r\n")
    model.write_bytes(original)
    staging = tmp_path / "staging"

    stage_inputs(f".lib {model} mos_tt\n", staging)

    staged_model = staging / str(model).lstrip("/")
    staged_extra = staging / str(extra).lstrip("/")
    assert staged_extra.is_file()
    expected = original.replace(
        b'"extra.inc"', b'"' + str(staged_extra).encode() + b'"')
    assert staged_model.read_bytes() == expected


def test_a_lib_section_header_in_a_model_file_is_left_alone(tmp_path):
    from longhaul.lsf import stage_inputs

    pdk = tmp_path / "pdk"
    pdk.mkdir()
    extra = pdk / "extra.inc"
    extra.write_text("* extra\n")
    model = pdk / "models.lib"
    model.write_text(
        ".lib Corner_SS\n.param x = 1\n.include extra.inc\n.endl Corner_SS\n")
    staging = tmp_path / "staging"

    stage_inputs(f".lib {model} mos_tt\n", staging)

    staged_model = staging / str(model).lstrip("/")
    staged_extra = staging / str(extra).lstrip("/")
    text = staged_model.read_text()
    assert ".lib Corner_SS\n" in text
    assert ".endl Corner_SS\n" in text
    assert f".include {staged_extra}" in text


# --- the LSF executor lifecycle ----------------------------------------------


def settings(tmp_path, **changes) -> LsfSettings:
    base: dict[str, object] = {
        "enabled": True, "queue": "batch", "project": None,
        "max_jobs": 2, "memory_mb": 512, "timeout_s": 1.0,
        "poll_interval_s": 0.01, "grace_s": 0.2}
    base.update(changes)
    return LsfSettings(**base)


def probe_job(key="k", decks=("rise", "fall"), retries=None, optional=()) -> ProbeJob:
    def make_deck(edge, tstop_s):
        names = ("delay", "tr_1") + (("integ_shield",) if optional else ())
        return Deck(text=f"{edge} deck {tstop_s}", edge=edge, n_stages=1,
                    tstop_s=tstop_s or 1e-9, names=names, derate=1.0,
                    optional=tuple(optional))
    return ProbeJob(key=key, make_deck=make_deck, backend_identity="ngspice:test",
                    simulator_identity="ngspice-test", decks=decks, retries=retries)


class FakeScheduler:
    """A scripted scheduler: one status per poll, then done."""

    def __init__(self, statuses=None, reasons=()):
        self.statuses = list(statuses or [])
        self.reasons = list(reasons)
        self.reason_calls = 0
        self.on_status = None
        self.submitted = []
        self.cancelled = []
        self.names = {}
        self.next_id = 100
        self.on_submit = None
        self.status_error = None
        self.lock = threading.Lock()
        self.active = 0
        self.high_water = 0
        self.release = threading.Event()
        self.release.set()

    def pending_reason(self, job_id, cancel=None):
        self.reason_calls += 1
        return self.reasons.pop(0) if self.reasons else None

    def submit(self, spec):
        with self.lock:
            job_id = str(self.next_id)
            self.next_id += 1
            self.submitted.append(spec)
            self.names[job_id] = spec.name
            self.active += 1
            self.high_water = max(self.high_water, self.active)
        if self.on_submit is not None:
            self.on_submit(spec, job_id)
        return job_id

    def status(self, job_id):
        self.release.wait(5)
        if self.status_error is not None:
            error, self.status_error = self.status_error, None
            raise error
        with self.lock:
            scripted = self.statuses.pop(0) if self.statuses else "done"
            if scripted in ("done", "failed", "gone"):
                self.active -= 1
        if self.on_status is not None:
            self.on_status()
        return scripted, self.names[job_id]

    def cancel(self, job_id):
        self.cancelled.append(job_id)

    def find(self, name):
        return next((job_id for job_id, job_name in self.names.items()
                     if job_name == name), None)


def write_response(job_dir: Path, *, key=None, backend=None, simulator=None,
                   host=None) -> None:
    """A valid worker response for the request in `job_dir`, plus its artifacts."""
    request = json.loads((job_dir / "request.json").read_text())
    (job_dir / "result").mkdir(exist_ok=True)
    edges = {}
    for item in request["edges"]:
        attempt = item["attempts"][0]
        edge = item["edge"]
        edges[edge] = {
            "attempt": 0, "tstop_s": attempt["tstop_s"],
            "deck_sha256": attempt["sha256"],
            "values": {name: 1.0 for name in attempt["names"]},
            "runs": 1, "seconds": 0.1}
        (job_dir / "result" / f"{edge}.sp").write_text(attempt["text"])
        (job_dir / "result" / f"{edge}.log").write_text("ok")
        (job_dir / "result" / f"{edge}_wave_full.dat").write_text("time v(x)\n")
    response = {"version": 3, "key": key or request["key"],
                "backend": backend or request["backend"],
                "simulator": simulator or request["simulator"], "edges": edges}
    if host is not None:
        response["host"] = host
    tmp = job_dir / "response.tmp"
    tmp.write_text(json.dumps(response))
    tmp.replace(job_dir / "response.json")


def test_unstaged_job_has_no_inputs_tree(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    sched = FakeScheduler(["done"])
    seen = {}

    def on_submit(spec, job_id):
        job_dir = Path(spec.cwd)
        seen["text"] = json.loads((job_dir / "request.json").read_text())[
            "edges"][0]["attempts"][0]["text"]
        seen["has_inputs"] = (job_dir / "inputs").exists()
        write_response(job_dir)

    sched.on_submit = on_submit
    ex = executor(tmp_path, sched, stage_inputs=False)

    def make_deck(edge, tstop_s):
        return Deck(text=f".include rel.lib\n{edge} deck", edge=edge, n_stages=1,
                    tstop_s=1e-9, names=("delay", "tr_1"), derate=1.0)
    job = ProbeJob(key="k", make_deck=make_deck, backend_identity="ngspice:test",
                   simulator_identity="ngspice-test", decks=("rise", "fall"))
    ex.run_probe(job, work_dir(tmp_path))

    assert f".include {tmp_path}/rel.lib" in seen["text"]
    assert seen["has_inputs"] is False


def test_job_spec_matches_the_executors_submission(tmp_path):
    from longhaul.lsf import job_spec

    sched = FakeScheduler(["done"])
    sched.on_submit = lambda spec, job_id: write_response(Path(spec.cwd))
    have = executor(tmp_path, sched, select="type==X86_64")
    have.run_probe(probe_job(), work_dir(tmp_path))

    recorded = sched.submitted[0]
    expect = job_spec(settings(tmp_path, select="type==X86_64"),
                      name=recorded.name, command=recorded.command,
                      directory=recorded.cwd, timeout_s=1.0)
    assert recorded == expect
    assert recorded.select == "type==X86_64"


def test_executor_explains_pending_once_per_change(tmp_path):
    now = [0.0]
    sched = FakeScheduler(["pending"] * 5 + ["done"], reasons=["r1", "r1", "r2"])
    sched.on_status = lambda: now.__setitem__(0, now[0] + 6.0)
    sched.on_submit = lambda spec, job_id: write_response(Path(spec.cwd))
    ex = executor(tmp_path, sched, explain_pending=True, timeout_s=3600.0,
                  clock=lambda: now[0], sleep=lambda s: None)
    said = []
    ex.run_probe(probe_job(), work_dir(tmp_path), progress=said.append)
    pending = [m for m in said if ": pending:" in m]
    assert pending == ["LSF job 100: pending: r1", "LSF job 100: pending: r2"]
    assert sched.reason_calls == 3


def test_studies_do_not_query_pending_reasons(tmp_path):
    sched = FakeScheduler(["pending", "done"], reasons=["r1"])
    sched.on_submit = lambda spec, job_id: write_response(Path(spec.cwd))
    executor(tmp_path, sched).run_probe(probe_job(), work_dir(tmp_path))
    assert sched.reason_calls == 0


def test_pending_deadline_names_the_reason(tmp_path):
    sched = FakeScheduler(["pending"] * 200, reasons=["No eligible hosts"])
    sched.on_submit = lambda spec, job_id: None
    with pytest.raises(SimulationFailed) as caught:
        executor(tmp_path, sched, explain_pending=True).run_probe(
            probe_job(), work_dir(tmp_path))
    message = str(caught.value)
    assert "pending" in message and "No eligible hosts" in message
    assert sched.cancelled == ["100"]


def executor(tmp_path, scheduler, *, explain_pending=False, clock=None, sleep=None,
             **changes) -> LsfExecutor:
    extra = {}
    if clock is not None:
        extra["clock"] = clock
    if sleep is not None:
        extra["sleep"] = sleep
    return LsfExecutor(settings(tmp_path, **changes), simulator_id="ngspice-test",
                       backend_identity="ngspice:test", scheduler=scheduler,
                       study_id="study1", explain_pending=explain_pending, **extra)


def work_dir(tmp_path, name="work") -> Path:
    path = tmp_path / name
    path.mkdir(parents=True, exist_ok=True)
    return path


def test_lsf_executor_publishes_a_completed_job(tmp_path):
    sched = FakeScheduler(["pending", "running", "done"])
    sched.on_submit = lambda spec, job_id: write_response(Path(spec.cwd))
    out = executor(tmp_path, sched).run_probe(probe_job(), work_dir(tmp_path))

    assert set(out.edges) == {"rise", "fall"}
    assert out.edges["rise"].output.values == {"delay": 1.0, "tr_1": 1.0}
    assert out.farm.job_id == "100"
    assert out.farm.submit_name == sched.submitted[0].name
    assert out.farm.submit_name.startswith("longhaul-study1-")
    assert out.farm.queue_wait_s >= 0 and out.farm.transfer_s >= 0
    assert (work_dir(tmp_path) / "rise.sp").exists()
    assert (work_dir(tmp_path) / "fall_wave_full.dat").exists()


def test_farm_stats_host_from_response(tmp_path):
    sched = FakeScheduler(["done"])
    sched.on_submit = lambda spec, job_id: write_response(
        Path(spec.cwd), host="exec42")
    out = executor(tmp_path, sched).run_probe(probe_job(), work_dir(tmp_path))
    assert out.farm.host == "exec42"
    assert "exec42" in out.farm.text()

    sched = FakeScheduler(["done"])
    sched.on_submit = lambda spec, job_id: write_response(Path(spec.cwd))
    out = executor(tmp_path, sched).run_probe(probe_job(), work_dir(tmp_path))
    assert out.farm.host == ""


def test_max_jobs_caps_concurrent_farm_jobs(tmp_path):
    sched = FakeScheduler()
    sched.release.clear()
    sched.on_submit = lambda spec, job_id: write_response(Path(spec.cwd))
    exec_ = executor(tmp_path, sched, max_jobs=2)
    errors = []

    def one(index):
        try:
            exec_.run_probe(probe_job(key=f"k{index}"), work_dir(tmp_path, f"w{index}"))
        except BaseException as error:  # noqa: BLE001 - reported below
            errors.append(error)

    threads = [threading.Thread(target=one, args=(i,)) for i in range(4)]
    for thread in threads:
        thread.start()
    time.sleep(0.15)
    assert sched.high_water == 2 and len(sched.submitted) == 2
    sched.release.set()
    for thread in threads:
        thread.join(5)
        assert not thread.is_alive()
    assert not errors and sched.high_water == 2
    assert len(sched.submitted) == 4


def test_two_lsf_studies_share_the_farm_cap(tmp_path):
    from typing import cast

    from longhaul.compute import FARM, ComputeBudget
    from longhaul.lsf import Scheduler

    sched = FakeScheduler()
    sched.release.clear()
    sched.on_submit = lambda spec, job_id: write_response(Path(spec.cwd))
    budget = ComputeBudget(farm=4)
    clients = {label: budget.client(label, interactive=False)
               for label in ("studyA", "studyB")}
    executors = {
        label: LsfExecutor(settings(tmp_path, max_jobs=4, timeout_s=30.0),
                           simulator_id="ngspice-test",
                           backend_identity="ngspice:test", scheduler=cast(Scheduler, sched),
                           study_id=label, client=clients[label])
        for label in ("studyA", "studyB")}
    errors = []
    threads = []

    def one(label, index):
        try:
            executors[label].run_probe(probe_job(key=f"{label}{index}"),
                                       work_dir(tmp_path, f"{label}{index}"))
        except BaseException as error:  # noqa: BLE001 - reported below
            errors.append(error)

    def start(label, index):
        thread = threading.Thread(target=one, args=(label, index), daemon=True)
        thread.start()
        threads.append(thread)

    def wait_until(predicate):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.005)
        raise AssertionError("timed out waiting for the farm cap to settle")

    try:
        for label in ("studyA", "studyB"):
            start(label, 0)
            start(label, 1)
        wait_until(lambda: len(sched.submitted) == 4)
        for label in ("studyA", "studyB"):
            start(label, 2)
            start(label, 3)
        wait_until(lambda: len(budget._waiters[FARM]) == 4)
        counts = {label: sum(1 for spec in sched.submitted if label in spec.name)
                  for label in ("studyA", "studyB")}
        assert counts == {"studyA": 2, "studyB": 2}
        assert sched.high_water == 4
    finally:
        sched.release.set()
    for thread in threads:
        thread.join(timeout=5)
        assert not thread.is_alive()
    assert not errors
    assert len(sched.submitted) == 8 and sched.high_water <= 4


def test_raising_the_farm_cap_in_place_admits_waiting_jobs(tmp_path):
    """The GUI's Execution page raises the window's farm cap mid-study."""
    from typing import cast

    from longhaul.compute import FARM, window_budget
    from longhaul.lsf import Scheduler

    sched = FakeScheduler()
    sched.release.clear()
    sched.on_submit = lambda spec, job_id: write_response(Path(spec.cwd))
    budget = window_budget(8, 2)
    exec_ = LsfExecutor(settings(tmp_path, max_jobs=2, timeout_s=30.0),
                        simulator_id="ngspice-test", backend_identity="ngspice:test",
                        scheduler=cast(Scheduler, sched), study_id="study",
                        client=budget.client("study", interactive=False))
    errors = []

    def one(index):
        try:
            exec_.run_probe(probe_job(key=f"k{index}"), work_dir(tmp_path, f"w{index}"))
        except BaseException as error:  # noqa: BLE001 - reported below
            errors.append(error)

    def wait_until(predicate):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.005)
        raise AssertionError("timed out waiting for the farm cap to settle")

    threads = [threading.Thread(target=one, args=(i,), daemon=True) for i in range(4)]
    try:
        for thread in threads:
            thread.start()
        wait_until(lambda: len(sched.submitted) == 2 and len(budget._waiters[FARM]) == 2)
        budget.set_launch_limits(local=8, farm=4, hard_local=False)
        wait_until(lambda: len(sched.submitted) == 4)
        assert sched.high_water == 4
    finally:
        sched.release.set()
    for thread in threads:
        thread.join(timeout=5)
        assert not thread.is_alive()
    assert not errors


def test_lsf_sweep_points_overlap_within_max_jobs(pdk, tmp_path):
    """Issue #7: a second sweep point submits while the first is still queued."""
    from dataclasses import replace

    from helpers import fake_tech, small_plan
    from longhaul.solve import solve as real_solve
    from longhaul.sweep import run_sweep

    sched = FakeScheduler()
    sched.release.clear()
    sched.on_submit = lambda spec, job_id: write_response(Path(spec.cwd))
    exec_ = executor(tmp_path, sched, max_jobs=2, timeout_s=30.0)
    tech = fake_tech(pdk, tmp_path / "cache")
    tech.cfg = replace(pdk.cfg, max_stages=2)
    plan = replace(small_plan(pdk), routes=small_plan(pdk).routes[:1])
    entered, got, errors = [], [], []

    def tracking(tech_, route, max_tran_ns, cancel=None, progress=None,
                 sweep_id=None, **extra):
        entered.append(max_tran_ns)
        return real_solve(tech_, route, max_tran_ns, cancel=cancel,
                          progress=progress, sweep_id=sweep_id, **extra)

    def drain():
        try:
            for item in run_sweep(tech, plan, "s", solve_fn=tracking, executor=exec_):
                got.append(item)
        except BaseException as error:  # noqa: BLE001 - asserted below
            errors.append(error)

    thread = threading.Thread(target=drain, daemon=True)
    thread.start()
    deadline = time.monotonic() + 4.0
    while time.monotonic() < deadline and len(entered) < 2:
        time.sleep(0.01)
    assert len(entered) >= 2, (f"second point never started while the first was "
                               f"queued: entered={entered} errors={errors!r}")
    deadline = time.monotonic() + 4.0
    while time.monotonic() < deadline and len(sched.submitted) < 2:
        time.sleep(0.01)
    assert len(sched.submitted) >= 2, "the second point submitted no probe"
    assert sched.high_water <= 2
    sched.release.set()
    thread.join(30)
    assert not thread.is_alive() and not errors
    assert len(got) == plan.point_count == 2
    assert sched.high_water <= 2


def test_cancel_kills_the_owned_job(tmp_path):
    sched = FakeScheduler(["running"] * 1000)
    token = CancelToken()

    def cancel_soon():
        while not sched.submitted:
            time.sleep(0.005)
        token.cancel()

    threading.Thread(target=cancel_soon).start()
    with pytest.raises(Cancelled):
        executor(tmp_path, sched).run_probe(probe_job(), work_dir(tmp_path),
                                           cancel=token)
    assert sched.cancelled == ["100"]


def test_a_job_the_study_does_not_own_is_never_killed(tmp_path):
    sched = FakeScheduler(["running"] * 1000)
    original = sched.submit

    def renamed(spec):
        job_id = original(spec)
        sched.names[job_id] = "another-study-job"
        return job_id

    sched.submit = renamed
    with pytest.raises(SimulationFailed, match="does not belong"):
        executor(tmp_path, sched).run_probe(probe_job(), work_dir(tmp_path))
    assert sched.cancelled == []


def test_timeout_kills_the_job(tmp_path):
    sched = FakeScheduler(["running"] * 1000)
    with pytest.raises(SimulationFailed, match="timed out"):
        executor(tmp_path, sched, timeout_s=0.08).run_probe(
            probe_job(), work_dir(tmp_path))
    assert sched.cancelled == ["100"]


def test_pending_timeout_does_not_sleep_past_the_deadline(tmp_path):
    clock = [0.0]

    def sleep(seconds):
        clock[0] += float(seconds)

    sched = FakeScheduler(["pending"] * 1000)
    ex = executor(tmp_path, sched, timeout_s=0.1, poll_interval_s=5.0,
                  clock=lambda: clock[0], sleep=sleep)
    try:
        with pytest.raises(SimulationFailed, match="timed out"):
            ex.run_probe(probe_job(), work_dir(tmp_path))
    finally:
        ex.close()
    assert clock[0] <= 0.5
    assert sched.cancelled == ["100"]


def test_a_response_written_before_the_deadline_is_not_a_timeout(tmp_path):
    """The job finishes between the last poll and the deadline."""
    clock = [0.0]

    def sleep(seconds):
        clock[0] += float(seconds)

    sched = FakeScheduler(["running"] * 1000)
    sched.on_submit = lambda spec, job_id: write_response(Path(spec.cwd))
    ex = executor(tmp_path, sched, timeout_s=10.0, poll_interval_s=5.0,
                  clock=lambda: clock[0], sleep=sleep)
    try:
        out = ex.run_probe(probe_job(), work_dir(tmp_path))
    finally:
        ex.close()
    assert out.farm.job_id == "100"
    assert clock[0] >= 10.0
    assert sched.cancelled == []


def test_a_transient_status_error_is_retried(tmp_path):
    sched = FakeScheduler(["running", "done"])
    sched.status_error = SimulationFailed("bjobs hiccup")
    sched.on_submit = lambda spec, job_id: write_response(Path(spec.cwd))
    out = executor(tmp_path, sched).run_probe(probe_job(), work_dir(tmp_path))
    assert out.farm.job_id == "100"


def test_done_without_a_response_fails_after_the_grace(tmp_path):
    sched = FakeScheduler(["done"])
    exec_ = executor(tmp_path, sched, grace_s=0.05)
    with pytest.raises(SimulationFailed, match="no response"):
        exec_.run_probe(probe_job(), work_dir(tmp_path))
    # The job directory is kept for its scheduler log.
    assert list(exec_._work_dir.iterdir())


def test_a_delayed_response_is_waited_for(tmp_path):
    sched = FakeScheduler(["done"])

    def delayed(spec, job_id):
        def write():
            time.sleep(0.03)
            write_response(Path(spec.cwd))
        threading.Thread(target=write).start()

    sched.on_submit = delayed
    out = executor(tmp_path, sched, grace_s=0.5).run_probe(
        probe_job(), work_dir(tmp_path))
    assert out.farm.job_id == "100"


@pytest.mark.parametrize("change, message", [
    ({"key": "other"}, "does not answer"),
    ({"backend": "other"}, "backend"),
    ({"simulator": "other"}, "simulator"),
])
def test_a_mismatched_response_is_rejected_and_nothing_is_copied(tmp_path, change,
                                                                 message):
    sched = FakeScheduler(["done"])
    sched.on_submit = lambda spec, job_id: write_response(Path(spec.cwd), **change)
    work = work_dir(tmp_path)
    with pytest.raises(SimulationFailed, match=message):
        executor(tmp_path, sched).run_probe(probe_job(), work)
    assert not list(work.glob("*.sp"))


def test_a_response_from_another_simulator_build_is_refused(tmp_path):
    sched = FakeScheduler(["done"])
    sched.on_submit = lambda spec, job_id: write_response(Path(spec.cwd),
                                                          simulator="spectre-B")
    exec_ = LsfExecutor(settings(tmp_path), simulator_id="spectre-A",
                        backend_identity="spectre:test", scheduler=sched,
                        study_id="study1")
    job = ProbeJob(key="k", make_deck=probe_job().make_deck,
                   backend_identity="spectre:test", simulator_identity="spectre-A")
    with pytest.raises(SimulationFailed, match="another simulator"):
        exec_.run_probe(job, work_dir(tmp_path))


def test_a_purged_job_still_gets_its_visibility_grace(tmp_path):
    sched = FakeScheduler(["gone"])

    def delayed(spec, job_id):
        def write():
            time.sleep(0.03)
            write_response(Path(spec.cwd))
        threading.Thread(target=write).start()

    sched.on_submit = delayed
    out = executor(tmp_path, sched, grace_s=0.5).run_probe(
        probe_job(), work_dir(tmp_path))
    assert out.farm.job_id == "100"
    assert sched.cancelled == []  # a purged job is not killed


def test_a_purged_job_without_a_response_fails_after_the_grace(tmp_path):
    sched = FakeScheduler(["gone"])
    with pytest.raises(SimulationFailed, match="purged"):
        executor(tmp_path, sched, grace_s=0.05).run_probe(
            probe_job(), work_dir(tmp_path))
    assert sched.cancelled == []


@pytest.mark.parametrize("change, message", [
    ({"runs": "two"}, "run count"),
    ({"runs": 0}, "run count"),
    ({"seconds": "fast"}, "runtime"),
    ({"seconds": -1}, "runtime"),
])
def test_a_malformed_response_run_record_fails_that_probe(tmp_path, change, message):
    sched = FakeScheduler(["done"])

    def submit(spec, job_id):
        directory = Path(spec.cwd)
        write_response(directory)
        response = json.loads((directory / "response.json").read_text())
        response["edges"]["rise"].update(change)
        (directory / "response.json").write_text(json.dumps(response))

    sched.on_submit = submit
    with pytest.raises(SimulationFailed, match=message):
        executor(tmp_path, sched).run_probe(probe_job(), work_dir(tmp_path))


def test_lsf_prepare_carries_one_named_cycle_deck(tmp_path):
    job = probe_job(decks=("cycle",), retries=0, optional=("integ_shield",))
    _directory, _name, request = executor(tmp_path, FakeScheduler())._prepare(job)

    assert request["version"] == 3
    assert [item["edge"] for item in request["edges"]] == ["cycle"]
    attempts = request["edges"][0]["attempts"]
    assert len(attempts) == 1  # retries=0 means one attempt
    assert attempts[0]["optional"] == ["integ_shield"]


def _submit_dropping(name: str):
    def submit(spec, job_id):
        directory = Path(spec.cwd)
        write_response(directory)
        response = json.loads((directory / "response.json").read_text())
        for item in response["edges"].values():
            item["values"].pop(name, None)
        (directory / "response.json").write_text(json.dumps(response))

    return submit


def test_lsf_response_may_miss_an_optional_measurement(tmp_path):
    sched = FakeScheduler(["done"])
    sched.on_submit = _submit_dropping("integ_shield")
    job = probe_job(optional=("integ_shield",))
    out = executor(tmp_path, sched).run_probe(job, work_dir(tmp_path))

    assert "integ_shield" not in out.edges["rise"].output.values
    assert out.edges["rise"].output.values["delay"] == 1.0


def test_lsf_response_missing_a_required_measurement_is_refused(tmp_path):
    sched = FakeScheduler(["done"])
    sched.on_submit = _submit_dropping("delay")
    job = probe_job(optional=("integ_shield",))
    with pytest.raises(SimulationFailed, match="do not match"):
        executor(tmp_path, sched).run_probe(job, work_dir(tmp_path))


def test_lsf_response_with_an_unknown_value_is_refused(tmp_path):
    sched = FakeScheduler(["done"])

    def submit(spec, job_id):
        directory = Path(spec.cwd)
        write_response(directory)
        response = json.loads((directory / "response.json").read_text())
        response["edges"]["rise"]["values"]["bogus"] = 1.0
        (directory / "response.json").write_text(json.dumps(response))

    sched.on_submit = submit
    with pytest.raises(SimulationFailed, match="do not match"):
        executor(tmp_path, sched).run_probe(probe_job(), work_dir(tmp_path))


@pytest.mark.parametrize("error_type", [RuntimeError, KeyboardInterrupt])
def test_submitted_job_is_killed_if_progress_raises(tmp_path, error_type):
    scheduler = FakeScheduler()
    run = executor(tmp_path, scheduler)

    def interrupt(message):
        raise error_type("progress interrupted")

    with pytest.raises(error_type):
        run.run_probe(probe_job(), work_dir(tmp_path), progress=interrupt)
    assert scheduler.cancelled == ["100"]


def test_an_ambiguous_submission_is_adopted_not_resubmitted(tmp_path):
    sched = FakeScheduler(["done"])
    submitted = []
    original_submit = sched.submit

    def failing_submit(spec):
        submitted.append(spec)
        original_submit(spec)
        raise SimulationFailed("bsub lost contact")

    sched.submit = failing_submit
    sched.on_submit = lambda spec, job_id: write_response(Path(spec.cwd))
    out = executor(tmp_path, sched).run_probe(probe_job(), work_dir(tmp_path))
    assert len(submitted) == 1 and out.farm.job_id == "100"


@pytest.mark.parametrize("submitted", [True, False])
def test_cancelled_submission_cleans_up_only_a_registered_job(tmp_path, submitted):
    scheduler = FakeScheduler()
    token = CancelToken()
    lookups = []
    original_submit, original_find = scheduler.submit, scheduler.find

    def submit(spec, cancel=None):
        if submitted:
            original_submit(spec)
        token.cancel()
        raise Cancelled("cancelled during bsub")

    def find(name, cancel=None):
        assert cancel is None
        lookups.append(name)
        return original_find(name)

    scheduler.submit, scheduler.find = submit, find
    with pytest.raises(Cancelled):
        executor(tmp_path, scheduler).run_probe(probe_job(), work_dir(tmp_path), cancel=token)
    assert len(lookups) == 1
    assert scheduler.cancelled == (["100"] if submitted else [])


def test_the_environment_is_an_allowlist_not_the_submitter_s(tmp_path, monkeypatch):
    monkeypatch.setenv("LONGHAUL_TEST_SECRET", "hunter2 with spaces")
    monkeypatch.setenv("UNRELATED_SECRET", "do-not-forward")
    monkeypatch.delenv("SPECTRE_DEFAULTS", raising=False)
    exec_ = executor(tmp_path, FakeScheduler(), env=("LONGHAUL_TEST_SECRET", "SPECTRE_DEFAULTS"))
    directory, _name, _request = exec_._prepare(probe_job())

    script = directory / "job.sh"
    assert "hunter2" not in script.read_text()
    assert "env -i" in script.read_text()
    assert "LONGHAUL_TEST_SECRET=" in script.read_text()
    assert "SPECTRE_DEFAULTS" not in script.read_text()
    # The value lives in a private file the worker sources.
    env_file = directory / "worker-env.sh"
    assert env_file.stat().st_mode & 0o777 == 0o600
    assert env_file.read_text() == "LONGHAUL_TEST_SECRET='hunter2 with spaces'\n"
    # The job directory itself is private too.
    assert directory.stat().st_mode & 0o777 == 0o700
    assert "UNRELATED_SECRET" not in script.read_text()
    # The generated script is valid POSIX shell.
    import subprocess
    subprocess.run(["/bin/sh", "-n", str(script)], check=True)


def test_an_unusable_work_dir_is_a_typed_failure(tmp_path):
    blocking = tmp_path / "not-a-dir"
    blocking.write_text("x")
    exec_ = LsfExecutor(settings(tmp_path), simulator_id="ngspice-test",
                        backend_identity="ngspice:test", scheduler=FakeScheduler(),
                        study_id="study1", work_dir=blocking)
    with pytest.raises(SimulationFailed, match="prepare the LSF job"):
        exec_.run_probe(probe_job(), work_dir(tmp_path))


def test_stale_job_directories_are_removed(tmp_path):
    import os

    ex = LsfExecutor(settings(tmp_path), scheduler=FakeScheduler(), clock=lambda: 60.0)
    work = ex._work_dir
    work.mkdir(parents=True, exist_ok=True)
    old = work / "longhaul-old-job"
    old.mkdir()
    fresh = work / "longhaul-fresh-job"
    fresh.mkdir()
    past = time.time() - 8 * 24 * 3600
    os.utime(old, (past, past))
    # A directory that is not this tool's is never touched.
    other = work / "someone-elses-job"
    other.mkdir()
    os.utime(other, (past, past))

    # The default clock is time.monotonic, seconds since boot: a submit host
    # booted a minute ago still cleans up on its first job.
    ex._prepare(probe_job())

    assert not old.exists() and fresh.exists() and other.exists()


def test_a_closed_executor_refuses_work(tmp_path):
    exec_ = executor(tmp_path, FakeScheduler())
    exec_.close()
    with pytest.raises(RuntimeError, match="closed"):
        exec_.run_probe(probe_job(), work_dir(tmp_path))


def test_a_probe_job_deadline_overrides_the_settings(tmp_path):
    sched = FakeScheduler(["running"] * 1000)
    job = probe_job()
    job = type(job)(key=job.key, make_deck=job.make_deck, timeout_s=0.08,
                    backend_identity=job.backend_identity,
                    simulator_identity=job.simulator_identity)
    with pytest.raises(SimulationFailed, match="timed out"):
        executor(tmp_path, sched, timeout_s=30.0).run_probe(job, work_dir(tmp_path))
    assert sched.cancelled == ["100"]


# --- end to end: the real request, worker and response, no LSF -----------------


def _values(deck: Deck) -> dict:
    return _cycle_values(deck)


def fake_run(deck, workdir, cancel):
    (workdir / f"{deck.edge}.sp").write_text(deck.text)
    (workdir / f"{deck.edge}.log").write_text("ok")
    (workdir / f"{deck.edge}_wave_full.dat").write_text("time v(x)\n")
    return RunOutput(_values(deck), "ok", 0.1, runs=1)


class LocalFakeScheduler(FakeScheduler):
    """Runs the real farm worker for each submitted job, in a thread."""

    def __init__(self, run_deck_fn):
        super().__init__()
        self.run_deck_fn = run_deck_fn
        self.requests = []

    def submit(self, spec):
        from longhaul.farm_worker import run_request

        job_dir = Path(spec.cwd)
        self.requests.append(job_dir)
        job_id = super().submit(spec)

        def work():
            run_request(job_dir / "request.json", job_dir / "response.json",
                        backends={"ngspice": (self.run_deck_fn, lambda: "ngspice-test")})

        threading.Thread(target=work, daemon=True).start()
        return job_id


def test_farm_and_local_execution_publish_the_same_probe(pdk, tmp_path, monkeypatch):
    import dataclasses

    from helpers import fake_tech, patch_runner, route

    from longhaul.probe import simulate

    r = route(pdk, length_um=2000.0)
    local_tech = fake_tech(pdk, tmp_path / "local")

    def local_runner(make_deck, workdir, cancel, retries=6):
        deck = make_deck(None)
        (workdir / f"{deck.edge}.sp").write_text(deck.text)
        (workdir / f"{deck.edge}.log").write_text("ok")
        (workdir / f"{deck.edge}_wave_full.dat").write_text("time v(x)\n")
        return deck, RunOutput(_values(deck), "ok", 0.1, runs=1)

    patch_runner(monkeypatch, local_tech, local_runner)
    local = simulate(local_tech, r, 2)

    farm_tech = fake_tech(pdk, tmp_path / "farm")
    sched = LocalFakeScheduler(fake_run)
    farm_executor = LsfExecutor(settings(tmp_path), simulator_id="ngspice-test",
                                backend_identity="ngspice:test", scheduler=sched)
    farm = simulate(farm_tech, r, 2, executor=farm_executor)

    assert farm.key == local.key  # scheduler metadata is not in the key
    assert not local.cached and not farm.cached
    assert dataclasses.replace(local, run_dir=farm.run_dir, seconds=0.0) == \
        dataclasses.replace(farm, seconds=0.0)
    assert (farm_tech.cache_dir / "probes" / farm.key / "result.json").is_file()


def _cycle_values(deck: Deck, *, drop=None) -> dict:
    """Canned cycle measurements: crossings inside both windows (period from tstop)."""
    from longhaul.deck import QUIET_S

    period = (deck.tstop_s - QUIET_S) / 2
    measured = deck.n_stages + (1 if deck.end is not None and deck.end.kind == "restorer"
                                 else 0)
    values = {"q_rise": 2e-13, "q_fall": 1.8e-13, "i_init": 1e-6}
    for edge, base in (("rise", QUIET_S + period), ("fall", QUIET_S + 1.5 * period)):
        values[f"a_{edge}"] = base + 40e-12
        for k in range(1, measured + 1):
            at = base + 40e-12 + k * 80e-12
            values[f"lo{k}_{edge}"] = at - 8e-12
            values[f"hi{k}_{edge}"] = at + 8e-12
            values[f"at{k}_{edge}"] = at
            values[f"irs_{k}_{edge}"] = base + 20e-12
            values[f"ire_{k}_{edge}"] = base + 120e-12
            values[f"irp_{k}_{edge}"] = 1.08 - (0.010 if edge == "rise" else 0.020) * k
            values[f"irg_{k}_{edge}"] = (0.005 if edge == "rise" else 0.004) * k
    from helpers import orient_cycle_values

    orient_cycle_values(deck, values)
    if drop is not None:
        values.pop(drop, None)
    return values


def _cycle_run(drop=None):
    def run(deck, workdir, cancel):
        (workdir / f"{deck.edge}.sp").write_text(deck.text)
        (workdir / f"{deck.edge}.log").write_text("ok")
        (workdir / f"{deck.edge}_wave_full.dat").write_text("time v(x)\n")
        return RunOutput(_cycle_values(deck, drop=drop), "ok", 0.1, runs=1)

    return run


def _active_route(pdk):
    from helpers import route

    from longhaul.sides import SideRoutes

    return route(pdk, length_um=2000.0,
                 sides=SideRoutes(period_ns=5.0))


def test_farm_and_local_execution_publish_the_same_active_probe(pdk, tmp_path, monkeypatch):
    import dataclasses
    import json

    from helpers import fake_tech, patch_runner

    from longhaul.probe import simulate

    r = _active_route(pdk)
    local_tech = fake_tech(pdk, tmp_path / "local")

    def local_runner(make_deck, workdir, cancel, retries=6):
        deck = make_deck(None)
        (workdir / f"{deck.edge}.sp").write_text(deck.text)
        (workdir / f"{deck.edge}.log").write_text("ok")
        (workdir / f"{deck.edge}_wave_full.dat").write_text("time v(x)\n")
        return deck, RunOutput(_cycle_values(deck), "ok", 0.1, runs=1)

    patch_runner(monkeypatch, local_tech, local_runner)
    local = simulate(local_tech, r, 2)

    farm_tech = fake_tech(pdk, tmp_path / "farm")
    sched = LocalFakeScheduler(_cycle_run())
    submitted: list[dict] = []
    real_submit = sched.submit

    def recording_submit(spec):
        submitted.append(json.loads((Path(spec.cwd) / "request.json").read_text()))
        return real_submit(spec)

    sched.submit = recording_submit
    farm_executor = LsfExecutor(settings(tmp_path), simulator_id="ngspice-test",
                                backend_identity="ngspice:test", scheduler=sched)
    farm = simulate(farm_tech, r, 2, executor=farm_executor)

    assert len(sched.requests) == 1
    assert [item["edge"] for item in submitted[0]["edges"]] == ["cycle"]
    assert farm.key == local.key  # scheduler metadata is not in the key
    assert not local.cached and not farm.cached
    assert farm.infeasible is None
    assert dataclasses.replace(local, run_dir=farm.run_dir, seconds=0.0) == \
        dataclasses.replace(farm, seconds=0.0)
    assert (farm_tech.cache_dir / "probes" / farm.key / "result.json").is_file()


def test_an_infeasible_active_probe_comes_back_from_the_farm(pdk, tmp_path):
    from helpers import fake_tech

    from longhaul.probe import simulate

    tech = fake_tech(pdk, tmp_path)
    sched = LocalFakeScheduler(_cycle_run(drop="at2_fall"))
    farm_executor = LsfExecutor(settings(tmp_path), simulator_id="ngspice-test",
                                backend_identity="ngspice:test", scheduler=sched)

    result = simulate(tech, _active_route(pdk), 2, executor=farm_executor)
    again = simulate(tech, _active_route(pdk), 2, executor=farm_executor)

    # The worker kept the run despite the missing optional crossing, the
    # submitter validated the response, and the infeasible result published.
    assert len(sched.requests) == 1
    assert result.infeasible is not None and "fall" in result.infeasible
    assert result.delay_rise_s == 0.0 and result.energy_rise_j is None
    assert again.cached and again.infeasible == result.infeasible


def test_concurrent_duplicate_probes_submit_one_farm_job(pdk, tmp_path):
    from helpers import fake_tech, route

    from longhaul.probe import ProbeLedger, simulate

    tech = fake_tech(pdk, tmp_path)
    sched = LocalFakeScheduler(fake_run)
    farm_executor = LsfExecutor(settings(tmp_path), simulator_id="ngspice-test",
                                backend_identity="ngspice:test", scheduler=sched)
    ledger = ProbeLedger()
    r = route(pdk, length_um=2000.0)
    barrier = threading.Barrier(2, timeout=10)

    def one():
        barrier.wait()
        simulate(tech, r, 2, ledger=ledger, executor=farm_executor)

    threads = [threading.Thread(target=one) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(20)
        assert not thread.is_alive()
    assert len(sched.requests) == 1
    assert ledger.launched == 1 and ledger.shared == 1


def test_a_failed_farm_probe_is_counted_once(pdk, tmp_path):
    from helpers import fake_tech, route

    from longhaul.probe import ProbeLedger, simulate

    tech = fake_tech(pdk, tmp_path)
    sched = FakeScheduler(["failed"])
    farm_executor = LsfExecutor(settings(tmp_path), simulator_id="ngspice-test",
                                backend_identity="ngspice:test", scheduler=sched)
    ledger = ProbeLedger()
    with pytest.raises(SimulationFailed):
        simulate(tech, route(pdk), 1, ledger=ledger, executor=farm_executor)
    assert ledger.launched == 1 and ledger.failed == 1


def test_a_failed_farm_probe_keeps_its_scheduler_log(pdk, tmp_path):
    from helpers import fake_tech, route

    from longhaul.probe import simulate

    tech = fake_tech(pdk, tmp_path)
    sched = FakeScheduler(["failed"])
    sched.on_submit = lambda spec, job_id: (
        Path(spec.cwd) / "scheduler.log").write_text("Job <100>: exited\n")
    farm_executor = LsfExecutor(settings(tmp_path), simulator_id="ngspice-test",
                                backend_identity="ngspice:test", scheduler=sched)
    with pytest.raises(SimulationFailed) as caught:
        simulate(tech, route(pdk), 1, executor=farm_executor)
    assert any(path.name == "scheduler.log" for path in caught.value.log_paths)
    # The probe's staging is quarantined for inspection, not deleted.
    assert list((tech.cache_dir / "probes" / "failed").iterdir())


def test_a_failed_farm_probe_brings_back_the_failed_deck_and_logs(pdk, tmp_path):
    from helpers import fake_tech, route

    from longhaul.probe import simulate

    def worker_failed(spec, job_id):
        result = Path(spec.cwd) / "result"
        result.mkdir(exist_ok=True)
        (result / "rise.failed.sp").write_text("* the failed deck\n")
        (result / "rise.failed.log").write_text("spectre: ERROR\n")
        (result / "rise.failed.spectre.log").write_text("ERROR (SFE-23)\n")
        (Path(spec.cwd) / "scheduler.log").write_text("Job <100>: exited\n")

    tech = fake_tech(pdk, tmp_path)
    sched = FakeScheduler(["failed"])
    sched.on_submit = worker_failed
    with pytest.raises(SimulationFailed) as caught:
        simulate(tech, route(pdk), 1, executor=executor(tmp_path, sched))
    names = [path.name for path in caught.value.log_paths]
    assert names[0] == "scheduler.log"
    assert {"rise.failed.log", "rise.failed.spectre.log"} <= set(names)
    # The quarantined staging holds the failed deck as well as its logs.
    (quarantine,) = (tech.cache_dir / "probes" / "failed").iterdir()
    assert (quarantine / "rise.failed.sp").read_text() == "* the failed deck\n"


def test_executor_packrats_scheduler_and_request_response_on_success(tmp_path):
    sched = FakeScheduler(["done"])

    def submit(spec_, job_id):
        directory = Path(spec_.cwd)
        (directory / "scheduler.log").write_text("bsub said so\n")
        write_response(directory)

    sched.on_submit = submit
    work = work_dir(tmp_path)
    executor(tmp_path, sched).run_probe(probe_job(), work)

    assert (work / "scheduler.log").read_text() == "bsub said so\n"
    assert (work / "farm_request.json").is_file()
    assert (work / "farm_response.json").is_file()
    assert (work / "rise.sp").is_file()


def test_executor_packrats_failed_artifacts_and_puts_scheduler_log_first(tmp_path):
    sched = FakeScheduler(["failed"])

    def submit(spec_, job_id):
        directory = Path(spec_.cwd)
        result = directory / "result"
        result.mkdir(exist_ok=True)
        (result / "rise.failed.sp").write_text("* failed deck\n")
        (result / "rise.failed.spectre.log").write_text("ERROR\n")
        (result / "rise.attempt0.log").write_text("attempt zero\n")
        (directory / "scheduler.log").write_text("Job <100>: exited\n")
        (directory / "response.json").write_text("{}\n")

    sched.on_submit = submit
    work = work_dir(tmp_path)
    with pytest.raises(SimulationFailed) as caught:
        executor(tmp_path, sched).run_probe(probe_job(), work)

    assert caught.value.log_paths[0] == work / "scheduler.log"
    assert (work / "rise.failed.sp").read_text() == "* failed deck\n"
    assert (work / "rise.failed.spectre.log").read_text() == "ERROR\n"
    assert (work / "rise.attempt0.log").read_text() == "attempt zero\n"
    assert (work / "farm_request.json").is_file()
    assert (work / "farm_response.json").read_text() == "{}\n"
    # A plain successful-edge deck is never brought back from a failed job:
    # that is what keeps a rejected response's artifacts out of the work dir.
    assert not (work / "rise.sp").exists()


def test_done_waits_for_the_scheduler_log_flush(tmp_path):
    # LSF flushes `-oo` after the worker exits: the response is already
    # visible when the executor copies, but the log lands a beat later.
    # The copy (and the job-directory removal) must wait for it.
    sched = FakeScheduler(["done"])

    def submit(spec_, job_id):
        directory = Path(spec_.cwd)
        write_response(directory)

        def flush_later():
            time.sleep(0.05)
            (directory / "scheduler.log").write_text("Job <100>: done\n")

        threading.Thread(target=flush_later).start()

    sched.on_submit = submit
    work = work_dir(tmp_path)
    exec_ = executor(tmp_path, sched, grace_s=0.5)
    exec_.run_probe(probe_job(), work)

    assert (work / "scheduler.log").read_text() == "Job <100>: done\n"
    assert not list(exec_._work_dir.iterdir())  # job directory removed


def test_done_without_a_scheduler_log_still_completes_and_cleans_up(tmp_path):
    sched = FakeScheduler(["done"])
    sched.on_submit = lambda spec_, job_id: write_response(Path(spec_.cwd))
    work = work_dir(tmp_path)
    exec_ = executor(tmp_path, sched, grace_s=0.05)
    exec_.run_probe(probe_job(), work)

    assert (work / "rise.sp").is_file()
    assert not (work / "scheduler.log").exists()
    assert not list(exec_._work_dir.iterdir())


def test_failed_waits_for_the_scheduler_log_flush(tmp_path):
    sched = FakeScheduler(["failed"])

    def submit(spec_, job_id):
        directory = Path(spec_.cwd)

        def flush_later():
            time.sleep(0.05)
            (directory / "scheduler.log").write_text("Job <100>: exited\n")

        threading.Thread(target=flush_later).start()

    sched.on_submit = submit
    work = work_dir(tmp_path)
    exec_ = executor(tmp_path, sched, grace_s=0.5)
    with pytest.raises(SimulationFailed) as caught:
        exec_.run_probe(probe_job(), work)

    assert caught.value.log_paths[0] == work / "scheduler.log"
    assert (work / "scheduler.log").read_text() == "Job <100>: exited\n"
    assert list(exec_._work_dir.iterdir())  # kept, as on failure today


def test_failed_without_a_scheduler_log_names_the_job_directory(tmp_path):
    sched = FakeScheduler(["failed"])
    sched.on_submit = lambda spec_, job_id: None
    exec_ = executor(tmp_path, sched, grace_s=0.05)
    with pytest.raises(SimulationFailed) as caught:
        exec_.run_probe(probe_job(), work_dir(tmp_path))

    named = [p for p in caught.value.log_paths if p.name == "scheduler.log"]
    assert len(named) == 1
    assert named[0].parent.parent == exec_._work_dir


def test_the_log_flush_wait_never_oversleeps_its_deadline(tmp_path):
    # poll_interval_s (30 s) dwarfs the 5 s flush window: every sleep the
    # flush wait makes must be clamped to the remaining budget, not a full
    # poll interval past the deadline.
    sleeps: list[float] = []
    sched = FakeScheduler(["done"])
    sched.on_submit = lambda spec_, job_id: write_response(Path(spec_.cwd))
    ex = executor(tmp_path, sched, grace_s=10.0, poll_interval_s=30.0,
                  sleep=sleeps.append)
    ex.run_probe(probe_job(), work_dir(tmp_path))
    assert sleeps, "the flush wait never slept"
    assert all(s <= 5.0 for s in sleeps), sleeps


def test_a_failed_submission_never_waits_for_a_scheduler_log(tmp_path):
    sleeps: list[float] = []
    sched = FakeScheduler(["done"])

    def refuse(spec_):
        raise SimulationFailed("bsub: no such queue")

    sched.submit = refuse
    with pytest.raises(SimulationFailed, match="no such queue") as caught:
        executor(tmp_path, sched, grace_s=5.0, sleep=sleeps.append).run_probe(
            probe_job(), work_dir(tmp_path))
    assert sleeps == []  # no flush window was waited out
    assert not any(p.name == "scheduler.log" for p in caught.value.log_paths)
    assert not (work_dir(tmp_path) / "scheduler.log").exists()


def test_an_empty_scheduler_log_is_not_copied_as_arrived(tmp_path):
    sched = FakeScheduler(["failed"])
    sched.on_submit = lambda spec_, job_id: (
        Path(spec_.cwd) / "scheduler.log").write_text("")
    work = work_dir(tmp_path)
    with pytest.raises(SimulationFailed) as caught:
        executor(tmp_path, sched, grace_s=0.05).run_probe(probe_job(), work)
    job_dir = Path(sched.submitted[0].cwd)
    assert not (work / "scheduler.log").exists()
    assert (job_dir / "scheduler.log") in caught.value.log_paths
    assert caught.value.log_paths[0] != work / "scheduler.log"


def test_absolute_inputs_refuses_a_host_local_alias_fallback(tmp_path):
    from longhaul.config import UNSAFE_IN_A_TOKEN, asset_alias, is_local_asset_fallback
    from longhaul.errors import ConfigError
    from longhaul.lsf import absolute_inputs

    spaced = tmp_path / "with space"
    spaced.mkdir()
    asset = spaced / "model.lib"
    asset.write_text("* model\n")
    alias = asset_alias(asset, UNSAFE_IN_A_TOKEN,
                        assets_dir=tmp_path / "base with space")
    assert is_local_asset_fallback(alias)

    with pytest.raises(ConfigError, match="stage_inputs"):
        absolute_inputs(f".include {alias}\n", base=tmp_path)
    # An ordinary absolute input is untouched by the refusal.
    plain = tmp_path / "plain.lib"
    plain.write_text("* plain\n")
    assert absolute_inputs(f".include {plain}\n", base=tmp_path) == \
        f".include {plain}\n"


def test_executor_defaults_to_the_run_farm_dir(tmp_path, monkeypatch):
    from longhaul.run_dir import current_run_paths, reset_run_paths

    umbrella = tmp_path / "umbrella"
    monkeypatch.setenv("LONGHAUL_ROOT", str(umbrella))
    reset_run_paths()
    try:
        exec_ = LsfExecutor(settings(tmp_path),
                            scheduler=FakeScheduler(), study_id="study1")
        assert exec_._work_dir == current_run_paths().farm_dir
        directory, _name, _request = exec_._prepare(probe_job())
    finally:
        reset_run_paths()
    assert directory.parents[3] == umbrella.resolve()


@pytest.mark.slow
def test_scheduler_client_against_the_real_emulator(tmp_path, monkeypatch):
    """Wire compatibility with lsfem: submit, -o status with name, bkill.

    The dev dependency provides the binaries. Where no daemon can start
    (for example a sandbox without Unix sockets) the test skips instead of
    failing; the fake-scheduler tests above cover the logic either way.
    """
    import os
    import shutil
    import subprocess
    import sys

    bindir = Path(sys.executable).parent
    if not (bindir / "bsub").exists():
        found = shutil.which("bsub")
        if found is None:
            pytest.skip("lsf-emulator binaries not installed (dev dependency)")
        bindir = Path(found).parent
    monkeypatch.setenv("LSF_EMULATOR_ROOT", str(tmp_path / "lsfem-root"))
    monkeypatch.setenv("PATH", str(bindir) + ":" + os.environ["PATH"])

    def job_spec(name, command):
        return JobSpec(name=name, command=command, queue="normal", project=None,
                       slots=1, memory_mb=1024, memory_limit_mb=None, wall_minutes=1,
                       log_path=tmp_path / "scheduler.log", cwd=tmp_path)

    def poll_until(sched, job_id, want, timeout=30.0):
        deadline = time.monotonic() + timeout
        last = ("", "")
        while time.monotonic() < deadline:
            last = sched.status(job_id)
            if last[0] in want:
                return last
            time.sleep(0.1)
        return last

    sched = LsfScheduler()
    try:
        try:
            job_id = sched.submit(job_spec(
                "longhaul-emulator-test-1", ("/bin/sh", "-c", "true")))
        except SimulationFailed as error:
            pytest.skip(f"emulator daemon unavailable: {error}")
        status, name = poll_until(sched, job_id, {"done"})
        assert status == "done"
        assert name == "longhaul-emulator-test-1"

        # A bare argv with no spaces or shell metacharacters: the emulator
        # writes job.sh by joining argv, and a shell compound would break.
        sleep = shutil.which("sleep")
        assert sleep is not None
        sleeper = sched.submit(job_spec(
            "longhaul-emulator-test-2", (sleep, "30")))
        status, _ = poll_until(sched, sleeper, {"running"})
        assert status == "running"
        sched.cancel(sleeper)
        status, _ = poll_until(sched, sleeper, {"failed", "gone", "done"}, timeout=15.0)
        assert status in ("failed", "gone", "done")
    finally:
        try:
            subprocess.run([str(bindir / "lsf-emulator"), "daemon", "stop"],
                           capture_output=True, timeout=10, check=False)
        except (OSError, subprocess.TimeoutExpired):
            pass


def _emulated_env(tmp_path, monkeypatch):
    """A private emulator instance; skip when its daemon cannot run a job."""
    import os
    import shutil
    import sys

    bindir = Path(sys.executable).parent
    if not (bindir / "bsub").exists():
        found = shutil.which("bsub")
        if found is None:
            pytest.skip("lsf-emulator binaries not installed (dev dependency)")
        bindir = Path(found).parent
    root = tmp_path / "lsfem-root"
    conf = root / "conf"
    conf.mkdir(parents=True)
    (conf / "lsb.hosts").write_text(
        "Begin Host\n"
        "HOST_NAME MXJ EMULATED TYPE NCPUS MAXMEM RESOURCES HIDDEN_PATHS\n"
        "exec01 4 Y X86_64 4 8192 () ()\n"
        "End Host\n")
    (conf / "lsb.queues").write_text(
        "Begin Queue\nQUEUE_NAME = normal\nHOSTS = exec01\nEnd Queue\n")
    monkeypatch.setenv("LSF_EMULATOR_ROOT", str(root))
    monkeypatch.setenv("PATH", str(bindir) + ":" + os.environ["PATH"])
    sched = LsfScheduler()
    try:
        job_id = sched.submit(JobSpec(
            name="longhaul-drivefarm-probe", command=("/bin/sh", "-c", "true"),
            queue="normal", project=None, slots=1, memory_mb=1024,
            memory_limit_mb=None, wall_minutes=1,
            log_path=tmp_path / "probe.log", cwd=tmp_path))
    except SimulationFailed as error:
        _stop_emulator(bindir)
        pytest.skip(f"emulator refuses emulated hosts here: {error}")
    deadline = time.monotonic() + 30
    status = ""
    while time.monotonic() < deadline:
        status, _name = sched.status(job_id)
        if status in ("done", "failed", "gone"):
            break
        time.sleep(0.1)
    if status != "done":
        _stop_emulator(bindir)
        pytest.skip(f"emulated probe job did not complete: {status}")
    return bindir


def _stop_emulator(bindir):
    import subprocess

    try:
        subprocess.run([str(bindir / "lsf-emulator"), "daemon", "stop"],
                       capture_output=True, timeout=10, check=False)
    except (OSError, subprocess.TimeoutExpired):
        pass


@pytest.mark.slow
def test_a_solve_on_the_lsf_emulator_measures_drive_on_the_farm(
        pdk, tmp_path, monkeypatch):
    import dataclasses
    from types import MethodType

    from helpers import fake_tech
    from helpers import route as make_route

    from longhaul import lsf as lsf_module
    from longhaul import ngspice as ngspice_module
    from longhaul.ngspice import ngspice_identity
    from longhaul.solve import solve
    from longhaul.tech import Tech
    from longhaul.transient import NgspiceTransientBackend

    bindir = _emulated_env(tmp_path, monkeypatch)
    settings = LsfSettings(
        enabled=True, queue="normal", project=None, max_jobs=1, memory_mb=512,
        timeout_s=30.0, poll_interval_s=0.05, grace_s=2.0, pilot_idle_min=0.0)
    tech = fake_tech(pdk, tmp_path / "cache")
    tech.cfg = dataclasses.replace(
        pdk.cfg, execution_lsf=settings, max_stages=1, default_max_tran_ns=0.5)
    tech.transient_backend = NgspiceTransientBackend(ngspice_identity())
    tech.drive_ohms = MethodType(Tech.drive_ohms, tech)

    def local_run_never(*args, **kwargs):
        raise AssertionError("ngspice ran in the submit process for the drive deck")

    monkeypatch.setattr(ngspice_module, "run_deck", local_run_never)
    prepared = []
    real_prepare = lsf_module.prepare_request

    def recording_prepare(directory, job, *args, **kwargs):
        request = real_prepare(directory, job, *args, **kwargs)
        prepared.append(request)
        return request

    monkeypatch.setattr(lsf_module, "prepare_request", recording_prepare)
    route = make_route(pdk, length_um=100.0, family="buf", drive=4)
    try:
        result = solve(tech, route, 0.5, seed_fn=lambda *args: None)
    finally:
        _stop_emulator(bindir)
    drive_requests = [request for request in prepared
                      if [item["edge"] for item in request["edges"]] == ["drive"]]
    assert drive_requests, [[item["edge"] for item in request["edges"]] for request in prepared]
    assert drive_requests[0]["backend"] == tech.transient_backend.identity
    assert result.status == "met"
    assert list((tech.cache_dir / "drive").glob("*.json"))


# -- Phase 2: interruptible scheduler calls, poll wakes and prep bounds --------


class RecordingRunner:
    """A run_tool stand-in that records its keyword arguments."""

    def __init__(self, *outputs):
        self.outputs = list(outputs)
        self.calls = []

    def __call__(self, argv, **kwargs):
        self.calls.append((list(argv), kwargs))
        return self.outputs.pop(0)


def test_scheduler_forwards_cancel_to_the_runner():
    token = CancelToken()
    runner = RecordingRunner(
        ToolOutput(0, "Job <123> is submitted.\n", "", 0.1),
        ToolOutput(0, "JOBID STAT JOB_NAME\n123 RUN longhaul-x\n", "", 0.1),
        ToolOutput(0, "123\n", "", 0.1))
    scheduler = LsfScheduler(runner)
    assert scheduler.submit(spec(), cancel=token) == "123"
    assert scheduler.status("123", cancel=token) == ("running", "longhaul-x")
    assert scheduler.find("longhaul-x", cancel=token) == "123"
    assert [kwargs.get("cancel") for _argv, kwargs in runner.calls] == [token] * 3
    # Without a token the runner sees exactly the old call shape.
    runner2 = RecordingRunner(ToolOutput(0, "Job <9> is submitted.\n", "", 0.1))
    LsfScheduler(runner2).submit(spec())
    assert "cancel" not in runner2.calls[0][1]


def test_scheduler_cancel_is_bounded_and_uncancellable():
    runner = RecordingRunner(ToolOutput(0, "", "", 0.1))
    LsfScheduler(runner).cancel("123")
    [(argv, kwargs)] = runner.calls
    assert argv == ["bkill", "123"]
    assert kwargs["timeout_s"] == 15.0
    assert "cancel" not in kwargs


def test_executor_poll_wakes_immediately_on_cancel(tmp_path):
    sched = FakeScheduler(["running"] * 1000)
    token = CancelToken()
    errors = []

    def run():
        try:
            executor(tmp_path, sched, poll_interval_s=30.0).run_probe(
                probe_job(), work_dir(tmp_path), cancel=token)
        except BaseException as error:  # noqa: BLE001 - asserted below
            errors.append(error)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 5
    while not sched.submitted and time.monotonic() < deadline:
        time.sleep(0.01)
    assert sched.submitted
    token.cancel()
    thread.join(5)
    assert not thread.is_alive(), "the poll interval did not wake on cancel"
    assert [type(error) for error in errors] == [Cancelled]
    assert sched.cancelled == ["100"]


def test_prepare_aborts_before_submit_when_cancelled_during_prepare(tmp_path):
    from dataclasses import replace

    sched = FakeScheduler()
    token = CancelToken()
    job = probe_job()
    original_make_deck = job.make_deck

    def cancelling_make_deck(edge, tstop_s):
        token.cancel()
        return original_make_deck(edge, tstop_s)

    job = replace(job, make_deck=cancelling_make_deck)
    with pytest.raises(Cancelled):
        executor(tmp_path, sched).run_probe(job, work_dir(tmp_path), cancel=token)
    assert sched.submitted == []


def test_prep_slot_wait_wakes_on_cancel(tmp_path, monkeypatch):
    import longhaul.lsf as lsf_module

    monkeypatch.setattr(lsf_module.os, "cpu_count", lambda: 2)
    exec_ = executor(tmp_path, FakeScheduler())
    token = CancelToken()
    errors = []

    def prepare():
        try:
            exec_._prepare(probe_job(), cancel=token)
        except BaseException as error:  # noqa: BLE001 - asserted below
            errors.append(error)

    assert exec_._prep_slots.acquire(timeout=1)  # the one prep slot is taken
    thread = threading.Thread(target=prepare, daemon=True)
    try:
        thread.start()
        time.sleep(0.2)
        assert thread.is_alive()
        token.cancel()
        thread.join(5)
        assert not thread.is_alive(), "the prep-slot wait did not wake on cancel"
        assert [type(error) for error in errors] == [Cancelled]
    finally:
        exec_._prep_slots.release()
        thread.join(5)


def test_executor_writes_deck_timeout_into_farm_request(tmp_path):
    from dataclasses import replace

    sched = FakeScheduler(["done"])
    seen = []

    def submit(spec_, job_id):
        directory = Path(spec_.cwd)
        seen.append(json.loads((directory / "request.json").read_text()))
        write_response(directory)

    sched.on_submit = submit
    job = replace(probe_job(), deck_timeout_min=0.0)
    executor(tmp_path, sched).run_probe(job, work_dir(tmp_path))
    assert seen[0]["deck_timeout_min"] == 0.0


def test_executor_writes_simulator_args_into_farm_request(tmp_path):
    from dataclasses import replace

    sched = FakeScheduler(["done"])
    seen = []

    def submit(spec_, job_id):
        directory = Path(spec_.cwd)
        seen.append(json.loads((directory / "request.json").read_text()))
        write_response(directory)

    sched.on_submit = submit
    job = replace(probe_job(), simulator_args=("+aps", "+mt=4"))
    executor(tmp_path, sched).run_probe(job, work_dir(tmp_path))
    assert seen[0]["simulator_args"] == ["+aps", "+mt=4"]
