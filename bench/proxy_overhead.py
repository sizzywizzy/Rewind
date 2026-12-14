"""Added latency of the proxy against the fake upstream, over real sockets.

    python bench/proxy_overhead.py [requests]
"""
import socket
import statistics
import sys
import tempfile
import threading
import time

import httpx
import uvicorn

from rewind.proxy import create_app
from rewind.testing import fake_upstream

BODY = {"model": "gpt-4o-mini", "messages": [
    {"role": "system", "content": "You are a strict critic. " * 40},
    {"role": "user", "content": "Review this draft."}]}


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def serve(app):
    port = free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    threading.Thread(target=server.run, daemon=True).start()
    while not server.started:
        time.sleep(0.01)
    return f"http://127.0.0.1:{port}/v1"


def measure(client, url, n, headers=None, stream=False):
    times = []
    for i in range(n):
        # A different request every time, as in a real run, so each one stores new bodies.
        body = {"model": BODY["model"], "stream": stream,
                "messages": BODY["messages"] + [{"role": "user", "content": f"Draft number {i}."}]}
        t0 = time.perf_counter()
        if stream:
            with client.stream("POST", url + "/chat/completions", json=body, headers=headers) as r:
                chunks = r.iter_bytes()
                next(chunks)
                times.append((time.perf_counter() - t0) * 1000)
                for _ in chunks:
                    pass
        else:
            client.post(url + "/chat/completions", json=body, headers=headers).raise_for_status()
            times.append((time.perf_counter() - t0) * 1000)
    times.sort()
    return statistics.median(times), times[int(len(times) * 0.99) - 1]


def main(n=1000):
    upstream = serve(fake_upstream())
    store = tempfile.mkdtemp(prefix="rewind-bench-")
    proxy = serve(create_app(store, upstream=upstream))
    client = httpx.Client(timeout=30)
    for url in (upstream, proxy):
        measure(client, url, 50)

    rows = [
        ("direct", measure(client, upstream, n)),
        ("record", measure(client, proxy, n, {"X-Rewind-Run": "bench_rec"})),
        ("replay", measure(client, proxy, n, {"X-Rewind-Run": "bench_rep", "X-Rewind-Mode": "replay",
                                              "X-Rewind-Source-Run": "bench_rec"})),
        ("direct ttft", measure(client, upstream, n, stream=True)),
        ("record ttft", measure(client, proxy, n, {"X-Rewind-Run": "bench_srec"}, stream=True)),
    ]
    print(f"{n} sequential requests, ms")
    print(f"{'':14}{'p50':>8}{'p99':>8}")
    for name, (p50, p99) in rows:
        print(f"{name:14}{p50:8.2f}{p99:8.2f}")
    print(f"record overhead p50: {rows[1][1][0] - rows[0][1][0]:.2f} ms")
    print(f"ttft overhead p50:   {rows[4][1][0] - rows[3][1][0]:.2f} ms")


if __name__ == "__main__":
    main(int(sys.argv[1]) if len(sys.argv) > 1 else 1000)
