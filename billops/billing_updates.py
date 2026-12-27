"""Billing-update incidents: a change happened somewhere but billing did not follow.

Same contract as catalog.py: preview (read-only), apply, verify. `facts_for` gives the
impact agent its read-only check for these incident codes.
"""
from datetime import datetime, timezone

from sqlalchemy import func, select

from .action_types import Action, PreconditionFailed, Preview
from .db import AccountDiscount, BillingAccount, BillRun, CreditNote, Invoice, Payment, PlanChange, Tariff, TaxRate


def rs(paise: int) -> str:
    return f"Rs {paise / 100:,.2f}"


def tax_paise(subtotal: int, bp: int) -> int:
    return (subtotal * bp + 5000) // 10000  # rounded to the nearest paisa


def _need(row, message: str):
    if not row:
        raise PreconditionFailed(message)
    return row


def _balance_ok(s, account_id: str) -> bool:
    """Recompute the balance from its parts instead of trusting the stored number."""
    acc = s.get(BillingAccount, account_id)
    paid = s.scalar(select(func.coalesce(func.sum(Payment.amount_paise), 0)).where(Payment.account_id == account_id, Payment.posted))
    credit = s.scalar(select(func.coalesce(func.sum(CreditNote.amount_paise), 0))
                      .where(CreditNote.account_id == account_id, CreditNote.applied))
    return acc.balance_paise == acc.charges_paise - paid - credit


# ----------------------------------------------------------- plan change
def _plan_preview(s, p):
    c = _need(s.get(PlanChange, p["change_id"]), f"no plan change {p['change_id']}")
    if c.crm_status != "CONFIRMED":
        raise PreconditionFailed(f"{c.change_id} is {c.crm_status} in the CRM")
    if c.billing_status == "APPLIED":
        raise PreconditionFailed(f"{c.change_id} is already applied")
    _need(s.get(Tariff, c.new_product_id), f"no tariff for {c.new_product_id}")
    acc = _need(s.get(BillingAccount, c.account_id), f"no billing account {c.account_id}")
    return Preview(2, f"Move {acc.account_id} from {acc.product_id} to {c.new_product_id}. Past charges are not prorated",
                   [{"account": acc.account_id, "product_id": acc.product_id, "new": c.new_product_id, "change": c.change_id}])


def _plan_apply(s, p):
    c = s.get(PlanChange, p["change_id"])
    s.get(BillingAccount, c.account_id).product_id = c.new_product_id
    c.billing_status = "APPLIED"
    return f"{c.account_id} is now on {c.new_product_id}"


def _plan_verify(s, p):
    c = s.get(PlanChange, p["change_id"])
    ok = c.billing_status == "APPLIED" and s.get(BillingAccount, c.account_id).product_id == c.new_product_id
    return ok, "account and plan change agree" if ok else "account is not on the new plan"


# --------------------------------------------------------------- payment
def _pay_preview(s, p):
    x = _need(s.get(Payment, p["payment_id"]), f"no payment {p['payment_id']}")
    if x.gateway_status != "SETTLED":
        raise PreconditionFailed(f"{x.payment_id} is {x.gateway_status} at the gateway")
    if x.posted:
        raise PreconditionFailed(f"{x.payment_id} is already posted")
    acc = _need(s.get(BillingAccount, x.account_id), f"no billing account {x.account_id}")
    return Preview(2, f"Post {rs(x.amount_paise)} to {acc.account_id}: balance {rs(acc.balance_paise)} becomes "
                      f"{rs(acc.balance_paise - x.amount_paise)}",
                   [{"account": acc.account_id, "balance_paise": acc.balance_paise, "payment": x.payment_id, "amount": x.amount_paise}])


def _pay_apply(s, p):
    x = s.get(Payment, p["payment_id"])
    s.get(BillingAccount, x.account_id).balance_paise -= x.amount_paise
    x.posted = True
    return f"{rs(x.amount_paise)} posted to {x.account_id}"


def _pay_verify(s, p):
    x = s.get(Payment, p["payment_id"])
    ok = x.posted and _balance_ok(s, x.account_id)
    return ok, "payment posted and balance adds up" if ok else "balance does not add up"


# ----------------------------------------------------------- credit note
def _cn_preview(s, p):
    n = _need(s.get(CreditNote, p["note_id"]), f"no credit note {p['note_id']}")
    if n.status != "ISSUED":
        raise PreconditionFailed(f"{n.note_id} is {n.status}, not issued")
    if n.applied:
        raise PreconditionFailed(f"{n.note_id} is already applied")
    acc = _need(s.get(BillingAccount, n.account_id), f"no billing account {n.account_id}")
    return Preview(2, f"Credit {rs(n.amount_paise)} to {acc.account_id}: balance {rs(acc.balance_paise)} becomes "
                      f"{rs(acc.balance_paise - n.amount_paise)}",
                   [{"account": acc.account_id, "balance_paise": acc.balance_paise, "note": n.note_id, "amount": n.amount_paise}])


def _cn_apply(s, p):
    n = s.get(CreditNote, p["note_id"])
    s.get(BillingAccount, n.account_id).balance_paise -= n.amount_paise
    n.applied = True
    return f"{rs(n.amount_paise)} credited to {n.account_id}"


def _cn_verify(s, p):
    n = s.get(CreditNote, p["note_id"])
    ok = n.applied and _balance_ok(s, n.account_id)
    return ok, "credit applied and balance adds up" if ok else "balance does not add up"


# -------------------------------------------------------------- bill run
def _run_preview(s, p):
    r = _need(s.get(BillRun, p["run_id"]), f"no bill run {p['run_id']}")
    if r.status != "STALLED":
        raise PreconditionFailed(f"{r.run_id} is {r.status}, not stalled")
    return Preview(1, f"Re-queue {r.run_id} from its checkpoint: {r.accounts_total - r.accounts_done:,} accounts left, "
                      f"{r.accounts_done:,} already billed are skipped",
                   [{"run": r.run_id, "status": r.status, "done": r.accounts_done}])


def _run_apply(s, p):
    s.get(BillRun, p["run_id"]).status = "QUEUED"
    return f"{p['run_id']} re-queued from its checkpoint"


def _run_verify(s, p):
    st = s.get(BillRun, p["run_id"]).status
    return st in ("QUEUED", "DONE"), f"{p['run_id']} is {st}"


# ------------------------------------------------------------------- tax
def _wrong_tax(s, run, status="DRAFT"):
    return s.execute(select(Invoice, TaxRate.rate_bp).join(TaxRate, TaxRate.tax_code == Invoice.tax_code)
                     .where(Invoice.run_id == run, Invoice.status == status, Invoice.tax_bp != TaxRate.rate_bp)
                     .order_by(Invoice.invoice_id)).all()


def _tax_preview(s, p):
    rows = _wrong_tax(s, p["run_id"])
    if not rows:
        raise PreconditionFailed(f"no draft invoice in {p['run_id']} has an outdated tax rate")
    delta, issued = sum(tax_paise(i.subtotal_paise, bp) - i.tax_paise for i, bp in rows), len(_wrong_tax(s, p["run_id"], "ISSUED"))
    note = f". {issued} already issued invoices are also wrong and need credit or debit notes" if issued else ""
    return Preview(len(rows), f"Recalculate tax on {len(rows)} draft invoices in {p['run_id']}: total tax changes by "
                              f"Rs {delta / 100:+,.2f}{note}",
                   [{"invoice": i.invoice_id, "tax_bp": i.tax_bp, "tax_paise": i.tax_paise, "new_bp": bp} for i, bp in rows])


def _tax_apply(s, p):
    rows = _wrong_tax(s, p["run_id"])
    for i, bp in rows:
        i.tax_bp, i.tax_paise = bp, tax_paise(i.subtotal_paise, bp)
    return f"Tax recalculated on {len(rows)} draft invoices in {p['run_id']}"


def _tax_verify(s, p):
    drafts = s.execute(select(Invoice, TaxRate.rate_bp).join(TaxRate, TaxRate.tax_code == Invoice.tax_code)
                       .where(Invoice.run_id == p["run_id"], Invoice.status == "DRAFT")).all()
    bad = sum(i.tax_bp != bp or i.tax_paise != tax_paise(i.subtotal_paise, bp) for i, bp in drafts)
    return bad == 0, f"{bad} draft invoices with wrong tax left"


# -------------------------------------------------------------- discount
def _expired(s, code):
    today = datetime.now(timezone.utc).date().isoformat()
    return list(s.scalars(select(AccountDiscount).where(AccountDiscount.discount_code == code, AccountDiscount.active,
                                                        AccountDiscount.valid_until < today).order_by(AccountDiscount.account_id)))


def _disc_preview(s, p):
    rows = _expired(s, p["discount_code"])
    if not rows:
        raise PreconditionFailed(f"{p['discount_code']} is not active past its end date on any account")
    return Preview(len(rows), f"End {p['discount_code']} ({rows[0].percent}%, valid until {rows[0].valid_until}) on {len(rows)} accounts",
                   [{"account": r.account_id, "code": r.discount_code, "valid_until": r.valid_until} for r in rows])


def _disc_apply(s, p):
    rows = _expired(s, p["discount_code"])
    for r in rows:
        r.active = False
    return f"{p['discount_code']} ended on {len(rows)} accounts"


def _disc_verify(s, p):
    left = len(_expired(s, p["discount_code"]))
    return left == 0, f"{left} accounts still have the expired discount"


BILLING_UPDATE_ACTIONS = [
    Action("apply_plan_change", "Apply confirmed plan change to billing", "medium", ("change_id",),
           _plan_preview, _plan_apply, _plan_verify,
           "UPDATE billing_accounts SET product_id = (SELECT new_product_id FROM plan_changes WHERE change_id = :change_id)\n"
           "  WHERE account_id = (SELECT account_id FROM plan_changes WHERE change_id = :change_id);\n"
           "UPDATE plan_changes SET billing_status = 'APPLIED' WHERE change_id = :change_id;"),
    Action("post_payment", "Post settled payment to the balance", "medium", ("payment_id",),
           _pay_preview, _pay_apply, _pay_verify,
           "UPDATE billing_accounts SET balance_paise = balance_paise - :amount WHERE account_id = :account;\n"
           "UPDATE payments SET posted = TRUE WHERE payment_id = :payment_id;"),
    Action("apply_credit_note", "Apply issued credit note to the balance", "medium", ("note_id",),
           _cn_preview, _cn_apply, _cn_verify,
           "UPDATE billing_accounts SET balance_paise = balance_paise - :amount WHERE account_id = :account;\n"
           "UPDATE credit_notes SET applied = TRUE WHERE note_id = :note_id;"),
    Action("resume_bill_run", "Resume bill run from its checkpoint", "low", ("run_id",),
           _run_preview, _run_apply, _run_verify,
           "UPDATE bill_runs SET status = 'QUEUED' WHERE run_id = :run_id;"),
    Action("recalculate_draft_tax", "Recalculate tax on draft invoices", "high", ("run_id",),
           _tax_preview, _tax_apply, _tax_verify,
           "UPDATE invoices i SET tax_bp = t.rate_bp, tax_paise = ROUND(i.subtotal_paise * t.rate_bp / 10000.0)\n"
           "  FROM tax_rates t WHERE t.tax_code = i.tax_code AND i.run_id = :run_id\n"
           "  AND i.status = 'DRAFT' AND i.tax_bp <> t.rate_bp;"),
    Action("deactivate_expired_discount", "End expired discount", "medium", ("discount_code",),
           _disc_preview, _disc_apply, _disc_verify,
           "UPDATE account_discounts SET active = FALSE\n"
           "  WHERE discount_code = :discount_code AND active AND valid_until < CURRENT_DATE;"),
]


def facts_for(s, code: str, e: dict[str, str]) -> tuple[bool, list[str], int] | None:
    """(does the data support the ticket, facts, accounts affected), or None if nothing can be checked."""
    if code == "PLAN_CHANGE_NOT_APPLIED" and "change_id" in e:
        c = s.get(PlanChange, e["change_id"])
        if not c:
            return False, [f"Plan change {e['change_id']} does not exist."], 0
        return (c.crm_status == "CONFIRMED" and c.billing_status == "PENDING",
                [f"Plan change {c.change_id} for {c.account_id} is {c.crm_status} in the CRM and {c.billing_status} in billing."], 1)
    if code == "PAYMENT_NOT_POSTED" and "payment_id" in e:
        x = s.get(Payment, e["payment_id"])
        if not x:
            return False, [f"Payment {e['payment_id']} does not exist."], 0
        return (x.gateway_status == "SETTLED" and not x.posted,
                [f"Payment {x.payment_id} of {rs(x.amount_paise)} for {x.account_id} is {x.gateway_status} at the gateway.",
                 f"It is {'already' if x.posted else 'not'} posted to the account."], 1)
    if code == "CREDIT_NOTE_NOT_APPLIED" and "note_id" in e:
        n = s.get(CreditNote, e["note_id"])
        if not n:
            return False, [f"Credit note {e['note_id']} does not exist."], 0
        return (n.status == "ISSUED" and not n.applied,
                [f"Credit note {n.note_id} of {rs(n.amount_paise)} for {n.account_id} is {n.status}.",
                 f"It is {'already' if n.applied else 'not'} applied to the balance."], 1)
    if code == "BILL_RUN_STALLED" and "run_id" in e:
        r = s.get(BillRun, e["run_id"])
        if not r:
            return False, [f"Bill run {e['run_id']} does not exist."], 0
        left = r.accounts_total - r.accounts_done
        return r.status == "STALLED", [f"Bill run {r.run_id} is {r.status}: {r.accounts_done:,} of {r.accounts_total:,} "
                                       f"accounts billed, {left:,} left."], left
    if code == "TAX_RATE_OUTDATED" and "run_id" in e:
        draft, issued = (len(_wrong_tax(s, e["run_id"], st)) for st in ("DRAFT", "ISSUED"))
        return draft > 0, [f"Bill run {e['run_id']} has {draft} draft and {issued} issued invoices with an outdated tax rate."], draft + issued
    if code == "EXPIRED_DISCOUNT_ACTIVE" and "discount_code" in e:
        n = len(_expired(s, e["discount_code"]))
        return n > 0, [f"Discount {e['discount_code']} is active past its end date on {n} accounts."], n
    return None
