"""What differs between the wire formats the proxy speaks.

Requests and responses are forwarded as they are. A dialect only knows where the upstream lives,
where token usage sits, when a stream is finished, and how to turn a recorded stream into a whole
response (and back) for a client that asks for the other form on replay.
"""
import json
import os
from dataclasses import dataclass
from typing import Callable

from . import streaming


def _openai_usage(payload):
    usage = (payload or {}).get("usage") or {}
    if not usage:
        return None
    return {"prompt_tokens": usage.get("prompt_tokens"),
            "completion_tokens": usage.get("completion_tokens")}


def _openai_stream_usage(events):
    return _openai_usage({"usage": streaming.usage_of(events)})


def _messages_usage(payload):
    usage = (payload or {}).get("usage") or {}
    if not usage:
        return None
    prompt = sum(usage.get(k) or 0 for k in
                 ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
    return {"prompt_tokens": prompt, "completion_tokens": usage.get("output_tokens")}


def _messages_assemble(events):
    """Fold recorded Messages stream events into one message."""
    message, blocks, partial = {}, {}, {}
    for ev in events:
        kind = ev.get("type")
        if kind == "message_start":
            message = dict(ev.get("message") or {})
            message["usage"] = dict(message.get("usage") or {})
        elif kind == "content_block_start":
            blocks[ev["index"]] = dict(ev.get("content_block") or {})
        elif kind == "content_block_delta":
            block, delta = blocks.setdefault(ev["index"], {}), ev.get("delta") or {}
            dtype = delta.get("type")
            if dtype == "text_delta":
                block["text"] = block.get("text", "") + delta.get("text", "")
            elif dtype == "thinking_delta":
                block["thinking"] = block.get("thinking", "") + delta.get("thinking", "")
            elif dtype == "signature_delta":
                block["signature"] = delta.get("signature")
            elif dtype == "input_json_delta":
                partial[ev["index"]] = partial.get(ev["index"], "") + delta.get("partial_json", "")
            elif dtype == "citations_delta":
                block.setdefault("citations", []).append(delta.get("citation"))
        elif kind == "message_delta":
            message.update(ev.get("delta") or {})
            message.setdefault("usage", {}).update(ev.get("usage") or {})
    for index, text in partial.items():
        try:
            blocks[index]["input"] = json.loads(text) if text else {}
        except ValueError:
            blocks[index]["input"] = {}
    message["content"] = [blocks[i] for i in sorted(blocks)]
    return message


def _messages_stream_usage(events):
    return _messages_usage(_messages_assemble(events))


def _sse(event):
    return f"event: {event['type']}\ndata: {json.dumps(event)}\n\n"


def _messages_synthesize(message):
    """Turn a recorded whole message into stream events for a client that asked to stream."""
    usage = message.get("usage") or {}
    head = {**message, "content": [], "stop_reason": None, "stop_sequence": None,
            "usage": {**usage, "output_tokens": 0}}
    out = [_sse({"type": "message_start", "message": head})]
    for index, block in enumerate(message.get("content") or []):
        btype = block.get("type")
        if btype == "text":
            start, deltas = {**block, "text": ""}, [{"type": "text_delta", "text": block.get("text", "")}]
            start.pop("citations", None)
            deltas += [{"type": "citations_delta", "citation": c} for c in block.get("citations") or []]
        elif btype == "thinking":
            start = {**block, "thinking": "", "signature": ""}
            deltas = [{"type": "thinking_delta", "thinking": block.get("thinking", "")},
                      {"type": "signature_delta", "signature": block.get("signature", "")}]
        elif btype in ("tool_use", "server_tool_use"):
            start = {**block, "input": {}}
            deltas = [{"type": "input_json_delta", "partial_json": json.dumps(block.get("input") or {})}]
        else:
            start, deltas = block, []
        out.append(_sse({"type": "content_block_start", "index": index, "content_block": start}))
        out += [_sse({"type": "content_block_delta", "index": index, "delta": d}) for d in deltas]
        out.append(_sse({"type": "content_block_stop", "index": index}))
    out.append(_sse({"type": "message_delta",
                     "delta": {"stop_reason": message.get("stop_reason"),
                               "stop_sequence": message.get("stop_sequence")},
                     "usage": {"output_tokens": usage.get("output_tokens")}}))
    out.append(_sse({"type": "message_stop"}))
    return out


@dataclass(frozen=True)
class Dialect:
    name: str
    path: str
    default_upstream: str
    env: str
    system_in_messages: bool
    usage: Callable
    stream_usage: Callable
    is_complete: Callable
    assemble: Callable
    synthesize: Callable

    def upstream_url(self, headers, configured=None):
        base = (headers.get("x-rewind-upstream") or configured
                or os.environ.get(self.env) or self.default_upstream)
        return base.rstrip("/") + self.path


OPENAI_CHAT = Dialect(
    name="openai-chat",
    path="/chat/completions",
    default_upstream="https://api.openai.com/v1",
    env="REWIND_UPSTREAM",
    system_in_messages=True,
    usage=_openai_usage,
    stream_usage=_openai_stream_usage,
    is_complete=streaming.is_complete,
    assemble=streaming.assemble,
    synthesize=streaming.synthesize,
)

ANTHROPIC_MESSAGES = Dialect(
    name="anthropic-messages",
    path="/messages",
    default_upstream="https://api.anthropic.com/v1",
    env="REWIND_ANTHROPIC_UPSTREAM",
    system_in_messages=False,
    usage=_messages_usage,
    stream_usage=_messages_stream_usage,
    is_complete=lambda text: '"message_stop"' in text,
    assemble=_messages_assemble,
    synthesize=_messages_synthesize,
)
