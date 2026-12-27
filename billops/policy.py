"""Routing: plain code, not an LLM, so every decision can be explained and tested."""
from .catalog import APPROVALS_BY_RISK
from .config import settings
from .schemas import Diagnosis, Plan, Scores, Triage


def decide(triage: Triage, diagnosis: Diagnosis, plan: Plan | None, scores: Scores) -> dict:
    """Returns {route: auto|approval|escalate, approvals_required, reasons}."""
    conf, reasons = diagnosis.confidence, []
    if plan is None or conf < settings.approval_threshold:
        reasons = diagnosis.caps or [f"confidence {conf:.2f} is below {settings.approval_threshold:.2f}"]
        if diagnosis.action and plan is None:
            reasons = ["the dry run refused the action", *diagnosis.caps]
        return {"route": "escalate", "approvals_required": 0, "reasons": reasons}

    need = APPROVALS_BY_RISK[plan.risk]
    if need:
        reasons.append(f"{plan.risk}-risk action needs {need} approver{'s' if need > 1 else ''}")
    if conf < settings.auto_threshold:
        reasons.append(f"confidence {conf:.2f} is below {settings.auto_threshold:.2f}")
    if triage.suspicious:
        reasons.append("ticket text looks manipulative: " + ", ".join(triage.suspicious))
    if scores.overall < settings.quality_threshold:
        reasons.append(f"evaluator score {scores.overall:.2f} is below {settings.quality_threshold:.2f}")
    if "offline-fallback" in (triage.engine, diagnosis.engine, scores.engine):
        reasons.append("the language model was unavailable")
    if reasons:
        return {"route": "approval", "approvals_required": max(1, need), "reasons": reasons}
    return {"route": "auto", "approvals_required": 0,
            "reasons": [f"low risk and confidence {conf:.2f}"]}
