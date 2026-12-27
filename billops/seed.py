"""Creates tables and loads runbooks, demo users and simulated billing data."""
import random
import secrets

import pyotp
from sqlalchemy import delete, insert

from . import security
from .config import settings
from .billing_updates import tax_paise
from .db import (BILLING_TABLES, AccountDiscount, Base, BillingAccount, BillRun, CreditNote, Invoice, MediationJob, Payment,
                 PbfMap, PbfTemplate, PlanChange, RatedCdr, Runbook, SwitchFile, Tariff, TaxRate, User, engine, session)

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
    ("RB-071", "PLAN_CHANGE_NOT_APPLIED", "Plan change confirmed in CRM but not in billing", "apply_plan_change",
     "Cause: the CRM confirmed the plan change but the update message to billing was lost, so the account is still billed "
     "on the old plan. Fix: apply the pending plan change to the billing account. Proration for past days is a separate step."),
    ("RB-074", "PAYMENT_NOT_POSTED", "Settled payment not posted to the account", "post_payment",
     "Cause: the payment gateway settled the payment but the posting update to billing failed, so the balance still shows "
     "it as unpaid. Fix: post the settled payment to the account balance once. Never post a failed payment."),
    ("RB-077", "CREDIT_NOTE_NOT_APPLIED", "Issued credit note not applied to the balance", "apply_credit_note",
     "Cause: the credit note was issued but the update that reduces the account balance did not run. "
     "Fix: apply the issued credit note to the account balance once. A draft credit note must be issued first."),
    ("RB-080", "BILL_RUN_STALLED", "Bill cycle run stalled before completion", "resume_bill_run",
     "Cause: the bill run worker stopped, so the remaining accounts in the cycle have no invoice. "
     "Fix: re-queue the bill run from its checkpoint; accounts already billed are not billed again."),
    ("RB-083", "TAX_RATE_OUTDATED", "Draft invoices calculated with an outdated tax rate", "recalculate_draft_tax",
     "Cause: the bill run used a cached tax rate from before the tax update, so tax on the draft invoices is wrong. "
     "Fix: recalculate tax on the draft invoices in the run. Issued invoices need a credit or debit note instead."),
    ("RB-086", "EXPIRED_DISCOUNT_ACTIVE", "Promotional discount still active after its end date", "deactivate_expired_discount",
     "Cause: the job that ends promotions did not update these accounts, so the expired discount is still applied. "
     "Fix: deactivate the discount only on accounts where its end date has passed."),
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
        s.add(TaxRate(tax_code="GST", rate_bp=1800))
        s.add_all([Payment(payment_id=i, account_id=a, amount_paise=p, gateway_status=g, posted=d) for i, a, p, g, d in [
            ("PAY-20261101", "ACC10000001", 59900, "SETTLED", False), ("PAY-20261102", "ACC10000002", 29900, "SETTLED", False),
            ("PAY-20261103", "ACC10000003", 49900, "FAILED", False), ("PAY-20261104", "ACC10000004", 19900, "SETTLED", True)]])
        s.add_all([CreditNote(note_id=i, account_id=a, amount_paise=p, status=st, applied=d) for i, a, p, st, d in [
            ("CN-004501", "ACC10000005", 15000, "ISSUED", False), ("CN-004502", "ACC10000006", 8000, "DRAFT", False),
            ("CN-004503", "ACC10000007", 12000, "ISSUED", True)]])
        reduced = {"ACC10000004": 19900, "ACC10000007": 12000}
        s.add_all([BillingAccount(account_id=f"ACC100000{n:02d}", product_id="TP_4G_DAY_199", charges_paise=79900,
                                  balance_paise=79900 - reduced.get(f"ACC100000{n:02d}", 0)) for n in range(1, 41)])
        s.add_all([PlanChange(change_id=i, account_id=a, new_product_id=p, crm_status=c, billing_status=b) for i, a, p, c, b in [
            ("PCR-330101", "ACC10000008", "TP_5G_UNL_299", "CONFIRMED", "PENDING"),
            ("PCR-330102", "ACC10000009", "TP_5G_UNL_499", "CONFIRMED", "PENDING"),
            ("PCR-330103", "ACC10000010", "TP_5G_UNL_299", "CANCELLED", "PENDING"),
            ("PCR-330104", "ACC10000011", "TP_4G_DAY_199", "CONFIRMED", "APPLIED")]])
        s.add_all([BillRun(run_id=i, status=st, accounts_done=d, accounts_total=t) for i, st, d, t in [
            ("BR_202611_C05", "STALLED", 41200, 60000), ("BR_202611_C10", "STALLED", 900, 35500),
            ("BR_202611_C15", "DONE", 28000, 28000), ("BR_202612_C05", "QUEUED", 0, 61000)]])
        for run, old, issued in [("BR_202612_C10", 24, 3), ("BR_202612_C15", 10, 0), ("BR_202612_C20", 0, 0)]:
            s.add(BillRun(run_id=run, status="DONE", accounts_done=30, accounts_total=30))
            for n in range(1, 31):  # the first `issued` invoices are wrong too, but already with the customer
                sub, bp = rnd.randint(20000, 150000), 1500 if n <= old else 1800
                s.add(Invoice(invoice_id=f"INV{run[2:]}_{n:04d}", run_id=run, account_id=f"ACC100000{n:02d}", subtotal_paise=sub,
                              tax_code="GST", tax_bp=bp, tax_paise=tax_paise(sub, bp), status="ISSUED" if n <= issued else "DRAFT"))
        for code, end, accounts in [("DISC_DIWALI_20", "2026-11-15", range(12, 30)), ("DISC_WELCOME_10", "2099-12-31", range(1, 8)),
                                    ("DISC_MONSOON_15", "2026-09-30", range(30, 36))]:
            s.add_all([AccountDiscount(account_id=f"ACC100000{n:02d}", discount_code=code, percent=int(code[-2:]),
                                       valid_until=end, active=True) for n in accounts])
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
