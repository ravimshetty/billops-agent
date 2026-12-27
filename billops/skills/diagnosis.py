"""Diagnosis agent (the generation half of RAG): cause, runbook choice, confidence.

The model writes the explanation and picks a runbook id. Code does the rest:
the id must be one that was retrieved, the action comes from the runbook, the
parameters come from regex-extracted entities, and confidence is computed from
evidence rather than taken from the model.
"""
from pydantic import BaseModel, Field

from .. import llm, prompts
from ..catalog import ACTIONS
from ..schemas import Diagnosis, DiagnosisIn


class _LLMDiagnosis(BaseModel):
    runbook_id: str | None
    text: str = Field(min_length=10, max_length=1500)


def _offline(q: DiagnosisIn) -> tuple[str | None, str]:
    hit = next((h for h in q.hits if h.code == q.triage.code), None)
    if not hit:
        return None, "No runbook matches this incident. An engineer needs to investigate."
    cause, _, fix = hit.body.partition("Fix:")
    cause = cause.replace("Cause:", "").strip()
    fix = f"Fix: {fix.strip()}" if fix else ""
    if q.variant == "B":
        return hit.id, " ".join(["Database check:", *q.impact.facts, "Cause:", cause, fix]).strip()
    return hit.id, f"{cause} {fix}".strip()


def run(q: DiagnosisIn) -> Diagnosis:
    engine = llm.engine_name()
    if llm.enabled():
        try:
            r = llm.ask(prompts.DIAGNOSIS_VARIANTS[q.variant], "\n".join([
                llm.fence("ticket", q.ticket.text), f"Triage code: {q.triage.code}",
                *(llm.fence("runbook", f"id: {h.id}\ncode: {h.code}\ntitle: {h.title}\n{h.body}") for h in q.hits),
                llm.fence("database_facts", "\n".join(q.impact.facts))]), _LLMDiagnosis)
            rid, text = r.runbook_id, r.text
        except llm.LLMUnavailable:
            (rid, text), engine = _offline(q), "offline-fallback"
    else:
        rid, text = _offline(q)

    hit = next((h for h in q.hits if h.id == rid), None)  # unknown ids are dropped here
    if not hit:
        return Diagnosis(runbook_id=None, text=text, confidence=0, caps=["no matching runbook"], engine=engine)

    conf, caps = 0.45 * q.triage.confidence + 0.55 * hit.score, []

    def cap(limit: float, why: str):
        nonlocal conf
        conf = min(conf, limit)
        caps.append(why)

    action = ACTIONS.get(hit.action)
    params = {}
    if hit.code != q.triage.code:
        cap(0.50, "runbook and triage disagree")
    if q.impact.corroborated is False:
        cap(0.40, "billing data contradicts the ticket")
    if action:
        for name in action.params:
            values = q.triage.entities.get(name, [])
            if len(values) == 1:
                params[name] = values[0]
            else:
                cap(0.50, f"ticket names {'several' if values else 'no'} {name}")
        if len(params) != len(action.params):
            action, params = None, {}
    else:
        cap(0.65, "runbook has no automated action")
    return Diagnosis(runbook_id=hit.id, text=text, action=action.key if action else "", params=params,
                     confidence=round(conf, 3), caps=caps, engine=engine)
