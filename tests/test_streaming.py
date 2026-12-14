import time

from conftest import chat, record_headers, replay_headers
from rewind.proxy import streaming

MSGS = [{"role": "user", "content": "tell me a story"}]


def text_of(sse):
    events = streaming.parse_events(sse)
    return "".join(c["delta"].get("content") or "" for e in events for c in e["choices"])


def test_stream_is_recorded_and_replayed_byte_for_byte(proxy, upstream, store):
    live = chat(proxy, MSGS, record_headers("run_a"), stream=True)
    assert live.headers["content-type"].startswith("text/event-stream")
    assert live.text.rstrip().endswith("data: [DONE]") and text_of(live.text).startswith("reply ")

    step = store.get_step("run_a", "main", 0)
    assert step.ttft_ms is not None and step.error is None
    assert (step.prompt_tokens, step.output_tokens) == (10, 5)

    replayed = chat(proxy, MSGS, replay_headers("run_b", "run_a"), stream=True)
    assert replayed.content == live.content
    assert upstream.state.calls == 1


def test_recorded_stream_served_to_non_streaming_client(proxy, upstream):
    live = chat(proxy, MSGS, record_headers("run_a"), stream=True)
    r = chat(proxy, MSGS, replay_headers("run_b", "run_a")).json()
    assert r["object"] == "chat.completion"
    assert r["choices"][0]["message"]["content"] == text_of(live.text)
    assert r["choices"][0]["finish_reason"] == "stop" and r["usage"]["prompt_tokens"] == 10
    assert upstream.state.calls == 1


def test_recorded_completion_served_to_streaming_client(proxy, upstream):
    live = chat(proxy, MSGS, record_headers("run_a")).json()
    r = chat(proxy, MSGS, replay_headers("run_b", "run_a"), stream=True)
    assert r.headers["content-type"].startswith("text/event-stream")
    assert text_of(r.text) == live["choices"][0]["message"]["content"]
    assert r.text.rstrip().endswith("data: [DONE]") and upstream.state.calls == 1


def test_realtime_replay_keeps_recorded_pacing(proxy, store):
    chat(proxy, MSGS, record_headers("run_a"), stream=True)
    step = store.get_step("run_a", "main", 0)
    slow = {"chunks": [[0, "data: {}\n\n"], [150, "data: [DONE]\n\n"]]}
    store._conn().execute("UPDATE steps SET response_hash=? WHERE run_id='run_a'", (store.put_json(slow),))
    assert step.response_hash != store.get_step("run_a", "main", 0).response_hash

    t0 = time.perf_counter()
    chat(proxy, MSGS, replay_headers("run_fast", "run_a"), stream=True)
    fast = time.perf_counter() - t0
    t0 = time.perf_counter()
    chat(proxy, MSGS, {**replay_headers("run_slow", "run_a"), "X-Rewind-Realtime": "1"}, stream=True)
    paced = time.perf_counter() - t0
    assert paced >= 0.14 and fast < paced


def test_assemble_merges_tool_call_fragments():
    events = [
        {"id": "x", "model": "m", "choices": [{"index": 0, "delta": {"role": "assistant", "tool_calls": [
            {"index": 0, "id": "call_1", "type": "function", "function": {"name": "search", "arguments": ""}}]}}]},
        {"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "function": {"arguments": '{"q":'}}]}}]},
        {"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "function": {"arguments": '"x"}'}}]}}]},
        {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
    ]
    out = streaming.assemble(events)
    call = out["choices"][0]["message"]["tool_calls"][0]
    assert call == {"id": "call_1", "type": "function", "function": {"name": "search", "arguments": '{"q":"x"}'}}
    assert out["choices"][0]["finish_reason"] == "tool_calls"

    again = streaming.assemble(streaming.parse_events("".join(streaming.synthesize(out))))
    assert again["choices"][0]["message"]["tool_calls"][0]["function"] == call["function"]
