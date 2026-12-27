"""Check 6: live A/B report. Variant A and B are the two diagnosis prompts."""
import math

from sqlalchemy import func, select

from .db import Approval, Incident, ReviewItem, session

MIN_PER_ARM = 50


def two_proportion_p(ok_a: int, n_a: int, ok_b: int, n_b: int) -> float | None:
    """Two-sided p-value for a difference between two rates."""
    if not n_a or not n_b:
        return None
    pooled = (ok_a + ok_b) / (n_a + n_b)
    se = math.sqrt(pooled * (1 - pooled) * (1 / n_a + 1 / n_b))
    if se == 0:
        return 1.0
    return math.erfc(abs(ok_a / n_a - ok_b / n_b) / se / math.sqrt(2))


def report() -> dict:
    arms = {}
    with session() as s:
        for v in "AB":
            votes = dict(s.execute(select(Approval.decision, func.count()).join(Incident).where(Incident.variant == v)
                                   .group_by(Approval.decision)).all())
            labels = dict(s.execute(select(ReviewItem.label, func.count()).join(Incident)
                                    .where(Incident.variant == v, ReviewItem.label != "").group_by(ReviewItem.label)).all())
            n, quality = s.execute(select(func.count(), func.avg(Incident.quality))
                                   .where(Incident.variant == v, Incident.route != "")).one()
            arms[v] = {"incidents": n, "avg_evaluator_score": round(quality or 0, 3),
                       "approved": votes.get("approve", 0), "rejected": votes.get("reject", 0),
                       "review_pass": labels.get("pass", 0), "review_fail": labels.get("fail", 0)}
    a, b = arms["A"], arms["B"]
    na, nb = a["approved"] + a["rejected"], b["approved"] + b["rejected"]
    p = two_proportion_p(a["approved"], na, b["approved"], nb)
    if min(na, nb) < MIN_PER_ARM:
        verdict = f"Not enough data: {na} and {nb} human decisions, {MIN_PER_ARM} needed in each arm."
    elif p < 0.05:
        verdict = f"Variant {'A' if a['approved'] / na > b['approved'] / nb else 'B'} is approved more often."
    else:
        verdict = "No significant difference in approval rate."
    return {"arms": arms, "p_value": p, "verdict": verdict}
