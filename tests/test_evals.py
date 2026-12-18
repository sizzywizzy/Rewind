import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

SRC = str(Path(__file__).resolve().parent.parent / "src")

SUITE = '''\
import rewind
from prompts import CRITIC

CASES = [{"id": f"c{i}", "brief": f"brief {i}", "expected": i % 2 == 0} for i in range(6)]


@rewind.tool
def plan(brief):
    return f"plan for {brief}"


@rewind.tool
def critic(prompt, plan, n):
    if "lenient" in prompt:
        return True
    if "unsure" in prompt and n % 2:
        return None
    return n % 2 == 0


def run_case(case):
    with rewind.lane("planner"):
        p = plan(case["brief"])
    with rewind.lane("critic"):
        return {"approved": critic(CRITIC, p, int(case["id"][1:]))}


def score(case, output):
    if output["approved"] is None:
        return None  # the run cannot be judged
    return output["approved"] == case["expected"]
'''


class Repo:
    def __init__(self, root, store_dir):
        self.root = root
        self.env = dict(os.environ, REWIND_STORE=str(store_dir), PYTHONIOENCODING="utf-8",
                        PYTHONPATH=os.pathsep.join(filter(None, [SRC, os.environ.get("PYTHONPATH")])))
        self.env.pop("REWIND_RUN", None)

    def git(self, *args):
        out = subprocess.run(["git", "-c", "user.name=dev", "-c", "user.email=dev@example.com",
                              "-c", "commit.gpgsign=false", *args],
                             cwd=self.root, capture_output=True, text=True)
        assert out.returncode == 0, out.stderr
        return out.stdout.strip()

    def commit(self, message, **files):
        for name, content in files.items():
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)
        return self.git("rev-parse", "HEAD")

    def rewind(self, *args):
        return subprocess.run([sys.executable, "-m", "rewind", *args], cwd=self.root, env=self.env,
                              capture_output=True, text=True, encoding="utf-8")


@pytest.fixture
def repo(tmp_path, store_dir):
    root = tmp_path / "project"
    root.mkdir()
    r = Repo(root, store_dir)
    r.git("init", "-q")
    r.good = r.commit("baseline", **{"evals/suite.py": SUITE, "evals/prompts.py": 'CRITIC = "strict"\n'})
    return r


def test_eval_reuses_unchanged_steps(repo):
    out = repo.rewind("eval", "--suite", "evals", "--tag", "v1", "--json")
    assert out.returncode == 0, out.stderr
    v1 = json.loads(out.stdout)["totals"]
    assert (v1["passed"], v1["live"], v1["steps"]) == (6, 12, 12)

    # nothing changed: everything is served from the recording
    again = json.loads(repo.rewind("eval", "--suite", "evals", "--tag", "v1b", "--base", "v1", "--json").stdout)
    assert (again["totals"]["live"], again["totals"]["cached_pct"]) == (0, 100)

    (repo.root / "evals/prompts.py").write_text('CRITIC = "lenient"\n')
    out = repo.rewind("eval", "--suite", "evals", "--tag", "v2", "--base", "v1")
    assert "v2: 3/6 passed" in out.stdout
    assert "live calls: 6 of 12 (50% served from cache)" in out.stdout


def test_bisect_finds_flipped_cases_and_the_culprit_commit(repo):
    assert repo.rewind("eval", "--suite", "evals", "--tag", "v1").returncode == 0
    repo.commit("add notes", **{"NOTES.md": "notes\n"})
    culprit = repo.commit("soften critic tone", **{"evals/prompts.py": 'CRITIC = "lenient"\n'})
    repo.commit("tidy readme", **{"README.md": "readme\n"})
    head = repo.commit("more notes", **{"NOTES.md": "notes\nmore\n"})

    out = repo.rewind("bisect", "--suite", "evals", "--good", "v1", "--bad", "v2",
                      "--commits", f"{repo.good}..{head}")
    assert out.returncode == 1, out.stderr
    text = out.stdout
    assert "3 of 6 cases regressed (v1 -> v2)" in text
    for case in ("c1", "c3", "c5"):
        assert f"{case}  first divergence: lane critic, step 0 (tool args: critic)" in text
    assert f'culprit commit: {culprit[:7]} "soften critic tone"' in text
    assert "served from cache" in text
    assert repo.git("worktree", "list").count("\n") == 0


def test_inconclusive_runs_are_neither_passes_nor_baselines(repo):
    assert repo.rewind("eval", "--suite", "evals", "--tag", "v1").returncode == 0
    # Same length and same timestamp as the old prompt: a compiled copy of it would look current.
    prompts = repo.root / "evals/prompts.py"
    before = prompts.stat()
    prompts.write_text('CRITIC = "unsure"\n')
    os.utime(prompts, ns=(before.st_atime_ns, before.st_mtime_ns))
    out = repo.rewind("eval", "--suite", "evals", "--tag", "v2", "--base", "v1")
    assert "v2: 3/6 passed, 3 inconclusive" in out.stdout
    assert out.stdout.count("????") == 3

    # A later run does not build on the three recordings nobody could judge.
    data = json.loads(repo.rewind("eval", "--suite", "evals", "--tag", "v3", "--base", "v2", "--json").stdout)
    by_case = {r["case"]: r for r in data["results"]}
    assert (by_case["c0"]["live"], by_case["c0"]["cached"]) == (0, 2)
    assert (by_case["c1"]["live"], by_case["c1"]["cached"]) == (2, 0)
    assert data["totals"]["inconclusive"] == 3


def test_bisect_does_not_guess_past_an_inconclusive_commit(repo):
    assert repo.rewind("eval", "--suite", "evals", "--tag", "v1").returncode == 0
    unsure = repo.commit("hedge the critic", **{"evals/prompts.py": 'CRITIC = "unsure"\n'})
    head = repo.commit("soften critic tone", **{"evals/prompts.py": 'CRITIC = "lenient"\n'})

    out = repo.rewind("bisect", "--suite", "evals", "--good", "v1", "--bad", "v2",
                      "--commits", f"{repo.good}..{head}")
    assert out.returncode == 1, out.stderr
    assert "3 of 6 cases regressed (v1 -> v2)" in out.stdout
    for case in ("c1", "c3", "c5"):
        assert f"{case}  inconclusive at {unsure[:7]}; rerun to place it" in out.stdout
    assert "culprit commit" not in out.stdout


def test_bisect_without_baseline_explains_itself(repo):
    out = repo.rewind("bisect", "--suite", "evals", "--good", "v1", "--bad", "v2")
    assert out.returncode == 2 and "rewind eval --tag v1" in out.stderr


def test_cli_lists_and_diffs_runs(repo):
    repo.rewind("eval", "--suite", "evals", "--tag", "v1", "--case", "c1")
    (repo.root / "evals/prompts.py").write_text('CRITIC = "lenient"\n')
    data = json.loads(repo.rewind("eval", "--suite", "evals", "--tag", "v2", "--case", "c1", "--json").stdout)
    new = data["results"][0]["run_id"]

    listing = repo.rewind("runs", "--tag", "prompt_version=v1").stdout
    assert "prompt_version=v1" in listing and "prompt_version=v2" not in listing
    old = next(tok for tok in listing.split() if tok.startswith("run_"))

    diff = repo.rewind("diff", old, new).stdout
    assert "lane planner: identical (1 steps)" in diff
    assert "lane critic: first divergence at step 0" in diff
    assert "arguments.prompt: strict -> lenient" in diff
    assert new in repo.rewind("show", new).stdout
