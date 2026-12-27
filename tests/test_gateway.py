"""The HTTP API: login, roles, step-up approval. Agents run in process."""
import time

import pyotp
import pytest
from evals.env import credentials, orch

from billops import gateway
from billops.db import User, session
from billops.seed import RUNBOOKS


@pytest.fixture(scope="module")
def make_client():
    from concurrent.futures import ThreadPoolExecutor
    from fastapi.testclient import TestClient
    gateway.app.state.orch, gateway.app.state.pool = orch, ThreadPoolExecutor(2)

    def make(name=None):  # no `with`: skip lifespan, we supplied the orchestrator
        c = TestClient(gateway.app, headers={"X-BillOps": "1"})
        if name:
            assert c.post("/api/login", json={"username": name, "password": credentials[name][0]}).status_code == 200
        return c
    return make


def code(name):
    with session() as s:
        s.get(User, name).last_totp_step = 0
    return pyotp.TOTP(credentials[name][1]).now()


def wait(c, iid, *states):
    for _ in range(100):
        d = c.get(f"/api/incidents/{iid}").json()
        if d["status"] in states:
            return d
        time.sleep(0.05)
    raise AssertionError(d["status"])


def new(c, title="Duplicate CDR spike", text="Duplicate CDR ratio in batch RT_1014_07"):
    r = c.post("/api/incidents", json={"title": title, "description": text})
    assert r.status_code == 202
    return r.json()["id"]


def test_login_is_required(make_client):
    c = make_client()
    assert c.get("/api/incidents").status_code == 401
    assert c.post("/api/login", json={"username": "asha", "password": "wrong"}).status_code == 401


def test_cross_site_post_is_blocked(make_client):
    assert make_client("asha").post("/api/logout", headers={"X-BillOps": ""}).status_code == 403


def test_full_approval_flow(make_client):
    eng, boss = make_client("asha"), make_client("vikram")
    iid = new(eng)
    d = wait(eng, iid, "awaiting_approval")
    body = {"decision": "approve", "totp": "000000", "plan_hash": d["plan"]["plan_hash"]}
    assert eng.post(f"/api/incidents/{iid}/decision", json=body).status_code == 403  # wrong role
    assert boss.post(f"/api/incidents/{iid}/decision", json=body).status_code == 401  # wrong code
    body["totp"] = code("vikram")
    assert boss.post(f"/api/incidents/{iid}/decision", json={**body, "plan_hash": "0" * 64}).status_code == 409
    assert boss.post(f"/api/incidents/{iid}/decision", json=body).json() == {"recorded": True, "resumed": True}
    d = wait(eng, iid, "resolved")
    assert d["execution"]["by"] == ["vikram"]
    assert boss.post(f"/api/incidents/{iid}/decision", json=body).status_code == 409


def test_nobody_approves_their_own_incident(make_client):
    boss = make_client("vikram")
    iid = new(boss)
    d = wait(boss, iid, "awaiting_approval")
    r = boss.post(f"/api/incidents/{iid}/decision",
                  json={"decision": "approve", "totp": code("vikram"), "plan_hash": d["plan"]["plan_hash"]})
    assert r.status_code == 403


def test_viewer_is_read_only(make_client):
    v = make_client("viewer")
    assert v.get("/api/incidents").status_code == 200
    assert v.post("/api/incidents", json={"title": "abc", "description": "abc"}).status_code == 403


def test_manual_fix_is_learned_but_cannot_execute(make_client):
    eng = make_client("asha")
    text = "ASN.1 decode failed at tag 9F 81 26 unknown field firmware 21.3"
    iid = new(eng, "ASN.1 decode error", text)
    wait(eng, iid, "escalated")
    rid = eng.post(f"/api/incidents/{iid}/resolve", json={
        "cause": "Firmware 21.3 added an optional roaming tag to the CDR record.",
        "fix": "Added the roaming tag to the decoder template and re-processed the files."}).json()["runbook"]
    d = wait(eng, new(eng, "ASN.1 decode error", text), "escalated")
    learned = next(h for h in d["hits"] if h["id"] == rid)
    assert learned["origin"] == "learned" and learned["action"] == ""
    assert rid not in {r[0] for r in RUNBOOKS}


def test_page_and_reports_load(make_client):
    c = make_client("asha")
    assert "BillOps" in c.get("/").text
    assert set(c.get("/api/experiments").json()["arms"]) == {"A", "B"}
    assert c.get("/api/audit/verify").json()["intact"]
