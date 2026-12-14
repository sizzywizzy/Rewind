"""Eval suite: Lumen's six-phase pipeline over a set of production briefs.

    rewind eval --suite examples/lumen_case_study --tag v1
"""
import adapter  # noqa: F401  (patches Lumen's model client)
import rewind
from core.orchestrator.graph import Orchestrator
from core.orchestrator.state import BudgetState, GlobalState

PROJECT = "PROJ_NEON_NIGHTS"

CASES = [
    {"id": "atl-250k", "budget": 250_000, "locality": "Atlanta, GA", "notes": ""},
    {"id": "la-400k", "budget": 400_000, "locality": "Los Angeles, CA", "notes": "Lean into neon noir."},
    {"id": "nola-180k", "budget": 180_000, "locality": "New Orleans, LA", "notes": "Cast local where possible."},
    {"id": "chi-300k", "budget": 300_000, "locality": "Chicago, IL", "notes": "Night shoots only."},
    {"id": "aus-150k", "budget": 150_000, "locality": "Austin, TX", "notes": "Young audience."},
]


def run_case(case):
    state = GlobalState(
        project_id=PROJECT,
        budget_state=BudgetState(cap=case["budget"]),
        locality=case["locality"],
        director_notes=case["notes"],
        script_context={"locality": case["locality"], "director_notes": case["notes"]},
    )
    orchestrator = Orchestrator()
    for node in orchestrator.nodes:
        with rewind.lane(node.key):
            state = orchestrator.run(state, start=node.key, end=node.key)
        if node.fail_fast and node.fail_fast(state):
            break
    report = state.audience_report
    return {
        "casting": state.casting_status,
        "locked": sorted(c.name for c in state.candidates if c.status == "LOCKED"),
        "compliance": dict(state.compliance_state),
        "tomatometer": report.tomatometer,
        "audience_score": report.audience_score,
        "verdict": report.verdict,
        "screening_source": report.screening_source,
        "assets": {a.asset_id: a.status for a in state.marketing_assets},
        "escalations": len(state.human_escalations),
        "model_use": state.model_use,
    }


def score(case, output):
    scheduled = [s for s in output["assets"].values() if s == "SCHEDULED"]
    return output["casting"] == "LOCKED" and output["verdict"] == "fresh" and len(scheduled) >= 4
