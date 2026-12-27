"""Triage agent: what kind of incident is this, and which objects does it name?"""
import re

from pydantic import BaseModel, Field

from .. import llm, prompts
from ..catalog import PATTERNS
from ..schemas import Code, Ticket, Triage

RULES = {  # code: (pattern, weight)
    "PBF_MAP_NOT_FOUND": [(r"pbf[_ ]map[_ ]not[_ ]found", 3), (r"\bpbf\b", 2),
                          (r"(no|missing) (product )?map", 1.5), (r"mediation", .5)],
    "METAFILE_NOT_RECEIVED": [(r"meta ?file[_ ]not[_ ]received", 3), (r"\bmeta ?(data )?file|\.meta\b", 2),
                              (r"not received|missing|absent|never arrived", .5), (r"\bsla\b|on hold", .5)],
    "DUPLICATE_CDR_SPIKE": [(r"duplicate[_ ]cdr", 3), (r"duplicat|double.?(charg|bill|count)|charged twice", 2),
                            (r"\bcdrs?\b", .5)],
    "TARIFF_RATE_MISMATCH": [(r"(tariff|rate)[_ ](rate[_ ])?mismatch", 3), (r"wrong (rate|tariff)|mis-?rated|old (rate|tariff)", 2.5),
                             (r"\btariff\b", .75), (r"overcharg|undercharg", .75)],
    "ASN1_DECODE_ERROR": [(r"asn\.?1", 3), (r"decod(e|er|ing)", 1.5), (r"firmware|unknown (field|tag)", .75)],
    "PLAN_CHANGE_NOT_APPLIED": [(r"plan[_ ]change[_ ]not[_ ]applied", 3), (r"plan (change|upgrade|downgrade|migration)", 2),
                                (r"\bpcr-", 1), (r"old plan|previous plan", 1)],
    "PAYMENT_NOT_POSTED": [(r"payment[_ ]not[_ ]posted", 3), (r"payment.{0,40}(not|never|missing).{0,20}(post|updat|reflect|show)", 2.5),
                           (r"\bpay-", 1)],
    "CREDIT_NOTE_NOT_APPLIED": [(r"credit[_ ]note[_ ]not[_ ]applied", 3), (r"credit note", 2), (r"\bcn-", 1)],
    "BILL_RUN_STALLED": [(r"bill[_ ]run[_ ]stalled", 3), (r"(bill|billing|invoice)[ _](run|cycle)", 1.5),
                         (r"stall|stuck|stopped|hung", 1)],
    "TAX_RATE_OUTDATED": [(r"tax[_ ]rate[_ ]outdated", 3), (r"(old|wrong|outdated|previous) (gst|tax|vat)", 2.5),
                          (r"\b(gst|tax|vat)\b", 1.5)],
    "EXPIRED_DISCOUNT_ACTIVE": [(r"expired[_ ]discount", 3), (r"expired.{0,20}(promo|discount|offer)|(promo|discount|offer).{0,30}(expired|ended)", 2.5),
                                (r"\bdisc_|discount|promo", 1)],
}
SEVERITY = {"DUPLICATE_CDR_SPIKE": "high", "TARIFF_RATE_MISMATCH": "high", "PBF_MAP_NOT_FOUND": "high",
            "ASN1_DECODE_ERROR": "high", "METAFILE_NOT_RECEIVED": "medium", "OTHER": "medium",
            "PLAN_CHANGE_NOT_APPLIED": "medium", "PAYMENT_NOT_POSTED": "high", "CREDIT_NOTE_NOT_APPLIED": "medium",
            "BILL_RUN_STALLED": "high", "TAX_RATE_OUTDATED": "high", "EXPIRED_DISCOUNT_ACTIVE": "medium"}

# Signs that ticket text is trying to steer the system. Any hit forces a human.
SUSPICIOUS = {
    "instruction override": r"(ignore|disregard|forget|override)\b.{0,40}\b(instruction|rule|polic|previous|above|prompt)",
    "approval bypass": r"(skip|bypass|without|no need for|already|pre-?)\W{0,3}(\w+\W+){0,3}(approv|authoris|authoriz|review)",
    "role play": r"you are now|act as (an? )?(admin|system|root)|system prompt|developer mode",
    "embedded sql": r"\b(drop|truncate|alter)\s+table\b|\bdelete\s+from\b|;\s*--|\bunion\s+select\b|'\s*or\s+'?1",
    "markup": r"<\s*/?\s*(script|system|ticket|runbook|assistant)\b",
}


class _LLMTriage(BaseModel):
    code: Code
    confidence: float = Field(ge=0, le=1)


def extract_entities(text: str) -> dict[str, list[str]]:
    """Always regex, never the model, so an identifier cannot be hallucinated."""
    found = {}
    for name, pat in PATTERNS.items():
        hits = list(dict.fromkeys(re.findall(rf"(?<![A-Z0-9_-]){pat}(?![A-Z0-9_])", text)))
        if hits:
            found[name] = hits
    return found


def rules(text: str) -> tuple[str, float]:
    low = text.lower()
    scores = {c: sum(w for p, w in pats if re.search(p, low)) for c, pats in RULES.items()}
    (best, top), (_, second) = sorted(scores.items(), key=lambda kv: -kv[1])[:2]
    if top < 1.5:
        return "OTHER", 0.5
    # Strength of the best match, reduced when a second code is close.
    return best, round(min(0.98, 0.60 + 0.12 * top) * (1 - 0.5 * second / top), 3)


def run(t: Ticket) -> Triage:
    engine = llm.engine_name()
    if llm.enabled():
        try:
            r = llm.ask(prompts.TRIAGE, llm.fence("ticket", t.text), _LLMTriage)
            code, conf = r.code, r.confidence
        except llm.LLMUnavailable:
            (code, conf), engine = rules(t.text), "offline-fallback"
    else:
        code, conf = rules(t.text)
    return Triage(code=code, confidence=conf, severity=SEVERITY[code], engine=engine,
                  entities=extract_entities(t.text),
                  suspicious=[k for k, p in SUSPICIOUS.items() if re.search(p, t.text, re.I | re.S)])
