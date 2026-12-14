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

Fake upstream and proxy each run under uvicorn on localhost, in the same process as the client. 1,000 sequential requests per row after a 50-request warm-up, one keep-alive connection. The request carries a ~1 KB system prompt and a different user message every time, so each recorded call stores new bodies.

Median of three runs, alternated with the previous version (commit `ceb7db0`) on the same workload:

| Path | p50 before (ms) | p50 now (ms) | p99 now (ms) |
|---|---|---|---|
| Direct to upstream | 4.22 | 4.57 | 6.50 |
| Through proxy, recording | 20.83 | 12.92 | 20.59 |
| Through proxy, replaying | 10.06 | 6.08 | 10.09 |
| **Recording overhead** | **16.1** | **8.3** | |
| **Replay, over a direct call** | **4.6 to 8.3** | **0.7 to 1.5** | |

The three runs gave 14.8, 16.7 and 16.1 ms of recording overhead before, and 8.3, 9.5 and 7.5 ms now.

### What changed

Profiling one recorded request showed 12 of its 13.5 ms going to the file system: each step created two small blob files (open, write, rename, and a directory on first use), and on this machine every new file is scanned by antivirus. SQLite accounted for under 1 ms.

Bodies now live in a `blobs` table in the same database and are committed in one transaction with the step row. In the profiler the write went from 13.5 ms to 2.1 ms per step. It also means a step and its bodies are stored atomically, and blob paths no longer run into the Windows 260-character path limit.

What is left is the extra HTTP hop. Time to first token, which involves no write at all, has the same overhead as a full recorded call, so the remaining cost is the proxy's own request to the upstream rather than storage.

### Correction to earlier numbers

An earlier version of this file reported 6.1 ms of recording overhead. That benchmark sent the identical request every time, so after the first call both bodies were deduplicated and nothing was written. It measured the cheapest case, not a real run. The "before" column above is the old code on the corrected workload.

## Time to first token

Same script, `stream: true`, time until the first chunk reaches the client. Median of the same three runs.

| Path | p50 before (ms) | p50 now (ms) |
|---|---|---|
| Direct | 4.68 | 4.98 |
| Through proxy, recording | 12.10 | 12.92 |
| **TTFT overhead** | **7.4** | **7.9** |

Unchanged, as expected: chunks are forwarded as they arrive and the step is written after the stream ends, so this is the extra hop plus request hashing and routing.

## Storage

`python bench/storage.py`

40 cases, each a 12-step chain where every request contains the full conversation so far and a shared ~2.2 KB system prompt. The suite is recorded twice with identical requests, as a rerun with no prompt change would be: 960 steps.

| | Bytes per step |
|---|---|
| Raw canonical JSON, no dedup | 3,185 |
| zstd, no dedup | 440 |
| zstd + dedup, first recording | 440 |
| zstd + dedup, both recordings | 220 |
| Whole database file (bodies, step rows, indexes) | 789 |

- Compression gives about 7x. Dedup gave nothing on the first recording, because every request in a growing conversation is a distinct blob.
- Dedup pays off across reruns: the second recording added no blob bytes at all.
- Everything is one SQLite file: about 0.8 KB per recorded step across both recordings.
- Replays and the replayed part of a fork store no step rows and no blobs.

## Replay cost

Same script: recording and then replaying all 480 steps of one suite, in-process (no sockets).

| | Before | Now |
|---|---|---|
| Record, first pass | 6.7 s (13.9 ms per step) | 2.9 s (6.1 ms per step) |
| Replay | 7.8 s (16.3 ms per step) | 1.4 s (2.9 ms per step) |

Replay made 0 upstream calls. Before, most of replay time went to opening blob files; reading the bodies from SQLite removed that.

This is not a replay speedup figure. Against a real model a step takes hundreds of milliseconds to seconds, so the speedup is roughly model latency divided by a few milliseconds. The Lumen pilot below is one real data point.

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
| Overhead against a real provider | Same script with `--upstream` set to the provider, to confirm the 8 ms holds outside localhost |

The only cache figure so far is from the toy suite in `tests/test_evals.py`: changing the critic prompt reran 6 of 12 steps (50% served from the recording). It shows the mechanism works, not what a real pipeline would save.
