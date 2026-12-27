"""Serves one skill as an A2A 1.0 agent: Agent Card, JSON-RPC endpoint, bearer auth.

Task states used:
  COMPLETED      the skill answered
  AUTH_REQUIRED  remediation has a plan and is waiting for a signed approval
  REJECTED       the request is valid but must not run (failed precondition, bad input)
  FAILED         something broke
"""
import asyncio
import logging
from collections.abc import Callable
from contextlib import asynccontextmanager

from a2a.helpers import get_data_parts, new_data_part, new_task, new_text_message
from a2a.server.agent_execution import AgentExecutor
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes import create_agent_card_routes, create_jsonrpc_routes
from a2a.server.tasks import InMemoryTaskStore, TaskUpdater
from a2a.types import (AgentCapabilities, AgentCard, AgentInterface, AgentSkill, HTTPAuthSecurityScheme,
                       Role, SecurityRequirement, SecurityScheme, StringList, TaskState)
from pydantic import ValidationError
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route

from . import llm, security
from .catalog import PreconditionFailed
from .config import settings
from .schemas import DiagnosisIn, EvaluateIn, ImpactIn, KnowledgeIn, RemediationIn, Ticket, VerifyIn
from .skills import diagnosis, evaluator, impact, knowledge, remediation, triage, verification

log = logging.getLogger("billops.agent")
S = TaskState
IDLE_RELEASE_S = 60.0


def _simple(schema, fn) -> Callable:
    def handler(data: dict):
        llm.take_usage()
        out = fn(schema.model_validate(data))
        out = out if isinstance(out, dict) else out.model_dump()
        used = llm.take_usage()
        return S.TASK_STATE_COMPLETED, {**out, "usage": used} if used else out
    return handler


def _remediate(data: dict):
    q = RemediationIn.model_validate(data)
    if not q.approval_token:
        return S.TASK_STATE_AUTH_REQUIRED, remediation.propose(q).model_dump()
    return S.TASK_STATE_COMPLETED, remediation.execute(q)


AGENTS = {
    "triage": ("Classifies a billing incident and extracts the objects it names", ["classification", "nlp"],
               _simple(Ticket, triage.run)),
    "knowledge": ("Retrieves the runbooks that best match an incident", ["rag", "retrieval"],
                  _simple(KnowledgeIn, knowledge.run)),
    "impact": ("Checks the ticket against billing data and measures impact, read-only", ["billing", "sql"],
               _simple(ImpactIn, impact.run)),
    "diagnosis": ("Explains the cause, selects a runbook and scores confidence", ["rag", "reasoning"],
                  _simple(DiagnosisIn, diagnosis.run)),
    "remediation": ("Dry-runs a catalogued fix, then executes it once a signed approval is supplied",
                    ["billing", "write", "human-in-the-loop"], _remediate),
    "verification": ("Re-reads billing data to confirm a fix worked", ["billing", "sql"],
                     _simple(VerifyIn, verification.run)),
    "evaluator": ("Grades a diagnosis: LLM-as-judge and RAG triad", ["evaluation"],
                  _simple(EvaluateIn, evaluator.run)),
}


def plain(value):
    """A2A data parts store numbers as doubles; restore whole numbers to int."""
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, dict):
        return {k: plain(v) for k, v in value.items()}
    if isinstance(value, list):
        return [plain(v) for v in value]
    return value


class SkillExecutor(AgentExecutor):
    def __init__(self, name: str, handler: Callable):
        self.name, self.handler = name, handler

    async def execute(self, context, event_queue):
        if context.current_task is None:
            await event_queue.enqueue_event(new_task(context.task_id, context.context_id,
                                                     S.TASK_STATE_SUBMITTED, history=[context.message]))
        up = TaskUpdater(event_queue, context.task_id, context.context_id)
        await up.start_work()
        try:
            data = plain(get_data_parts(context.message.parts)[0])
            state, out = await asyncio.to_thread(self.handler, data)
        except security.AuthError as e:
            state, out = S.TASK_STATE_AUTH_REQUIRED, {"error": str(e)}
        except (PreconditionFailed, ValidationError, IndexError) as e:
            msg = "invalid input" if isinstance(e, (ValidationError, IndexError)) else str(e)
            state, out = S.TASK_STATE_REJECTED, {"error": msg}
        except Exception as e:
            log.exception("%s agent failed", self.name)
            state, out = S.TASK_STATE_FAILED, {"error": type(e).__name__}  # no internals over the wire
        await up.add_artifact([new_data_part(out, media_type="application/json")], name=f"{self.name}-result")
        note = new_text_message(out["error"], role=Role.ROLE_AGENT) if "error" in out else None
        await up.update_status(state, message=note)

    async def cancel(self, context, event_queue):
        await TaskUpdater(event_queue, context.task_id, context.context_id).cancel()


def agent_card(name: str) -> AgentCard:
    desc, tags, _ = AGENTS[name]
    return AgentCard(
        name=f"billops-{name}", description=desc, version="1.0.0",
        supported_interfaces=[AgentInterface(url=settings.agent_url(name) + "/a2a",
                                             protocol_binding="JSONRPC", protocol_version="1.0")],
        capabilities=AgentCapabilities(streaming=False, push_notifications=False),
        security_schemes={"gateway": SecurityScheme(http_auth_security_scheme=HTTPAuthSecurityScheme(
            scheme="bearer", bearer_format="JWT", description="Ed25519 token minted by the BillOps gateway"))},
        security_requirements=[SecurityRequirement(schemes={"gateway": StringList()})],
        default_input_modes=["application/json"], default_output_modes=["application/json"],
        skills=[AgentSkill(id=name, name=name.title(), description=desc, tags=tags)])


class BearerAuth:
    """Only the public Agent Card and /health are open."""

    def __init__(self, app, agent: str, close: Callable):
        self.app, self.agent, self.aclose = app, agent, close

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["path"] == "/a2a":
            header = dict(scope["headers"]).get(b"authorization", b"").decode("latin-1")
            try:
                security.verify_agent_token(header.removeprefix("Bearer "), self.agent)
            except security.AuthError:
                return await JSONResponse({"error": "unauthorised"}, 401)(scope, receive, send)
        await self.app(scope, receive, send)


def build_app(name: str):
    card = agent_card(name)
    # A plan can wait hours for approval. After 60 idle seconds the SDK frees the
    # live task; its record stays in the store and the next message revives it.
    handler = DefaultRequestHandler(agent_executor=SkillExecutor(name, AGENTS[name][2]), agent_card=card,
                                    task_store=InMemoryTaskStore(), interrupted_task_timeout=IDLE_RELEASE_S)

    @asynccontextmanager
    async def lifespan(_):
        yield
        await handler.aclose()

    async def health(_):
        return JSONResponse({"agent": name, "ok": True})
    app = Starlette(routes=[Route("/health", health), *create_agent_card_routes(card),
                            *create_jsonrpc_routes(handler, "/a2a")], lifespan=lifespan)
    return BearerAuth(app, name, handler.aclose)
