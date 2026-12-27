"""Creates tables and loads runbooks, demo users and simulated billing data."""
import random
import secrets

import pyotp
from sqlalchemy import delete, insert

from . import security
from .config import settings
from .db import (BILLING_TABLES, Base, MediationJob, PbfMap, PbfTemplate, RatedCdr, Runbook, SwitchFile, Tariff,
                 User, engine, session)

RUNBOOKS = [
    ("RB-017", "PBF_MAP_NOT_FOUND", "Missing PBF map for a newly launched tariff plan", "insert_pbf_map",
     "Cause: a new tariff product was launched but its PBF map row was not created, so the mediation job fails "
     "and rating is blocked. Fix: create the PBF map from the plan family template and re-queue the failed job."),
    ("RB-031", "METAFILE_NOT_RECEIVED", "Metafile missing after switch-side SFTP retry limit", "request_metafile_resend",
     "Cause: the switch sent the data file but its SFTP retries ran out before the metafile was sent, so the "
     "collector keeps the file on hold. Fix: request the metafile again from the switch and release the hold on arrival."),
    ("RB-044", "DUPLICATE_CDR_SPIKE", "Duplicate CDRs after a mediation re-run", "quarantine_duplicate_cdrs",
     "Cause: a mediation re-run loaded the same CDRs into the batch twice, so subscribers would be charged twice. "
     "Fix: quarantine every copy after the first in the batch, then release the batch to billing."),
    ("RB-052", "TARIFF_RATE_MISMATCH", "Batch rated with an outdated tariff rate", "rerate_batch",
     "Cause: the rating engine used a cached tariff rate from before the price change, so charges in the batch are "
     "wrong. Fix: re-rate the affected CDRs in the batch with the current tariff before invoicing."),
    ("RB-027", "ASN1_DECODE_ERROR", "Decoder template outdated after a switch firmware upgrade", "",
     "Cause: a switch firmware upgrade added a field that the ASN.1 decoder template does not know, so CDR files are "
     "rejected. Fix: an engineer must update the decoder template, test it on a sample file and re-process the files."),
    ("RB-060", "OTHER", "Autopay rejected by the payment gateway", "",
     "Cause: the payment gateway or bank rejected the automatic payment. Fix: the payments team must check the gateway "
     "response; never retry a customer payment automatically."),
]

USERS = [("asha", "engineer"), ("vikram", "approver"), ("meera", "approver"), ("viewer", "viewer")]


def reset_billing() -> None:
    """Restore the simulated billing data to its broken starting state."""
    rnd = random.Random(7)
    with session() as s:
        for t in BILLING_TABLES:
            s.execute(delete(t))
        s.add_all([Tariff(product_id=p, plan_family=f, rate_paise=r) for p, f, r in [
            ("TP_5G_UNL_299", "5G_UNLIMITED", 45), ("TP_5G_UNL_499", "5G_UNLIMITED", 40),
            ("TP_4G_DAY_199", "4G_DAILY", 60), ("TP_4G_DAY_249", "4G_DAILY", 55),
            ("TP_ROAM_GCC_999", "ROAMING_GCC", 300)]])  # no template for ROAMING_GCC
        s.add_all([PbfTemplate(plan_family="5G_UNLIMITED", rating_group="RG510", charge_code="CC5G"),
                   PbfTemplate(plan_family="4G_DAILY", rating_group="RG410", charge_code="CC4G"),
                   PbfMap(product_id="TP_4G_DAY_199", rating_group="RG410", charge_code="CC4G")])
        s.add_all([MediationJob(job_id=j, product_id=p, status=st, cdr_count=n) for j, p, st, n in [
            ("MED_DAILY_0417", "TP_5G_UNL_299", "FAILED", 18240), ("MED_DAILY_0418", "TP_5G_UNL_499", "FAILED", 7310),
            ("MED_HOURLY_0932", "TP_4G_DAY_249", "FAILED", 2150), ("MED_DAILY_0402", "TP_4G_DAY_199", "DONE", 15002),
            ("MED_ROAM_0055", "TP_ROAM_GCC_999", "FAILED", 640)]])
        s.add_all([SwitchFile(node=n, seq=q, data_present=d, meta_present=m, status=st, cdr_count=c)
                   for n, q, d, m, st, c in [
            ("MSC-HYD-02", "004812", True, False, "HELD", 9610), ("MSC-BLR-01", "011207", True, False, "HELD", 4420),
            ("MSC-MUM-03", "007731", True, False, "HELD", 12875), ("MSC-DEL-04", "002290", False, False, "HELD", 0),
            ("MSC-HYD-02", "004811", True, True, "RELEASED", 9544)]])
        rows, rid = [], 0

        def cdr(cid, batch, sub, product, minutes, rate):
            nonlocal rid
            rid += 1
            rows.append(dict(row_id=rid, cdr_id=cid, batch_id=batch, subscriber=sub, product_id=product, minutes=minutes,
                             rate_paise=rate, charge_paise=minutes * rate, status="STAGED"))
        for batch, dups, wrong in [("RT_1014_07", 26, 0), ("RT_1016_02", 9, 0), ("RT_1018_03", 0, 74),
                                   ("RT_1021_05", 0, 31), ("RT_1012_01", 0, 0)]:
            made = []
            for i in range(400):
                right = 45
                row = (f"{batch[3:]}-{i:05d}", batch, f"SUB{rnd.randrange(250):05d}", "TP_5G_UNL_299",
                       rnd.randint(1, 40), 60 if i < wrong else right)
                made.append(row)
                cdr(*row)
            for row in rnd.sample(made, dups):
                cdr(*row)
        s.execute(insert(RatedCdr), rows)


def init(reset_users: bool = False) -> list[tuple[str, str, str, str]]:
    """Safe to run twice. Returns newly created users as (name, role, password, totp secret)."""
    security.ensure_keys()
    Base.metadata.create_all(engine)
    created = []
    with session() as s:
        for rid, code, title, action, body in RUNBOOKS:
            s.merge(Runbook(id=rid, code=code, title=title, action=action, body=body, origin="curated"))
        for name, role in USERS:
            u = s.get(User, name)
            if u and not reset_users:
                continue
            pw, secret = secrets.token_urlsafe(12), pyotp.random_base32()
            s.merge(User(username=name, role=role, password_hash=security.hash_password(pw), totp_secret=secret,
                         last_totp_step=0, failed_attempts=0, locked_until=0, active=True))
            created.append((name, role, pw, secret))
    reset_billing()
    return created


def save_credentials(created) -> str:
    path = settings.secrets_dir / "demo_users.txt"
    lines = ["Demo logins. Generated on this machine; this folder is git-ignored.",
             "Add each approver to an authenticator app with its setup key.", ""]
    for name, role, pw, secret in created:
        lines += [f"{name} ({role})", f"  password:  {pw}", f"  setup key: {secret}",
                  f"  otpauth:   {pyotp.TOTP(secret).provisioning_uri(name=name, issuer_name='BillOps')}", ""]
    path.write_text("\n".join(lines), encoding="utf-8")
    path.chmod(0o600)
    return str(path)
