import asyncio
import random

import httpx

from conftest import MODEL, make_proxy, record_headers, replay_headers
from rewind.store import SQLiteStore
from rewind.testing import fake_upstream

LANES = [f"persona-{n:03d}" for n in range(5)]
STEPS = 4
REPLAYS = 100


async def lane_agent(client, headers, lane, rng):
    messages = [{"role": "system", "content": f"You are {lane}."}]
    replies = []
    for i in range(STEPS):
        await asyncio.sleep(rng.random() * 0.003)
        messages.append({"role": "user", "content": f"step {i}"})
        r = await client.post("/v1/chat/completions", headers={**headers, "X-Rewind-Lane": lane},
                              json={"model": MODEL, "messages": messages})
        r.raise_for_status()
        reply = r.json()["choices"][0]["message"]["content"]
        messages.append({"role": "assistant", "content": reply})
        replies.append(reply)
    return replies


async def run_all(client, headers, seed):
    rng = random.Random(seed)
    order = LANES[:]
    rng.shuffle(order)
    results = await asyncio.gather(*(lane_agent(client, headers, lane, rng) for lane in order))
    return dict(zip(order, results))


def test_parallel_lanes_replay_under_random_scheduling(store_dir):
    upstream = fake_upstream(vary=True)

    async def main():
        app = make_proxy(store_dir, upstream)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://proxy") as client:
            recorded = await run_all(client, record_headers("run_rec"), seed=0)
            assert upstream.state.calls == len(LANES) * STEPS
            for n in range(REPLAYS):
                replayed = await run_all(client, replay_headers(f"run_rep{n}", "run_rec"), seed=n + 1)
                assert replayed == recorded, f"replay {n} differed"
        return recorded

    asyncio.run(main())
    assert upstream.state.calls == len(LANES) * STEPS

    store = SQLiteStore(store_dir)
    assert store.lanes("run_rec") == sorted(LANES)
    assert all(len(store.lane_steps("run_rec", lane)) == STEPS for lane in LANES)
    assert not any(r.status == "diverged" for r in store.list_runs())
    store.close()


def test_single_global_sequence_would_have_failed(store_dir):
    """Same workload on one lane: interleaving differs between runs, so strict replay diverges."""
    upstream = fake_upstream()

    async def main():
        app = make_proxy(store_dir, upstream)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://proxy") as client:
            async def one(headers, name, delay):
                await asyncio.sleep(delay)
                return await client.post("/v1/chat/completions", headers=headers, json={
                    "model": MODEL, "messages": [{"role": "user", "content": name}]})

            await asyncio.gather(one(record_headers("run_a"), "A", 0), one(record_headers("run_a"), "B", 0.02))
            headers = replay_headers("run_b", "run_a")
            return await asyncio.gather(one(headers, "A", 0.02), one(headers, "B", 0))

    statuses = sorted(r.status_code for r in asyncio.run(main()))
    assert 409 in statuses
