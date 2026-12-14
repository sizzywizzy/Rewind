import dataclasses
import hashlib
import json
import math
import re
from functools import lru_cache

# Fields that never change what the model returns.
VOLATILE = frozenset({"user", "stream", "stream_options", "metadata", "request_id"})


@lru_cache(maxsize=256)
def _compile(pattern):
    return re.compile(pattern)


def _norm(value, scrubbers):
    if isinstance(value, dict):
        return {str(k): _norm(v, scrubbers) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_norm(v, scrubbers) for v in value]
    if isinstance(value, str):
        for pattern, repl in scrubbers:
            value = _compile(pattern).sub(repl, value)
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("non-finite float in request")
        return int(value) if value.is_integer() else value
    return value


def _sort_required(node):
    if isinstance(node, dict):
        req = node.get("required")
        if isinstance(req, list) and all(isinstance(r, str) for r in req):
            node["required"] = sorted(req)
        for v in node.values():
            _sort_required(v)
    elif isinstance(node, list):
        for v in node:
            _sort_required(v)


def canonical_request(body, scrubbers=()):
    out = {k: v for k, v in body.items() if k not in VOLATILE}
    out = _norm(out, tuple(map(tuple, scrubbers)))
    if "tools" in out:
        _sort_required(out["tools"])
    return out


def canonical_tool_call(name, arguments, scrubbers=()):
    return _norm({"tool": name, "arguments": jsonable(arguments)}, tuple(map(tuple, scrubbers)))


def dumps(obj):
    return json.dumps(
        obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode("utf-8")


def digest(data):
    return hashlib.sha256(data).hexdigest()


def hash_request(body, scrubbers=()):
    return digest(dumps(canonical_request(body, scrubbers)))


def _default(o):
    if dataclasses.is_dataclass(o) and not isinstance(o, type):
        return dataclasses.asdict(o)
    if hasattr(o, "model_dump"):
        return o.model_dump()
    if isinstance(o, (set, frozenset)):
        return sorted(o, key=repr)
    if isinstance(o, bytes):
        return o.hex()
    if hasattr(o, "__dict__"):
        return vars(o)
    raise TypeError(f"{type(o).__name__} is not JSON serializable; register a serializer")


def jsonable(obj):
    return json.loads(json.dumps(obj, default=_default))
