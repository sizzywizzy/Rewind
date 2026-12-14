# Benchmarks

Measured 2026-12-15 on one laptop. Everything here runs against the fake upstream, which answers in a few milliseconds, so the numbers isolate Rewind's own cost from network and model latency.

## Setup

| | |
|---|---|
| CPU | Intel Core i7-13700H (20 logical cores) |
| RAM | 14 GB |
| OS | Windows 11 (build 26300), real-time antivirus scanning on |
| Python | 3.12.10 |
| Libraries | fastapi 0.115.12, uvicorn 0.34.2, httpx 0.28.1, zstandard 0.26.0, SQLite 3.49.1 |
| Model | none; `rewind.testing.fake_upstream` |

Single runs, not averaged. p99 figures moved by a factor of several between runs on this machine; treat them as indicative.

## Proxy overhead

`python bench/proxy_overhead.py 1000`

Fake upstream and proxy each run under uvicorn on localhost, in the same process as the client. 1,000 sequential requests per row after a 50-request warm-up, one keep-alive connection. The request carries a ~1 KB system prompt.

| Path | p50 (ms) | p99 (ms) |
|---|---|---|
| Direct to upstream | 3.10 | 4.92 |
| Through proxy, recording | 9.18 | 15.52 |
| Through proxy, replaying | 4.17 | 6.63 |

**Recording adds 6.1 ms at p50.** Replaying a step costs 4.2 ms in total and makes no upstream call.

An earlier 500-request run of the same script gave 8.4 ms of recording overhead at p50 and a p99 of 89 ms, so expect 6 to 9 ms and a long tail.

Where the recording cost comes from: one extra HTTP hop, canonicalizing and hashing the request, two blob writes (compress, write, rename) and one SQLite insert, all done synchronously before the response is returned.

## Time to first token

Same script, `stream: true`, time until the first chunk reaches the client.

| Path | p50 (ms) | p99 (ms) |
|---|---|---|
| Direct | 3.53 | 5.68 |
| Through proxy, recording | 8.80 | 12.38 |

**TTFT overhead is 5.3 ms at p50.** Chunks are forwarded as they arrive; the blob and step are written after the stream ends, so this is the extra hop plus request hashing and routing.

## Storage

`python bench/storage.py`

40 cases, each a 12-step chain where every request contains the full conversation so far and a shared ~2.2 KB system prompt. The suite is recorded twice with identical requests, as a rerun with no prompt change would be: 960 steps.

| | Bytes per step |
|---|---|
| Raw canonical JSON, no dedup | 3,185 |
| zstd, no dedup | 440 |
| zstd + dedup, first recording | 440 |
| zstd + dedup, both recordings | 220 |
| SQLite metadata | 384 |

- Compression gives about 7x. Dedup gave nothing on the first recording, because every request in a growing conversation is a distinct blob.
- Dedup pays off across reruns: the second recording added no blob bytes at all.
- A recorded step costs about 0.8 KB on disk the first time (blobs plus metadata) and about 0.4 KB when its bodies already exist.
- Replays and the replayed part of a fork store no step rows and no blobs.

## Replay cost

Same script: replaying all 480 steps of one recording, in-process (no sockets).

| | Wall time | Per step |
|---|---|---|
| Record, first pass | 5.2 s | 10.8 ms |
| Replay | 4.6 s and 11.2 s (two runs) | 9.7 to 23 ms |

Replay made 0 upstream calls. Profiling showed about 60% of replay time in opening blob files (6 ms per open), which is antivirus scanning of recently written files rather than Rewind's own work; the socket benchmark above, replaying one step repeatedly, saw 4 ms.

This is not a replay speedup figure. Against a real model a step takes hundreds of milliseconds to seconds, so the speedup is roughly model latency divided by 4 to 20 ms. The Lumen pilot below is one real data point.

## Determinism

`pytest tests/test_concurrency.py`

5 parallel lanes x 4 steps, random 0 to 3 ms jitter before each call, lane start order shuffled per run, upstream configured to answer differently on every call.

| | |
|---|---|
| Replays attempted | 100 |
| Replays identical to the recording | 100 |
| Upstream calls during replay | 0 |

The companion test sends the same parallel calls through a single lane and gets a divergence, which is the failure lanes exist to prevent.

## Pilot on a real pipeline (Lumen)

One brief of [Lumen](https://github.com/sizzywizzy/Lumen), a six-phase multi-agent film production pipeline, run through the proxy against Groq's free tier (`openai/gpt-oss-20b` and `openai/gpt-oss-120b`). Lumen's code was not changed; [examples/lumen_case_study/adapter.py](examples/lumen_case_study/adapter.py) wraps its one HTTP function and its thread fan-out.

| | |
|---|---|
| Recorded steps | 24 across 10 lanes (4 phase lanes, 6 fan-out lanes) |
| Answered by the model | 16 |
| Rejected by the provider (HTTP 429) | 8, recorded and replayed like any other step |
| Tokens | 19,952 |
| Wall time, live | 38.6 s |
| Wall time, strict replay | 10.3 s |
| Model calls during replay | 0 |
| Final pipeline output, replay vs live | identical |

The replay time includes Python start-up and Lumen's own back-off sleeps after the recorded 429s, so it understates the speedup of the model calls themselves.

The recording also showed something about Lumen: the free tier's 8,000 tokens-per-minute limit rejected every call in the marketing phase, and Lumen completed that phase on its built-in sample output. The run reported success; the step list is what made the fallback visible.

This is a single brief, so it shows that record and replay hold up on a real threaded pipeline, not what an eval suite would save. A five-brief baseline was attempted and discarded: the provider's daily quota ran out and four of the five briefs ran mostly on sample output.

## Not measured yet

These need a multi-brief suite on a real model with enough quota. The suite in `examples/lumen_case_study/` is ready to run.

| Metric | How |
|---|---|
| Eval iteration cost | Dollars and wall time for a full live rerun vs `rewind eval` after a one-prompt change |
| % of steps served from cache | Across a realistic sequence of prompt edits |
| Overhead against a real provider | Same script with `--upstream` set to the provider, to confirm the 6 ms holds outside localhost |

The only cache figure so far is from the toy suite in `tests/test_evals.py`: changing the critic prompt reran 6 of 12 steps (50% served from the recording). It shows the mechanism works, not what a real pipeline would save.
