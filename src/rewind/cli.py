import json
import os
import subprocess
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from rich.table import Table

from . import bisect as bisect_mod
from . import evals
from .diff import diff_runs, render
from .sdk import context
from .store import SQLiteStore

app = typer.Typer(add_completion=False, no_args_is_help=True,
                  help="Record, replay, fork, diff and bisect LLM agent runs.")
console = Console()

StoreOpt = typer.Option(None, "--store", help="Trace store directory (default .rewind or $REWIND_STORE)")


def _store(path):
    return SQLiteStore(path or os.environ.get("REWIND_STORE") or ".rewind")


def _resolve(store, ref):
    try:
        return store.resolve(ref)
    except KeyError as e:
        raise typer.BadParameter(str(e))


def _counts(store, run_id):
    steps = list(store.iter_steps(run_id))
    return len(steps), sum(s.source == "live" for s in steps)


@app.command()
def proxy(
    port: int = 8787,
    host: str = "127.0.0.1",
    upstream: Optional[str] = typer.Option(None, help="Upstream base URL, e.g. https://api.openai.com/v1"),
    anthropic_upstream: Optional[str] = typer.Option(
        None, help="Upstream base URL for /v1/messages, e.g. https://api.anthropic.com/v1"),
    realtime: bool = typer.Option(False, help="Replay streams with their recorded timing"),
    store: Optional[str] = StoreOpt,
):
    """Start the recording proxy (also serves the web UI at /)."""
    import uvicorn

    from .proxy import create_app

    path = store or os.environ.get("REWIND_STORE") or ".rewind"
    uvicorn.run(create_app(path, upstream=upstream, realtime=realtime,
                           anthropic_upstream=anthropic_upstream),
                host=host, port=port, log_level="warning")


ui = app.command("ui", help="Start the web UI (same server as the proxy).")(proxy)


@app.command()
def runs(
    tag: list[str] = typer.Option([], "--tag", help="Filter by tag, key=value"),
    status: Optional[str] = None,
    limit: int = typer.Option(30, "-n"),
    store: Optional[str] = StoreOpt,
):
    """List recorded runs."""
    s = _store(store)
    tags = dict(t.split("=", 1) for t in tag)
    table = Table("run", "created", "status", "mode", "parent", "steps", "live", "tags")
    for run in s.list_runs(tags=tags or None, status=status, limit=limit):
        total, live = _counts(s, run.id)
        parent = f"{run.parent_run_id}@{run.fork_step}" if run.fork_step is not None else (run.parent_run_id or "")
        row = (run.id, run.created_at[:19].replace("T", " "), run.status, run.mode, parent,
               str(total), str(live), " ".join(f"{k}={v}" for k, v in run.tags.items()))
        if console.is_terminal:
            table.add_row(*row)
        else:
            typer.echo("\t".join(row))
    if console.is_terminal:
        console.print(table)


@app.command()
def show(
    run: str,
    step: Optional[int] = typer.Option(None, help="Print this step's request and response"),
    lane: str = "main",
    store: Optional[str] = StoreOpt,
):
    """Show a run's steps, or one step in full."""
    s = _store(store)
    r = _resolve(s, run)
    if step is not None:
        st = s.get_step(r.id, lane, step)
        if st is None:
            raise typer.BadParameter(f"no step {step} in lane {lane}")
        console.print_json(json.dumps({
            "step": st.model_dump(),
            "request": s.get_json(st.request_hash),
            "response": s.get_json(st.response_hash),
        }))
        return
    console.print(f"{r.id}  {r.status}  mode={r.mode}  git={(r.git_sha or '-')[:7]}  tags={r.tags}")
    if r.parent_run_id:
        at = f" at {r.fork_lane}:{r.fork_step}" if r.fork_step is not None else ""
        console.print(f"parent {r.parent_run_id}{at}")
    for name in s.lanes(r.id):
        table = Table("seq", "kind", "name", "source", "ms", "tokens", "cost", "error", title=f"lane {name}",
                      title_justify="left")
        for st in s.lane_steps(r.id, name):
            tokens = f"{st.prompt_tokens}+{st.output_tokens}" if st.prompt_tokens is not None else ""
            table.add_row(str(st.seq), st.kind, st.name or "", st.source,
                          f"{st.latency_ms:.0f}" if st.latency_ms is not None else "",
                          tokens, f"${st.cost_usd:.4f}" if st.cost_usd is not None else "", st.error or "")
        console.print(table)
    if r.output_hash:
        console.print("output:", json.dumps(s.get_json(r.output_hash))[:500])
    report = s.kv_get(f"divergence:{r.id}")
    if report:
        console.print(report, markup=False)


def _drive(s, run, cmd):
    """Pin `run` so the proxy and SDK attach to it, then run the agent command."""
    if not cmd:
        s.kv_set("pinned_run", run.id)
        typer.echo(f"{run.id} is pinned: the next agent run through the proxy uses it.")
        typer.echo("Run `rewind unpin` when the agent finishes.")
        return
    s.kv_set("pinned_run", run.id)
    env = dict(os.environ, REWIND_RUN=run.id, REWIND_STORE=str(s.root.resolve()))
    try:
        code = subprocess.run(cmd, env=env).returncode
    finally:
        s.kv_set("pinned_run", None)
    s.finish_run(run.id, "ok" if code == 0 else "error")
    final = s.get_run(run.id)
    total, live = _counts(s, run.id)
    typer.echo(f"{run.id}: {final.status} | {total - live} steps replayed, {live} live")
    if final.fork_step is not None:
        typer.echo(f"went live at lane {final.fork_lane}, step {final.fork_step}")
    report = s.kv_get(f"divergence:{run.id}")
    if report:
        typer.echo(report)
    if final.status != "ok":
        raise typer.Exit(1)


@app.command(context_settings={"ignore_unknown_options": True})
def replay(
    run: str,
    until: Optional[int] = typer.Option(None, help="Replay up to and including this step, then go live"),
    lane: str = "main",
    realtime: bool = typer.Option(False, help="Replay streams with their recorded timing"),
    store: Optional[str] = StoreOpt,
    cmd: Optional[list[str]] = typer.Argument(None, help="Agent command, after --"),
):
    """Replay a run. Strict by default: any request that differs from the recording is an error."""
    s = _store(store)
    src = _resolve(s, run)
    spec = {"realtime": realtime} if realtime else {}
    if until is not None:
        spec.update(until=until, lane=lane)
    new = s.create_run(mode="fork" if until is not None else "replay", parent_run_id=src.id,
                       tags=src.tags, spec=spec)
    _drive(s, new, cmd)


@app.command(context_settings={"ignore_unknown_options": True})
def fork(
    run: str,
    at: int = typer.Option(..., "--at", help="Step to change"),
    lane: str = "main",
    edit: Optional[Path] = typer.Option(None, help="File with the new system prompt (or message text with --message)"),
    message: Optional[int] = typer.Option(None, help="Index of the message to replace instead of the system prompt"),
    tool_result: Optional[Path] = typer.Option(None, help="JSON file with a replacement tool result"),
    store: Optional[str] = StoreOpt,
    cmd: Optional[list[str]] = typer.Argument(None, help="Agent command, after --"),
):
    """Replay steps before --at, apply an edit at that step, and continue live."""
    s = _store(store)
    src = _resolve(s, run)
    change = {"at": at, "lane": lane}
    if tool_result:
        change["tool_result"] = json.loads(tool_result.read_text(encoding="utf-8"))
    elif edit and message is not None:
        change.update(message=message, content=edit.read_text(encoding="utf-8"))
    elif edit:
        change["system"] = edit.read_text(encoding="utf-8")
    else:
        raise typer.BadParameter("give --edit or --tool-result")
    new = s.create_run(mode="fork", parent_run_id=src.id, tags=src.tags, spec={"edit": change})
    _drive(s, new, cmd)


@app.command()
def unpin(store: Optional[str] = StoreOpt):
    """Release a run pinned by replay/fork and close it."""
    s = _store(store)
    pinned = s.kv_get("pinned_run")
    if pinned:
        s.finish_run(pinned, "ok")
        s.kv_set("pinned_run", None)
        typer.echo(f"unpinned {pinned}")


@app.command()
def diff(a: str, b: str, store: Optional[str] = StoreOpt):
    """Show where two runs diverged."""
    s = _store(store)
    typer.echo(render(diff_runs(s, _resolve(s, a).id, _resolve(s, b).id)))


@app.command("eval")
def eval_(
    suite: Path = typer.Option(..., help="Suite file or directory containing suite.py"),
    tag: str = typer.Option(..., help="Version label for these runs, e.g. v2"),
    base: Optional[str] = typer.Option(None, help="Version whose recordings to reuse (default: latest)"),
    case: list[str] = typer.Option([], "--case", help="Only run these case ids"),
    as_json: bool = typer.Option(False, "--json"),
    store: Optional[str] = StoreOpt,
):
    """Run an eval suite, reusing recorded steps whose requests did not change."""
    context.init(store=store)
    results = evals.run_suite(evals.load_suite(suite), tag, base=base, only=set(case) or None)
    if as_json:
        typer.echo(json.dumps(evals.as_json(results)))
        return
    for r in results:
        verdict = {True: "pass", False: "FAIL", None: "????"}[r.passed]
        line = f"  {r.case}  {verdict}  {r.run_id}  {r.live} live / {r.cached} cached"
        typer.echo(line + (f"  {r.error}" if r.error else ""))
    t = evals.totals(results)
    unsure = f", {t['inconclusive']} inconclusive" if t["inconclusive"] else ""
    typer.echo(f"{tag}: {t['passed']}/{t['cases']} passed{unsure}")
    typer.echo(evals.summary_line(t))


@app.command()
def bisect(
    suite: Path = typer.Option(...),
    good: str = typer.Option(..., help="Version tag that passed"),
    bad: str = typer.Option(..., help="Version tag that regressed"),
    commits: Optional[str] = typer.Option(None, help="Git range GOOD_SHA..BAD_SHA to search for the culprit"),
    store: Optional[str] = StoreOpt,
):
    """Find which cases regressed between two versions, and where each one diverged."""
    context.init(store=store)
    try:
        report, flipped = bisect_mod.run_bisect(suite, good, bad, rev_range=commits)
    except RuntimeError as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(2)
    typer.echo(report)
    raise typer.Exit(1 if flipped else 0)


@app.command()
def gc(
    older_than: int = typer.Option(60, help="Minutes a run may stay 'running' before it is marked failed"),
    store: Optional[str] = StoreOpt,
):
    """Mark stale running runs as errors."""
    typer.echo(f"marked {_store(store).gc(older_than * 60)} stale runs as error")


@app.command()
def price(model: str, input_per_mtok: float, output_per_mtok: float, store: Optional[str] = StoreOpt):
    """Set USD prices per million tokens for a model prefix."""
    s = _store(store)
    s.kv_set("prices", {**(s.kv_get("prices") or {}), model: [input_per_mtok, output_per_mtok]})
