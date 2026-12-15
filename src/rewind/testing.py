"""Deterministic fake upstream for tests, examples and benchmarks.

Speaks OpenAI chat completions and the Anthropic Messages API.
"""
import hashlib
import json

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse


def fake_upstream(vary=False):
    """Replies are derived from the request hash. With vary=True every call answers differently."""
    app = FastAPI()
    app.state.calls = 0
    app.state.auth = None

    @app.post("/v1/chat/completions")
    async def chat(request: Request):
        body = await request.json()
        app.state.calls += 1
        app.state.auth = request.headers.get("authorization")
        messages = body.get("messages", [])
        last = messages[-1].get("content") if messages else ""
        if isinstance(last, str) and "FAIL" in last:
            return JSONResponse({"error": {"message": "boom", "type": "server_error"}}, status_code=500)

        key = hashlib.sha256(
            json.dumps([body.get("model"), messages], sort_keys=True).encode()
        ).hexdigest()[:12]
        text = f"reply {key}" + (f" #{app.state.calls}" if vary else "")
        usage = {"prompt_tokens": 10 * len(messages), "completion_tokens": 5}
        usage["total_tokens"] = usage["prompt_tokens"] + usage["completion_tokens"]
        head = {"id": f"chatcmpl-{key}", "created": 1700000000, "model": body.get("model")}

        if not body.get("stream"):
            return {
                **head, "object": "chat.completion",
                "choices": [{"index": 0, "finish_reason": "stop",
                             "message": {"role": "assistant", "content": text}}],
                "usage": usage,
            }

        def chunk(delta, finish=None, **extra):
            payload = {**head, "object": "chat.completion.chunk",
                       "choices": [{"index": 0, "delta": delta, "finish_reason": finish}], **extra}
            return f"data: {json.dumps(payload)}\n\n"

        async def gen():
            yield chunk({"role": "assistant", "content": ""})
            for word in text.split(" "):
                yield chunk({"content": word + " "})
            yield chunk({}, finish="stop", usage=usage)
            yield "data: [DONE]\n\n"

        return StreamingResponse(gen(), media_type="text/event-stream")

    @app.post("/v1/messages")
    async def messages(request: Request):
        body = await request.json()
        app.state.calls += 1
        app.state.auth = request.headers.get("x-api-key")
        turns = body.get("messages", [])
        last = turns[-1].get("content") if turns else ""
        if isinstance(last, str) and "FAIL" in last:
            return JSONResponse(
                {"type": "error", "error": {"type": "api_error", "message": "boom"}}, status_code=500)

        key = hashlib.sha256(
            json.dumps([body.get("model"), body.get("system"), turns], sort_keys=True).encode()
        ).hexdigest()[:12]
        text = f"reply {key}" + (f" #{app.state.calls}" if vary else "")
        usage = {"input_tokens": 10 * len(turns), "output_tokens": 5}
        message = {"id": f"msg_{key}", "type": "message", "role": "assistant",
                   "model": body.get("model"), "content": [{"type": "text", "text": text}],
                   "stop_reason": "end_turn", "stop_sequence": None, "usage": usage}
        if not body.get("stream"):
            return message

        def event(payload):
            return f"event: {payload['type']}\ndata: {json.dumps(payload)}\n\n"

        async def gen():
            yield event({"type": "message_start", "message": {
                **message, "content": [], "stop_reason": None, "usage": {**usage, "output_tokens": 0}}})
            yield event({"type": "content_block_start", "index": 0,
                         "content_block": {"type": "text", "text": ""}})
            for word in text.split(" "):
                yield event({"type": "content_block_delta", "index": 0,
                             "delta": {"type": "text_delta", "text": word + " "}})
            yield event({"type": "content_block_stop", "index": 0})
            yield event({"type": "message_delta",
                         "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                         "usage": {"output_tokens": 5}})
            yield event({"type": "message_stop"})

        return StreamingResponse(gen(), media_type="text/event-stream")

    return app


if __name__ == "__main__":
    import sys

    import uvicorn

    port = int(sys.argv[1]) if len(sys.argv) > 1 else 9999
    uvicorn.run(fake_upstream(), host="127.0.0.1", port=port, log_level="warning")
