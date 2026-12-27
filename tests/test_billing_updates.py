"""The six billing-update incidents, from ticket to verified database change."""
from evals.env import orch, submit

import pytest

from billops.db import AccountDiscount, Approval, BillingAccount, BillRun, Incident, Invoice, PlanChange, session


def approve(inc, *names):
    with session() as s:
        for n in names:
            s.add(Approval(incident_id=inc.id, plan_hash=inc.plan_hash, username=n, decision="approve"))
    orch.resume(inc.id)
    with session() as s:
        return s.get(Incident, inc.id)


def row(model, key):
    with session() as s:
        return s.get(model, key)


def test_plan_change_moves_the_account():
    inc, _ = submit("Plan change not applied", "Plan change PCR-330101 not applied")
    assert row(BillingAccount, "ACC10000008").product_id == "TP_4G_DAY_199"  # nothing before approval
    assert approve(inc, "vikram").status == "resolved"
    assert row(BillingAccount, "ACC10000008").product_id == "TP_5G_UNL_299"
    assert row(PlanChange, "PCR-330101").billing_status == "APPLIED"


@pytest.mark.parametrize("title,ref,account,amount", [
    ("Payment not posted", "PAY-20261101", "ACC10000001", 59900),
    ("Credit note not applied", "CN-004501", "ACC10000005", 15000)])
def test_balance_is_reduced_exactly_once(title, ref, account, amount):
    first, _ = submit(title, f"{title} {ref}")
    second, _ = submit(title, f"{title} {ref}")  # the same problem reported twice
    assert approve(first, "vikram").status == "resolved"
    assert approve(second, "vikram").status == "escalated"  # data changed, so this approval is void
    assert row(BillingAccount, account).balance_paise == 79900 - amount


def test_bill_run_resumes_on_its_own():
    inc, _ = submit("Bill run stalled", "Bill run BR_202611_C05 stalled")
    r = row(BillRun, "BR_202611_C05")
    assert (inc.status, inc.route, r.status, r.accounts_done) == ("resolved", "auto", "QUEUED", 41200)


def test_tax_fix_needs_two_people_and_leaves_issued_invoices_alone():
    inc, _ = submit("Tax rate outdated", "Old GST rate in BR_202612_C10")
    assert inc.approvals_required == 2 and "3 already issued" in inc.plan["summary"]
    assert approve(inc, "vikram", "meera").status == "resolved"
    issued, draft = row(Invoice, "INV_202612_C10_0001"), row(Invoice, "INV_202612_C10_0004")
    assert (issued.status, issued.tax_bp) == ("ISSUED", 1500)
    assert draft.tax_bp == 1800 and draft.tax_paise == round(draft.subtotal_paise * 0.18)


def test_only_expired_discounts_end():
    inc, _ = submit("Expired discount still active", "Expired discount DISC_DIWALI_20")
    assert approve(inc, "vikram").status == "resolved"
    assert not row(AccountDiscount, ("ACC10000012", "DISC_DIWALI_20")).active
    assert row(AccountDiscount, ("ACC10000001", "DISC_WELCOME_10")).active
