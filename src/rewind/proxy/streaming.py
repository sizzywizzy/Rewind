import asyncio
import json


def parse_events(text):
    """SSE text -> list of decoded `data:` payloads (the [DONE] marker is dropped)."""
    events = []
    for line in text.splitlines():
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if not data or data == "[DONE]":
            continue
        try:
            events.append(json.loads(data))
        except ValueError:
            pass
    return events


def is_complete(text):
    return "[DONE]" in text


def usage_of(events):
    for ev in reversed(events):
        if isinstance(ev, dict) and ev.get("usage"):
            return ev["usage"]
    return None


def assemble(events):
    """Fold recorded chat.completion.chunk events into one chat.completion."""
    base = events[0] if events else {}
    choices = {}
    for ev in events:
        for ch in ev.get("choices") or []:
            cur = choices.setdefault(
                ch.get("index", 0),
                {"index": ch.get("index", 0),
                 "message": {"role": "assistant", "content": None},
                 "finish_reason": None},
            )
            delta = ch.get("delta") or {}
            msg = cur["message"]
            if delta.get("role"):
                msg["role"] = delta["role"]
            if delta.get("content"):
                msg["content"] = (msg["content"] or "") + delta["content"]
            for tc in delta.get("tool_calls") or []:
                calls = msg.setdefault("tool_calls", [])
                idx = tc.get("index", len(calls))
                while len(calls) <= idx:
                    calls.append({"id": None, "type": "function",
                                  "function": {"name": "", "arguments": ""}})
                slot = calls[idx]
                slot["id"] = tc.get("id") or slot["id"]
                fn = tc.get("function") or {}
                slot["function"]["name"] += fn.get("name") or ""
                slot["function"]["arguments"] += fn.get("arguments") or ""
            if ch.get("finish_reason"):
                cur["finish_reason"] = ch["finish_reason"]
    out = {
        "id": base.get("id"),
        "object": "chat.completion",
        "created": base.get("created"),
        "model": base.get("model"),
        "choices": [choices[k] for k in sorted(choices)],
    }
    usage = usage_of(events)
    if usage:
        out["usage"] = usage
    return out


def synthesize(completion):
    """Turn a recorded chat.completion into SSE chunks for a client that asked to stream."""
    head = {
        "id": completion.get("id"),
        "object": "chat.completion.chunk",
        "created": completion.get("created"),
        "model": completion.get("model"),
    }
    first, last = [], []
    for ch in completion.get("choices") or []:
        msg = dict(ch.get("message") or {})
        if msg.get("tool_calls"):
            msg["tool_calls"] = [{"index": i, **tc} for i, tc in enumerate(msg["tool_calls"])]
        first.append({"index": ch.get("index", 0), "delta": msg, "finish_reason": None})
        last.append({"index": ch.get("index", 0), "delta": {},
                     "finish_reason": ch.get("finish_reason")})
    tail = {**head, "choices": last}
    if completion.get("usage"):
        tail["usage"] = completion["usage"]
    return [
        f"data: {json.dumps({**head, 'choices': first})}\n\n",
        f"data: {json.dumps(tail)}\n\n",
        "data: [DONE]\n\n",
    ]


async def emit(chunks, realtime=False):
    """Re-emit recorded [offset_ms, text] chunks, optionally with the original pacing."""
    prev = 0.0
    for offset, text in chunks:
        if realtime and offset > prev:
            await asyncio.sleep((offset - prev) / 1000)
        prev = offset
        yield text.encode("utf-8")
