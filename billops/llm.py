"""One function for every model call: JSON in, validated object out.

Providers: openai (and any OpenAI-compatible URL), anthropic, or offline. When
offline, or when the model fails twice, the caller uses its rules engine and the
result says so in `engine`, which policy treats as "a human must look".
"""
import json
import re
from functools import lru_cache
from typing import TypeVar

from pydantic import BaseModel, ValidationError

from .config import settings

T = TypeVar("T", bound=BaseModel)


class LLMUnavailable(Exception):
    pass


def enabled() -> bool:
    return settings.llm_provider != "offline"


def engine_name() -> str:
    return f"{settings.llm_provider}:{settings.llm_model}" if enabled() else "offline"


@lru_cache
def _client():
    if not settings.llm_model or not settings.llm_api_key:
        raise RuntimeError("LLM_MODEL and LLM_API_KEY are required unless LLM_PROVIDER=offline")
    kw = {"api_key": settings.llm_api_key, "timeout": settings.llm_timeout_s, "max_retries": 1}
    if settings.llm_base_url:
        kw["base_url"] = settings.llm_base_url
    if settings.llm_provider == "openai":
        from openai import OpenAI
        return OpenAI(**kw)
    if settings.llm_provider == "anthropic":
        from anthropic import Anthropic
        return Anthropic(**kw)
    raise RuntimeError(f"unknown LLM_PROVIDER {settings.llm_provider!r}")


def _raw(system: str, user: str) -> str:
    c = _client()
    if settings.llm_provider == "openai":
        r = c.chat.completions.create(
            model=settings.llm_model, response_format={"type": "json_object"},
            messages=[{"role": "system", "content": system}, {"role": "user", "content": user}])
        return r.choices[0].message.content or ""
    r = c.messages.create(model=settings.llm_model, max_tokens=2000, system=system,
                          messages=[{"role": "user", "content": user}])
    return "".join(b.text for b in r.content if b.type == "text")


def ask(system: str, user: str, schema: type[T]) -> T:
    """Raises LLMUnavailable after two failed attempts."""
    system += "\n\nReply with one JSON object only, matching this schema:\n" + json.dumps(schema.model_json_schema())
    error = ""
    for _ in range(2):
        try:
            text = _raw(system, user + error)
            found = re.search(r"\{.*\}", text, re.S)
            return schema.model_validate_json(found.group(0) if found else text)
        except ValidationError as e:
            error = f"\n\nYour previous reply was invalid: {e.errors()[0]['msg']}. Return valid JSON."
        except RuntimeError:
            raise
        except Exception as e:  # provider/network errors differ per SDK
            last = f"{type(e).__name__}"
            error = ""
            continue
        last = "invalid JSON"
    raise LLMUnavailable(last)


def fence(label: str, text: str) -> str:
    """Mark untrusted text as data. Closing tags inside it are neutralised."""
    return f"<{label}>\n{text.replace('</', '< /')}\n</{label}>"
