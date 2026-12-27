"""Remediation agent: the only agent that changes billing data.

propose(): read-only dry run that returns a fingerprinted plan.
execute(): runs that plan only with a valid approval token. It trusts nobody,
including the gateway's routing: risk rules are checked again here.
"""
from sqlalchemy import select

from .. import security
from ..catalog import ACTIONS, APPROVALS_BY_RISK, PreconditionFailed, check_params
from ..db import Execution, session
from ..schemas import Plan, RemediationIn


def _plan(s, q: RemediationIn):
    action = ACTIONS.get(q.action)
    if not action:
        raise PreconditionFailed(f"unknown action {q.action!r}")
    params = check_params(action, q.params)
    pv = action.preview(s, params)
    core = {"incident_id": q.incident_id, "action": action.key, "params": params,
            "affected_rows": pv.affected_rows, "state_digest": pv.digest}
    return action, pv, Plan(**core, title=action.title, risk=action.risk, summary=pv.summary,
                            sql=action.sql, plan_hash=security.plan_hash(core))


def propose(q: RemediationIn) -> Plan:
    with session() as s:
        return _plan(s, q)[2]


def execute(q: RemediationIn) -> dict:
    claims = security.verify_approval_token(q.approval_token)
    if claims["incident_id"] != q.incident_id or claims["plan_hash"] != q.plan_hash:
        raise security.AuthError("approval was given for a different plan")
    with session() as s:
        # Preview and change see one consistent snapshot; a concurrent write aborts us.
        s.connection(execution_options={"isolation_level": "SERIALIZABLE"})
        done = s.scalar(select(Execution).where(Execution.incident_id == q.incident_id,
                                                Execution.plan_hash == q.plan_hash))
        if done:  # a retry after a crash: report, do not run twice
            return {"summary": done.summary, "affected_rows": done.affected_rows, "replayed": True}
        if s.scalar(select(Execution.id).where(Execution.token_id == claims["jti"])):
            raise security.AuthError("approval token already used")
        action, pv, plan = _plan(s, q)
        if plan.plan_hash != q.plan_hash:
            raise PreconditionFailed("billing data changed after approval; a new approval is needed")
        need = APPROVALS_BY_RISK[action.risk]
        if claims["mode"] == "auto":
            if need:
                raise security.AuthError(f"{action.risk}-risk action cannot run without human approval")
        elif len(set(claims["approvers"])) < max(1, need):
            raise security.AuthError(f"{need} different approvers are required")
        summary = action.apply(s, plan.params)
        s.add(Execution(incident_id=q.incident_id, plan_hash=q.plan_hash, token_id=claims["jti"],
                        authorised_by=claims["approvers"], affected_rows=pv.affected_rows,
                        before_image=pv.before, summary=summary))
        return {"summary": summary, "affected_rows": pv.affected_rows, "replayed": False}
