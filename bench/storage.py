"""Bytes per step with and without blob dedup, and replay wall time, against the fake upstream.

Workload: CASES briefs, each a STEPS-step chain sharing one system prompt. The suite is
recorded twice (as a rerun with no prompt change would be), then replayed once.

    python bench/storage.py
"""
import asyncio
import tempfile
import time
from pathlib import Path

import httpx
import zstandard

from rewind.proxy import create_app
from rewind.store import SQLiteStore
from rewind.testing import fake_upstream

CASES, STEPS = 40, 12
SYSTEM = "You are a strict critic for a film production pipeline. " * 40


async def case(client, headers, n):
    messages = [{"role": "system", "content": SYSTEM}]
    for i in range(STEPS):
        messages.append({"role": "user", "content": f"brief {n}, step {i}"})
        r = await client.post("/v1/chat/completions", headers=headers,
                              json={"model": "gpt-4o-mini", "messages": messages})
        r.raise_for_status()
        messages.append(r.json()["choices"][0]["message"])


async def suite(client, prefix, source=None):
    t0 = time.perf_counter()
    for n in range(CASES):
        headers = {"X-Rewind-Run": f"{prefix}_{n}"}
        if source:
            headers.update({"X-Rewind-Mode": "replay", "X-Rewind-Source-Run": f"{source}_{n}"})
        await case(client, headers, n)
    return time.perf_counter() - t0


def blob_bytes(root):
    return SQLiteStore(root).blob_bytes()


async def main():
    root = Path(tempfile.mkdtemp(prefix="rewind-bench-"))
    upstream = fake_upstream()
    up = httpx.AsyncClient(transport=httpx.ASGITransport(app=upstream))
    app = create_app(root, upstream="http://fake/v1", client=up)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://proxy") as client:
        record_s = await suite(client, "a")
        after_one = blob_bytes(root)
        await suite(client, "b")
        after_two = blob_bytes(root)
        calls = upstream.state.calls
        replay_s = await suite(client, "r", source="a")
        assert upstream.state.calls == calls

    store = SQLiteStore(root)
    raw = packed = 0
    steps = 0
    cctx = zstandard.ZstdCompressor(level=3)
    for run in store.list_runs():
        for step in store._own_steps(run.id, "main"):
            steps += 1
            for sha in (step.request_hash, step.response_hash):
                data = store.get_blob(sha)
                raw += len(data)
                packed += len(cctx.compress(data))
    store._conn().execute("PRAGMA wal_checkpoint(TRUNCATE)")
    db = (root / "trace.db").stat().st_size

    print(f"{steps} recorded steps ({CASES} cases x {STEPS} steps, recorded twice)")
    print(f"raw JSON, no dedup:        {raw / steps:9.0f} bytes/step")
    print(f"zstd, no dedup:            {packed / steps:9.0f} bytes/step")
    print(f"zstd + dedup (first pass): {after_one / (steps / 2):9.0f} bytes/step")
    print(f"zstd + dedup (both):       {after_two / steps:9.0f} bytes/step")
    print(f"database file, everything: {db / steps:9.0f} bytes/step")
    print(f"record {record_s:.2f}s, replay {replay_s:.2f}s for {CASES * STEPS} steps (in-process, no network)")


if __name__ == "__main__":
    asyncio.run(main())
