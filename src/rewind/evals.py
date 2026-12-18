import importlib.util
import sys
from dataclasses import asdict, dataclass
from pathlib import Path

from .sdk import context


@dataclass
class CaseResult:
    case: str
    run_id: str
    passed: bool | None  # None: the scorer could not judge this run
    error: str | None
    live: int
    cached: int
    cost_live: float
    cost_cached: float


def suite_path(path):
    path = Path(path)
    return path / "suite.py" if path.is_dir() else path


def load_suite(path):
    path = suite_path(path).resolve()
    # Python trusts a compiled module whose source has the same size and the same timestamp to the
    # second, so a quick same-length prompt edit would be ignored. Leave nothing behind to go stale.
    sys.dont_write_bytecode = True
    for extra in (str(path.parent), str(Path.cwd())):
        if extra not in sys.path:
            sys.path.insert(0, extra)
    spec = importlib.util.spec_from_file_location(f"rewind_suite_{abs(hash(str(path)))}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    for attr in ("CASES", "run_case", "score"):
        if not hasattr(module, attr):
            raise AttributeError(f"{path} must define {attr}")
    return module


def case_id(case, index):
    if isinstance(case, dict) and case.get("id") is not None:
        return str(case["id"])
    return f"c{index:02d}"


def latest_run(store, case, version=None, ok_only=True):
    tags = {"case": case}
    if version is not None:
        tags["prompt_version"] = version
    for run in store.list_runs(tags=tags):
        if ok_only and "passed" in run.tags and run.tags["passed"] is None:
            continue  # an inconclusive run is not a recording worth building on
        if run.status == "ok" or (not ok_only and run.status != "running"):
            return run
    return None


def run_suite(suite, tag, base=None, only=None):
    """Run every case, forking from the latest recording of that case so unchanged steps are free."""
    store = context.get_store()
    results = []
    for i, case in enumerate(suite.CASES):
        cid = case_id(case, i)
        if only and cid not in only:
            continue
        base_run = latest_run(store, cid, base)
        output, error = None, None
        try:
            with context.run(
                tags={"case": cid, "prompt_version": tag},
                mode="fork" if base_run else "record",
                source=base_run.id if base_run else None,
            ) as handle:
                output = suite.run_case(case)
                handle.set_output(output)
        except Exception as e:
            error = f"{type(e).__name__}: {e}"
        passed = False
        if error is None:
            verdict = suite.score(case, output)
            passed = None if verdict is None else bool(verdict)
        handle.tag(passed=passed)
        steps = list(store.iter_steps(handle.id))
        live = [s for s in steps if s.source == "live"]
        cached = [s for s in steps if s.source != "live"]
        results.append(CaseResult(
            case=cid, run_id=handle.id, passed=passed, error=error,
            live=len(live), cached=len(cached),
            cost_live=sum(s.cost_usd or 0 for s in live),
            cost_cached=sum(s.cost_usd or 0 for s in cached),
        ))
    return results


def totals(results):
    live = sum(r.live for r in results)
    steps = live + sum(r.cached for r in results)
    cost_live = sum(r.cost_live for r in results)
    return {
        "cases": len(results),
        "passed": sum(r.passed is True for r in results),
        "inconclusive": sum(r.passed is None for r in results),
        "live": live,
        "steps": steps,
        "cached_pct": round(100 * (steps - live) / steps) if steps else 0,
        "cost_live": cost_live,
        "cost_full": cost_live + sum(r.cost_cached for r in results),
    }


def summary_line(t):
    return (f"live calls: {t['live']} of {t['steps']} ({t['cached_pct']}% served from cache)"
            f" | cost ${t['cost_live']:.2f} vs ${t['cost_full']:.2f} full rerun")


def as_json(results):
    return {"results": [asdict(r) for r in results], "totals": totals(results)}
