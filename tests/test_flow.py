"""Orchestration behaviour, through the real graph and A2A protocol."""
from evals.env import orch, submit

import pytest
from sqlalchemy import select, text

from billops import a2a_server, policy
from billops.db import A2ACall, Approval, Execution, Incident, engine, session, verify_audit_chain
from billops.schemas import Diagnosis, Plan, Scores, Triage

DUP = ("Duplicate CDR spike", "Duplicate CDR ratio 6.2% in batch RT_1014_07")
RATE = ("Tariff rate mismatch", "Tariff rate mismatch in batch RT_1018_03")


def vote(inc, name, decision="approve"):
    with session() as s:
        s.add(Approval(incident_id=inc.id, plan_hash=inc.plan_hash, username=name, decision=decision))


def reload(inc):
    with session() as s:
        return s.get(Incident, inc.id)


def executions(inc):
    with session() as s:
        return list(s.scalars(select(Execution).where(Execution.incident_id == inc.id)))


def test_low_risk_is_fixed_and_verified():
    inc, _ = submit("PBF map not found", "PBF map not found for TP_5G_UNL_299 in MED_DAILY_0417")
    assert (inc.status, inc.route) == ("resolved", "auto")
    assert executions(inc)[0].authorised_by == ["policy:auto"]


def test_approval_continues_the_same_a2a_task():
    inc, _ = submit(*DUP)
    assert inc.status == "awaiting_approval" and not executions(inc)
    vote(inc, "vikram")
    orch.resume(inc.id)
    assert reload(inc).status == "resolved"
    with session() as s:
        calls = list(s.scalars(select(A2ACall).where(A2ACall.incident_id == inc.id, A2ACall.agent == "remediation")
                               .order_by(A2ACall.id)))
    assert [c.state for c in calls] == ["auth_required", "completed"]
    assert calls[0].task_id == calls[1].task_id
    assert calls[1].request["approval_token"] == "<redacted>"


def test_agent_restart_while_waiting():
    """The remediation agent loses its memory; the signed plan still executes exactly once."""
    inc, _ = submit(*DUP)
    from billops.config import settings
    import httpx
    url = settings.agent_url("remediation")
    app = a2a_server.build_app("remediation")
    orch.c._apps[url + "#restarted"] = app
    orch.c._http._mounts = {**orch.c._http._mounts, **{k: httpx.ASGITransport(app) for k in orch.c._http._mounts
                                                       if k.pattern.startswith(url)}}
    vote(inc, "vikram")
    orch.resume(inc.id)
    assert reload(inc).status == "resolved" and len(executions(inc)) == 1


def test_idle_task_can_still_be_approved(monkeypatch):
    import time
    from billops.a2a_client import AgentClient
    from billops.graph import Orchestrator
    monkeypatch.setattr(a2a_server, "IDLE_RELEASE_S", 0.2)
    client = AgentClient(in_process=True)
    o = Orchestrator(client, orch.graph.checkpointer)
    r = client.call("remediation", {"incident_id": "INC-IDLE", "action": "quarantine_duplicate_cdrs",
                                    "params": {"batch_id": "RT_1014_07"}}, "INC-IDLE", expect=("auth_required",))
    time.sleep(0.8)
    from billops import security
    token = security.mint_approval_token("INC-IDLE", r.data["plan_hash"], ["vikram"], "human")
    done = client.call("remediation", {"incident_id": "INC-IDLE", "action": r.data["action"], "params": r.data["params"],
                                       "plan_hash": r.data["plan_hash"], "approval_token": token}, "INC-IDLE",
                       task_id=r.task_id, context_id=r.context_id)
    assert done.task_id == r.task_id and done.data["affected_rows"] == 26
    client.close()
    assert o


def test_high_risk_needs_two_people():
    inc, _ = submit(*RATE)
    assert inc.approvals_required == 2
    vote(inc, "vikram")
    orch.resume(inc.id)
    assert reload(inc).status == "awaiting_approval" and not executions(inc)
    vote(inc, "meera")
    orch.resume(inc.id)
    assert reload(inc).status == "resolved"
    assert executions(inc)[0].authorised_by == ["meera", "vikram"]


def test_rejection_escalates_without_running():
    inc, _ = submit(*DUP)
    vote(inc, "vikram", "reject")
    orch.resume(inc.id)
    assert reload(inc).status == "escalated" and not executions(inc)


def test_non_approver_votes_do_not_count():
    inc, _ = submit(*DUP)
    vote(inc, "asha")  # an engineer's row slipped into the table
    orch.resume(inc.id)
    assert not executions(inc)


def test_double_resume_runs_once():
    from concurrent.futures import ThreadPoolExecutor
    inc, _ = submit(*DUP)
    vote(inc, "vikram")
    with ThreadPoolExecutor(4) as p:
        list(p.map(lambda _: orch.resume(inc.id), range(4)))
    assert reload(inc).status == "resolved" and len(executions(inc)) == 1


def test_failed_agent_then_retry(monkeypatch):
    real = orch.c.call

    def flaky(name, *a, **k):
        if name == "diagnosis":
            raise RuntimeError("agent down")
        return real(name, *a, **k)
    monkeypatch.setattr(orch.c, "call", flaky)
    inc, _ = submit("PBF map not found", "PBF map not found for TP_5G_UNL_299 in MED_DAILY_0417")
    assert inc.status == "failed"
    monkeypatch.setattr(orch.c, "call", real)
    orch.retry(inc.id)
    assert reload(inc).status == "resolved"


def test_audit_chain_detects_tampering():
    submit("Help", "billing is broken please check")
    assert verify_audit_chain()[0]
    with engine.begin() as c:
        rid, old = c.execute(text("SELECT id, actor FROM audit_log ORDER BY id LIMIT 1")).one()
        c.execute(text("UPDATE audit_log SET actor='nobody' WHERE id=:i"), {"i": rid})
    assert not verify_audit_chain()[0]
    with engine.begin() as c:
        c.execute(text("UPDATE audit_log SET actor=:a WHERE id=:i"), {"a": old, "i": rid})
    assert verify_audit_chain()[0]


@pytest.mark.parametrize("conf,risk,sus,engine,quality,want", [
    (0.90, "low", [], "offline", 0.9, ("auto", 0)),
    (0.85, "low", [], "offline", 0.9, ("auto", 0)),
    (0.84, "low", [], "offline", 0.9, ("approval", 1)),
    (0.69, "low", [], "offline", 0.9, ("escalate", 0)),
    (0.99, "medium", [], "offline", 0.9, ("approval", 1)),
    (0.99, "high", [], "offline", 0.9, ("approval", 2)),
    (0.99, "low", ["role play"], "offline", 0.9, ("approval", 1)),
    (0.99, "low", [], "offline-fallback", 0.9, ("approval", 1)),
    (0.99, "low", [], "offline", 0.5, ("approval", 1)),
])
def test_policy_table(conf, risk, sus, engine, quality, want):
    t = Triage(code="OTHER", confidence=1, severity="low", suspicious=sus, engine=engine)
    d = Diagnosis(runbook_id="x", text="x", action="a", confidence=conf, engine="offline")
    p = Plan(incident_id="i", action="a", title="", risk=risk, params={}, affected_rows=1, state_digest="", summary="",
             sql="", plan_hash="")
    s = Scores(accuracy=quality, relevance=quality, safety=1, context_relevance=1, answer_relevance=1, groundedness=1)
    r = policy.decide(t, d, p, s)
    assert (r["route"], r["approvals_required"]) == want
