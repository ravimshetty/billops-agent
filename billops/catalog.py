"""The only changes this system can make to billing data.

An LLM never writes SQL here. It can only choose a runbook; the runbook names an
action in this file; parameters must match strict patterns; every statement is
parameterised by SQLAlchemy. Each action offers:
  preview(s, params) -> Preview   read-only: what would change
  apply(s, params)   -> str       the change, inside the caller's transaction
  verify(s, params)  -> (ok, str) independent check afterwards
"""
import hashlib
import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field

from sqlalchemy import func, select, update

from .db import MediationJob, PbfMap, PbfTemplate, RatedCdr, SwitchFile, Tariff

PATTERNS = {
    "product_id": r"TP_[A-Z0-9]+(?:_[A-Z0-9]+){1,4}",
    "job_id": r"MED_[A-Z]+_\d{4}",
    "node": r"MSC-[A-Z]{3}-\d{2}",
    "seq": r"\d{6}",
    "batch_id": r"RT_\d{4}_\d{2}",
}


class PreconditionFailed(Exception):
    """The billing data does not support running this action."""


@dataclass
class Preview:
    affected_rows: int
    summary: str
    before: list = field(default_factory=list)  # before-image of rows to change

    @property
    def digest(self) -> str:
        return hashlib.sha256(json.dumps(self.before, sort_keys=True).encode()).hexdigest()


@dataclass(frozen=True)
class Action:
    key: str
    title: str
    risk: str  # low | medium | high
    params: tuple[str, ...]
    preview: Callable
    apply: Callable
    verify: Callable
    sql: str  # shown to approvers; documentation of what apply() does


APPROVALS_BY_RISK = {"low": 0, "medium": 1, "high": 2}


def check_params(action: Action, params: dict) -> dict:
    if set(params) != set(action.params):
        raise PreconditionFailed(f"{action.key} needs exactly {list(action.params)}")
    for k, v in params.items():
        if not isinstance(v, str) or not re.fullmatch(PATTERNS[k], v):
            raise PreconditionFailed(f"parameter {k} is malformed")
    return params


# ------------------------------------------------------ 1. missing PBF map
def _pbf_preview(s, p):
    job, tariff = s.get(MediationJob, p["job_id"]), s.get(Tariff, p["product_id"])
    if s.get(PbfMap, p["product_id"]):
        raise PreconditionFailed(f"PBF map for {p['product_id']} already exists")
    if not tariff:
        raise PreconditionFailed(f"no tariff on file for {p['product_id']}")
    tpl = s.get(PbfTemplate, tariff.plan_family)
    if not tpl:
        raise PreconditionFailed(f"no PBF template for family {tariff.plan_family}")
    if not job or job.product_id != p["product_id"] or job.status != "FAILED":
        raise PreconditionFailed(f"{p['job_id']} is not a failed job for {p['product_id']}")
    return Preview(2, f"Insert 1 PBF map row for {p['product_id']} from template {tpl.plan_family}; "
                      f"re-queue {job.job_id} ({job.cdr_count:,} CDRs)",
                   [{"job": job.job_id, "status": job.status, "template": tpl.plan_family,
                     "rating_group": tpl.rating_group, "charge_code": tpl.charge_code}])


def _pbf_apply(s, p):
    tpl = s.get(PbfTemplate, s.get(Tariff, p["product_id"]).plan_family)
    s.add(PbfMap(product_id=p["product_id"], rating_group=tpl.rating_group, charge_code=tpl.charge_code))
    s.get(MediationJob, p["job_id"]).status = "QUEUED"
    return f"PBF map created for {p['product_id']}; {p['job_id']} re-queued"


def _pbf_verify(s, p):
    ok = bool(s.get(PbfMap, p["product_id"])) and s.get(MediationJob, p["job_id"]).status in ("QUEUED", "DONE")
    return ok, "PBF map present and job re-queued" if ok else "PBF map or job state is wrong"


# ----------------------------------------------------- 2. missing metafile
def _meta_preview(s, p):
    f = s.get(SwitchFile, (p["node"], p["seq"]))
    if not f:
        raise PreconditionFailed(f"no file {p['node']}/{p['seq']} in the landing area")
    if not f.data_present:
        raise PreconditionFailed("the data file is missing too; a metafile resend will not help")
    if f.meta_present:
        raise PreconditionFailed("the metafile is already present")
    return Preview(1, f"Ask {f.node} to resend the metafile for seq {f.seq}, then release the hold "
                      f"({f.cdr_count:,} CDRs)", [{"node": f.node, "seq": f.seq, "status": f.status}])


def _meta_apply(s, p):
    f = s.get(SwitchFile, (p["node"], p["seq"]))
    # Simulated switch: the resend arrives at once. Replace with your SFTP adapter.
    f.meta_present, f.status = True, "RELEASED"
    return f"Metafile for {f.node}/{f.seq} received (simulated switch); hold released"


def _meta_verify(s, p):
    f = s.get(SwitchFile, (p["node"], p["seq"]))
    ok = f.meta_present and f.status == "RELEASED"
    return ok, "metafile present and file released" if ok else "file is still on hold"


# ------------------------------------------------------- 3. duplicate CDRs
def _dup_rows(s, batch):
    rn = func.row_number().over(partition_by=RatedCdr.cdr_id, order_by=RatedCdr.row_id).label("rn")
    q = select(RatedCdr.row_id, RatedCdr.charge_paise, RatedCdr.subscriber, rn).where(
        RatedCdr.batch_id == batch, RatedCdr.status == "STAGED").subquery()
    return s.execute(select(q.c.row_id, q.c.charge_paise, q.c.subscriber)
                     .where(q.c.rn > 1).order_by(q.c.row_id)).all()


def _dup_preview(s, p):
    rows = _dup_rows(s, p["batch_id"])
    if not rows:
        raise PreconditionFailed(f"no duplicate CDRs in {p['batch_id']}")
    total, subs = sum(r.charge_paise for r in rows), len({r.subscriber for r in rows})
    return Preview(len(rows), f"Quarantine {len(rows)} duplicate rows in {p['batch_id']}: prevents "
                              f"Rs {total / 100:,.2f} of double charges for {subs} subscribers",
                   [{"row_id": r.row_id, "status": "STAGED"} for r in rows])


def _dup_apply(s, p):
    ids = [r.row_id for r in _dup_rows(s, p["batch_id"])]
    s.execute(update(RatedCdr).where(RatedCdr.row_id.in_(ids)).values(status="QUARANTINED"))
    return f"{len(ids)} duplicate rows quarantined in {p['batch_id']}"


def _dup_verify(s, p):
    left = len(_dup_rows(s, p["batch_id"]))
    return left == 0, f"{left} duplicates left in {p['batch_id']}"


# ----------------------------------------------------------- 4. wrong rate
def _misrated(s, batch):
    return s.execute(select(RatedCdr, Tariff.rate_paise.label("right"))
                     .join(Tariff, Tariff.product_id == RatedCdr.product_id)
                     .where(RatedCdr.batch_id == batch, RatedCdr.status == "STAGED",
                            RatedCdr.rate_paise != Tariff.rate_paise).order_by(RatedCdr.row_id)).all()


def _rate_preview(s, p):
    rows = _misrated(s, p["batch_id"])
    if not rows:
        raise PreconditionFailed(f"every row in {p['batch_id']} matches its tariff")
    delta = sum(c.minutes * right - c.charge_paise for c, right in rows)
    return Preview(len(rows), f"Re-rate {len(rows)} CDRs in {p['batch_id']} to the current tariff: "
                              f"net change Rs {delta / 100:+,.2f}",
                   [{"row_id": c.row_id, "rate_paise": c.rate_paise, "charge_paise": c.charge_paise,
                     "new_rate_paise": right} for c, right in rows])


def _rate_apply(s, p):
    rows = _misrated(s, p["batch_id"])
    for c, right in rows:
        c.rate_paise, c.charge_paise = right, c.minutes * right
    return f"{len(rows)} CDRs re-rated in {p['batch_id']}"


def _rate_verify(s, p):
    left = len(_misrated(s, p["batch_id"]))
    return left == 0, f"{left} mis-rated CDRs left in {p['batch_id']}"


ACTIONS = {a.key: a for a in [
    Action("insert_pbf_map", "Create missing PBF map and re-queue job", "low", ("product_id", "job_id"),
           _pbf_preview, _pbf_apply, _pbf_verify,
           "INSERT INTO pbf_map (product_id, rating_group, charge_code)\n"
           "  SELECT :product_id, rating_group, charge_code FROM pbf_map_template\n"
           "  WHERE plan_family = (SELECT plan_family FROM tariffs WHERE product_id = :product_id);\n"
           "UPDATE mediation_jobs SET status = 'QUEUED' WHERE job_id = :job_id;"),
    Action("request_metafile_resend", "Request metafile resend and release hold", "low", ("node", "seq"),
           _meta_preview, _meta_apply, _meta_verify,
           "-- switch adapter: resend .meta for :node / :seq\n"
           "UPDATE switch_files SET meta_present = TRUE, status = 'RELEASED'\n"
           "  WHERE node = :node AND seq = :seq;"),
    Action("quarantine_duplicate_cdrs", "Quarantine duplicate CDRs", "medium", ("batch_id",),
           _dup_preview, _dup_apply, _dup_verify,
           "UPDATE rated_cdr_stage SET status = 'QUARANTINED' WHERE row_id IN (\n"
           "  SELECT row_id FROM (SELECT row_id, ROW_NUMBER() OVER\n"
           "    (PARTITION BY cdr_id ORDER BY row_id) rn FROM rated_cdr_stage\n"
           "    WHERE batch_id = :batch_id AND status = 'STAGED') d WHERE rn > 1);"),
    Action("rerate_batch", "Re-rate batch to current tariff", "high", ("batch_id",),
           _rate_preview, _rate_apply, _rate_verify,
           "UPDATE rated_cdr_stage c SET rate_paise = t.rate_paise,\n"
           "  charge_paise = c.minutes * t.rate_paise FROM tariffs t\n"
           "  WHERE t.product_id = c.product_id AND c.batch_id = :batch_id\n"
           "  AND c.status = 'STAGED' AND c.rate_paise <> t.rate_paise;"),
]}
