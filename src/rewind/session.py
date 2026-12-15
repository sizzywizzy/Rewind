from dataclasses import dataclass

from .diff import request_diff
from .store import Step


@dataclass
class Hit:
    step: Step


@dataclass
class Live:
    edit: dict | None = None


class Divergence(Exception):
    def __init__(self, run_id, lane, seq, report):
        super().__init__(report)
        self.run_id = run_id
        self.lane = lane
        self.seq = seq
        self.report = report


def _go_live(store, run, lane, pos):
    store.set_cursor(run.id, lane, pos, live=True)
    if run.fork_step is None:
        store.update_run(run.id, fork_step=pos, fork_lane=lane)


def route(store, run_id, lane, kind, name, request, request_hash):
    """Decide whether a call is served from the recording or goes live.

    `request` is the canonical request; `request_hash` its digest.
    """
    run = store.get_run(run_id)
    if run is None:
        raise KeyError(f"unknown run {run_id}")
    if run.mode == "record" or not run.parent_run_id:
        return Live()

    pos, live = store.get_cursor(run.id, lane)
    if live:
        return Live()

    expected = store.get_step(run.parent_run_id, lane, pos)
    edit = run.spec.get("edit")
    at_edit = bool(edit) and edit.get("lane", "main") == lane and edit.get("at") == pos
    until = run.spec.get("until")
    past_until = until is not None and run.spec.get("lane", "main") == lane and pos > until

    if expected and expected.kind == kind and expected.request_hash == request_hash:
        if at_edit:
            _go_live(store, run, lane, pos)
            return Live(edit=edit)
        if past_until:
            _go_live(store, run, lane, pos)
            return Live()
        store.set_cursor(run.id, lane, pos + 1)
        return Hit(expected)

    if run.mode == "fork":
        _go_live(store, run, lane, pos)
        return Live(edit=edit if at_edit else None)

    lines = [f"divergence in run {run.parent_run_id} at lane {lane}, step {pos}"]
    if expected is None:
        count = len(store.lane_steps(run.parent_run_id, lane))
        lines.append(f"  recording has {count} steps in this lane; got an extra {kind} call ({name})")
    else:
        lines.append(f"  expected: {expected.kind} {expected.name}")
        lines.append(f"  actual:   {kind} {name}")
        lines += ["  " + l for l in request_diff(store.get_json(expected.request_hash), request)]
    report = "\n".join(lines)
    store.update_run(run.id, status="diverged")
    store.kv_set(f"divergence:{run.id}", report)
    raise Divergence(run.id, lane, pos, report)


def apply_edit(body, edit, system_in_messages=True):
    """Apply a fork edit to a request body. Some APIs carry the system prompt as a top-level field."""
    messages = [dict(m) for m in body.get("messages", [])]
    if "system" in edit and not system_in_messages:
        return {**body, "system": edit["system"]}
    if "system" in edit:
        for m in messages:
            if m.get("role") in ("system", "developer"):
                m["content"] = edit["system"]
                break
        else:
            messages.insert(0, {"role": "system", "content": edit["system"]})
    elif "message" in edit:
        messages[edit["message"]]["content"] = edit["content"]
    return {**body, "messages": messages}
