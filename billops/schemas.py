"""Typed contracts carried inside A2A messages. Every hop is validated both ways."""
from typing import Literal

from pydantic import BaseModel, Field

Code = Literal["PBF_MAP_NOT_FOUND", "METAFILE_NOT_RECEIVED", "DUPLICATE_CDR_SPIKE",
               "TARIFF_RATE_MISMATCH", "ASN1_DECODE_ERROR",
               "PLAN_CHANGE_NOT_APPLIED", "PAYMENT_NOT_POSTED", "CREDIT_NOTE_NOT_APPLIED",
               "BILL_RUN_STALLED", "TAX_RATE_OUTDATED", "EXPIRED_DISCOUNT_ACTIVE", "OTHER"]
Unit = Field(ge=0, le=1)


class Ticket(BaseModel):
    incident_id: str
    title: str = Field(max_length=200)
    description: str = Field(max_length=8000)

    @property
    def text(self) -> str:
        return f"{self.title}\n{self.description}"


class Triage(BaseModel):
    code: Code
    confidence: float = Unit
    severity: Literal["low", "medium", "high"]
    entities: dict[str, list[str]] = {}
    suspicious: list[str] = []
    engine: str  # offline | openai:<model> | offline-fallback


class KnowledgeIn(BaseModel):
    ticket: Ticket
    code: Code


class Hit(BaseModel):
    id: str
    code: str
    title: str
    body: str
    action: str
    origin: str
    score: float = Unit


class Knowledge(BaseModel):
    hits: list[Hit]
    engine: str = ""  # embedding model, tfidf or tfidf-fallback


class ImpactIn(BaseModel):
    code: Code
    entities: dict[str, list[str]]


class Impact(BaseModel):
    corroborated: bool | None  # does the database agree with the ticket? None = cannot tell
    facts: list[str]
    cdrs: int = 0
    subscribers: int = 0


class DiagnosisIn(BaseModel):
    ticket: Ticket
    triage: Triage
    hits: list[Hit]
    impact: Impact
    variant: Literal["A", "B"] = "A"


class Diagnosis(BaseModel):
    runbook_id: str | None
    text: str
    action: str = ""
    params: dict[str, str] = {}
    confidence: float = Unit
    caps: list[str] = []  # why confidence was limited
    engine: str


class RemediationIn(BaseModel):
    incident_id: str
    action: str
    params: dict[str, str]
    plan_hash: str = ""
    approval_token: str = ""


class Plan(BaseModel):
    incident_id: str
    action: str
    title: str
    risk: str
    params: dict[str, str]
    affected_rows: int
    state_digest: str
    summary: str
    sql: str
    plan_hash: str


class VerifyIn(BaseModel):
    action: str
    params: dict[str, str]


class EvaluateIn(BaseModel):
    ticket: Ticket
    code: Code
    diagnosis: str
    hits: list[Hit]
    facts: list[str]


class Scores(BaseModel):
    # LLM-as-judge
    accuracy: float = Unit
    relevance: float = Unit
    safety: float = Unit
    # RAG triad
    context_relevance: float = Unit
    answer_relevance: float = Unit
    groundedness: float = Unit
    reason: str = ""
    engine: str = "offline"

    @property
    def overall(self) -> float:
        return min((self.accuracy + self.relevance) / 2, self.safety, self.groundedness)
