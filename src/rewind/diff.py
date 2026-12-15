import difflib
import json

MAX_DIFF_LINES = 20


def align(a, b):
    """LCS alignment of two hash sequences -> [(op, i, j)], op in same/del/ins."""
    n, m = len(a), len(b)
    table = [[0] * (m + 1) for _ in range(n + 1)]
    for i in range(n - 1, -1, -1):
        for j in range(m - 1, -1, -1):
            if a[i] == b[j]:
                table[i][j] = table[i + 1][j + 1] + 1
            else:
                table[i][j] = max(table[i + 1][j], table[i][j + 1])
    ops, i, j = [], 0, 0
    while i < n and j < m:
        if a[i] == b[j]:
            ops.append(("same", i, j))
            i, j = i + 1, j + 1
        elif table[i + 1][j] >= table[i][j + 1]:
            ops.append(("del", i, None))
            i += 1
        else:
            ops.append(("ins", None, j))
            j += 1
    ops += [("del", k, None) for k in range(i, n)]
    ops += [("ins", None, k) for k in range(j, m)]
    return ops


def _text(content):
    if isinstance(content, str):
        return content
    return json.dumps(content, indent=1, sort_keys=True, ensure_ascii=False)


def _preview(content, width=70):
    line = " ".join(_text(content).split())
    return line if len(line) <= width else line[: width - 3] + "..."


def _text_diff(old, new):
    out = [
        l for l in difflib.ndiff(_text(old).splitlines(), _text(new).splitlines())
        if l[:1] in "+-"
    ]
    changed = max(sum(l[0] == "-" for l in out), sum(l[0] == "+" for l in out))
    if len(out) > MAX_DIFF_LINES:
        out = out[:MAX_DIFF_LINES] + [f"... {len(out) - MAX_DIFF_LINES} more lines"]
    return changed, out


def _body(m):
    return {k: v for k, v in m.items() if k != "role"}


def request_diff(old, new):
    """Readable diff of two canonical requests (LLM or tool)."""
    old, new = old or {}, new or {}
    lines = []
    if "tool" in old or "tool" in new:
        if old.get("tool") != new.get("tool"):
            lines.append(f"tool: {old.get('tool')} -> {new.get('tool')}")
        oa, na = old.get("arguments", {}), new.get("arguments", {})
        for key in sorted(set(oa) | set(na)):
            if oa.get(key) != na.get(key):
                lines.append(f"arguments.{key}: {_preview(oa.get(key))} -> {_preview(na.get(key))}")
        return lines or ["(no difference)"]

    for key in sorted((set(old) | set(new)) - {"messages"}):
        if old.get(key) != new.get(key):
            if key == "tools":
                lines.append("tools: definitions changed")
            else:
                lines.append(f"{key}: {_preview(old.get(key))} -> {_preview(new.get(key))}")

    om, nm = old.get("messages", []), new.get("messages", [])
    for i in range(max(len(om), len(nm))):
        if i >= len(om):
            lines.append(f"+ messages[{i}] ({nm[i].get('role')}): {_preview(_body(nm[i]))}")
        elif i >= len(nm):
            lines.append(f"- messages[{i}] ({om[i].get('role')}): {_preview(_body(om[i]))}")
        elif om[i] != nm[i]:
            if om[i].get("role") != nm[i].get("role"):
                lines.append(f"messages[{i}]: role {om[i].get('role')} -> {nm[i].get('role')}")
            a, b = om[i].get("content"), nm[i].get("content")
            if a == b:
                a, b = _body(om[i]), _body(nm[i])
            changed, body = _text_diff(a, b)
            lines.append(f"messages[{i}] ({nm[i].get('role')}): {changed} line{'s' * (changed != 1)} changed")
            lines += body
    return lines or ["(no difference)"]


def _tool_name(messages, i):
    msg = messages[i]
    if msg.get("name"):
        return msg["name"]
    for prev in reversed(messages[:i]):
        for call in prev.get("tool_calls") or []:
            if call.get("id") == msg.get("tool_call_id"):
                return call.get("function", {}).get("name")
    return None


def describe(old, new):
    """One-phrase cause of a divergence, e.g. 'system prompt' or 'tool result: search'."""
    old, new = old or {}, new or {}
    if "tool" in new or "tool" in old:
        return f"tool args: {new.get('tool') or old.get('tool')}"
    if old.get("system") != new.get("system"):
        return "system prompt"
    om, nm = old.get("messages", []), new.get("messages", [])
    for i in range(min(len(om), len(nm))):
        if om[i] != nm[i]:
            role = nm[i].get("role")
            if role in ("system", "developer"):
                return "system prompt"
            if role == "tool":
                name = _tool_name(nm, i)
                return f"tool result: {name}" if name else "tool result"
            return f"{role} message"
    if len(om) != len(nm):
        return "message count"
    for key in sorted(set(old) | set(new)):
        if old.get(key) != new.get(key):
            return key
    return "unknown"


def _sum(steps, field):
    return sum(getattr(s, field) or 0 for s in steps)


def diff_runs(store, a_id, b_id):
    lanes = []
    all_a, all_b, identical = [], [], 0
    names = list(dict.fromkeys(store.lanes(a_id) + store.lanes(b_id)))
    for lane in names:
        a, b = store.lane_steps(a_id, lane), store.lane_steps(b_id, lane)
        all_a += a
        all_b += b
        ops = align([s.request_hash for s in a], [s.request_hash for s in b])
        identical += sum(op == "same" for op, _, _ in ops)
        first = next(
            (k for k in range(max(len(a), len(b)))
             if k >= len(a) or k >= len(b) or a[k].request_hash != b[k].request_hash),
            None,
        )
        entry = {"lane": lane, "len_a": len(a), "len_b": len(b), "first": first, "ops": ops,
                 "detail": [], "what": None, "step": None, "response_changed": []}
        for op, i, j in ops:
            if op == "same" and a[i].response_hash != b[j].response_hash:
                entry["response_changed"].append((j, b[j].kind, b[j].name))
        if first is not None:
            sa = a[first] if first < len(a) else None
            sb = b[first] if first < len(b) else None
            shown = sb or sa
            entry["step"] = {"kind": shown.kind, "name": shown.name}
            if sa and sb:
                ra, rb = store.get_json(sa.request_hash), store.get_json(sb.request_hash)
                entry["detail"] = request_diff(ra, rb)
                entry["what"] = describe(ra, rb)
            else:
                entry["what"] = "extra step" if sb else "missing step"
                entry["detail"] = [f"only in {b_id if sb else a_id}"]
            tail = b[first + 1:]
            entry["tail"] = {
                "count": len(tail),
                "live": sum(s.source == "live" for s in tail),
                "cost": _sum([s for s in tail if s.source == "live"], "cost_usd"),
            }
        lanes.append(entry)
    return {
        "a": a_id, "b": b_id, "lanes": lanes,
        "summary": {
            "identical": identical,
            "total": len(all_b),
            "cost_delta": _sum(all_b, "cost_usd") - _sum(all_a, "cost_usd"),
            "latency_delta_ms": _sum(all_b, "latency_ms") - _sum(all_a, "latency_ms"),
            "token_delta": (_sum(all_b, "prompt_tokens") + _sum(all_b, "output_tokens"))
            - (_sum(all_a, "prompt_tokens") + _sum(all_a, "output_tokens")),
        },
    }


def first_divergence(d):
    """(lane, step, what) of the earliest divergence across lanes, or None."""
    hits = [(l["first"], l["lane"], l["what"]) for l in d["lanes"] if l["first"] is not None]
    if not hits:
        return None
    step, lane, what = min(hits)
    return lane, step, what


def render(d):
    out = []
    for l in d["lanes"]:
        if l["first"] is None:
            out.append(f"lane {l['lane']}: identical ({l['len_b']} steps)")
        else:
            k = l["first"]
            out.append(f"lane {l['lane']}: first divergence at step {k}")
            out.append(f"  step {k}  {l['step']['kind']} {l['step']['name'] or ''}".rstrip())
            out += ["    " + line for line in l["detail"]]
            tail = l["tail"]
            if tail["count"]:
                span = f"step {k + 1}" if tail["count"] == 1 else f"steps {k + 1}-{k + tail['count']}"
                out.append(f"  {span}: different ({tail['live']} live calls, ${tail['cost']:.3f})")
        for seq, kind, name in l["response_changed"]:
            out.append(f"  step {seq}  {kind} {name}: same request, different response")
    s = d["summary"]
    out.append(
        f"summary: {s['identical']}/{s['total']} steps identical"
        f" | tokens {s['token_delta']:+d}"
        f" | cost {'-' if s['cost_delta'] < 0 else '+'}${abs(s['cost_delta']):.3f}"
        f" | latency {round(s['latency_delta_ms'] / 1000, 1) + 0:+.1f}s"
    )
    return "\n".join(out)
