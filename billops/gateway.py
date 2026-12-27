"""The gateway: login, incident API, authenticated approvals and the web page."""
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from . import experiments, llm, security
from .a2a_client import AgentClient
from .config import AGENT_PORTS, settings
from .db import (A2ACall, Approval, AuditLog, Execution, Incident, ReviewItem, Runbook, User, audit, new_id, session,
                 verify_audit_chain)
from .graph import Orchestrator, checkpointer, valid_approvals, variant_for

log = logging.getLogger("billops.gateway")
COOKIE = "billops_session"


@asynccontextmanager
async def lifespan(app: FastAPI):
    with checkpointer() as cp:
        app.state.orch = Orchestrator(AgentClient(), cp)
        app.state.pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="incident")
        recover(app)
        yield
        app.state.pool.shutdown(wait=True, cancel_futures=True)
        app.state.orch.c.close()


def recover(app: FastAPI) -> None:
    """After a crash, continue anything that was mid-flight or fully approved."""
    with session() as s:
        rows = list(s.scalars(select(Incident).where(Incident.status.in_(["running", "awaiting_approval"]))))
    for i in rows:
        if i.status == "running":
            app.state.pool.submit(app.state.orch.retry, i.id)
        else:
            resume_if_decided(app, i)


def resume_if_decided(app: FastAPI, inc: Incident) -> bool:
    names, rejected = valid_approvals(inc.id, inc.plan_hash)
    if rejected or len(names) >= inc.approvals_required:
        app.state.pool.submit(app.state.orch.resume, inc.id)
        return True
    return False


app = FastAPI(title="BillOps gateway", lifespan=lifespan)
PAGE = Path(__file__).parent / "static" / "index.html"


@app.middleware("http")
async def protect(request: Request, call_next):
    # Cross-site pages cannot set a custom header, so this stops forged form posts.
    if request.method == "POST" and request.headers.get("x-billops") != "1":
        return Response("missing X-BillOps header", 403)
    r = await call_next(request)
    r.headers["X-Content-Type-Options"] = "nosniff"
    r.headers["X-Frame-Options"] = "DENY"
    r.headers["Referrer-Policy"] = "no-referrer"
    if not request.url.path.startswith(("/docs", "/openapi")):
        r.headers["Content-Security-Policy"] = ("default-src 'self'; style-src 'self' 'unsafe-inline'; "
                                                "script-src 'self' 'unsafe-inline'; frame-ancestors 'none'")
    return r


# --------------------------------------------------------------------- auth
def current_user(request: Request) -> User:
    try:
        name = security.verify_session(request.cookies.get(COOKIE, ""))
    except security.AuthError:
        raise HTTPException(401, "please log in")
    with session() as s:
        u = s.get(User, name)
    if not u or not u.active:
        raise HTTPException(401, "please log in")
    return u


def role(*allowed: str):
    def dep(u: User = Depends(current_user)) -> User:
        if u.role not in allowed:
            raise HTTPException(403, f"needs role: {' or '.join(allowed)}")
        return u
    return dep


Staff = Depends(role("engineer", "approver"))
Approver = Depends(role("approver"))
Anyone = Depends(current_user)


class Login(BaseModel):
    username: str = Field(max_length=64)
    password: str = Field(max_length=200)


@app.post("/api/login")
def login(body: Login, response: Response):
    try:
        u = security.check_password(body.username, body.password)
    except security.AuthError as e:
        audit("", body.username, "login_failed")
        raise HTTPException(401, str(e))
    response.set_cookie(COOKIE, security.mint_session(u.username), httponly=True, samesite="strict",
                        secure=settings.cookie_secure, max_age=1800)
    audit("", u.username, "login")
    return {"username": u.username, "role": u.role}


@app.post("/api/logout")
def logout(response: Response):
    response.delete_cookie(COOKIE)
    return {}


@app.get("/api/me")
def me(u: User = Anyone):
    return {"username": u.username, "role": u.role, "env": settings.billops_env, "llm": llm.engine_name()}


# ---------------------------------------------------------------- incidents
class NewIncident(BaseModel):
    title: str = Field(min_length=3, max_length=200)
    description: str = Field(min_length=3, max_length=8000)
    source: str = Field(default="", max_length=120)


@app.post("/api/incidents", status_code=202)
def create_incident(body: NewIncident, u: User = Staff):
    iid = new_id("INC")
    with session() as s:
        s.add(Incident(id=iid, title=body.title, description=body.description, source=body.source,
                       created_by=u.username, variant=variant_for(iid)))
    audit(iid, u.username, "created", {"title": body.title})
    app.state.pool.submit(app.state.orch.start, iid, body.title, body.description, variant_for(iid))
    return {"id": iid}


def _row(i: Incident) -> dict:
    return {k: getattr(i, k) for k in ("id", "title", "status", "code", "confidence", "route", "variant", "created_by",
                                       "created_at", "updated_at")}


@app.get("/api/incidents")
def list_incidents(u: User = Anyone):
    with session() as s:
        return [_row(i) for i in s.scalars(select(Incident).order_by(Incident.created_at.desc()).limit(100))]


def get_incident(iid: str) -> Incident:
    with session() as s:
        i = s.get(Incident, iid)
    if not i:
        raise HTTPException(404, "no such incident")
    return i


@app.get("/api/incidents/{iid}")
def incident_detail(iid: str, u: User = Anyone):
    i, st = get_incident(iid), app.state.orch.state(iid)
    with session() as s:
        calls = [{"agent": c.agent, "state": c.state, "ms": c.latency_ms, "task_id": c.task_id, "at": c.created_at,
                  "request": c.request, "response": c.response}
                 for c in s.scalars(select(A2ACall).where(A2ACall.incident_id == iid).order_by(A2ACall.id))]
        votes = [{"username": a.username, "decision": a.decision, "comment": a.comment, "at": a.created_at}
                 for a in s.scalars(select(Approval).where(Approval.incident_id == iid).order_by(Approval.id))]
        trail = [{"at": a.ts, "actor": a.actor, "event": a.event, "detail": a.detail}
                 for a in s.scalars(select(AuditLog).where(AuditLog.incident_id == iid).order_by(AuditLog.id))]
        ex = s.scalar(select(Execution).where(Execution.incident_id == iid))
    return {**_row(i), "description": i.description, "source": i.source, "plan": i.plan, "result": i.result,
            "approvals_required": i.approvals_required, "approvals": votes, "a2a_calls": calls, "audit": trail,
            "execution": ex and {"summary": ex.summary, "affected_rows": ex.affected_rows, "by": ex.authorised_by},
            **{k: st.get(k) for k in ("triage", "hits", "impact", "diagnosis", "scores", "decision")}}


class Decision(BaseModel):
    decision: Literal["approve", "reject"]
    totp: str = Field(min_length=6, max_length=8)
    plan_hash: str = Field(min_length=64, max_length=64)  # what the approver's screen showed
    comment: str = Field(default="", max_length=1000)


@app.post("/api/incidents/{iid}/decision")
def decide(iid: str, body: Decision, u: User = Approver):
    i = get_incident(iid)
    if i.status != "awaiting_approval":
        raise HTTPException(409, "this incident is not waiting for approval")
    if i.created_by == u.username:
        raise HTTPException(403, "you cannot approve an incident you created")
    if body.plan_hash != i.plan_hash:
        raise HTTPException(409, "the plan changed, reload the page")
    try:
        security.check_totp(u.username, body.totp)
    except security.AuthError as e:
        audit(iid, u.username, "approval_auth_failed", {"reason": str(e)})
        raise HTTPException(401, str(e))
    try:
        with session() as s:
            s.add(Approval(incident_id=iid, plan_hash=i.plan_hash, username=u.username, decision=body.decision,
                           comment=body.comment))
    except IntegrityError:
        raise HTTPException(409, "you already decided on this plan")
    audit(iid, u.username, body.decision, {"plan_hash": i.plan_hash, "comment": body.comment, "auth": "password+totp"})
    resumed = resume_if_decided(app, i)
    return {"recorded": True, "resumed": resumed}


class Resolution(BaseModel):
    cause: str = Field(min_length=10, max_length=1500)
    fix: str = Field(min_length=10, max_length=1500)


@app.post("/api/incidents/{iid}/resolve")
def resolve(iid: str, body: Resolution, u: User = Staff):
    """An engineer fixed it by hand. The knowledge base learns the cause and fix.

    Learned runbooks never carry an automated action: they inform, they cannot execute.
    """
    i = get_incident(iid)
    if i.status not in ("escalated", "failed"):
        raise HTTPException(409, "only escalated incidents can be resolved by hand")
    rid = new_id("RB")
    with session() as s:
        s.add(Runbook(id=rid, code=i.code or "OTHER", title=re.sub(r"\s+", " ", i.title), action="", origin="learned",
                      body=f"Cause: {body.cause} Fix: {body.fix}"))
        row = s.get(Incident, iid)
        row.status, row.result = "resolved", {"summary": f"Resolved by {u.username}; learned as {rid}"}
    audit(iid, u.username, "resolved_by_hand", {"runbook": rid})
    return {"runbook": rid}


@app.post("/api/incidents/{iid}/retry", status_code=202)
def retry(iid: str, u: User = Staff):
    if get_incident(iid).status != "failed":
        raise HTTPException(409, "only failed incidents can be retried")
    audit(iid, u.username, "retry")
    app.state.pool.submit(app.state.orch.retry, iid)
    return {}


# ------------------------------------------------- review, experiments, health
@app.get("/api/reviews")
def reviews(u: User = Anyone):
    with session() as s:
        return [{"id": r.id, "incident_id": r.incident_id, "title": i.title, "reason": r.reason,
                 "judge_score": r.judge_score, "label": r.label, "reviewer": r.reviewer}
                for r, i in s.execute(select(ReviewItem, Incident).join(Incident).order_by(ReviewItem.id.desc()).limit(100))]


class Review(BaseModel):
    label: Literal["pass", "fail"]
    notes: str = Field(default="", max_length=1000)


@app.post("/api/reviews/{rid}")
def label_review(rid: int, body: Review, u: User = Staff):
    with session() as s:
        r = s.get(ReviewItem, rid)
        if not r:
            raise HTTPException(404, "no such review")
        r.label, r.notes, r.reviewer = body.label, body.notes, u.username
        iid = r.incident_id
    audit(iid, u.username, "reviewed", {"label": body.label})
    return {}


@app.get("/api/experiments")
def experiment_report(u: User = Anyone):
    return experiments.report()


@app.get("/api/agents")
async def agents(u: User = Anyone):
    out = []
    async with httpx.AsyncClient(timeout=3, trust_env=False) as c:
        for name in AGENT_PORTS:
            url = settings.agent_url(name)
            try:
                card = (await c.get(f"{url}/.well-known/agent-card.json")).json()
                out.append({"name": name, "up": True, "url": url, "description": card["description"]})
            except (httpx.HTTPError, KeyError, ValueError):
                out.append({"name": name, "up": False, "url": url, "description": ""})
    return out


@app.get("/api/audit/verify")
def audit_check(u: User = Anyone):
    ok, n = verify_audit_chain()
    return {"intact": ok, "entries": n}


@app.get("/health")
def health():
    return {"ok": True}


@app.get("/", include_in_schema=False)
def page():
    return FileResponse(PAGE)
