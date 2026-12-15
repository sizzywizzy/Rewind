"""The Anthropic Messages endpoint: same record, replay and fork behaviour as chat completions."""
import json

import zstandard
from fastapi.testclient import TestClient

from conftest import make_proxy, record_headers, replay_headers
from rewind.proxy.dialects import ANTHROPIC_MESSAGES as D
from rewind.proxy.streaming import parse_events
from rewind.store import SQLiteStore

MODEL = "test-model"
SYSTEM = "You are a strict critic."


def send(proxy, turns, headers, system=SYSTEM, **body):
    return proxy.post("/v1/messages", headers={"anthropic-version": "2023-06-01", **headers},
                      json={"model": MODEL, "max_tokens": 256, "system": system,
                            "messages": turns, **body})


def text_of(message):
    return "".join(b["text"] for b in message["content"] if b["type"] == "text")


def agent(proxy, headers, system=SYSTEM, steps=4):
    turns, replies = [], []
    for i in range(steps):
        turns.append({"role": "user", "content": f"question {i}"})
        r = send(proxy, turns, headers, system=system)
        r.raise_for_status()
        replies.append(text_of(r.json()))
        turns.append({"role": "assistant", "content": replies[-1]})
    return replies


def stream_text(response):
    events = parse_events(response.text)
    return "".join(e["delta"]["text"] for e in events
                   if e["type"] == "content_block_delta" and e["delta"]["type"] == "text_delta")


def test_record_then_replay_makes_no_upstream_calls(proxy, upstream, store):
    first = agent(proxy, record_headers("run_a"))
    assert upstream.state.calls == 4
    steps = store.lane_steps("run_a")
    assert [s.name for s in steps] == [MODEL] * 4
    assert steps[0].prompt_tokens == 10 and steps[0].output_tokens == 5

    assert agent(proxy, replay_headers("run_b", "run_a")) == first
    assert upstream.state.calls == 4


def test_usage_counts_cached_input_tokens():
    usage = {"input_tokens": 7, "cache_read_input_tokens": 100, "cache_creation_input_tokens": 20,
             "output_tokens": 9}
    assert D.usage({"usage": usage}) == {"prompt_tokens": 127, "completion_tokens": 9}
    assert D.usage({"type": "error"}) is None


def test_strict_replay_reports_a_changed_system_prompt(proxy, upstream):
    agent(proxy, record_headers("run_a"))
    r = send(proxy, [{"role": "user", "content": "question 0"}], replay_headers("run_b", "run_a"),
             system="You are a constructive critic.")
    assert r.status_code == 409
    error = r.json()["error"]
    assert error["type"] == "rewind_divergence" and "system" in error["message"]
    assert upstream.state.calls == 4


def test_fork_edits_the_top_level_system_prompt(proxy, upstream, store):
    agent(proxy, record_headers("run_a"))
    store.create_run(id="run_f", mode="fork", parent_run_id="run_a",
                     spec={"edit": {"at": 2, "lane": "main", "system": "You are a constructive critic."}})
    agent(proxy, {"X-Rewind-Run": "run_f"})
    assert upstream.state.calls == 6  # steps 2 and 3 went live
    run = store.get_run("run_f")
    assert (run.fork_lane, run.fork_step) == ("main", 2)
    sent = store.get_json(store.get_step("run_f", "main", 2).request_hash)
    assert sent["system"] == "You are a constructive critic."
    assert all(m["role"] != "system" for m in sent["messages"])


def test_stream_is_recorded_and_replayed_in_both_forms(proxy, upstream, store):
    turns = [{"role": "user", "content": "stream please"}]
    live = send(proxy, turns, record_headers("run_a"), stream=True)
    assert live.headers["content-type"].startswith("text/event-stream")
    text = stream_text(live)
    assert text.startswith("reply ")
    step = store.lane_steps("run_a")[0]
    assert step.error is None and step.ttft_ms is not None
    assert (step.prompt_tokens, step.output_tokens) == (10, 5)

    again = send(proxy, turns, replay_headers("run_b", "run_a"), stream=True)
    assert again.text == live.text
    whole = send(proxy, turns, replay_headers("run_c", "run_a"))
    message = whole.json()
    assert text_of(message) == text and message["stop_reason"] == "end_turn"
    assert message["usage"]["output_tokens"] == 5
    assert upstream.state.calls == 1


def test_whole_response_replays_as_a_stream(proxy, upstream):
    turns = [{"role": "user", "content": "hello"}]
    recorded = send(proxy, turns, record_headers("run_a")).json()
    replayed = send(proxy, turns, replay_headers("run_b", "run_a"), stream=True)
    events = parse_events(replayed.text)
    assert [e["type"] for e in events][0] == "message_start" and events[-1]["type"] == "message_stop"
    assert stream_text(replayed) == text_of(recorded)
    assert D.assemble(events) == recorded
    assert upstream.state.calls == 1


def test_stream_round_trip_keeps_tool_calls_and_thinking():
    message = {
        "id": "msg_1", "type": "message", "role": "assistant", "model": MODEL,
        "content": [
            {"type": "thinking", "thinking": "Check the weather first.", "signature": "sig"},
            {"type": "text", "text": "Looking that up."},
            {"type": "tool_use", "id": "toolu_1", "name": "get_weather",
             "input": {"city": "Paris", "units": "c"}},
        ],
        "stop_reason": "tool_use", "stop_sequence": None,
        "usage": {"input_tokens": 12, "output_tokens": 30},
    }
    events = parse_events("".join(D.synthesize(message)))
    assert D.assemble(events) == message
    assert D.stream_usage(events) == {"prompt_tokens": 12, "completion_tokens": 30}
    assert D.is_complete("".join(D.synthesize(message)))


def test_upstream_errors_are_recorded_and_replayed(proxy, upstream, store):
    turns = [{"role": "user", "content": "FAIL"}]
    live = send(proxy, turns, record_headers("run_a"))
    assert live.status_code == 500 and live.json()["error"]["type"] == "api_error"
    assert store.lane_steps("run_a")[0].error == "HTTP 500"
    again = send(proxy, turns, replay_headers("run_b", "run_a"))
    assert (again.status_code, again.json()) == (500, live.json())
    assert upstream.state.calls == 1


def test_api_key_header_never_reaches_disk(proxy, upstream, store_dir):
    key = "sk-test-0a1b2c3d4e5f60718293"
    agent(proxy, {**record_headers("run_a"), "x-api-key": key})
    assert upstream.state.auth == key
    needle = key.encode()
    for path in store_dir.rglob("*"):
        if path.is_file():
            assert needle not in path.read_bytes(), path
    for (packed,) in SQLiteStore(store_dir)._conn().execute("SELECT data FROM blobs"):
        assert needle not in zstandard.ZstdDecompressor().decompress(packed)


def test_the_two_endpoints_share_one_run(store_dir, upstream, store):
    with TestClient(make_proxy(store_dir, upstream)) as proxy:
        headers = record_headers("run_a")
        send(proxy, [{"role": "user", "content": "hello"}], headers)
        proxy.post("/v1/chat/completions", headers=headers, json={
            "model": "gpt-4o-mini", "messages": [{"role": "user", "content": "hello"}]})
    names = [s.name for s in store.lane_steps("run_a")]
    assert names == [MODEL, "gpt-4o-mini"]
    assert json.dumps(store.get_json(store.lane_steps("run_a")[0].request_hash)).count("max_tokens") == 1
