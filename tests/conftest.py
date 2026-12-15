import httpx
import pytest
from fastapi.testclient import TestClient

import rewind
from rewind.proxy import create_app
from rewind.store import SQLiteStore
from rewind.testing import fake_upstream

MODEL = "gpt-4o-mini"

pytest_plugins = ["pytester"]


@pytest.fixture
def store_dir(tmp_path):
    return tmp_path / ".rewind"


@pytest.fixture(autouse=True)
def sdk(store_dir, monkeypatch):
    for var in ("REWIND_RUN", "REWIND_STORE", "REWIND_PROXY", "REWIND_UPSTREAM",
                "REWIND_ANTHROPIC_UPSTREAM"):
        monkeypatch.delenv(var, raising=False)
    rewind.init(store=store_dir)
    yield
    rewind.init()


@pytest.fixture
def store(store_dir):
    s = SQLiteStore(store_dir)
    yield s
    s.close()


@pytest.fixture
def upstream():
    return fake_upstream()


def make_proxy(store_dir, upstream, **kwargs):
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=upstream))
    return create_app(store_dir, upstream="http://fake/v1", anthropic_upstream="http://fake/v1",
                      client=client, **kwargs)


@pytest.fixture
def proxy(store_dir, upstream):
    with TestClient(make_proxy(store_dir, upstream)) as client:
        yield client


def record_headers(run):
    return {"X-Rewind-Run": run}


def replay_headers(run, source, mode="replay"):
    return {"X-Rewind-Run": run, "X-Rewind-Mode": mode, "X-Rewind-Source-Run": source}


def chat(proxy, messages, headers, **body):
    return proxy.post("/v1/chat/completions", headers=headers,
                      json={"model": MODEL, "messages": messages, **body})


def agent(proxy, headers, system="You are a strict critic.", steps=5):
    """A chain where each request contains every earlier reply."""
    messages = [{"role": "system", "content": system}]
    replies = []
    for i in range(steps):
        messages.append({"role": "user", "content": f"question {i}"})
        r = chat(proxy, messages, headers)
        r.raise_for_status()
        reply = r.json()["choices"][0]["message"]["content"]
        messages.append({"role": "assistant", "content": reply})
        replies.append(reply)
    return replies
