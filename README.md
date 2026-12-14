# Rewind

**Record, replay, fork, diff and bisect LLM agent runs.**

Rewind sits between your agent and its LLM and tool calls. Every run is recorded step by step, so you can:

- **Replay** a past run exactly, with zero API cost and zero flakiness
- **Fork** from step *k* with an edited prompt or tool result and continue live from there
- **Diff** two runs and see the exact step where they diverged
- **Bisect** a prompt change that made your evals worse, and find which cases broke and where

```bash
pip install -e .
rewind proxy --port 8787 --upstream https://api.openai.com/v1
python my_agent.py                                   # agent points at http://localhost:8787/v1
rewind runs                                          # list recorded runs
rewind replay run_7f3a -- python my_agent.py         # strict replay, no upstream calls
rewind replay run_7f3a --until 14 -- python my_agent.py
rewind fork run_7f3a --at 9 --edit prompt.txt -- python my_agent.py
rewind diff run_7f3a run_91bc                        # where did these two runs diverge?
rewind eval --suite evals/ --tag v2 --base v1
rewind bisect --suite evals/ --good v1 --bad v2 --commits a1b2c3d..HEAD
```

Rewind is to agent runs what `git` and `rr` are to code.

## Contents

1. [Why](#why)
2. [Quick start](#quick-start)
3. [Concepts](#concepts)
4. [Architecture](#architecture)
5. [Data model](#data-model)
6. [Determinism](#determinism)
7. [CLI](#cli)
8. [SDK](#sdk)
9. [Evals and bisect](#evals-and-bisect)
10. [Web UI](#web-ui)
11. [Testing](#testing)
12. [Benchmarks](#benchmarks)
13. [Limitations](#limitations)
14. [Non-goals](#non-goals)

## Why

| Pain | Today | With Rewind |
|---|---|---|
| Non-reproducible failures | Step 14 fails; rerun and it passes. | Replay the exact failing run, offline, as often as needed. |
| Expensive iteration | Change one prompt, rerun 40 eval cases x 12 steps live. | Unchanged steps come from the recording; only changed steps hit the API. |
| Silent regressions | A fix for case A breaks cases F, K and R. | `rewind bisect` reports which cases flipped and the first divergent step in each. |
| "What did the model actually see?" | Print-debugging across four agents. | Every request, response, tool call and timing is stored and browsable. |

## Quick start

No API key needed: the package ships a deterministic fake upstream.

```bash
python -m rewind.testing 9999                                    # fake OpenAI-compatible server
rewind proxy --port 8787 --upstream http://127.0.0.1:9999/v1     # in a second terminal
python examples/minimal_agent.py                                 # in a third: records a run
rewind runs
rewind replay <run> -- python examples/minimal_agent.py          # 6 steps replayed, 0 live
```

Fork it with a different critic prompt and compare:

```bash
echo "You are a constructive critic." > prompt.txt
rewind fork <run> --at 0 --lane critic --edit prompt.txt -- python examples/minimal_agent.py
rewind diff <run> <fork>
```

```
lane critic: first divergence at step 0
  step 0  llm gpt-4o-mini
    messages[0] (system): 1 line changed
    - You are a strict critic. Reject drafts that are vague.
    + You are a constructive critic.
lane persona-analyst: identical (2 steps)
lane persona-skeptic: identical (2 steps)
summary: 4/6 steps identical | tokens +0 | cost +$0.000 | latency +0.0s
```

For a real provider, set `--upstream` to its OpenAI-compatible base URL (Gemini works through Google's OpenAI-compatible endpoint). The agent sends its own `Authorization` header; Rewind forwards it and never writes it to disk.

## Concepts

| Term | Meaning |
|---|---|
| **Run** | One end-to-end execution of an agent pipeline: an id (`run_7f3a91bc`), tags, git sha, and ordered steps. |
| **Step** | One interaction with the outside world: an LLM call or a tool call, with request, response, timing, tokens and cost. |
| **Lane** | An ordered sequence of steps within a run. Parallel agents get one lane each. |
| **Blob** | A request or response body, stored once under its SHA-256. |
| **Mode** | How a call is treated: `record`, `replay`, `fork` or `passthrough`. |
| **Divergence** | During replay, the agent sends a request that doesn't match the recorded one at that position. |

## Architecture

```
                ┌──────────────────────────────────────────────┐
                │                 Your agent                   │
                │   LLM calls ──────┐       tool calls ───┐    │
                └───────────────────┼─────────────────────┼────┘
                   OpenAI-compatible HTTP          @rewind.tool
                ┌───────────────────▼─────────────────────▼────┐
                │  canonicalize + hash ─▶ mode router ─▶ cursor│
                │                  live ┌────┴────┐ recorded   │
                │                       ▼         ▼            │
                │              upstream (httpx)  trace store   │
                │                                SQLite + blobs│
                └──────────────────────────────────────────────┘
                 CLI and web UI read the same trace store.
```

Two integration points:

1. **HTTP proxy** for LLM calls. Set `base_url` to Rewind; no code changes, any language.
2. **Python SDK** for tool calls. Tools are arbitrary functions the proxy can't see, so a decorator records them.

Both go through the same routing function ([src/rewind/session.py](src/rewind/session.py)) and write to the same store, so LLM and tool steps interleave correctly within a lane.

## Data model

SQLite (WAL) for metadata, a directory of content-addressed, zstd-compressed blobs for bodies. Full schema: [src/rewind/store/schema.sql](src/rewind/store/schema.sql).

- `runs`: id, parent, fork point, status (`running | ok | error | diverged`), mode, git sha, tags, output.
- `steps`: `(run_id, lane, seq)` primary key, kind, name, request and response hashes, latency, TTFT, tokens, cost, source.
- `cursors`: per `(run, lane)`, how many parent steps a replay or fork has consumed.

Blobs live at `.rewind/blobs/ab/cdef...`. The request blob is the canonical request, so its hash is also the replay key.

**Forks don't copy steps.** A fork stores only the steps it executed live. Reading a fork takes the parent's steps below the lane's cursor and the fork's own steps above it, recursively for forks of forks. A fork point is tracked per lane, because parallel lanes diverge independently.

## Determinism

Replay is only useful if "same request" is defined correctly.

### Canonicalization

Before hashing ([src/rewind/canonical.py](src/rewind/canonical.py)):

- JSON with sorted keys, no insignificant whitespace, integral floats normalized (`1.0` equals `1`).
- Dropped, because they don't affect the output: `user`, `stream`, `stream_options`, `metadata`, `request_id`.
- Everything else is kept, including fields Rewind doesn't know about. An unknown field is assumed to matter.
- `required` lists in tool schemas are sorted, so dict ordering in Python doesn't look like a prompt change.
- Optional scrubbers for values that legitimately change every run:

```python
rewind.scrub(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}", "<TIMESTAMP>")
```

### Matching: position and hash

- **Position only** silently returns wrong answers when control flow changed.
- **Hash only** breaks when the same request legitimately appears twice with different responses (retries, sampling).

Rewind uses both. Each lane has a cursor; a call at position `n` must hash equal to recorded step `n`:

```
match      -> serve the recorded response, advance the cursor
mismatch   -> strict replay: mark the run diverged, return a diff of expected vs actual
              fork: this lane goes live from here on
```

In strict replay the proxy answers a divergent call with HTTP 409 and the diff; the SDK raises `rewind.Divergence`.

### Tools and side effects

```python
@rewind.tool                      # recorded; in replay, returns the recorded result
def search_filings(query: str) -> list[dict]: ...

@rewind.tool(side_effect=True)    # never executed during strict replay
def send_email(to: str, body: str) -> str: ...
```

During replay the function body does not run; the recorded return value or exception comes back. Arguments are bound to parameter names first, so `f("x", 2)` and `f(limit=2, query="x")` hash the same. Return values must be JSON-serializable, or pass `dump=` and `load=`.

In a fork, tools before the fork point are replayed and tools after it run for real. That includes side-effect tools, since "continue live" means live.

### Concurrency

Parallel agents change the global call order between runs, so ordering is only enforced within a lane:

```python
with rewind.lane("critic"):
    critic.run(draft)
```

The proxy reads `X-Rewind-Lane`; the SDK uses a `ContextVar`, which follows asyncio tasks. With threads, submit work through `contextvars.copy_context().run` (see [examples/minimal_agent.py](examples/minimal_agent.py)). Name dynamic lanes deterministically (`persona-017`), never by thread id.

### Streaming

On record, each SSE chunk is forwarded as it arrives and stored with its offset. On replay, chunks are re-emitted byte for byte, instantly by default or with recorded pacing (`--realtime`). A recording made with `stream: true` can serve a non-streaming client and vice versa, because `stream` is not part of the hash.

### Other non-determinism

`rewind.now()`, `rewind.random()` and `rewind.uuid()` are recorded on first run and replayed after. Anything else your agent reads from the outside world needs to go through `@rewind.tool`.

## CLI

| Command | What it does |
|---|---|
| `rewind proxy [--port --upstream --realtime]` | Start the recording proxy and web UI. |
| `rewind runs [--tag k=v --status S -n N]` | List runs. |
| `rewind show RUN [--step N --lane L]` | Steps of a run, or one step's request and response. |
| `rewind replay RUN [--until N] -- CMD` | Strict replay. With `--until`, go live after step N. |
| `rewind fork RUN --at K [--lane L] (--edit FILE [--message I] \| --tool-result FILE) -- CMD` | Replay up to K, apply the edit, continue live. |
| `rewind diff A B` | Per-lane alignment and first divergence. |
| `rewind eval --suite S --tag T [--base B --case ID --json]` | Run an eval suite against recordings. |
| `rewind bisect --suite S --good A --bad B [--commits X..Y]` | Find regressed cases and the culprit commit. |
| `rewind gc` / `rewind price MODEL IN OUT` / `rewind unpin` | Housekeeping. |

`replay` and `fork` take the agent command after `--`. Rewind creates the new run, launches the command with that run attached, and prints what was replayed and what went live. Run ids can be shortened to any unique prefix. The store defaults to `.rewind`, or `$REWIND_STORE`.

### Proxy headers

All optional.

| Header | Purpose |
|---|---|
| `X-Rewind-Run` | Run id. Created if it doesn't exist. Without it, calls join the run set up by `replay`/`fork`, or an implicit run that rolls over after 30 s idle. |
| `X-Rewind-Mode` | `record` (default), `replay`, `fork`, `passthrough` |
| `X-Rewind-Lane` | Lane name (default `main`) |
| `X-Rewind-Source-Run` | Run to replay or fork from |
| `X-Rewind-Upstream` | Upstream base URL for this call |
| `X-Rewind-Realtime` | `1` to replay a stream with recorded timing |

Responses carry `X-Rewind-Source: live | replayed | diverged`.

## SDK

```python
import rewind

rewind.init(store=".rewind", proxy="http://localhost:8787")
client = rewind.client()                    # OpenAI client that tags calls with run and lane

with rewind.run(tags={"case": "c17", "prompt_version": "v2"}) as run:
    result = pipeline.execute(brief)        # LLM and @rewind.tool calls land in this run
    run.set_output(result)
```

`rewind.http_client()` gives the same thing as a plain `httpx.Client`, and `rewind.headers()` returns the headers for any other HTTP library. `rewind.run()` with no arguments joins the run created by `rewind replay` or `rewind fork`, so the same agent script works for recording and replaying.

## Evals and bisect

A suite is a Python file (or a directory with `suite.py`):

```python
CASES = [{"id": "c01", "brief": "...", "expected_approved": True}, ...]

def run_case(case):
    return pipeline.execute(case["brief"])

def score(case, output) -> bool:
    return output["approved"] == case["expected_approved"]
```

`rewind eval --tag v2 --base v1` runs each case as a fork of its latest `v1` recording. Each lane is served from the recording until its first changed request and is live after that.

`rewind bisect --good v1 --bad v2` reports the cases that flipped from pass to fail and where each diverged. With `--commits GOOD..BAD` it binary-searches the commits, running only the flipped cases at each probe in a temporary git worktree:

Output from the toy suite in `tests/test_evals.py` (its "model" is a local function, hence the zero cost):

```
3 of 6 cases regressed (v1 -> v2)
  c1  first divergence: lane critic, step 0 (tool args: critic)
  c3  first divergence: lane critic, step 0 (tool args: critic)
  c5  first divergence: lane critic, step 0 (tool args: critic)
culprit commit: 8467fdf "soften critic tone"
live calls: 12 of 30 (60% served from cache) | cost $0.00 vs $0.00 full rerun
```

## Web UI

`rewind proxy` serves a small UI at `/`: run list with filter, a timeline with lanes as rows and steps as bars (width is latency; colour is live, replayed or error), step detail, and a text diff against another run.

## Testing

```bash
pip install -e ".[dev]"
pytest
```

- **Fake upstream** ([src/rewind/testing.py](src/rewind/testing.py)) derives replies from the request hash and counts calls. Replay tests assert the exact number of upstream calls.
- **Golden tests** for canonicalization: pairs that must hash equal and pairs that must not.
- **Property tests** (hypothesis): canonicalization is idempotent, key order never changes the hash, any change to `messages` does.
- **Concurrency**: 5 lanes with random jitter, recorded once, replayed 100 times.
- **Side effects**: a `side_effect=True` tool runs once across 20 replays and a diverging replay.
- **Secret leak**: after a run, every file in the store, including decompressed blobs, is searched for the API key.
- **Crash**: an abandoned run stays readable and `rewind gc` marks it failed.
- **Bisect**: end to end in a temporary git repo with a deliberately introduced regression.

## Benchmarks

See [BENCHMARKS.md](BENCHMARKS.md). Short version: recording adds about 6 ms per call at p50 on a laptop, replaying a step costs about 4 ms, and a recorded step takes roughly 0.4 to 0.8 KB on disk.

## Limitations

- Only `POST /v1/chat/completions` is proxied. `/v1/responses` and Anthropic `/v1/messages` are not implemented.
- Fork reuse is prefix-based per lane: once a lane goes live, later steps in it are live even if a request happens to match the recording.
- Dedup is per whole blob. A system prompt shared by many different requests is compressed, not deduplicated.
- The store is a local SQLite file, meant for one developer. Recording writes synchronously on the request path.
- Blob paths are about 80 characters. On Windows, keep the store out of very deep directories or enable long paths.
- No LangGraph adapter, OpenTelemetry export or pytest fixture plugin yet.

## Non-goals

- Not a hosted observability platform. Rewind is local-first and focused on deterministic replay and regression finding.
- Not a prompt-management tool.
- Does not make LLMs deterministic. It makes your debugging deterministic by replaying what they already said.

## License

MIT
