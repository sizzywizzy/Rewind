import codecs
import time
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse

from ..canonical import canonical_request, digest, dumps
from ..diff import diff_runs, render
from ..session import Divergence, Hit, apply_edit, route
from ..store import SQLiteStore, now_iso
from . import streaming
from .dialects import ANTHROPIC_MESSAGES, OPENAI_CHAT
from .upstream import cost_usd, forward_headers, make_client

UI_DIR = Path(__file__).parent.parent / "ui"
SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}


def create_app(store=".rewind", upstream=None, client=None, realtime=False, idle_seconds=30.0,
               anthropic_upstream=None):
    store = store if isinstance(store, SQLiteStore) else SQLiteStore(store)
    owns_client = client is None
    implicit = {}  # (mode, source) -> [run_id, last_used]
    upstreams = {OPENAI_CHAT.name: upstream, ANTHROPIC_MESSAGES.name: anthropic_upstream}

    @asynccontextmanager
    async def lifespan(app):
        if app.state.client is None:
            app.state.client = make_client()
        yield
        for run_id, _ in implicit.values():
            store.finish_run(run_id, "ok")
        if owns_client:
            await app.state.client.aclose()

    app = FastAPI(title="rewind", lifespan=lifespan)
    app.state.client = client
    app.state.store = store

    def get_client():
        if app.state.client is None:
            app.state.client = make_client()
        return app.state.client

    def run_for(headers):
        run_id = headers.get("x-rewind-run")
        mode = headers.get("x-rewind-mode")
        source = headers.get("x-rewind-source-run")
        if run_id:
            return store.get_run(run_id) or _create(run_id, mode or "record", source)
        pinned = store.kv_get("pinned_run")
        if pinned:
            run = store.get_run(pinned)
            if run:
                return run
        key = (mode or "record", source)
        now = time.monotonic()
        entry = implicit.get(key)
        if entry and now - entry[1] <= idle_seconds:
            entry[1] = now
            return store.get_run(entry[0])
        if entry:
            store.finish_run(entry[0], "ok")
        run = _create(None, key[0], source)
        implicit[key] = [run.id, now]
        return run

    def _create(run_id, mode, source):
        if mode not in ("record", "replay", "fork"):
            raise HTTPException(400, f"unknown X-Rewind-Mode {mode!r}")
        parent = None
        if mode != "record":
            if not source:
                raise HTTPException(400, f"{mode} mode needs X-Rewind-Source-Run")
            try:
                parent = store.resolve(source).id
            except KeyError as e:
                raise HTTPException(404, str(e))
        return store.create_run(id=run_id, mode=mode, parent_run_id=parent)

    def record(run, lane, body, request_hash, canon, response, t0, started, **extra):
        usage = extra.pop("usage", None) or {}
        pt, ot = usage.get("prompt_tokens"), usage.get("completion_tokens")
        latency_ms = (time.perf_counter() - t0) * 1000
        # Both bodies and the step row go in as one commit.
        with store.transaction():
            step = store.append_step(
                run.id, lane,
                kind="llm",
                name=body.get("model"),
                request_hash=store.put_blob(dumps(canon)),
                response_hash=store.put_json(response) if response is not None else None,
                started_at=started,
                latency_ms=latency_ms,
                prompt_tokens=pt,
                output_tokens=ot,
                cost_usd=cost_usd(body.get("model"), pt, ot, store.kv_get("prices")),
                **extra,
            )
        assert step.request_hash == request_hash
        return step

    def tag(run, lane, source):
        return {"X-Rewind-Run": run.id, "X-Rewind-Lane": lane, "X-Rewind-Source": source}

    def serve_recorded(dialect, rec, want_stream, realtime_, headers):
        if "chunks" in rec:
            if want_stream:
                return StreamingResponse(
                    streaming.emit(rec["chunks"], realtime_),
                    media_type="text/event-stream", headers={**SSE_HEADERS, **headers})
            text = "".join(t for _, t in rec["chunks"])
            return JSONResponse(dialect.assemble(streaming.parse_events(text)), headers=headers)
        if want_stream and rec["status"] == 200:
            chunks = [[0, c] for c in dialect.synthesize(rec["body"])]
            return StreamingResponse(
                streaming.emit(chunks), media_type="text/event-stream",
                headers={**SSE_HEADERS, **headers})
        return JSONResponse(rec["body"], status_code=rec["status"], headers=headers)

    async def passthrough(dialect, request, body):
        url = dialect.upstream_url(request.headers, upstreams[dialect.name])
        fwd = forward_headers(request.headers)
        if body.get("stream"):
            req = get_client().build_request("POST", url, json=body, headers=fwd)
            r = await get_client().send(req, stream=True)

            async def gen():
                try:
                    async for chunk in r.aiter_bytes():
                        yield chunk
                finally:
                    await r.aclose()

            return StreamingResponse(gen(), status_code=r.status_code,
                                     media_type=r.headers.get("content-type"))
        r = await get_client().post(url, json=body, headers=fwd)
        return JSONResponse(_payload(r), status_code=r.status_code)

    @app.post("/v1/chat/completions")
    async def chat(request: Request):
        return await handle(OPENAI_CHAT, request)

    @app.post("/v1/messages")
    async def messages(request: Request):
        return await handle(ANTHROPIC_MESSAGES, request)

    async def handle(dialect, request):
        body = await request.json()
        headers = request.headers
        if headers.get("x-rewind-mode") == "passthrough":
            return await passthrough(dialect, request, body)

        run = run_for(headers)
        lane = headers.get("x-rewind-lane", "main")
        scrubbers = store.kv_get("scrubbers") or []
        canon = canonical_request(body, scrubbers)
        request_hash = digest(dumps(canon))
        want_stream = bool(body.get("stream"))

        try:
            decision = route(store, run.id, lane, "llm", body.get("model"), canon, request_hash)
        except Divergence as d:
            return JSONResponse(
                {"error": {"type": "rewind_divergence", "message": d.report,
                           "run": d.run_id, "lane": d.lane, "step": d.seq}},
                status_code=409, headers=tag(run, lane, "diverged"))

        if isinstance(decision, Hit):
            rec = store.get_json(decision.step.response_hash)
            rt = realtime or bool(run.spec.get("realtime")) or headers.get("x-rewind-realtime") == "1"
            return serve_recorded(dialect, rec, want_stream, rt, tag(run, lane, "replayed"))

        if decision.edit:
            body = apply_edit(body, decision.edit, system_in_messages=dialect.system_in_messages)
            canon = canonical_request(body, scrubbers)
            request_hash = digest(dumps(canon))

        url = dialect.upstream_url(headers, upstreams[dialect.name])
        fwd = forward_headers(headers)
        started, t0 = now_iso(), time.perf_counter()
        out_headers = tag(run, lane, "live")

        if not want_stream:
            try:
                r = await get_client().post(url, json=body, headers=fwd)
            except httpx.HTTPError as e:
                record(run, lane, body, request_hash, canon, None, t0, started,
                       error=f"{type(e).__name__}: {e}")
                return JSONResponse({"error": {"type": "upstream_error", "message": str(e)}},
                                    status_code=502, headers=out_headers)
            payload = _payload(r)
            record(run, lane, body, request_hash, canon,
                   {"status": r.status_code, "body": payload}, t0, started,
                   usage=dialect.usage(payload) if isinstance(payload, dict) else None,
                   error=None if r.status_code < 400 else f"HTTP {r.status_code}")
            if "retry-after" in r.headers:
                out_headers["Retry-After"] = r.headers["retry-after"]
            return JSONResponse(payload, status_code=r.status_code, headers=out_headers)

        try:
            req = get_client().build_request("POST", url, json=body, headers=fwd)
            r = await get_client().send(req, stream=True)
        except httpx.HTTPError as e:
            record(run, lane, body, request_hash, canon, None, t0, started,
                   error=f"{type(e).__name__}: {e}")
            return JSONResponse({"error": {"type": "upstream_error", "message": str(e)}},
                                status_code=502, headers=out_headers)

        if r.status_code != 200 or "text/event-stream" not in r.headers.get("content-type", ""):
            await r.aread()
            await r.aclose()
            payload = _payload(r)
            record(run, lane, body, request_hash, canon,
                   {"status": r.status_code, "body": payload}, t0, started,
                   usage=dialect.usage(payload) if isinstance(payload, dict) else None,
                   error=None if r.status_code < 400 else f"HTTP {r.status_code}")
            return JSONResponse(payload, status_code=r.status_code, headers=out_headers)

        async def relay():
            chunks, ttft = [], None
            decoder = codecs.getincrementaldecoder("utf-8")("replace")
            try:
                async for raw in r.aiter_bytes():
                    elapsed = (time.perf_counter() - t0) * 1000
                    if ttft is None:
                        ttft = elapsed
                    yield raw
                    text = decoder.decode(raw)
                    if text:
                        chunks.append([round(elapsed, 2), text])
            finally:
                await r.aclose()
                text = "".join(t for _, t in chunks)
                record(run, lane, body, request_hash, canon, {"chunks": chunks}, t0, started,
                       ttft_ms=ttft,
                       usage=dialect.stream_usage(streaming.parse_events(text)),
                       error=None if dialect.is_complete(text) else "stream ended early")

        return StreamingResponse(relay(), media_type="text/event-stream",
                                 headers={**SSE_HEADERS, **out_headers})

    # read-only API for the web UI

    def _resolve(ref):
        try:
            return store.resolve(ref)
        except KeyError as e:
            raise HTTPException(404, str(e))

    @app.get("/api/runs")
    def api_runs(limit: int = 200):
        return [r.model_dump() for r in store.list_runs(limit=limit)]

    @app.get("/api/runs/{ref}")
    def api_run(ref: str):
        run = _resolve(ref)
        lanes = {l: [s.model_dump() for s in store.lane_steps(run.id, l)] for l in store.lanes(run.id)}
        return {"run": run.model_dump(), "lanes": lanes}

    @app.get("/api/blob/{sha}")
    def api_blob(sha: str):
        if not (len(sha) == 64 and all(c in "0123456789abcdef" for c in sha)):
            raise HTTPException(400, "bad hash")
        try:
            return store.get_json(sha)
        except FileNotFoundError:
            raise HTTPException(404, "no such blob")

    @app.get("/api/diff/{a}/{b}")
    def api_diff(a: str, b: str):
        return {"text": render(diff_runs(store, _resolve(a).id, _resolve(b).id))}

    @app.get("/")
    @app.get("/ui")
    def ui():
        return FileResponse(UI_DIR / "index.html")

    return app


def _payload(r):
    try:
        return r.json()
    except ValueError:
        return {"error": {"type": "upstream_error", "message": r.text[:2000]}}
