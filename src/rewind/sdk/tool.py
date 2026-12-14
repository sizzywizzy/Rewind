import builtins
import functools
import inspect
import random as _random
import time
import uuid as _uuid

from ..canonical import canonical_tool_call, digest, dumps, jsonable
from ..session import Hit, route
from ..store import now_iso
from .context import current_lane, current_run, get_store

_MISSING = object()


class ReplayedToolError(Exception):
    """A recorded tool exception whose original type can't be rebuilt."""

    def __init__(self, type_name, message):
        super().__init__(f"{type_name}: {message}")
        self.type_name = type_name
        self.message = message


def _reraise(err):
    cls = getattr(builtins, err["type"], None)
    if isinstance(cls, type) and issubclass(cls, Exception):
        try:
            exc = cls(err["message"])
        except Exception:
            exc = None
        if exc is not None:
            raise exc
    raise ReplayedToolError(err["type"], err["message"])


class _Call:
    """One tool invocation: decides replay vs live and records the outcome."""

    def __init__(self, name, sig, side_effect, dump, load, args, kwargs):
        self.name, self.side_effect, self.dump, self.load = name, side_effect, dump, load
        self.handle = current_run()
        if self.handle is None:
            return
        self.store = get_store()
        self.lane = current_lane()
        bound = sig.bind(*args, **kwargs)
        bound.apply_defaults()
        self.canon = canonical_tool_call(
            name, dict(bound.arguments), self.store.kv_get("scrubbers") or [])
        self.request_hash = digest(dumps(self.canon))

    def recorded(self):
        """Return the recorded result, raise the recorded error, or _MISSING to go live."""
        decision = route(self.store, self.handle.id, self.lane, "tool", self.name,
                         self.canon, self.request_hash)
        if isinstance(decision, Hit):
            rec = self.store.get_json(decision.step.response_hash)
            if "error" in rec:
                _reraise(rec["error"])
            return self.load(rec["result"]) if self.load else rec["result"]

        run = self.store.get_run(self.handle.id)
        if self.side_effect and run.mode == "replay":
            raise RuntimeError(f"side-effect tool {self.name} reached live execution during replay")
        self.started, self.t0 = now_iso(), time.perf_counter()
        edit = decision.edit
        if edit and "tool_result" in edit:
            self.finish(result=edit["tool_result"], raw=True)
            return self.load(edit["tool_result"]) if self.load else edit["tool_result"]
        return _MISSING

    def finish(self, result=None, error=None, raw=False):
        if error is not None:
            payload = {"error": {"type": type(error).__name__, "message": str(error)}}
        else:
            payload = {"result": result if raw else jsonable(self.dump(result) if self.dump else result)}
        latency_ms = (time.perf_counter() - self.t0) * 1000
        with self.store.transaction():
            self.store.append_step(
                self.handle.id, self.lane,
                kind="tool",
                name=self.name,
                request_hash=self.store.put_blob(dumps(self.canon)),
                response_hash=self.store.put_json(payload),
                started_at=self.started,
                latency_ms=latency_ms,
                error=payload["error"]["type"] if error is not None else None,
            )


def tool(fn=None, *, side_effect=False, name=None, dump=None, load=None):
    """Record a function's calls; during replay return the recorded result without running it.

    side_effect=True marks tools that must never run again while replaying.
    dump/load convert non-JSON return values to and from a JSON-serializable form.
    """
    def wrap(fn):
        tool_name = name or fn.__name__
        sig = inspect.signature(fn)
        make = functools.partial(_Call, tool_name, sig, side_effect, dump, load)

        if inspect.iscoroutinefunction(fn):
            @functools.wraps(fn)
            async def wrapper(*args, **kwargs):
                call = make(args, kwargs)
                if call.handle is None:
                    return await fn(*args, **kwargs)
                value = call.recorded()
                if value is not _MISSING:
                    return value
                try:
                    result = await fn(*args, **kwargs)
                except Exception as e:
                    call.finish(error=e)
                    raise
                call.finish(result)
                return result
        else:
            @functools.wraps(fn)
            def wrapper(*args, **kwargs):
                call = make(args, kwargs)
                if call.handle is None:
                    return fn(*args, **kwargs)
                value = call.recorded()
                if value is not _MISSING:
                    return value
                try:
                    result = fn(*args, **kwargs)
                except Exception as e:
                    call.finish(error=e)
                    raise
                call.finish(result)
                return result

        wrapper.__wrapped__ = fn
        return wrapper

    return wrap(fn) if fn is not None else wrap


@tool(name="rewind.now")
def now():
    return time.time()


@tool(name="rewind.random")
def random():
    return _random.random()


@tool(name="rewind.uuid")
def uuid():
    return str(_uuid.uuid4())
