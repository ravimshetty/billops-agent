"""The orchestrator: a LangGraph state machine whose nodes call A2A agents.

  triage -> knowledge + impact (parallel) -> diagnose -> dry_run -> evaluate -> route
     route = auto      -> execute -> verify -> END
     route = approval  -> wait_for_human (interrupt) -> execute | escalate
     route = escalate  -> escalate -> END

State is checkpointed after every node, so a paused or crashed run resumes
where it stopped, even days later and in a new process.
"""
import hashlib
import random
import threading
from contextlib import contextmanager
from typing import TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt
from sqlalchemy import select

from . import policy, security
from .a2a_client import AgentClient
from .config import settings
from .db import Approval, Incident, ReviewItem, User, audit, session
from .schemas import Diagnosis, Hit, Impact, Knowledge, Plan, Scores, Triage


class State(TypedDict, total=False):
    ticket: dict
    variant: str
    triage: dict
    hits: list
    impact: dict
    diagnosis: dict
    plan: dict | None
    task: dict  # the remediation task waiting in AUTH_REQUIRED
    dry_run_error: str
    scores: dict
    decision: dict
    approvers: list
    approved: bool
    execution: dict
    verification: dict


def variant_for(incident_id: str) -> str:
    """Check 6: stable 50/50 assignment, no state needed."""
    return "AB"[hashlib.sha256(f"diagnosis-v1:{incident_id}".encode()).digest()[0] & 1]


def set_incident(incident_id: str, **values) -> None:
    with session() as s:
        inc = s.get(Incident, incident_id)
        for k, v in values.items():
            setattr(inc, k, v)


def valid_approvals(incident_id: str, plan_hash: str) -> tuple[list[str], bool]:
    """Read decisions from the database; never from whatever resumed the graph."""
    with session() as s:
        rows = s.execute(select(Approval.username, Approval.decision).join(User, User.username == Approval.username)
                         .where(Approval.incident_id == incident_id, Approval.plan_hash == plan_hash,
                                User.active, User.role == "approver")).all()
    return sorted(r.username for r in rows if r.decision == "approve"), any(r.decision == "reject" for r in rows)


class Orchestrator:
    def __init__(self, client: AgentClient, checkpointer):
        self.c = client
        self._guard, self._locks = threading.Lock(), {}
        g = StateGraph(State)
        for node, fn in {"triage_agent": self.triage, "knowledge_agent": self.knowledge, "impact_agent": self.impact,
                         "diagnosis_agent": self.diagnose, "dry_run": self.dry_run, "evaluator_agent": self.evaluate,
                         "policy_router": self.route, "wait_for_human": self.wait_for_human, "execute": self.execute,
                         "verify": self.verify, "escalate": self.escalate}.items():
            g.add_node(node, fn)
        g.add_edge(START, "triage_agent")
        g.add_edge("triage_agent", "knowledge_agent")  # these two run in parallel
        g.add_edge("triage_agent", "impact_agent")
        g.add_edge(["knowledge_agent", "impact_agent"], "diagnosis_agent")
        g.add_edge("diagnosis_agent", "dry_run")
        g.add_edge("dry_run", "evaluator_agent")
        g.add_edge("evaluator_agent", "policy_router")
        g.add_conditional_edges("policy_router", lambda s: s["decision"]["route"],
                                {"auto": "execute", "approval": "wait_for_human", "escalate": "escalate"})
        g.add_conditional_edges("wait_for_human", lambda s: "execute" if s["approved"] else "escalate",
                                ["execute", "escalate"])
        g.add_edge("execute", "verify")
        g.add_edge("verify", END)
        g.add_edge("escalate", END)
        self.graph = g.compile(checkpointer=checkpointer)

    # ------------------------------------------------------------- nodes
    def triage(self, st: State):
        iid = st["ticket"]["incident_id"]
        t = Triage(**self.c.call("triage", st["ticket"], iid).data)
        set_incident(iid, code=t.code)
        audit(iid, "agent:triage", "classified", {"code": t.code, "confidence": t.confidence, "suspicious": t.suspicious})
        return {"triage": t.model_dump()}

    def knowledge(self, st: State):
        iid = st["ticket"]["incident_id"]
        k = Knowledge(**self.c.call("knowledge", {"ticket": st["ticket"], "code": st["triage"]["code"]}, iid).data)
        return {"hits": [h.model_dump() for h in k.hits]}

    def impact(self, st: State):
        iid = st["ticket"]["incident_id"]
        r = self.c.call("impact", {"code": st["triage"]["code"], "entities": st["triage"]["entities"]}, iid)
        return {"impact": Impact(**r.data).model_dump()}

    def diagnose(self, st: State):
        iid = st["ticket"]["incident_id"]
        d = Diagnosis(**self.c.call("diagnosis", {k: st[k] for k in ("ticket", "triage", "hits", "impact", "variant")},
                                    iid).data)
        set_incident(iid, confidence=d.confidence)
        audit(iid, "agent:diagnosis", "diagnosed", {"runbook": d.runbook_id, "confidence": d.confidence, "caps": d.caps})
        return {"diagnosis": d.model_dump()}

    def dry_run(self, st: State):
        iid, d = st["ticket"]["incident_id"], st["diagnosis"]
        if not d["action"]:
            return {"plan": None}
        r = self.c.call("remediation", {"incident_id": iid, "action": d["action"], "params": d["params"]}, iid,
                        expect=("auth_required", "rejected"))
        if r.state == "rejected":
            audit(iid, "agent:remediation", "dry_run_refused", r.data)
            return {"plan": None, "dry_run_error": r.data["error"]}
        plan = Plan(**r.data).model_dump()
        set_incident(iid, plan=plan, plan_hash=plan["plan_hash"])
        audit(iid, "agent:remediation", "plan_proposed", {"plan_hash": plan["plan_hash"], "summary": plan["summary"]})
        return {"plan": plan, "task": {"task_id": r.task_id, "context_id": r.context_id}}

    def evaluate(self, st: State):
        iid = st["ticket"]["incident_id"]
        r = self.c.call("evaluator", {"ticket": st["ticket"], "code": st["triage"]["code"], "hits": st["hits"],
                                      "diagnosis": st["diagnosis"]["text"], "facts": st["impact"]["facts"]}, iid)
        return {"scores": Scores(**r.data).model_dump()}

    def route(self, st: State):
        iid = st["ticket"]["incident_id"]
        scores = Scores(**st["scores"])
        d = policy.decide(Triage(**st["triage"]), Diagnosis(**st["diagnosis"]),
                          Plan(**st["plan"]) if st.get("plan") else None, scores)
        if st.get("dry_run_error"):
            d["reasons"].append(st["dry_run_error"])
        set_incident(iid, route=d["route"], quality=scores.overall, approvals_required=d["approvals_required"],
                     status={"approval": "awaiting_approval", "escalate": "escalated"}.get(d["route"], "running"))
        audit(iid, "policy", "routed", d)
        self._queue_review(iid, scores, st)
        return {"decision": d}

    @staticmethod
    def _queue_review(iid: str, scores: Scores, st: State) -> None:
        """Check 5: flagged, uncertain and a random sample of answers go to people."""
        why = ("evaluator score is low" if scores.overall < settings.quality_threshold else
               "manipulative ticket text" if st["triage"]["suspicious"] else
               "low confidence" if st["diagnosis"]["confidence"] < settings.approval_threshold else
               "random sample" if random.random() < settings.review_sample_rate else "")
        if why:
            with session() as s:
                if not s.scalar(select(ReviewItem.id).where(ReviewItem.incident_id == iid)):
                    s.add(ReviewItem(incident_id=iid, reason=why, judge_score=scores.overall))

    def wait_for_human(self, st: State):
        iid, h = st["ticket"]["incident_id"], st["plan"]["plan_hash"]
        while True:
            interrupt({"incident_id": iid, "plan_hash": h})  # pauses; the node re-runs on resume
            approvers, rejected = valid_approvals(iid, h)
            if rejected:
                return {"approved": False}
            if len(approvers) >= st["decision"]["approvals_required"]:
                return {"approved": True, "approvers": approvers}

    def execute(self, st: State):
        iid, plan = st["ticket"]["incident_id"], st["plan"]
        auto = st["decision"]["route"] == "auto"
        who = ["policy:auto"] if auto else st["approvers"]
        payload = {"incident_id": iid, "action": plan["action"], "params": plan["params"], "plan_hash": plan["plan_hash"],
                   "approval_token": security.mint_approval_token(iid, plan["plan_hash"], who, "auto" if auto else "human")}
        set_incident(iid, status="running")
        ok = ("completed", "rejected", "auth_required")
        try:  # continue the same A2A task that is waiting in AUTH_REQUIRED
            r = self.c.call("remediation", payload, iid, **st["task"], expect=ok)
        except Exception:  # agent restarted and forgot the task: the signed plan still stands on its own
            r = self.c.call("remediation", payload, iid, expect=ok)
        done = r.state == "completed"
        audit(iid, "agent:remediation", "executed" if done else "execution_refused", {**r.data, "authorised_by": who})
        return {"execution": {"ok": done, **r.data}}

    def verify(self, st: State):
        iid, ex = st["ticket"]["incident_id"], st["execution"]
        if ex["ok"]:
            v = self.c.call("verification", {"action": st["plan"]["action"], "params": st["plan"]["params"]}, iid).data
        else:
            v = {"ok": False, "detail": ex["error"]}
        audit(iid, "agent:verification", "verified" if v["ok"] else "verification_failed", v)
        set_incident(iid, status="resolved" if v["ok"] else "escalated",
                     result={"summary": ex.get("summary", ""), "verification": v["detail"]})
        return {"verification": v}

    def escalate(self, st: State):
        iid = st["ticket"]["incident_id"]
        why = "rejected by an approver" if st.get("approved") is False else "; ".join(st["decision"]["reasons"])
        set_incident(iid, status="escalated", result={"summary": f"Handed to an engineer: {why}"})
        audit(iid, "orchestrator", "escalated", {"why": why})
        return {}

    # ------------------------------------------------------------ driving
    @staticmethod
    def _cfg(iid: str) -> dict:
        return {"configurable": {"thread_id": iid}}

    def _lock(self, iid: str) -> threading.RLock:
        with self._guard:
            return self._locks.setdefault(iid, threading.RLock())

    def start(self, incident_id: str, title: str, description: str, variant: str) -> dict:
        with self._lock(incident_id):
            return self._run(incident_id, {"variant": variant, "ticket": {
                "incident_id": incident_id, "title": title, "description": description}})

    def resume(self, incident_id: str) -> dict:
        """Safe to call twice: two approvers can click at the same moment."""
        with self._lock(incident_id):
            if "wait_for_human" not in self.graph.get_state(self._cfg(incident_id)).next:
                return self.state(incident_id)
            return self._run(incident_id, Command(resume=True))

    def retry(self, incident_id: str) -> dict:
        """Continue a crashed or failed run from its last checkpoint."""
        set_incident(incident_id, status="running")
        if not self.graph.get_state(self._cfg(incident_id)).values:
            with session() as s:
                i = s.get(Incident, incident_id)
            return self.start(i.id, i.title, i.description, i.variant)
        with self._lock(incident_id):
            return self._run(incident_id, None)

    def _run(self, iid: str, arg) -> dict:
        try:
            return self.graph.invoke(arg, self._cfg(iid))
        except Exception as e:
            set_incident(iid, status="failed", result={"summary": str(e)[:300]})
            audit(iid, "orchestrator", "run_failed", {"error": str(e)[:300]})
            return self.state(iid)

    def state(self, incident_id: str) -> dict:
        return self.graph.get_state(self._cfg(incident_id)).values


@contextmanager
def checkpointer():
    """LangGraph's own tables, in the same database as everything else."""
    url = settings.database_url
    if url.startswith("sqlite"):
        from langgraph.checkpoint.sqlite import SqliteSaver
        with SqliteSaver.from_conn_string(url.removeprefix("sqlite:///")) as cp:
            cp.conn.execute("PRAGMA busy_timeout=20000")
            cp.setup()
            yield cp
    else:
        from langgraph.checkpoint.postgres import PostgresSaver
        from psycopg.rows import dict_row
        from psycopg_pool import ConnectionPool
        with ConnectionPool(url.replace("+psycopg", ""), max_size=10,
                            kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row}) as pool:
            cp = PostgresSaver(pool)
            cp.setup()
            yield cp
