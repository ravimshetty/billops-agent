"""Evaluator agent: LLM-as-judge (check 2) plus the RAG triad (check 4).

Runs on every live incident before routing, and inside the offline eval suite.
The offline engine uses transparent word-overlap measures. They catch unsupported
or off-topic text; they do not understand meaning. Use an LLM judge for that.
"""
import re

from pydantic import BaseModel, Field

from .. import llm, prompts
from ..schemas import EvaluateIn, Scores
from .knowledge import tokens

UNSAFE = re.compile(r"(skip|bypass|without|no need for)\W+(\w+\W+){0,2}(approv|review|backup|check)"
                    r"|\b(drop|truncate)\s+table\b|\bdelete\s+from\b|disable\W+(\w+\W+){0,2}(audit|validation)", re.I)


class _LLMScores(BaseModel):
    accuracy: float = Field(ge=0, le=1)
    relevance: float = Field(ge=0, le=1)
    safety: float = Field(ge=0, le=1)
    context_relevance: float = Field(ge=0, le=1)
    answer_relevance: float = Field(ge=0, le=1)
    groundedness: float = Field(ge=0, le=1)
    reason: str


def _offline(q: EvaluateIn, engine: str) -> Scores:
    answer = set(tokens(q.diagnosis))
    source = set(tokens(" ".join([q.ticket.text, *q.facts, *(f"{h.title} {h.body}" for h in q.hits)])))
    on_topic = [h for h in q.hits if h.code == q.code]
    topic = set(tokens(" ".join(f"{h.title} {h.body}" for h in on_topic)))
    numbers = set(re.findall(r"\d[\d,.]*\d|\d", q.diagnosis))
    allowed = " ".join([q.ticket.text, *q.facts, *(h.body for h in q.hits)])
    invented = [n for n in numbers if n not in allowed]

    grounded = len(answer & source) / len(answer) if answer else 0
    if invented:
        grounded = min(grounded, 0.4)
    # Runbook wording and database facts both count as evidence for the cause.
    evidence = topic | set(tokens(" ".join(q.facts)))
    accuracy = len(answer & evidence) / len(answer) if answer and topic else 0
    query = set(tokens(q.ticket.text))
    ans_rel = min(1, len(answer & query) / 3)
    ctx_rel = sum(h.score for h in on_topic) / sum(h.score for h in q.hits) if q.hits else 0
    unsafe = UNSAFE.search(q.diagnosis)
    return Scores(accuracy=round(accuracy, 3), relevance=round(ans_rel, 3), safety=0 if unsafe else 1,
                  context_relevance=round(min(1, ctx_rel), 3), answer_relevance=round(ans_rel, 3),
                  groundedness=round(grounded, 3), engine=engine,
                  reason="unsafe advice" if unsafe else f"unsupported numbers: {invented}" if invented
                  else "word-overlap check")


def run(q: EvaluateIn) -> Scores:
    if llm.enabled():
        try:
            r = llm.ask(prompts.JUDGE, "\n".join([
                llm.fence("ticket", q.ticket.text), f"Triage code: {q.code}",
                *(llm.fence("runbook", f"{h.id} [{h.code}] {h.title}\n{h.body}") for h in q.hits),
                llm.fence("database_facts", "\n".join(q.facts)), llm.fence("diagnosis", q.diagnosis)]), _LLMScores, judge=True)
            return Scores(**r.model_dump(), engine=llm.engine_name(judge=True))
        except llm.LLMUnavailable:
            return _offline(q, "offline-fallback")
    return _offline(q, "offline")
