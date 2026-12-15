"""pytest plugin: record a test's LLM and tool calls once, replay them on every later run.

    def test_agent(rewind_run):
        assert my_agent("brief") == "expected"

The first run records. Later runs replay strictly, so the test makes no live calls and fails with a
divergence report if the agent starts asking for something different.

    pytest --rewind=record     record again, replacing what each test replays from
    pytest --rewind=replay     never record; a test with no recording fails
    pytest --rewind=off        run tests live, outside any run
    pytest --rewind-store DIR  where recordings live (ini: rewind_store, default .rewind)
"""
import os

import pytest

from .sdk import context

MODES = ("auto", "record", "replay", "off")


def pytest_addoption(parser):
    group = parser.getgroup("rewind")
    group.addoption("--rewind", choices=MODES, default="auto",
                    help="auto: replay when a recording exists, else record (default)")
    group.addoption("--rewind-store", default=None, help="trace store directory")
    parser.addini("rewind_store", "trace store directory for the rewind_run fixture", default=".rewind")


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    if call.when == "call":
        item._rewind_failed = outcome.get_result().failed


def _recording(store, test):
    for run in store.list_runs(tags={"test": test, "recording": True}):
        if run.status == "ok":
            return run
    return None


@pytest.fixture
def rewind_run(request):
    """The run this test records into or replays from; None with --rewind=off."""
    config = request.config
    mode = config.getoption("rewind")
    if mode == "off":
        yield None
        return

    path = config.getoption("rewind_store") or config.getini("rewind_store")
    context.init(store=os.path.join(str(config.rootpath), path), proxy=context._config["proxy"])
    store = context.get_store()
    test = request.node.nodeid
    recorded = None if mode == "record" else _recording(store, test)
    if recorded is None and mode == "replay":
        pytest.fail(f"no recording for {test}; run pytest --rewind=record", pytrace=False)

    if recorded is not None:
        with context.run(mode="replay", source=recorded.id, tags={"test": test}) as handle:
            yield handle
        return

    with context.run(tags={"test": test}) as handle:
        yield handle
    # Only a passing test becomes something later runs replay from.
    if not getattr(request.node, "_rewind_failed", True):
        handle.tag(recording=True)
