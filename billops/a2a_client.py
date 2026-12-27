"""The gateway's A2A client: discovers agents by card, calls them, logs every hop."""
import asyncio
import threading
import time
from dataclasses import dataclass

import httpx
from a2a.client import A2ACardResolver, ClientCallContext, ClientConfig, ClientFactory
from a2a.helpers import get_data_parts, new_data_message
from a2a.types import Role, SendMessageRequest, TaskState

from . import security
from .a2a_server import plain
from .config import AGENT_PORTS, settings
from .db import A2ACall, session


class AgentError(Exception):
    pass


@dataclass
class Reply:
    state: str  # completed | auth_required | rejected | failed
    data: dict
    task_id: str
    context_id: str


class AgentClient:
    """Synchronous facade over the async SDK, using one background event loop."""

    def __init__(self, in_process: bool = False):
        self._apps = {}
        if in_process:  # tests and evals: full A2A protocol, no sockets
            from .a2a_server import build_app
            self._apps = {settings.agent_url(n): build_app(n) for n in AGENT_PORTS}
        mounts = {url: httpx.ASGITransport(a) for url, a in self._apps.items()}
        self._http = httpx.AsyncClient(timeout=settings.llm_timeout_s * 4 + 10, mounts=mounts, trust_env=False)
        self._factory = ClientFactory(ClientConfig(streaming=False, httpx_client=self._http))
        self._clients: dict = {}
        self._loop = asyncio.new_event_loop()
        threading.Thread(target=self._loop.run_forever, daemon=True, name="a2a-client").start()

    def close(self) -> None:
        async def shut():
            for a in self._apps.values():
                await a.aclose()
            await self._http.aclose()
        asyncio.run_coroutine_threadsafe(shut(), self._loop).result(timeout=30)
        self._loop.call_soon_threadsafe(self._loop.stop)

    async def _client(self, name: str):
        if name not in self._clients:
            url = settings.agent_url(name)
            card = await A2ACardResolver(self._http, url).get_agent_card()
            # A card must not redirect our bearer tokens to another host.
            if any(not i.url.startswith(url + "/") for i in card.supported_interfaces):
                raise AgentError(f"{name}: agent card points to an unexpected address")
            self._clients[name] = self._factory.create(card)
        return self._clients[name]

    async def _send(self, name: str, payload: dict, task_id: str, context_id: str) -> Reply:
        client = await self._client(name)
        msg = new_data_message(payload, media_type="application/json", role=Role.ROLE_USER,
                               task_id=task_id or None, context_id=context_id or None)
        ctx = ClientCallContext(service_parameters={"Authorization": f"Bearer {security.mint_agent_token(name)}"})
        task = None
        async for event in client.send_message(SendMessageRequest(message=msg), context=ctx):
            if event.HasField("task"):
                task = event.task
        if task is None or not task.artifacts:
            raise AgentError(f"{name}: no result")
        state = TaskState.Name(task.status.state).removeprefix("TASK_STATE_").lower()
        # The last artifact belongs to the latest turn of a multi-turn task.
        return Reply(state, plain(get_data_parts(task.artifacts[-1].parts)[0]), task.id, task.context_id)

    def call(self, name: str, payload: dict, incident_id: str, *, task_id: str = "", context_id: str = "",
             expect: tuple[str, ...] = ("completed",)) -> Reply:
        """Retries lost connections: reads are harmless and execution is idempotent."""
        for attempt in range(3):
            started = time.perf_counter()
            try:
                reply = asyncio.run_coroutine_threadsafe(
                    self._send(name, payload, task_id, context_id), self._loop).result()
                break
            except Exception as e:
                self._clients.pop(name, None)
                if attempt == 2 or isinstance(e, AgentError):
                    self._log(incident_id, name, task_id, "error", started, payload, {"error": type(e).__name__})
                    raise AgentError(f"{name} agent call failed: {type(e).__name__}: {e}") from e
                time.sleep(0.5 * 2 ** attempt)
        self._log(incident_id, name, reply.task_id, reply.state, started, payload, reply.data)
        if reply.state not in expect:
            raise AgentError(f"{name} agent returned {reply.state}: {reply.data.get('error', '')}")
        return reply

    @staticmethod
    def _log(incident_id, agent, task_id, state, started, request, response):
        safe = {k: ("<redacted>" if k == "approval_token" and v else v) for k, v in request.items()}
        with session() as s:
            s.add(A2ACall(incident_id=incident_id, agent=agent, task_id=task_id, state=state,
                          latency_ms=round((time.perf_counter() - started) * 1000), request=safe, response=response))
