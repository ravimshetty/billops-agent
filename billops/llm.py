"""Every OpenAI API call in the project goes through this file.

  ask()    Responses API with strict Structured Outputs: returns a validated object
  embed()  Embeddings API: vectors for runbook search

LLM_PROVIDER=offline replaces both with built-in rules (CI, demos with no key).
If OpenAI fails during a run, the agent uses the same rules, its result is marked
"offline-fallback", and policy then refuses to fix anything without a person.
"""
import logging
import threading
from functools import lru_cache
from typing import TypeVar

from openai import OpenAI, OpenAIError
from pydantic import BaseModel, ValidationError

from .config import settings

log = logging.getLogger("billops.llm")
T = TypeVar("T", bound=BaseModel)
_usage = threading.local()


class LLMUnavailable(Exception):
    pass


class NotConfigured(RuntimeError):
    pass


def enabled() -> bool:
    if settings.llm_provider not in ("openai", "offline"):
        raise NotConfigured(f"LLM_PROVIDER must be openai or offline, not {settings.llm_provider!r}")
    return settings.llm_provider == "openai"


def require_config() -> None:
    """Called at startup, so a missing key is an error and never a silent switch to rules."""
    if enabled() and not settings.openai_api_key:
        raise NotConfigured("OPENAI_API_KEY is not set. Put it in .env, or set LLM_PROVIDER=offline to run without OpenAI.")


def engine_name(judge: bool = False) -> str:
    return f"openai:{settings.openai_judge_model if judge else settings.openai_model}" if enabled() else "offline"


@lru_cache
def _client() -> OpenAI:
    require_config()
    return OpenAI(api_key=settings.openai_api_key, base_url=settings.openai_base_url or None,
                  timeout=settings.llm_timeout_s, max_retries=2)  # retries 429, 5xx and lost connections


def _count(model: str, tokens_in: int, tokens_out: int) -> None:
    if not hasattr(_usage, "rows"):
        _usage.rows = []
    _usage.rows.append({"model": model, "input_tokens": tokens_in, "output_tokens": tokens_out})


def take_usage() -> list[dict]:
    """Tokens used on this thread since the last call."""
    rows, _usage.rows = getattr(_usage, "rows", []), []
    return rows


def ask(instructions: str, data: str, schema: type[T], judge: bool = False) -> T:
    model = settings.openai_judge_model if judge else settings.openai_model
    why = "no usable answer"
    for _ in range(2):
        try:
            r = _client().responses.parse(
                model=model, instructions=instructions, input=data, text_format=schema,
                reasoning={"effort": settings.openai_reasoning_effort}, max_output_tokens=8000,
                store=False)  # do not keep ticket text as stored responses
        except ValidationError:  # cut off, or a value outside the allowed range
            why = "invalid output"
            continue
        except OpenAIError as e:
            log.warning("OpenAI call failed: %s", describe(e))
            raise LLMUnavailable(type(e).__name__) from e
        if r.usage:
            _count(model, r.usage.input_tokens, r.usage.output_tokens)
        if r.output_parsed is not None:
            return r.output_parsed
        why = "refused or incomplete"
    log.warning("OpenAI gave %s", why)
    raise LLMUnavailable(why)


def embed(texts: list[str]) -> list[list[float]]:
    try:
        r = _client().embeddings.create(model=settings.openai_embedding_model, input=texts, encoding_format="float")
    except OpenAIError as e:
        log.warning("OpenAI embeddings failed: %s", describe(e))
        raise LLMUnavailable(type(e).__name__) from e
    _count(settings.openai_embedding_model, r.usage.prompt_tokens, 0)
    return [d.embedding for d in sorted(r.data, key=lambda d: d.index)]


HINTS = {
    "AuthenticationError": "the key is wrong or was revoked",
    "PermissionDeniedError": "this key or project may not use that model",
    "NotFoundError": "the model name is wrong, or your project has no access to it",
    "RateLimitError": "rate limit reached, or the account has no credit: check billing at platform.openai.com",
    "APIConnectionError": "cannot reach api.openai.com: check the internet, proxy or firewall",
    "APITimeoutError": "OpenAI took too long to answer",
    "BadRequestError": "OpenAI rejected the request, often a setting that this model does not support",
}


def describe(e: Exception) -> str:
    """Error type and a hint. Never the message itself, which can echo part of the key."""
    code = getattr(e, "code", None)
    return f"{type(e).__name__}{f' ({code})' if code else ''}: {HINTS.get(type(e).__name__, 'unexpected error')}"


def fence(label: str, text: str) -> str:
    """Mark untrusted text as data. Closing tags inside it are neutralised."""
    return f"<{label}>\n{text.replace('</', '< /')}\n</{label}>"
