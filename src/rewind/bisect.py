import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from .diff import diff_runs, first_divergence
from .evals import case_id, latest_run, load_suite, run_suite, suite_path, summary_line, totals
from .sdk import context


def _git(repo, *args):
    out = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True)
    if out.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {out.stderr.strip()}")
    return out.stdout.strip()


class Inconclusive(Exception):
    """The suite's scorer could not judge a case at this commit, so the search cannot continue."""

    def __init__(self, sha):
        super().__init__(sha)
        self.sha = sha


def find_flipped(store, cases, good, bad):
    """Cases that passed at `good` and fail at `bad` -> [(case, good_run, bad_run)]."""
    flipped = []
    for cid in cases:
        g, b = latest_run(store, cid, good), latest_run(store, cid, bad, ok_only=False)
        if g and b and g.tags.get("passed") is True and b.tags.get("passed") is False:
            flipped.append((cid, g, b))
    return flipped


def _probe(repo, suite_rel, sha, good, cases):
    """Run the given cases at one commit in a throwaway worktree. Returns {case: passed}."""
    store_path = str(context.get_store().root.resolve())
    tmp = tempfile.mkdtemp(prefix="rewind-bisect-")
    tree = os.path.join(tmp, "wt")
    _git(repo, "worktree", "add", "--detach", tree, sha)
    try:
        env = dict(os.environ, REWIND_STORE=store_path)
        env.pop("REWIND_RUN", None)
        pkg_root = str(Path(__file__).resolve().parent.parent)
        env["PYTHONPATH"] = os.pathsep.join(filter(None, [pkg_root, env.get("PYTHONPATH")]))
        cmd = [sys.executable, "-m", "rewind", "eval", "--suite", suite_rel,
               "--tag", f"bisect-{sha[:7]}", "--base", good, "--json"]
        for cid in cases:
            cmd += ["--case", cid]
        out = subprocess.run(cmd, cwd=tree, env=env, capture_output=True, text=True)
        if out.returncode != 0:
            raise RuntimeError(f"eval failed at {sha[:7]}: {out.stderr.strip()[-500:]}")
        data = json.loads(out.stdout.strip().splitlines()[-1])
        return {r["case"]: r["passed"] for r in data["results"]}, data["totals"]
    finally:
        subprocess.run(["git", "worktree", "remove", "--force", tree], cwd=repo, capture_output=True)


def bisect_commits(repo, suite, good, rev_range, cases):
    """Binary-search `rev_range` (GOOD_SHA..BAD_SHA) for the first commit where each case fails."""
    repo = _git(repo, "rev-parse", "--show-toplevel")
    suite_rel = os.path.relpath(suite_path(suite).resolve(), repo).replace(os.sep, "/")
    commits = _git(repo, "rev-list", "--reverse", rev_range).split()
    if not commits:
        return {}, [], {}
    probes, probe_totals = {}, []

    def fails(index, cid):
        sha = commits[index]
        if sha not in probes:
            probes[sha], t = _probe(repo, suite_rel, sha, good, cases)
            probe_totals.append(t)
        verdict = probes[sha].get(cid)
        if verdict is None:
            raise Inconclusive(sha)
        return verdict is False

    culprits, unknown = {}, {}
    for cid in cases:
        lo, hi = 0, len(commits) - 1
        try:
            if not fails(hi, cid):
                continue
            while lo < hi:
                mid = (lo + hi) // 2
                if fails(mid, cid):
                    hi = mid
                else:
                    lo = mid + 1
        except Inconclusive as e:
            unknown[cid] = e.sha
            continue
        sha = commits[lo]
        culprits[cid] = (sha, _git(repo, "log", "-1", "--format=%s", sha))
    return culprits, probe_totals, unknown


def run_bisect(suite, good, bad, rev_range=None, repo="."):
    store = context.get_store()
    module = load_suite(suite)
    cases = [case_id(c, i) for i, c in enumerate(module.CASES)]
    if not any(latest_run(store, c, good) for c in cases):
        raise RuntimeError(f"no recorded runs tagged prompt_version={good}; "
                           f"record them first with `rewind eval --tag {good}`")

    lines, all_totals = [], []
    missing = [c for c in cases if not latest_run(store, c, bad, ok_only=False)]
    if missing:
        all_totals.append(totals(run_suite(module, bad, base=good, only=set(missing))))

    flipped = find_flipped(store, cases, good, bad)
    lines.append(f"{len(flipped)} of {len(cases)} cases regressed ({good} -> {bad})")
    for cid, g, b in flipped:
        where = first_divergence(diff_runs(store, g.id, b.id))
        if where:
            lane, step, what = where
            lines.append(f"  {cid}  first divergence: lane {lane}, step {step} ({what})")
        else:
            lines.append(f"  {cid}  same requests, different outcome")

    if flipped and rev_range:
        culprits, probe_totals, unknown = bisect_commits(
            repo, suite, good, rev_range, [c for c, _, _ in flipped])
        all_totals += probe_totals
        by_commit = {}
        for cid, (sha, subject) in culprits.items():
            by_commit.setdefault((sha, subject), []).append(cid)
        for (sha, subject), cids in by_commit.items():
            whole = len(by_commit) == 1 and not unknown
            suffix = "" if whole else f"  [{', '.join(cids)}]"
            lines.append(f'culprit commit: {sha[:7]} "{subject}"{suffix}')
        for cid, sha in unknown.items():
            lines.append(f"  {cid}  inconclusive at {sha[:7]}; rerun to place it")

    if all_totals:
        merged = {k: sum(t[k] for t in all_totals) for k in ("live", "steps", "cost_live", "cost_full")}
        merged["cached_pct"] = round(100 * (merged["steps"] - merged["live"]) / merged["steps"]) if merged["steps"] else 0
        lines.append(summary_line(merged))
    return "\n".join(lines), flipped
