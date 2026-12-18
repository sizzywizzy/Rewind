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

## Case study: a prompt regression in Lumen

Three briefs of Lumen's six-phase pipeline, recorded 2026-12-17 on Groq's free tier with Lumen's default models (`openai/gpt-oss-20b` and `openai/gpt-oss-120b`) as version `v1`. Then two commits to the copywriter prompt in a scratch repository:

1. "Ask the copywriter for a warmer tone" (harmless)
2. "Rename caption to text in the copy schema" (Lumen drops any post without a `caption`, so every social post disappears and nothing errors)

The suite's check: casting locked, a "fresh" verdict, and at least one scheduled social post. A run whose marketing phase fell back to Lumen's built-in sample output is inconclusive.

### Baseline

Two of three briefs pass. `nola-180k` fails on its own merits: the simulated audience scored it 50%, below the 60% needed for "fresh". It is left in the suite as a failing case, and cannot count as a regression. Its first recording was inconclusive (the connection to the provider dropped during the marketing phase), so it was recorded a second time; the second result stands.

All 61 calls in the baseline were answered by the model. None were rate-limited and no phase used sample output.

### Rerunning the suite after the change

`rewind eval --suite examples/lumen_case_study --tag v2 --base v1`

| | Baseline, all live | `rewind eval` after the change |
|---|---|---|
| Calls sent to the provider | 61 | 3 (95% served from the recording) |
| Tokens | 81,950 | 8,437 (90% fewer) |
| Time spent waiting on the model | 93.4 s | 8.5 s |
| Briefs passing | 2 of 3 | 0 of 3 |

The change touches one late call per brief, which is the favourable case: a change to an early prompt would rerun most of the pipeline.

Wall time was about 19 minutes for the first three-brief recording and 72 s for the rerun. Most of the 19 minutes is pacing to stay under the free tier's tokens-per-minute limit, so the ratio says little about other tiers. Calls and tokens are the portable numbers.

### Finding the commit

`rewind bisect --suite examples/lumen_case_study --good v1 --bad v2 --commits <v1 commit>..<v2 commit>`

```
2 of 3 cases regressed (v1 -> v2)
  atl-250k  first divergence: lane phase6, step 2 (system prompt)
  la-400k  first divergence: lane phase6, step 2 (system prompt)
culprit commit: ba7b160 "Rename caption to text in the copy schema"
live calls: 5 of 83 (94% served from cache)
```

Both regressed briefs fail at that commit and pass at the one before it, on real model output. The bisect took 93 s.

This is the second bisect run. In the first, `atl-250k` hit a rate limit at the harmless commit and fell back to sample output, so it was reported as `inconclusive at 4ddd14e; rerun to place it`, while `la-400k` already named the same commit.

### What the recordings showed about Lumen

- Under rate limits or dropped connections Lumen completes on sample output and reports success. Only the step list shows it.
- The same fallback can hide a regression, because the sample copy always has captions.

### Limits of this study

- Three briefs, one deliberately introduced regression and a two-commit range. Enough to show the workflow end to end, not to estimate savings in general.
- Groq's free tier has no dollar cost, so cost columns read $0.00.

### Correction to an earlier version

This section replaces a run from 2026-12-15 that reported 5 calls instead of 75. That write-up had two errors. It counted `atl-250k` as a baseline pass although its marketing phase had partly run on sample output, and it blamed that brief's failed first recording on the proxy not being up, when the recording shows the proxy failing to reach the provider. Its bisect also rested on a single brief, because two probes had passed on sample output.

## Not measured yet

| Metric | How |
|---|---|
| Cache rate across a longer sequence of prompt edits | More briefs and more than one change, on a tier without per-minute output caps |
| Overhead against a real provider | Same script with `--upstream` set to the provider, to confirm the 8 ms holds outside localhost |
