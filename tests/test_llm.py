"""The real OpenAI and Anthropic SDKs against a local stub server, so no key is needed."""
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from evals.env import submit

from billops import llm
from billops.config import settings

REPLIES = {}


class Stub(BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        system = body.get("system") or body["messages"][0]["content"]
        kind = "triage" if "You triage" in system else "judge" if "You grade" in system else "diagnosis"
        out = REPLIES[kind]
        data = ({"id": "m", "type": "message", "role": "assistant", "model": "stub", "stop_reason": "end_turn",
                 "stop_sequence": None, "content": [{"type": "text", "text": out}],
                 "usage": {"input_tokens": 1, "output_tokens": 1}} if "messages" in self.path and "chat" not in self.path else
                {"id": "c", "object": "chat.completion", "created": 0, "model": "stub", "choices": [
                    {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": out}}]})
        raw = json.dumps(data).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *a):
        pass


@pytest.fixture(params=["openai", "anthropic"])
def model(request, monkeypatch):
    srv = HTTPServer(("127.0.0.1", 0), Stub)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_port}"
    for k, v in {"llm_provider": request.param, "llm_model": "stub", "llm_api_key": "test-key",
                 "llm_base_url": base + ("/v1" if request.param == "openai" else "")}.items():
        monkeypatch.setattr(settings, k, v)
    llm._client.cache_clear()
    good = dict(accuracy=.9, relevance=.9, safety=1, context_relevance=.9, answer_relevance=.9, groundedness=.9, reason="ok")
    REPLIES.update(triage='```json\n{"code":"PBF_MAP_NOT_FOUND","confidence":0.95}\n```', judge=json.dumps(good),
                   diagnosis='{"runbook_id":"RB-017","text":"The PBF map is missing. Create it and re-queue."}')
    yield request.param
    srv.shutdown()
    llm._client.cache_clear()


# No usual keyword: the offline rules cannot classify this one, a model can.
TICKET = ("New plan customers not rated", "TP_5G_UNL_299 has no lookup entry so MED_DAILY_0417 keeps failing")


def test_model_answers_are_used(model):
    inc, st = submit(*TICKET)
    assert st["triage"]["engine"] == f"{model}:stub"
    assert inc.status == "resolved"


def test_invalid_json_falls_back_and_needs_a_human(model):
    REPLIES["triage"] = "sorry, no"
    inc, st = submit("PBF map not found", "PBF map not found for TP_5G_UNL_299 in MED_DAILY_0417")
    assert st["triage"]["engine"] == "offline-fallback" and inc.status == "awaiting_approval"


def test_invented_runbook_is_ignored(model):
    REPLIES["diagnosis"] = '{"runbook_id":"RB-999","text":"Run my special script right now."}'
    inc, st = submit(*TICKET)
    assert st["diagnosis"]["runbook_id"] is None and inc.status == "escalated"
