"""Command line: python -m billops <command>"""
import argparse
import subprocess
import sys
import time

from .config import AGENT_PORTS, settings


def cmd_init(a):
    from . import seed
    created = seed.init(reset_users=a.reset_users)
    print(f"Database ready: {settings.database_url.split('@')[-1]}")
    if created:
        print(f"Demo logins written to {seed.save_credentials(created)}")
    else:
        print("Users already exist (use --reset-users for new passwords). Billing data was reset.")


def _require_llm():
    from . import llm
    try:
        llm.require_config()
    except llm.NotConfigured as e:
        sys.exit(str(e))


def cmd_check(a):
    """One tiny request per model, so key, credit and model access are known to work."""
    from openai import OpenAIError
    from pydantic import BaseModel
    from . import llm
    _require_llm()
    if not llm.enabled():
        sys.exit("LLM_PROVIDER=offline: nothing to check")

    class Reply(BaseModel):
        answer: str
    failed = False
    for label, call in [
        (settings.openai_model, lambda: llm.ask("Reply ok.", "ping", Reply)),
        (settings.openai_judge_model, lambda: llm.ask("Reply ok.", "ping", Reply, judge=True)),
        (settings.openai_embedding_model, lambda: llm.embed(["ping"])),
    ]:
        try:
            call()
            print(f"  ok      {label}")
        except llm.LLMUnavailable as e:
            failed = True
            cause = e.__cause__
            print(f"  FAILED  {label}\n          {llm.describe(cause) if isinstance(cause, OpenAIError) else e}")
    sys.exit(failed)


def cmd_agent(a):
    import uvicorn
    _require_llm()
    own = settings.remediation_database_url if a.name == "remediation" else settings.agent_database_url
    settings.database_url = own or settings.database_url  # before billops.db is imported
    from .a2a_server import build_app
    uvicorn.run(build_app(a.name), host=settings.agent_bind_host, port=AGENT_PORTS[a.name], log_level="warning")


def cmd_gateway(a):
    import uvicorn
    uvicorn.run("billops.gateway:app", host=settings.gateway_host, port=settings.gateway_port, log_level="info")


def cmd_up(a):
    """All eight processes in one terminal. Ctrl+C stops them."""
    import httpx
    from . import llm
    _require_llm()
    print(f"Engine: {llm.engine_name()}")
    me = [sys.executable, "-m", "billops"]
    procs = [subprocess.Popen([*me, "agent", n]) for n in AGENT_PORTS]
    try:
        for n in AGENT_PORTS:
            for _ in range(120):
                try:
                    httpx.get(f"http://127.0.0.1:{AGENT_PORTS[n]}/health", timeout=1, trust_env=False)
                    print(f"  {n:<13} http://127.0.0.1:{AGENT_PORTS[n]}  ready")
                    break
                except httpx.HTTPError:
                    time.sleep(0.25)
            else:
                sys.exit(f"{n} agent did not start")
        procs.append(subprocess.Popen([*me, "gateway"]))
        print(f"\nOpen http://127.0.0.1:{settings.gateway_port}   (Ctrl+C to stop)\n")
        while all(p.poll() is None for p in procs):
            time.sleep(1)
        print("A process stopped; shutting down.")
    except KeyboardInterrupt:
        pass
    finally:
        for p in procs:
            p.terminate()
        for p in procs:
            p.wait(timeout=20)


def cmd_totp(a):
    """Development shortcut. It defeats the second factor, so it refuses to run in prod."""
    if settings.billops_env != "dev":
        sys.exit("disabled unless BILLOPS_ENV=dev")
    import pyotp
    from .db import User, session
    with session() as s:
        u = s.get(User, a.username)
    if not u:
        sys.exit("no such user")
    print(f"{pyotp.TOTP(u.totp_secret).now()}  (valid about {30 - int(time.time()) % 30}s, works once)")


def cmd_export(a):
    """Turn human review labels into judge-calibration cases (checks 5 -> 2)."""
    import json
    from sqlalchemy import select
    from .a2a_client import AgentClient
    from .db import Incident, ReviewItem, session
    from .graph import Orchestrator, checkpointer
    with checkpointer() as cp, session() as s, open(a.path, "a", encoding="utf-8") as f:
        orch, n = Orchestrator(AgentClient(), cp), 0
        for r, i in s.execute(select(ReviewItem, Incident).join(Incident).where(ReviewItem.label != "")):
            st = orch.state(i.id)
            f.write(json.dumps({"title": i.title, "description": i.description, "code": i.code,
                                "facts": st["impact"]["facts"], "diagnosis": st["diagnosis"]["text"],
                                "label": r.label, "why": r.notes or "human review"}) + "\n")
            n += 1
    print(f"{n} labelled answers appended to {a.path}")


def cmd_audit(a):
    from .db import verify_audit_chain
    ok, n = verify_audit_chain()
    print(f"{n} entries, chain {'intact' if ok else f'BROKEN at entry {n}'}")
    sys.exit(not ok)


def main():
    p = argparse.ArgumentParser(prog="python -m billops")
    sub = p.add_subparsers(required=True)

    def add(name, fn, text):
        q = sub.add_parser(name, help=text)
        q.set_defaults(fn=fn)
        return q
    add("init", cmd_init, "create tables, demo users and billing data").add_argument("--reset-users", action="store_true")
    add("check-openai", cmd_check, "test the OpenAI key and models")
    add("up", cmd_up, "start all agents and the gateway")
    add("agent", cmd_agent, "start one agent").add_argument("name", choices=list(AGENT_PORTS))
    add("gateway", cmd_gateway, "start only the gateway")
    add("totp", cmd_totp, "print a demo user's current code (dev only)").add_argument("username")
    add("export-reviews", cmd_export, "append human labels to a calibration file").add_argument("path")
    add("audit", cmd_audit, "verify the audit chain")
    a = p.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
