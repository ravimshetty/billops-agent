"""Verification agent: re-reads the database after a fix. It never trusts the fixer's word."""
from ..catalog import ACTIONS, check_params
from ..db import session
from ..schemas import VerifyIn


def run(q: VerifyIn) -> dict:
    action = ACTIONS[q.action]
    with session() as s:
        ok, detail = action.verify(s, check_params(action, q.params))
    return {"ok": bool(ok), "detail": detail}
