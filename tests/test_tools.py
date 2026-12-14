import asyncio
from dataclasses import dataclass

import pytest

import rewind
from rewind.sdk.context import get_store

calls = {"search": 0, "email": 0, "flaky": 0}


@pytest.fixture(autouse=True)
def reset():
    for k in calls:
        calls[k] = 0


@rewind.tool
def search(query: str, limit: int = 3) -> list[dict]:
    calls["search"] += 1
    return [{"title": f"{query} #{i}", "call": calls["search"]} for i in range(limit)]


@rewind.tool(side_effect=True)
def send_email(to: str, body: str) -> str:
    calls["email"] += 1
    return f"sent-{calls['email']}"


@rewind.tool
def flaky(n):
    calls["flaky"] += 1
    raise ValueError(f"bad input {n}")


def pipeline(query="filings"):
    hits = search(query)
    receipt = send_email("a@example.com", body=f"{len(hits)} results")
    return hits, receipt


def test_outside_a_run_tools_just_run():
    assert len(search("x")) == 3 and calls["search"] == 1
    assert get_store().list_runs() == []


def test_tool_results_are_replayed_without_running():
    with rewind.run() as rec:
        recorded = pipeline()
    assert calls == {"search": 1, "email": 1, "flaky": 0}
    steps = get_store().lane_steps(rec.id)
    assert [(s.kind, s.name) for s in steps] == [("tool", "search"), ("tool", "send_email")]

    with rewind.run(mode="replay", source=rec.id) as rep:
        assert pipeline() == recorded
    assert calls == {"search": 1, "email": 1, "flaky": 0}
    assert rep.record.status == "ok"


def test_side_effect_tool_never_reruns_during_replay():
    with rewind.run() as rec:
        pipeline()
    for _ in range(20):
        with rewind.run(mode="replay", source=rec.id):
            pipeline()
    assert calls["email"] == 1

    with pytest.raises(rewind.Divergence) as exc:
        with rewind.run(mode="replay", source=rec.id) as bad:
            search("filings")
            send_email("someone-else@example.com", body="3 results")
    assert calls["email"] == 1
    assert "arguments.to" in exc.value.report
    assert bad.record.status == "diverged"


def test_fork_skips_side_effects_before_the_fork_point():
    with rewind.run() as rec:
        search("a")
        send_email("a@example.com", body="first")
        search("b")
    with rewind.run(mode="fork", source=rec.id) as fork:
        search("a")
        send_email("a@example.com", body="first")
        search("changed")
        send_email("a@example.com", body="second")
    assert calls["email"] == 2  # only the one after the fork point ran
    assert (fork.record.fork_lane, fork.record.fork_step) == ("main", 2)


def test_positional_and_keyword_arguments_hash_the_same():
    with rewind.run() as rec:
        search("x", 2)
    with rewind.run(mode="replay", source=rec.id):
        search(limit=2, query="x")
    assert calls["search"] == 1


def test_recorded_exception_is_raised_again():
    with rewind.run() as rec:
        with pytest.raises(ValueError):
            flaky(7)
    assert get_store().get_step(rec.id, "main", 0).error == "ValueError"
    with rewind.run(mode="replay", source=rec.id):
        with pytest.raises(ValueError, match="bad input 7"):
            flaky(7)
    assert calls["flaky"] == 1


def test_run_status_and_output():
    with pytest.raises(KeyError):
        with rewind.run() as failed:
            raise KeyError("x")
    assert failed.record.status == "error"
    with rewind.run(tags={"case": "c1"}) as ok:
        ok.set_output({"approved": True})
    record = ok.record
    assert record.status == "ok" and record.tags == {"case": "c1"}
    assert get_store().get_json(record.output_hash) == {"approved": True}


def test_custom_serializer():
    @dataclass
    class Asset:
        name: str
        size: int

    made = []

    @rewind.tool(dump=lambda a: {"name": a.name, "size": a.size}, load=lambda d: Asset(**d))
    def fetch(name):
        made.append(name)
        return Asset(name, 42)

    with rewind.run() as rec:
        first = fetch("logo")
    with rewind.run(mode="replay", source=rec.id):
        again = fetch("logo")
    assert again == first and isinstance(again, Asset) and made == ["logo"]


def test_replaced_tool_result(monkeypatch):
    store = get_store()
    with rewind.run() as rec:
        search("a")
        search("b")
    fork = store.create_run(mode="fork", parent_run_id=rec.id,
                            spec={"edit": {"at": 1, "lane": "main", "tool_result": [{"title": "injected"}]}})
    monkeypatch.setenv("REWIND_RUN", fork.id)  # what `rewind fork -- cmd` sets for the agent
    with rewind.run():
        first = search("a")
        second = search("b")
    assert first[0]["title"] == "a #0" and second == [{"title": "injected"}]
    assert calls["search"] == 2


def test_recorded_time_random_uuid():
    with rewind.run() as rec:
        values = (rewind.now(), rewind.random(), rewind.uuid())
    with rewind.run(mode="replay", source=rec.id):
        assert (rewind.now(), rewind.random(), rewind.uuid()) == values


def test_async_tools_and_lanes():
    ran = []

    @rewind.tool
    async def research(persona, i):
        ran.append((persona, i))
        await asyncio.sleep(0)
        return f"{persona}:{i}"

    async def persona(n):
        with rewind.lane(f"persona-{n:03d}"):
            return [await research(n, i) for i in range(3)]

    async def main():
        return await asyncio.gather(*(persona(n) for n in range(4)))

    with rewind.run() as rec:
        recorded = asyncio.run(main())
    assert len(ran) == 12
    assert get_store().lanes(rec.id) == [f"persona-{n:03d}" for n in range(4)]
    with rewind.run(mode="replay", source=rec.id):
        assert asyncio.run(main()) == recorded
    assert len(ran) == 12
