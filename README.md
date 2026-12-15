# Rewind

[![CI](https://github.com/sizzywizzy/Rewind/actions/workflows/ci.yml/badge.svg)](https://github.com/sizzywizzy/Rewind/actions/workflows/ci.yml)

**Record, replay, fork, diff and bisect LLM agent runs.**

Rewind sits between your agent and its LLM and tool calls and records every step. Then you can:

- **Replay** a past run exactly, with no API calls and no flakiness
- **Fork** from any step with an edited prompt or tool result and continue live
- **Diff** two runs and see the step where they diverged
- **Bisect** a prompt change that broke your evals, down to the case, step and commit

![demo](https://raw.githubusercontent.com/sizzywizzy/Rewind/main/docs/demo.gif)

## Quick start

Runs offline against the bundled fake model. Three terminals:

```bash
pip install -e .
python -m rewind.testing 9999                                  # fake OpenAI-compatible server
rewind proxy --port 8787 --upstream http://127.0.0.1:9999/v1   # recording proxy + web UI
python examples/minimal_agent.py                               # records a run
```

```bash
rewind runs
rewind replay <run> -- python examples/minimal_agent.py
echo "You are a constructive critic." > prompt.txt
rewind fork <run> --at 0 --lane critic --edit prompt.txt -- python examples/minimal_agent.py
rewind diff <run> <fork>
```

For a real provider, point `--upstream` at its OpenAI-compatible base URL. The proxy also speaks the Anthropic Messages API at `/v1/messages` (`--anthropic-upstream`, default `https://api.anthropic.com/v1`). Your `Authorization` or `x-api-key` header is forwarded and never written to disk.

## How it works

Two integration points share one trace store (SQLite plus zstd-compressed, content-addressed blobs):

- **HTTP proxy** for LLM calls. Set your client's `base_url` to Rewind; no code changes. With the OpenAI SDK, `rewind.client()` does that and tags each call with the current run and lane.
- **Python SDK** for tool calls, which a proxy can't see.

```python
import rewind

@rewind.tool                      # recorded; on replay returns the recorded result
def search_filings(query: str) -> list[dict]: ...

@rewind.tool(side_effect=True)    # never executed during strict replay
def send_email(to: str, body: str) -> str: ...

with rewind.run(tags={"case": "c17"}) as run:
    with rewind.lane("critic"):   # one lane per parallel agent
        result = pipeline.execute(brief)
    run.set_output(result)
```

The design decisions that make replay trustworthy:

- **Canonical hashing.** Requests are hashed after sorting keys, normalizing numbers and dropping fields that don't affect output (`user`, `stream`, `metadata`). Unknown fields are kept. `rewind.scrub(pattern, repl)` handles timestamps and ids inside prompts.
- **Position and hash.** A call at position *n* in a lane must hash equal to recorded step *n*. Position alone hides control-flow changes; hash alone breaks on repeated requests with different answers.
- **Divergence is loud.** In strict replay a mismatch returns HTTP 409 (or raises `rewind.Divergence`) with a message-level diff. In a fork, that lane goes live from there.
- **Lanes.** Parallel agents reorder calls between runs, so order is enforced per lane, not globally.
- **Forks copy nothing.** A fork stores only its live steps and reads the rest from its parent.
- **Streaming.** SSE chunks are forwarded as they arrive and replayed byte for byte, optionally with recorded timing.

## CLI

| Command | What it does |
|---|---|
| `rewind proxy --upstream URL` | Recording proxy and web UI at `/` |
| `rewind runs` / `rewind show RUN` | List runs; inspect steps, requests and responses |
| `rewind replay RUN [--until N] -- CMD` | Strict replay; with `--until`, go live after step N |
| `rewind fork RUN --at K --edit FILE -- CMD` | Replay to step K, swap the prompt (or `--tool-result`), continue live |
| `rewind diff A B` | First divergence per lane, with token, cost and latency deltas |
| `rewind eval --suite S --tag v2 --base v1` | Run evals, reusing every step whose request didn't change |
| `rewind bisect --suite S --good v1 --bad v2 [--commits A..B]` | Cases that flipped, where they diverged, and the culprit commit |

Without the SDK, control the proxy per request with `X-Rewind-Run`, `X-Rewind-Mode`, `X-Rewind-Lane` and `X-Rewind-Source-Run`.

## Evals and bisect

A suite is a Python file with `CASES`, `run_case(case)` and `score(case, output)`; `score` may return `None` for a run it cannot judge, which counts as neither pass nor fail. `rewind eval` forks each case from its last recording, so only steps after the first changed request cost anything. `rewind bisect` then finds what broke:

```
3 of 6 cases regressed (v1 -> v2)
  c1  first divergence: lane critic, step 0 (tool args: critic)
  c3  first divergence: lane critic, step 0 (tool args: critic)
  c5  first divergence: lane critic, step 0 (tool args: critic)
culprit commit: 8467fdf "soften critic tone"
```

## pytest plugin

Installing Rewind adds a `rewind_run` fixture. The first run of a test records its LLM and tool calls; later runs replay them strictly, so the test is fast, free and fails with a divergence report when the agent's requests change.

```python
def test_agent(rewind_run):
    assert my_agent("brief") == "expected"
```

`pytest --rewind=record` records again, `--rewind=replay` refuses to record (for CI), `--rewind=off` runs live.

## Tests and benchmarks

```bash
pip install -e ".[dev]" && pytest
```

93 tests, including: replay makes exactly 0 upstream calls, side-effect tools never re-run, parallel lanes replay 100 out of 100 times under random scheduling, and the API key never appears anywhere in the store.

Recording adds about 8 ms per call at p50 on a laptop, nearly all of it the extra HTTP hop; a replayed step costs about 1 ms more than a direct call. Details and methodology in [BENCHMARKS.md](BENCHMARKS.md); how the overhead was halved is written up in [docs/overhead.md](docs/overhead.md).

Case study on [Lumen](https://github.com/sizzywizzy/Lumen), a multi-agent film production system: after a one-line prompt change, `rewind eval` reran a 3-brief suite with 5 provider calls instead of 75 (89% fewer tokens), caught the regression, and `rewind bisect` named the commit. Details and caveats are in [BENCHMARKS.md](BENCHMARKS.md); the adapter that wires Lumen in without changing its code is in [examples/lumen_case_study](examples/lumen_case_study).

## Limitations

- Two endpoints are proxied: `POST /v1/chat/completions` and `POST /v1/messages`. OpenAI's `/v1/responses` is not.
- Once a lane goes live in a fork, the rest of that lane is live.
- Local, single-developer store. This is not a hosted observability platform.
- Rewind doesn't make LLMs deterministic; it replays what they already said.

## License

MIT
