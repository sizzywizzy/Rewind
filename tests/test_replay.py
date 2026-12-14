import zstandard
from fastapi.testclient import TestClient

from conftest import agent, chat, make_proxy, record_headers, replay_headers
from rewind.store import SQLiteStore
from rewind.testing import fake_upstream


def test_record_then_replay_makes_no_upstream_calls(proxy, upstream, store):
    recorded = agent(proxy, record_headers("run_a"))
    assert upstream.state.calls == 5
    steps = store.lane_steps("run_a")
    assert [s.seq for s in steps] == [0, 1, 2, 3, 4]
    assert all(s.kind == "llm" and s.source == "live" and s.prompt_tokens for s in steps)
    assert steps[0].cost_usd > 0

    for n in range(3):
        assert agent(proxy, replay_headers(f"run_r{n}", "run_a")) == recorded
    assert upstream.state.calls == 5
    assert store.get_run("run_r0").parent_run_id == "run_a"
    assert len(store.lane_steps("run_r0")) == 5
    assert store._own_steps("run_r0", "main") == []


def test_response_headers_say_where_the_answer_came_from(proxy):
    msgs = [{"role": "user", "content": "hi"}]
    assert chat(proxy, msgs, record_headers("run_a")).headers["x-rewind-source"] == "live"
    r = chat(proxy, msgs, replay_headers("run_b", "run_a"))
    assert r.headers["x-rewind-source"] == "replayed" and r.headers["x-rewind-run"] == "run_b"


def test_strict_replay_reports_divergence(proxy, upstream, store):
    agent(proxy, record_headers("run_a"))
    headers = replay_headers("run_b", "run_a")
    r = chat(proxy, [{"role": "system", "content": "You are a constructive critic."},
                     {"role": "user", "content": "question 0"}], headers)
    assert r.status_code == 409
    err = r.json()["error"]
    assert err["type"] == "rewind_divergence" and err["lane"] == "main" and err["step"] == 0
    assert "messages[0] (system): 1 line changed" in err["message"]
    assert "- You are a strict critic." in err["message"]
    assert "+ You are a constructive critic." in err["message"]
    assert upstream.state.calls == 5
    assert store.get_run("run_b").status == "diverged"


def test_replay_past_the_end_diverges(proxy, upstream):
    agent(proxy, record_headers("run_a"), steps=2)
    headers = replay_headers("run_b", "run_a")
    replies = agent(proxy, headers, steps=2)
    r = chat(proxy, [{"role": "user", "content": "one more"}], headers)
    assert r.status_code == 409 and "extra llm call" in r.json()["error"]["message"]
    assert len(replies) == 2 and upstream.state.calls == 2


def test_same_request_twice_replays_in_order(store_dir):
    """Hash-only lookup can't tell these apart; position-only can't detect drift."""
    upstream = fake_upstream(vary=True)
    with TestClient(make_proxy(store_dir, upstream)) as proxy:
        msgs = [{"role": "user", "content": "roll a die"}]
        live = [chat(proxy, msgs, record_headers("run_a")).json()["choices"][0]["message"]["content"]
                for _ in range(3)]
        assert len(set(live)) == 3
        replayed = [chat(proxy, msgs, replay_headers("run_b", "run_a")).json()["choices"][0]["message"]["content"]
                    for _ in range(3)]
        assert replayed == live and upstream.state.calls == 3


def test_fork_replays_prefix_then_goes_live(proxy, upstream, store):
    recorded = agent(proxy, record_headers("run_a"))
    headers = replay_headers("run_f", "run_a", mode="fork")

    messages = [{"role": "system", "content": "You are a strict critic."}]
    replies = []
    for i in range(5):
        messages.append({"role": "user", "content": f"question {i}" if i != 2 else "a different question"})
        reply = chat(proxy, messages, headers).json()["choices"][0]["message"]["content"]
        messages.append({"role": "assistant", "content": reply})
        replies.append(reply)

    assert replies[:2] == recorded[:2] and replies[2] != recorded[2]
    assert upstream.state.calls == 5 + 3
    run = store.get_run("run_f")
    assert (run.fork_lane, run.fork_step) == ("main", 2)
    assert [s.seq for s in store._own_steps("run_f", "main")] == [2, 3, 4]
    assert [s.source for s in store.lane_steps("run_f")] == ["replayed", "replayed", "live", "live", "live"]


def test_fork_with_edited_system_prompt(proxy, upstream, store):
    recorded = agent(proxy, record_headers("run_a"))
    store.create_run(id="run_f", mode="fork", parent_run_id="run_a",
                     spec={"edit": {"at": 1, "lane": "main", "system": "You are a constructive critic."}})
    replies = agent(proxy, record_headers("run_f"))  # the agent itself is unchanged

    assert replies[0] == recorded[0] and replies[1] != recorded[1]
    assert upstream.state.calls == 5 + 4
    sent = store.get_json(store.get_step("run_f", "main", 1).request_hash)
    assert sent["messages"][0]["content"] == "You are a constructive critic."
    assert store.get_run("run_f").fork_step == 1


def test_replay_until_then_live(proxy, upstream, store):
    recorded = agent(proxy, record_headers("run_a"))
    store.create_run(id="run_u", mode="fork", parent_run_id="run_a", spec={"until": 2, "lane": "main"})
    assert agent(proxy, record_headers("run_u")) == recorded
    assert upstream.state.calls == 5 + 2
    assert [s.source for s in store.lane_steps("run_u")] == ["replayed"] * 3 + ["live"] * 2


def test_upstream_errors_are_recorded_and_replayed(proxy, upstream, store):
    msgs = [{"role": "user", "content": "please FAIL"}]
    assert chat(proxy, msgs, record_headers("run_a")).status_code == 500
    assert store.get_step("run_a", "main", 0).error == "HTTP 500"
    r = chat(proxy, msgs, replay_headers("run_b", "run_a"))
    assert r.status_code == 500 and r.json()["error"]["message"] == "boom"
    assert upstream.state.calls == 1


def test_volatile_fields_do_not_cause_divergence(proxy, upstream):
    msgs = [{"role": "user", "content": "hi"}]
    chat(proxy, msgs, record_headers("run_a"), user="alice", metadata={"trace": "1"})
    r = chat(proxy, msgs, replay_headers("run_b", "run_a"), user="bob", temperature=1.0)
    assert r.status_code == 409  # temperature is semantic
    r = chat(proxy, msgs, replay_headers("run_c", "run_a"), user="bob", metadata={"trace": "2"})
    assert r.status_code == 200 and upstream.state.calls == 1


def test_scrubbed_values_do_not_cause_divergence(proxy, upstream, store):
    store.kv_set("scrubbers", [[r"\d{2}:\d{2}:\d{2}", "<TIME>"]])
    chat(proxy, [{"role": "user", "content": "it is 10:00:00"}], record_headers("run_a"))
    r = chat(proxy, [{"role": "user", "content": "it is 23:59:59"}], replay_headers("run_b", "run_a"))
    assert r.status_code == 200 and upstream.state.calls == 1


def test_no_run_header_creates_an_implicit_run(proxy, store):
    msgs = [{"role": "user", "content": "hi"}]
    proxy.post("/v1/chat/completions", json={"model": "m", "messages": msgs})
    proxy.post("/v1/chat/completions", json={"model": "m", "messages": msgs})
    runs = store.list_runs()
    assert len(runs) == 1 and len(store.lane_steps(runs[0].id)) == 2


def test_pinned_run_takes_calls_without_headers(proxy, upstream, store):
    msgs = [{"role": "user", "content": "hi"}]
    chat(proxy, msgs, record_headers("run_a"))
    pinned = store.create_run(mode="replay", parent_run_id="run_a")
    store.kv_set("pinned_run", pinned.id)
    r = proxy.post("/v1/chat/completions", json={"model": "gpt-4o-mini", "messages": msgs})
    assert r.headers["x-rewind-source"] == "replayed" and upstream.state.calls == 1


def test_passthrough_records_nothing(proxy, upstream, store):
    r = chat(proxy, [{"role": "user", "content": "hi"}], {"X-Rewind-Mode": "passthrough"})
    assert r.status_code == 200 and upstream.state.calls == 1
    assert store.list_runs() == []


def test_replay_needs_a_source(proxy):
    r = chat(proxy, [{"role": "user", "content": "hi"}], {"X-Rewind-Mode": "replay"})
    assert r.status_code == 400


def test_api_key_never_reaches_disk(proxy, upstream, store_dir):
    key = "sk-test-9f8e7d6c5b4a39281706"
    headers = {**record_headers("run_a"), "Authorization": f"Bearer {key}"}
    agent(proxy, headers, steps=3)
    chat(proxy, [{"role": "user", "content": "stream"}], headers, stream=True)
    chat(proxy, [{"role": "user", "content": "FAIL"}], headers)
    assert upstream.state.auth == f"Bearer {key}"

    needle = key.encode()
    files = [p for p in store_dir.rglob("*") if p.is_file()]
    assert files
    for path in files:
        assert needle not in path.read_bytes(), path
    blobs = SQLiteStore(store_dir)._conn().execute("SELECT data FROM blobs").fetchall()
    assert len(blobs) > 5
    for (packed,) in blobs:
        assert needle not in zstandard.ZstdDecompressor().decompress(packed)
