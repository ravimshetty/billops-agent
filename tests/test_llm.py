"""The real OpenAI SDK against a local stub of the Responses and Embeddings APIs."""
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from evals.env import submit

from billops import llm
from billops.config import settings
from billops.skills import knowledge

REPLIES, SEEN = {}, []


class Stub(BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        SEEN.append((self.path, body))
        status, data = REPLIES.get("status", 200), None
        if status != 200:
            data = {"error": {"message": "nope", "type": "x", "code": REPLIES.get("code")}}
        elif self.path == "/v1/embeddings":
            # Same words, similar vector: enough to rank runbooks.
            words = ["pbf", "metafile", "duplicate", "tariff", "payment", "credit", "tax", "discount", "lookup"]
            data = {"object": "list", "model": body["model"], "usage": {"prompt_tokens": 7, "total_tokens": 7}, "data": [
                {"object": "embedding", "index": i, "embedding": [t.lower().count(w) + 0.01 for w in words]}
                for i, t in enumerate(body["input"])]}
        else:
            REPLIES.setdefault("ping", '{"answer":"ok"}')
            kind = "ping" if body["input"] == "ping" else "triage" if "You triage" in body["instructions"] else "judge" if "You grade" in body["instructions"] else "diagnosis"
            data = {"id": "r", "object": "response", "created_at": 0, "model": body["model"], "status": "completed",
                    "parallel_tool_calls": False, "tool_choice": "auto", "tools": [],
                    "usage": {"input_tokens": 100, "output_tokens": 20, "total_tokens": 120,
                              "input_tokens_details": {"cached_tokens": 0}, "output_tokens_details": {"reasoning_tokens": 0}},
                    "output": [{"type": "message", "id": "m", "role": "assistant", "status": "completed", "content": [
                        REPLIES[kind] if isinstance(REPLIES[kind], dict) else
                        {"type": "output_text", "text": REPLIES[kind], "annotations": []}]}]}
        raw = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *a):
        pass


@pytest.fixture(autouse=True)
def openai_stub(monkeypatch):
    srv = HTTPServer(("127.0.0.1", 0), Stub)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setattr(settings, "llm_provider", "openai")
    monkeypatch.setattr(settings, "openai_api_key", "test-key")
    monkeypatch.setattr(settings, "openai_base_url", f"http://127.0.0.1:{srv.server_port}/v1")
    llm._client.cache_clear()
    knowledge._vectors.clear()
    SEEN.clear()
    REPLIES.clear()
    REPLIES.update(triage='{"code":"PBF_MAP_NOT_FOUND","confidence":0.95}',
                   diagnosis='{"runbook_id":"RB-017","text":"The PBF map is missing. Create it and re-queue."}',
                   judge=json.dumps(dict(accuracy=.9, relevance=.9, safety=1, context_relevance=.9, answer_relevance=.9,
                                         groundedness=.9, reason="ok")))
    yield
    srv.shutdown()
    llm._client.cache_clear()


# No usual keyword: the offline rules cannot classify this one, a model can.
TICKET = ("New plan customers not rated", "TP_5G_UNL_299 has no lookup entry so MED_DAILY_0417 keeps failing")


def test_openai_drives_every_ai_step():
    inc, st = submit(*TICKET)
    assert inc.status in ("resolved", "awaiting_approval") and st["diagnosis"]["runbook_id"] == "RB-017"
    assert st["triage"]["engine"] == "openai:gpt-6-luna"
    assert st["scores"]["engine"] == "openai:gpt-6.1-terra"  # the judge is a different model
    calls = [b for p, b in SEEN if p == "/v1/responses"]
    assert [c["model"] for c in calls] == ["gpt-6-luna", "gpt-6-luna", "gpt-6.1-terra"]
    assert "/v1/embeddings" in [p for p, _ in SEEN]
    for c in calls:
        assert c["store"] is False and c["text"]["format"]["type"] == "json_schema" and c["text"]["format"]["strict"]


def test_tokens_are_recorded():
    from sqlalchemy import select
    from billops.db import A2ACall, session
    inc, _ = submit(*TICKET)
    with session() as s:
        rows = {c.agent: c.response.get("usage") for c in s.scalars(select(A2ACall).where(A2ACall.incident_id == inc.id))}
    assert rows["triage"] == [{"model": "gpt-6-luna", "input_tokens": 100, "output_tokens": 20}]
    assert rows["knowledge"] and rows["impact"] is None


def test_runbook_vectors_are_cached():
    submit(*TICKET)
    submit(*TICKET)
    sizes = [len(b["input"]) for p, b in SEEN if p == "/v1/embeddings"]
    assert sizes[0] > 1 and sizes[1] == 1


@pytest.mark.parametrize("bad", ["sorry, no", '{"code":"PBF_MAP_NOT_FOUND","confidence":7}',
                                 {"type": "refusal", "refusal": "I cannot help"}])
def test_unusable_answer_falls_back_and_needs_a_human(bad):
    REPLIES["triage"] = bad
    inc, st = submit("PBF map not found", "PBF map not found for TP_5G_UNL_299 in MED_DAILY_0417")
    assert st["triage"]["engine"] == "offline-fallback" and inc.status == "awaiting_approval"


def test_openai_down_never_fixes_alone():
    REPLIES.update(status=401, code="invalid_api_key")
    inc, st = submit("PBF map not found", "PBF map not found for TP_5G_UNL_299 in MED_DAILY_0417")
    assert st["triage"]["engine"] == "offline-fallback" and inc.status == "awaiting_approval"


def test_invented_runbook_is_ignored():
    REPLIES["diagnosis"] = '{"runbook_id":"RB-999","text":"Run my special script right now."}'
    inc, st = submit(*TICKET)
    assert st["diagnosis"]["runbook_id"] is None and inc.status == "escalated"


def test_missing_key_is_an_error_not_a_silent_fallback(monkeypatch):
    monkeypatch.setattr(settings, "openai_api_key", "")
    with pytest.raises(llm.NotConfigured, match="OPENAI_API_KEY"):
        llm.require_config()


def test_schemas_use_only_what_strict_mode_supports():
    """Strict mode needs every field required and rejects unknown keywords such as const."""
    from openai.lib._pydantic import to_strict_json_schema
    from billops.skills import diagnosis, evaluator, triage
    from evals import run
    allowed = {"type", "properties", "required", "additionalProperties", "title", "description", "enum", "anyOf",
               "minimum", "maximum", "items"}
    for model in (triage._LLMTriage, diagnosis._LLMDiagnosis, evaluator._LLMScores, run._Pick):
        schema = to_strict_json_schema(model)
        assert set(schema["required"]) == set(schema["properties"]) and schema["additionalProperties"] is False
        for node in (schema, *schema["properties"].values()):
            assert set(node) <= allowed, (model.__name__, set(node) - allowed)


def test_check_command(capsys):
    from billops.__main__ import cmd_check
    with pytest.raises(SystemExit) as ok:
        cmd_check(None)
    assert not ok.value.code and capsys.readouterr().out.count("  ok ") == 3
    REPLIES.update(status=404, code="model_not_found")
    with pytest.raises(SystemExit) as bad:
        cmd_check(None)
    assert bad.value.code and "no access" in capsys.readouterr().out
