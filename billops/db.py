"""Database schema, sessions and the hash-chained audit log.

Two groups of tables share one database for the demo:
  * operations tables (users, incidents, approvals, audit...) owned by the gateway
  * simulated billing tables (pbf_map, switch_files, rated_cdr_stage...)
"""
import hashlib
import json
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import (JSON, Boolean, Float, ForeignKey, Integer, String, Text,
                        UniqueConstraint, create_engine, event, select)
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column

from .config import settings


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:10].upper()}"


class Base(DeclarativeBase):
    pass


# ---------------------------------------------------------------- operations
class User(Base):
    __tablename__ = "users"
    username: Mapped[str] = mapped_column(String(64), primary_key=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    role: Mapped[str] = mapped_column(String(16))  # viewer | engineer | approver
    totp_secret: Mapped[str] = mapped_column(String(64))
    last_totp_step: Mapped[int] = mapped_column(Integer, default=0)
    failed_attempts: Mapped[int] = mapped_column(Integer, default=0)
    locked_until: Mapped[float] = mapped_column(Float, default=0)
    active: Mapped[bool] = mapped_column(Boolean, default=True)


class Incident(Base):
    __tablename__ = "incidents"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    title: Mapped[str] = mapped_column(String(200))
    description: Mapped[str] = mapped_column(Text)
    source: Mapped[str] = mapped_column(String(120), default="")
    created_by: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[str] = mapped_column(String(40), default=now)
    updated_at: Mapped[str] = mapped_column(String(40), default=now, onupdate=now)
    # running | awaiting_approval | escalated | resolved | failed
    status: Mapped[str] = mapped_column(String(24), default="running", index=True)
    variant: Mapped[str] = mapped_column(String(1), default="A")
    code: Mapped[str] = mapped_column(String(40), default="")
    confidence: Mapped[float] = mapped_column(Float, default=0)
    quality: Mapped[float] = mapped_column(Float, default=0)  # evaluator score
    route: Mapped[str] = mapped_column(String(16), default="")
    plan: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    plan_hash: Mapped[str] = mapped_column(String(64), default="")
    approvals_required: Mapped[int] = mapped_column(Integer, default=0)
    result: Mapped[dict | None] = mapped_column(JSON, nullable=True)


class Approval(Base):
    __tablename__ = "approvals"
    __table_args__ = (UniqueConstraint("incident_id", "plan_hash", "username"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    incident_id: Mapped[str] = mapped_column(ForeignKey("incidents.id"), index=True)
    plan_hash: Mapped[str] = mapped_column(String(64))
    username: Mapped[str] = mapped_column(ForeignKey("users.username"))
    decision: Mapped[str] = mapped_column(String(8))  # approve | reject
    comment: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[str] = mapped_column(String(40), default=now)


class Execution(Base):
    """One row per executed plan. The unique key makes execution idempotent."""
    __tablename__ = "executions"
    __table_args__ = (UniqueConstraint("incident_id", "plan_hash"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    incident_id: Mapped[str] = mapped_column(String(32), index=True)
    plan_hash: Mapped[str] = mapped_column(String(64))
    token_id: Mapped[str] = mapped_column(String(64), unique=True)
    authorised_by: Mapped[list] = mapped_column(JSON)
    affected_rows: Mapped[int] = mapped_column(Integer)
    before_image: Mapped[list] = mapped_column(JSON)
    summary: Mapped[str] = mapped_column(Text)
    created_at: Mapped[str] = mapped_column(String(40), default=now)


class A2ACall(Base):
    __tablename__ = "a2a_calls"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    incident_id: Mapped[str] = mapped_column(String(32), index=True)
    agent: Mapped[str] = mapped_column(String(24))
    task_id: Mapped[str] = mapped_column(String(64))
    state: Mapped[str] = mapped_column(String(40))
    latency_ms: Mapped[int] = mapped_column(Integer)
    request: Mapped[dict] = mapped_column(JSON)
    response: Mapped[dict] = mapped_column(JSON)
    created_at: Mapped[str] = mapped_column(String(40), default=now)


class AuditLog(Base):
    __tablename__ = "audit_log"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ts: Mapped[str] = mapped_column(String(40))
    incident_id: Mapped[str] = mapped_column(String(32), index=True)
    actor: Mapped[str] = mapped_column(String(64))
    event: Mapped[str] = mapped_column(String(48))
    detail: Mapped[str] = mapped_column(Text)
    prev_hash: Mapped[str] = mapped_column(String(64))
    hash: Mapped[str] = mapped_column(String(64))


class Runbook(Base):
    __tablename__ = "runbooks"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    code: Mapped[str] = mapped_column(String(40), index=True)
    title: Mapped[str] = mapped_column(String(200))
    body: Mapped[str] = mapped_column(Text)
    action: Mapped[str] = mapped_column(String(48), default="")  # catalogue key or ""
    origin: Mapped[str] = mapped_column(String(16), default="curated")  # curated | learned


class ReviewItem(Base):
    """Check 5: answers a human should grade."""
    __tablename__ = "review_queue"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    incident_id: Mapped[str] = mapped_column(ForeignKey("incidents.id"), unique=True)
    reason: Mapped[str] = mapped_column(String(120))
    judge_score: Mapped[float] = mapped_column(Float)
    label: Mapped[str] = mapped_column(String(8), default="")  # pass | fail
    reviewer: Mapped[str] = mapped_column(String(64), default="")
    notes: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[str] = mapped_column(String(40), default=now)


# --------------------------------------------------------- simulated billing
class Tariff(Base):
    __tablename__ = "tariffs"
    product_id: Mapped[str] = mapped_column(String(40), primary_key=True)
    plan_family: Mapped[str] = mapped_column(String(40))
    rate_paise: Mapped[int] = mapped_column(Integer)  # per minute


class PbfTemplate(Base):
    __tablename__ = "pbf_map_template"
    plan_family: Mapped[str] = mapped_column(String(40), primary_key=True)
    rating_group: Mapped[str] = mapped_column(String(20))
    charge_code: Mapped[str] = mapped_column(String(20))


class PbfMap(Base):
    __tablename__ = "pbf_map"
    product_id: Mapped[str] = mapped_column(String(40), primary_key=True)
    rating_group: Mapped[str] = mapped_column(String(20))
    charge_code: Mapped[str] = mapped_column(String(20))


class MediationJob(Base):
    __tablename__ = "mediation_jobs"
    job_id: Mapped[str] = mapped_column(String(40), primary_key=True)
    product_id: Mapped[str] = mapped_column(String(40))
    status: Mapped[str] = mapped_column(String(20))  # FAILED | QUEUED | DONE
    cdr_count: Mapped[int] = mapped_column(Integer)


class SwitchFile(Base):
    __tablename__ = "switch_files"
    node: Mapped[str] = mapped_column(String(24), primary_key=True)
    seq: Mapped[str] = mapped_column(String(6), primary_key=True)
    data_present: Mapped[bool] = mapped_column(Boolean)
    meta_present: Mapped[bool] = mapped_column(Boolean)
    status: Mapped[str] = mapped_column(String(20))  # HELD | RELEASED
    cdr_count: Mapped[int] = mapped_column(Integer)


class RatedCdr(Base):
    __tablename__ = "rated_cdr_stage"
    row_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    cdr_id: Mapped[str] = mapped_column(String(32), index=True)
    batch_id: Mapped[str] = mapped_column(String(24), index=True)
    subscriber: Mapped[str] = mapped_column(String(24))  # pseudonymous id
    product_id: Mapped[str] = mapped_column(String(40))
    minutes: Mapped[int] = mapped_column(Integer)
    rate_paise: Mapped[int] = mapped_column(Integer)
    charge_paise: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(16), default="STAGED")  # or QUARANTINED


class BillingAccount(Base):
    """balance = charges - posted payments - applied credit notes, always."""
    __tablename__ = "billing_accounts"
    account_id: Mapped[str] = mapped_column(String(16), primary_key=True)
    product_id: Mapped[str] = mapped_column(String(40))
    charges_paise: Mapped[int] = mapped_column(Integer)
    balance_paise: Mapped[int] = mapped_column(Integer)


class PlanChange(Base):
    __tablename__ = "plan_changes"
    change_id: Mapped[str] = mapped_column(String(16), primary_key=True)
    account_id: Mapped[str] = mapped_column(String(16))
    new_product_id: Mapped[str] = mapped_column(String(40))
    crm_status: Mapped[str] = mapped_column(String(16))  # CONFIRMED | CANCELLED
    billing_status: Mapped[str] = mapped_column(String(16))  # PENDING | APPLIED


class Payment(Base):
    __tablename__ = "payments"
    payment_id: Mapped[str] = mapped_column(String(16), primary_key=True)
    account_id: Mapped[str] = mapped_column(String(16))
    amount_paise: Mapped[int] = mapped_column(Integer)
    gateway_status: Mapped[str] = mapped_column(String(16))  # SETTLED | FAILED
    posted: Mapped[bool] = mapped_column(Boolean)


class CreditNote(Base):
    __tablename__ = "credit_notes"
    note_id: Mapped[str] = mapped_column(String(16), primary_key=True)
    account_id: Mapped[str] = mapped_column(String(16))
    amount_paise: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(16))  # DRAFT | ISSUED
    applied: Mapped[bool] = mapped_column(Boolean)


class BillRun(Base):
    __tablename__ = "bill_runs"
    run_id: Mapped[str] = mapped_column(String(16), primary_key=True)
    status: Mapped[str] = mapped_column(String(16))  # STALLED | QUEUED | DONE
    accounts_done: Mapped[int] = mapped_column(Integer)
    accounts_total: Mapped[int] = mapped_column(Integer)


class TaxRate(Base):
    __tablename__ = "tax_rates"
    tax_code: Mapped[str] = mapped_column(String(12), primary_key=True)
    rate_bp: Mapped[int] = mapped_column(Integer)  # basis points: 1800 = 18%


class Invoice(Base):
    __tablename__ = "invoices"
    invoice_id: Mapped[str] = mapped_column(String(20), primary_key=True)
    run_id: Mapped[str] = mapped_column(String(16), index=True)
    account_id: Mapped[str] = mapped_column(String(16))
    subtotal_paise: Mapped[int] = mapped_column(Integer)
    tax_code: Mapped[str] = mapped_column(String(12))
    tax_bp: Mapped[int] = mapped_column(Integer)
    tax_paise: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(12))  # DRAFT | ISSUED


class AccountDiscount(Base):
    __tablename__ = "account_discounts"
    account_id: Mapped[str] = mapped_column(String(16), primary_key=True)
    discount_code: Mapped[str] = mapped_column(String(32), primary_key=True)
    percent: Mapped[int] = mapped_column(Integer)
    valid_until: Mapped[str] = mapped_column(String(10))  # ISO date, inclusive
    active: Mapped[bool] = mapped_column(Boolean)


BILLING_TABLES = [Tariff, PbfTemplate, PbfMap, MediationJob, SwitchFile, RatedCdr, BillingAccount, PlanChange,
                  Payment, CreditNote, BillRun, TaxRate, Invoice, AccountDiscount]


# ------------------------------------------------------------------- engine
def make_engine(url: str):
    if url.startswith("sqlite"):
        path = url.removeprefix("sqlite:///")
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        engine = create_engine(url, connect_args={"timeout": 20})

        @event.listens_for(engine, "connect")
        def _pragmas(conn, _):
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA foreign_keys=ON")
        return engine
    return create_engine(url, pool_pre_ping=True)


engine = make_engine(settings.database_url)


@contextmanager
def session():
    """Commit on success, roll back on any exception."""
    with Session(engine, expire_on_commit=False) as s:
        with s.begin():
            yield s


# -------------------------------------------------------------------- audit
_audit_lock = threading.Lock()  # only the gateway process writes the chain


def _digest(prev: str, *fields: str) -> str:
    return hashlib.sha256(json.dumps([prev, *fields]).encode()).hexdigest()


def audit(incident_id: str, actor: str, event_name: str, detail: dict | None = None) -> None:
    text = json.dumps(detail or {}, sort_keys=True, default=str)
    with _audit_lock, session() as s:
        prev = s.scalar(select(AuditLog.hash).order_by(AuditLog.id.desc()).limit(1)) or "0" * 64
        ts = now()
        s.add(AuditLog(ts=ts, incident_id=incident_id, actor=actor, event=event_name,
                       detail=text, prev_hash=prev,
                       hash=_digest(prev, ts, incident_id, actor, event_name, text)))


def verify_audit_chain() -> tuple[bool, int]:
    """Recompute every hash. Returns (intact, rows checked)."""
    prev, n = "0" * 64, 0
    with session() as s:
        for r in s.scalars(select(AuditLog).order_by(AuditLog.id)):
            n += 1
            if r.prev_hash != prev or r.hash != _digest(prev, r.ts, r.incident_id, r.actor, r.event, r.detail):
                return False, n
            prev = r.hash
    return True, n
