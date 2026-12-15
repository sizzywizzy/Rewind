"""rewind.client() against the real OpenAI SDK, over real sockets."""
import asyncio
import socket
import threading
import time

import httpx
import pytest
import uvicorn

import rewind
from rewind.proxy import create_app

openai = pytest.importorskip("openai")

MODEL = "gpt-4o-mini"


@pytest.fixture
def live_proxy(store_dir, upstream):
    """The proxy on a real port, with the fake upstream still in-process."""
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=upstream))
    app = create_app(store_dir, upstream="http://fake/v1", client=client)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started:
        time.sleep(0.01)
    rewind.init(store=store_dir, proxy=f"http://127.0.0.1:{port}")
    yield upstream
    server.should_exit = True
    thread.join(timeout=5)


def ask(client, text, **kwargs):
    return client.chat.completions.create(
        model=MODEL, messages=[{"role": "user", "content": text}], **kwargs)


def test_sdk_records_and_replays(live_proxy, store):
    client = rewind.client(api_key="sk-test")
    with rewind.run(tags={"case": "sdk"}) as recorded:
        first = ask(client, "hello")
        with rewind.lane("critic"):
            second = ask(client, "review this")
    assert first.choices[0].message.content.startswith("reply ")
    assert first.usage.prompt_tokens == 10
    assert live_proxy.state.calls == 2
    assert live_proxy.state.auth == "Bearer sk-test"
    assert {lane: len(store.lane_steps(recorded.id, lane)) for lane in store.lanes(recorded.id)} == {
        "main": 1, "critic": 1}

    with rewind.run(mode="replay", source=recorded.id):
        again = ask(client, "hello")
        with rewind.lane("critic"):
            again_critic = ask(client, "review this")
    assert live_proxy.state.calls == 2
    assert again.choices[0].message.content == first.choices[0].message.content
    assert again_critic.choices[0].message.content == second.choices[0].message.content


def test_sdk_streaming_replays_the_same_text(live_proxy):
    client = rewind.client(api_key="sk-test")

    def stream():
        chunks = ask(client, "stream this", stream=True)
        return "".join(c.choices[0].delta.content or "" for c in chunks if c.choices)

    with rewind.run() as recorded:
        live = stream()
    with rewind.run(mode="replay", source=recorded.id):
        replayed = stream()
        # A recorded stream also answers a client that did not ask to stream.
    with rewind.run(mode="replay", source=recorded.id):
        whole = ask(client, "stream this").choices[0].message.content
    assert live.startswith("reply ") and replayed == live and whole == live
    assert live_proxy.state.calls == 1


def test_sdk_divergence_is_a_conflict_error(live_proxy):
    client = rewind.client(api_key="sk-test", max_retries=0)
    with rewind.run() as recorded:
        ask(client, "hello")
    with rewind.run(mode="replay", source=recorded.id):
        with pytest.raises(openai.ConflictError) as err:
            ask(client, "something else")
    assert "divergence" in str(err.value)
    assert live_proxy.state.calls == 1


def test_async_sdk_client(live_proxy):
    async def go():
        client = rewind.async_client(api_key="sk-test")
        with rewind.run() as recorded:
            first = await client.chat.completions.create(
                model=MODEL, messages=[{"role": "user", "content": "hello"}])
        with rewind.run(mode="replay", source=recorded.id):
            second = await client.chat.completions.create(
                model=MODEL, messages=[{"role": "user", "content": "hello"}])
        await client.close()
        return first, second

    first, second = asyncio.run(go())
    assert first.choices[0].message.content == second.choices[0].message.content
    assert live_proxy.state.calls == 1
