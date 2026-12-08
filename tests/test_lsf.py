"""The LSF scheduler client and the LSF executor."""

from pathlib import Path

import pytest

from longhaul.errors import SimulationFailed
from longhaul.lsf import JobSpec, LsfScheduler
from longhaul.ngspice import ToolOutput


def spec(**changes) -> JobSpec:
    base = dict(name="longhaul-abc-1", command=("/bin/sh", "/shared/j/job.sh"),
                queue="batch", project="proj", slots=2, memory_mb=1024,
                memory_limit_mb=2048, wall_minutes=15,
                log_path=Path("/shared/j/scheduler.log"), cwd=Path("/shared/j"))
    base.update(changes)
    return JobSpec(**base)


class Runner:
    """A recording stand-in for run_tool, answering scripted outputs."""

    def __init__(self, *outputs):
        self.outputs = list(outputs)
        self.calls = []

    def __call__(self, argv, **kwargs):
        self.calls.append(list(argv))
        return self.outputs.pop(0)


def test_submit_arguments_and_job_id():
    runner = Runner(ToolOutput(0, "Job <123> is submitted to queue <batch>.\n", "", 0.1))
    assert LsfScheduler(runner).submit(spec()) == "123"
    assert runner.calls == [[
        "bsub", "-q", "batch", "-P", "proj", "-J", "longhaul-abc-1", "-n", "2",
        "-R", "span[hosts=1] rusage[mem=1024]", "-M", "2048", "-W", "15",
        "-o", "/shared/j/scheduler.log", "-e", "/shared/j/scheduler.log",
        "/bin/sh", "/shared/j/job.sh"]]


def test_submit_omits_unset_project_and_memory_limit():
    runner = Runner(ToolOutput(0, "Job <7> is submitted to queue <q>.\n", "", 0.1))
    LsfScheduler(runner).submit(spec(project=None, memory_limit_mb=None))
    assert runner.calls[0] == [
        "bsub", "-q", "batch", "-J", "longhaul-abc-1", "-n", "2",
        "-R", "span[hosts=1] rusage[mem=1024]", "-W", "15",
        "-o", "/shared/j/scheduler.log", "-e", "/shared/j/scheduler.log",
        "/bin/sh", "/shared/j/job.sh"]


def test_a_single_slot_job_asks_for_no_host_span():
    runner = Runner(ToolOutput(0, "Job <7> is submitted.\n", "", 0.1))
    LsfScheduler(runner).submit(spec(slots=1))
    assert "span[hosts=1] rusage[mem=1024]" not in runner.calls[0]
    assert "rusage[mem=1024]" in runner.calls[0]


def test_a_rejected_submission_names_bsub():
    runner = Runner(ToolOutput(255, "", "Bad queue <batch>\n", 0.1))
    with pytest.raises(SimulationFailed, match="bsub"):
        LsfScheduler(runner).submit(spec())


@pytest.mark.parametrize("word, status", [
    ("PEND", "pending"), ("RUN", "running"), ("DONE", "done"), ("EXIT", "failed"),
    ("UNKWN", "unknown"), ("PSUSP", "unknown"),
])
def test_status_words(word, status):
    runner = Runner(ToolOutput(0, f"123 longhaul-abc-1 {word}\n", "", 0.1))
    assert LsfScheduler(runner).status("123") == (status, "longhaul-abc-1")
    assert runner.calls == [["bjobs", "-noheader", "-o", "jobid name stat", "123"]]


def test_a_missing_job_is_gone():
    runner = Runner(ToolOutput(255, "", "Job <123> is not found\n", 0.1))
    assert LsfScheduler(runner).status("123") == ("gone", "")


def test_cancel_calls_bkill():
    runner = Runner(ToolOutput(0, "", "", 0.1))
    LsfScheduler(runner).cancel("123")
    assert runner.calls == [["bkill", "123"]]


def test_find_by_name():
    runner = Runner(ToolOutput(0, "123\n", "", 0.1))
    assert LsfScheduler(runner).find("longhaul-abc-1") == "123"
    assert runner.calls == [["bjobs", "-J", "longhaul-abc-1", "-noheader", "-o", "jobid"]]


def test_find_returns_none_when_absent():
    runner = Runner(ToolOutput(255, "", "Job <1> is not found\n", 0.1))
    assert LsfScheduler(runner).find("longhaul-abc-1") is None
