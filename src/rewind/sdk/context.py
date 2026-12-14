import os
from contextlib import contextmanager
from contextvars import ContextVar

from ..canonical import jsonable
from ..store import SQLiteStore

_config = {"store": None, "store_path": None, "proxy": None}
_run = ContextVar("rewind_run", default=None)
_lane = ContextVar("rewind_lane", default="main")


def init(store=None, proxy=None):
    if _config["store"] is not None:
        _config["store"].close()
    _config.update(store=None, store_path=str(store) if store else None, proxy=proxy)


def get_store():
    if _config["store"] is None:
        path = _config["store_path"] or os.environ.get("REWIND_STORE") or ".rewind"
        _config["store"] = SQLiteStore(path)
    return _config["store"]


def proxy_url():
    return (_config["proxy"] or os.environ.get("REWIND_PROXY") or "http://localhost:8787").rstrip("/")


class RunHandle:
    def __init__(self, id):
        self.id = id

    @property
    def record(self):
        return get_store().get_run(self.id)

    def set_output(self, output):
        store = get_store()
        store.update_run(self.id, output_hash=store.put_json(jsonable(output)))

    def tag(self, **tags):
        store = get_store()
        store.update_run(self.id, tags={**store.get_run(self.id).tags, **tags})


def current_run():
    return _run.get()


def current_lane():
    return _lane.get()


@contextmanager
def run(tags=None, mode=None, source=None, id=None):
    """Open a run. With no arguments, joins the run set up by `rewind replay/fork -- cmd`."""
    store = get_store()
    env_run = os.environ.get("REWIND_RUN")
    if env_run and not (mode or source or id) and store.get_run(env_run):
        handle = RunHandle(env_run)
        if tags:
            handle.tag(**tags)
    else:
        mode = mode or "record"
        parent = store.resolve(source).id if source else None
        if mode != "record" and not parent:
            raise ValueError(f"{mode} mode needs a source run")
        handle = RunHandle(store.create_run(id=id, mode=mode, parent_run_id=parent, tags=tags).id)

    token = _run.set(handle)
    lane_token = _lane.set("main")
    try:
        yield handle
    except BaseException:
        store.finish_run(handle.id, "error")
        raise
    else:
        store.finish_run(handle.id, "ok")
    finally:
        _lane.reset(lane_token)
        _run.reset(token)


@contextmanager
def lane(name):
    token = _lane.set(name)
    try:
        yield
    finally:
        _lane.reset(token)


def headers():
    """Control headers for the current run and lane; empty outside a run."""
    handle = _run.get()
    if handle is None:
        return {}
    return {"X-Rewind-Run": handle.id, "X-Rewind-Lane": _lane.get()}


def scrub(pattern, repl):
    """Replace text matching `pattern` before hashing (timestamps, uuids in prompts)."""
    store = get_store()
    rules = store.kv_get("scrubbers") or []
    if [pattern, repl] not in rules:
        store.kv_set("scrubbers", rules + [[pattern, repl]])
