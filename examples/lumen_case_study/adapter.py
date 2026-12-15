"""Route Lumen's model calls through the Rewind proxy without changing Lumen.

Lumen posts OpenAI-compatible JSON from one function (services/llm.py:_post_json)
and fans work out to threads with llm.map_concurrent. Both are wrapped here.

    LUMEN_DIR         path to a checkout of https://github.com/sizzywizzy/Lumen
    REWIND_PROXY      proxy address (default http://127.0.0.1:8787)
    LUMEN_TPM_BUDGET  tokens per minute to allow per model on live calls (default 6500)
    LUMEN_OTPM_BUDGET output tokens per minute for models that cap it, as model=limit,model=limit
"""
import contextvars
import itertools
import json
import os
import sys
import threading
import time
from collections import defaultdict, deque
from pathlib import Path

import rewind
from rewind.canonical import hash_request
from rewind.sdk.context import _lane, get_store

LUMEN_DIR = Path(os.environ["LUMEN_DIR"]).resolve()
sys.path.insert(0, str(LUMEN_DIR / "backend"))

from services import llm  # noqa: E402

PROXY = os.environ.get("REWIND_PROXY", "http://127.0.0.1:8787").rstrip("/")
SUFFIX = "/chat/completions"
UPSTREAMS = [url[: -len(SUFFIX)] for url in llm._OPENAI_COMPATIBLE.values()]

_post_json = llm._post_json
_map_concurrent = llm.map_concurrent
_fanouts = {}

# Free tiers meter tokens per minute per model; stay under it instead of collecting 429s.
TPM_BUDGET = int(os.environ.get("LUMEN_TPM_BUDGET", "6500"))
_spent = defaultdict(deque)

# Some models also cap output tokens per minute, far lower: "model=limit,model=limit".
OUTPUT_BUDGET = {
    model: int(limit)
    for model, _, limit in (
        pair.partition("=") for pair in os.environ.get("LUMEN_OTPM_BUDGET", "").split(",") if pair
    )
}
_written = defaultdict(deque)
_lock = threading.Lock()


def _is_live(run, lane, payload):
    """Whether this call will reach the provider: recording, already diverged, or about to diverge."""
    store = get_store()
    row = store.get_run(run.id)
    if row.mode == "record":
        return True
    pos, live = store.get_cursor(run.id, lane)
    if live:
        return True
    recorded = store.get_step(row.parent_run_id, lane, pos)
    return recorded is None or recorded.request_hash != hash_request(payload, store.kv_get("scrubbers") or [])


def _wait_for_budget(model, estimate):
    """Hold a live call until the provider's tokens-per-minute window has room."""
    while True:
        with _lock:
            now = time.monotonic()
            window = _spent[model]
            while window and now - window[0][0] > 60:
                window.popleft()
            if not window or sum(t for _, t in window) + estimate <= TPM_BUDGET:
                window.append((now, estimate))
                return
            wait = 60 - (now - window[0][0]) + 0.5
        time.sleep(wait)


def _reserve_output(model, prompt_tokens):
    """Hold a live call until the model's output-tokens-per-minute window has room for the reply."""
    limit = OUTPUT_BUDGET.get(model)
    if limit is None:
        return None
    expected = 800 if prompt_tokens > 150 else 150
    while True:
        with _lock:
            now = time.monotonic()
            window = _written[model]
            while window and now - window[0][0] > 60:
                window.popleft()
            if not window or sum(entry[1] for entry in window) + expected <= limit:
                entry = [now, expected]
                window.append(entry)
                return entry
            wait = 60 - (now - window[0][0]) + 0.5
        time.sleep(wait)


def post_via_rewind(url, payload, headers):
    run = rewind.current_run()
    if run is None or not any(url == base + SUFFIX for base in UPSTREAMS):
        return _post_json(url, payload, headers)
    lane = rewind.current_lane()
    if _is_live(run, lane, payload):
        # Rough size of the call: prompt characters / 4, plus room for the reply.
        prompt_tokens = len(json.dumps(payload)) // 4
        _wait_for_budget(payload.get("model"), prompt_tokens + 900)
        reserved = _reserve_output(payload.get("model"), prompt_tokens)
    else:
        reserved = None
    headers = {**headers, **rewind.headers(), "X-Rewind-Upstream": url[: -len(SUFFIX)]}
    try:
        response = _post_json(PROXY + "/v1" + SUFFIX, payload, headers)
    except Exception:
        if reserved:
            reserved[1] = 0
        raise
    if reserved:
        # Replace the guess with what the reply actually used.
        reserved[1] = (response.get("usage") or {}).get("completion_tokens", reserved[1])
    return response


def map_with_lanes(items, worker, max_workers=None):
    """Give each fanned-out item its own lane, named by position rather than by thread."""
    items = list(items)
    run = rewind.current_run()
    if run is None:
        return _map_concurrent(items, worker, max_workers)
    fanout = next(_fanouts.setdefault(run.id, itertools.count()))
    parent = rewind.current_lane()
    contexts = [contextvars.copy_context() for _ in items]

    def in_lane(index, item):
        _lane.set(f"{parent}/fan{fanout:02d}-{index:03d}")
        return worker(item)

    results = _map_concurrent(
        list(enumerate(items)),
        lambda pair: contexts[pair[0]].run(in_lane, *pair),
        max_workers,
    )
    return results


llm._post_json = post_via_rewind
llm.map_concurrent = map_with_lanes
