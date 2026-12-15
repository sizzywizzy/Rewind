from importlib.metadata import entry_points
from pathlib import Path

import pytest

SRC = str(Path(__file__).resolve().parent.parent / "src")
# With the package installed the plugin loads by itself; from a source checkout it is named.
INSTALLED = any(ep.name == "rewind" for ep in entry_points(group="pytest11"))
PLUGIN = [] if INSTALLED else ["-p", "rewind.pytest_plugin"]

TEST = '''\
import pathlib
import rewind

CALLS = pathlib.Path(__file__).with_name("calls.txt")
QUESTION = "{question}"


@rewind.tool
def lookup(question):
    CALLS.write_text(CALLS.read_text() + "x" if CALLS.exists() else "x")
    return f"answer to {{question}}"


def test_agent(rewind_run):
    assert lookup(QUESTION) == f"answer to {{QUESTION}}"
'''


@pytest.fixture
def project(pytester, monkeypatch):
    monkeypatch.setenv("PYTHONPATH", SRC)
    for var in ("REWIND_RUN", "REWIND_STORE"):
        monkeypatch.delenv(var, raising=False)
    pytester.makepyfile(test_agent=TEST.format(question="first"))

    def run(*args):
        return pytester.runpytest_subprocess(*PLUGIN, "-p", "no:cacheprovider", *args)

    def calls():
        path = pytester.path / "calls.txt"
        return len(path.read_text()) if path.exists() else 0

    return pytester, run, calls


def test_first_run_records_and_later_runs_replay(project):
    pytester, run, calls = project
    run().assert_outcomes(passed=1)
    assert calls() == 1 and (pytester.path / ".rewind" / "trace.db").exists()
    run().assert_outcomes(passed=1)
    run().assert_outcomes(passed=1)
    assert calls() == 1  # the tool body never ran again


def test_a_changed_call_fails_the_test_with_a_divergence(project):
    pytester, run, calls = project
    run().assert_outcomes(passed=1)
    pytester.makepyfile(test_agent=TEST.format(question="second"))
    result = run()
    result.assert_outcomes(failed=1)
    result.stdout.fnmatch_lines(["*Divergence*"])
    assert calls() == 1

    run("--rewind=record").assert_outcomes(passed=1)
    assert calls() == 2
    run().assert_outcomes(passed=1)
    assert calls() == 2


def test_replay_only_mode_refuses_to_record(project):
    pytester, run, calls = project
    result = run("--rewind=replay")
    result.assert_outcomes(errors=1)
    result.stdout.fnmatch_lines(["*no recording for test_agent.py::test_agent*"])
    assert calls() == 0


def test_off_runs_live_and_stores_nothing(project):
    pytester, run, calls = project
    run("--rewind=off", "--rewind-store", "elsewhere").assert_outcomes(passed=1)
    run("--rewind=off", "--rewind-store", "elsewhere").assert_outcomes(passed=1)
    assert calls() == 2 and not (pytester.path / "elsewhere").exists()


def test_a_failing_test_is_not_kept_as_a_recording(project):
    pytester, run, calls = project
    pytester.makepyfile(test_agent=TEST.format(question="first").replace(
        'f"answer to {QUESTION}"', '"something else"'))
    run().assert_outcomes(failed=1)
    run().assert_outcomes(failed=1)
    assert calls() == 2  # recorded again, not replayed from the failed attempt
