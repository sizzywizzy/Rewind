"""Route Lumen's model calls through the Rewind proxy without changing Lumen.

Lumen posts OpenAI-compatible JSON from one function (services/llm.py:_post_json)
and fans work out to threads with llm.map_concurrent. Both are wrapped here.

    LUMEN_DIR         path to a checkout of https://github.com/sizzywizzy/Lumen
    REWIND_PROXY      proxy address (default http://127.0.0.1:8787)
    LUMEN_TPM_BUDGET  tokens per minute to allow per model on live calls (default 6500)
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
_lock = threading.Lock()


def _is_live(run, lane):
    store = get_store()
    return store.get_run(run.id).mode == "record" or store.get_cursor(run.id, lane)[1]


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


def post_via_rewind(url, payload, headers):
    run = rewind.current_run()
    if run is None or not any(url == base + SUFFIX for base in UPSTREAMS):
        return _post_json(url, payload, headers)
    lane = rewind.current_lane()
    if _is_live(run, lane):
        # Rough size of the call: prompt characters / 4, plus room for the reply.
        _wait_for_budget(payload.get("model"), len(json.dumps(payload)) // 4 + 900)
    headers = {**headers, **rewind.headers(), "X-Rewind-Upstream": url[: -len(SUFFIX)]}
    return _post_json(PROXY + "/v1" + SUFFIX, payload, headers)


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
