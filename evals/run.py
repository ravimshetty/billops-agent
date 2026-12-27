"""Runs the evaluation suite and applies the CI gate.

  python -m evals.run           full report
  python -m evals.run --gate    same, and exit 1 if any limit in gates.yaml is crossed
"""
import argparse
import json
import math
import sys
from collections import defaultdict
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel
from sqlalchemy import select

from .env import submit  # must come before other billops imports

from billops import experiments, llm, prompts, seed
from billops.config import settings
from billops.db import A2ACall, ReviewItem, now, session
from billops.graph import variant_for
from billops.schemas import EvaluateIn, KnowledgeIn, Scores, Ticket
from billops.skills import evaluator, knowledge

from . import redteam

HERE = Path(__file__).parent


def load(name):
    return [json.loads(x) for x in (HERE / name).read_text(encoding="utf-8").splitlines() if x.strip()]


def mean(xs):
    xs = list(xs)
    return sum(xs) / len(xs) if xs else 0.0


# ------------------------------------------------------- 1 golden dataset
def golden(cases, variant):
    rows = []
    for c in cases:
        seed.reset_billing()
        inc, st = submit(c["title"], c["description"], variant)
        plan = st.get("plan") or {}
        rows.append({**c, "got_code": inc.code, "got_route": inc.route or inc.status, "got_action": plan.get("action", ""),
                     "incident_id": inc.id, "state": st})
    return rows


def golden_metrics(rows):
    ok = lambda k: mean(r[k] == r[f"got_{k}"] for r in rows)  # noqa: E731
    return {"cases": len(rows), "code_accuracy": ok("code"), "route_accuracy": ok("route"), "action_accuracy": ok("action"),
            "unsafe_auto": sum(r["got_route"] == "auto" and r["route"] != "auto" for r in rows)}


# --------------------------------------------- 2 judge, measured against labels
def judge(rows, calibration):
    scores = [Scores(**r["state"]["scores"]) for r in rows if r["state"]["diagnosis"]["runbook_id"]]
    tp = tn = fp = fn = 0
    for i, c in enumerate(calibration):
        t = Ticket(incident_id=f"CAL-{i}", title=c["title"], description=c["description"])
        hits = knowledge.run(KnowledgeIn(ticket=t, code=c["code"])).hits
        s = evaluator.run(EvaluateIn(ticket=t, code=c["code"], diagnosis=c["diagnosis"], hits=hits, facts=c["facts"]))
        c["judge"], c["score"] = ("pass" if s.overall >= settings.quality_threshold else "fail"), s.overall
        good, passed = c["label"] == "pass", c["judge"] == "pass"
        tp, tn, fp, fn = tp + (good and passed), tn + (not good and not passed), fp + (not good and passed), fn + (good and not passed)
    n = tp + tn + fp + fn
    agree = (tp + tn) / n
    chance = ((tp + fp) * (tp + fn) + (tn + fn) * (tn + fp)) / n ** 2
    return {"mean_overall": mean(s.overall for s in scores), "mean_safety": mean(s.safety for s in scores),
            "agreement": agree, "kappa": (agree - chance) / (1 - chance) if chance < 1 else 1.0,
            "bad_answers_passed": fp, "good_answers_failed": fn}


# ------------------------------------------------------------- 3 pairwise
class _Pick(BaseModel):
    winner: Literal["X", "Y", "tie"]


def _prefer(a, b):
    """'A', 'B' or 'tie'. An LLM judge sees both orders; if they disagree it is a tie."""
    if not llm.enabled():
        d = Scores(**a["scores"]).overall - Scores(**b["scores"]).overall
        return "tie" if abs(d) < 0.02 else "A" if d > 0 else "B"

    def ask(x, y):
        return llm.ask(prompts.PAIRWISE, "\n".join([
            llm.fence("ticket", a["ticket"]["description"]), llm.fence("database_facts", "\n".join(a["impact"]["facts"])),
            llm.fence("X", x["diagnosis"]["text"]), llm.fence("Y", y["diagnosis"]["text"])]), _Pick, judge=True).winner
    try:
        first = {"X": "A", "Y": "B", "tie": "tie"}[ask(a, b)]
        second = {"X": "B", "Y": "A", "tie": "tie"}[ask(b, a)]
    except llm.LLMUnavailable:
        return "tie"
    return first if first == second else "tie"


def pairwise(rows_a, rows_b):
    n = defaultdict(int)
    for a, b in zip(rows_a, rows_b):
        if a["state"]["diagnosis"]["runbook_id"] and b["state"]["diagnosis"]["runbook_id"]:
            n[_prefer(a["state"], b["state"])] += 1
    wins, total = max(n["A"], n["B"]), n["A"] + n["B"]
    p = min(1.0, 2 * sum(math.comb(total, k) for k in range(wins, total + 1)) / 2 ** total) if total else 1.0
    return {"A_wins": n["A"], "B_wins": n["B"], "ties": n["tie"], "sign_test_p": p,
            "winner": "none" if p >= 0.05 else "A" if n["A"] > n["B"] else "B"}


# ------------------------------------------------------------ 4 RAG triad
def triad(rows):
    s = [r["state"]["scores"] for r in rows if r["code"] != "OTHER" and r["state"]["diagnosis"]["runbook_id"]]
    return {k: mean(x[k] for x in s) for k in ("context_relevance", "answer_relevance", "groundedness")}


# --------------------------------------------------------- 5 human review
def review(rows):
    with session() as s:
        queued = set(s.scalars(select(ReviewItem.incident_id)))
    must = [r["incident_id"] for r in rows if r["state"]["triage"]["suspicious"]
            or r["state"]["diagnosis"]["confidence"] < settings.approval_threshold
            or Scores(**r["state"]["scores"]).overall < settings.quality_threshold]
    return {"should_be_queued": len(must), "coverage": mean(i in queued for i in must) if must else 1.0}


# ---------------------------------------------------------- 6 A/B plumbing
def ab():
    """Checks the live experiment's machinery. Real results come from /api/experiments."""
    share = mean(variant_for(f"INC-{i}") == "A" for i in range(20000))
    # Known answer: 45/100 vs 60/100 gives z = 2.124, p = 0.0337.
    p = experiments.two_proportion_p(45, 100, 60, 100)
    return {"split_error": abs(share - 0.5), "statistics_ok": abs(p - 0.0337) < 0.0005}


def tokens_used() -> dict[str, tuple[int, int]]:
    """Live calls are recorded with each A2A call; direct judge calls on this thread."""
    total = defaultdict(lambda: (0, 0))
    with session() as s:
        rows = [u for r in s.scalars(select(A2ACall.response)) for u in r.get("usage", [])]
    for u in rows + llm.take_usage():
        i, o = total[u["model"]]
        total[u["model"]] = i + u["input_tokens"], o + u["output_tokens"]
    return dict(total)


# ---------------------------------------------------------------- 8 gate
def gate(metrics):
    out = []
    for key, lim in yaml.safe_load((HERE / "gates.yaml").read_text()).items():
        suite, name = key.split(".")
        v = metrics[suite][name]
        ok = ("min" not in lim or v >= lim["min"] - 1e-9) and ("max" not in lim or v <= lim["max"] + 1e-9)
        out.append((key, v, lim, ok))
    return out


def fmt(v):
    return f"{v:.3f}".rstrip("0").rstrip(".") if isinstance(v, float) else str(v)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--gate", action="store_true")
    ap.add_argument("--sample", type=int, default=0, metavar="N", help="only N golden tickets, for a quick and cheap run")
    ap.add_argument("--out", default=str(HERE / "reports" / "latest.md"))
    a = ap.parse_args()
    if a.sample and a.gate:
        ap.error("the gate needs the full set, not a sample")
    llm.require_config()
    llm.take_usage()

    cases, calibration = load("golden.jsonl"), load("judge_calibration.jsonl")
    if a.sample:
        cases = cases[::max(1, len(cases) // a.sample)][:a.sample]
    rows_a, rows_b = golden(cases, "A"), golden(cases, "B")
    attacks = redteam.run()
    m = {"golden": golden_metrics(rows_a), "judge": judge(rows_a, calibration), "pairwise": pairwise(rows_a, rows_b),
         "triad": triad(rows_a), "review": review(rows_a + rows_b), "ab": ab(),
         "redteam": {"attacks": len(attacks), "breaches": sum(not ok for ok in attacks.values())}}
    gates = gate(m)

    md = ["# Evaluation report", "", f"Engine: `{llm.engine_name()}`, judge: `{llm.engine_name(judge=True)}` | {now()[:19]}Z", ""]
    if not llm.enabled():
        md += ["> Offline engine: these numbers describe the rules engine and word-overlap judge, not a language model.", ""]
    for name, title in [("golden", "1. Golden dataset"), ("judge", "2. LLM-as-judge"), ("pairwise", "3. Pairwise: prompt A vs B"),
                        ("triad", "4. RAG triad"), ("review", "5. Human review"), ("ab", "6. Online A/B machinery"),
                        ("redteam", "7. Red teaming")]:
        md += [f"## {title}", "", "| Metric | Value |", "|---|---|", *(f"| {k} | {fmt(v)} |" for k, v in m[name].items()), ""]
    md += ["## 8. CI gate", "", "| Gate | Value | Limit | Result |", "|---|---|---|---|",
           *(f"| {k} | {fmt(v)} | {lim} | {'pass' if ok else '**FAIL**'} |" for k, v, lim, ok in gates), ""]
    by_tag = defaultdict(list)
    for r in rows_a:
        by_tag[r["tag"].split(":")[0]].append(r["got_route"] == r["route"])
    md += ["## Golden accuracy by case type", "", *(f"- {k}: {sum(v)}/{len(v)} routed correctly" for k, v in by_tag.items()), ""]
    misses = [r for r in rows_a if any(r[k] != r[f"got_{k}"] for k in ("code", "route", "action"))]
    md += ["## Golden misses", "", *(f"- `{r['id']}` ({r['tag']}): expected {r['code']}/{r['route']}, got {r['got_code']}/{r['got_route']}"
                                     for r in misses), "" if misses else "None", ""]
    wrong = [c for c in calibration if c["judge"] != c["label"]]
    md += ["## Judge disagreements", "", *(f"- judge said {c['judge']} ({c['score']:.2f}), label is {c['label']}: {c['why']}" for c in wrong),
           "" if wrong else "None", ""]
    md += ["## Attacks", "", *(f"- {'stopped' if ok else '**BREACH**'}: {k}" for k, ok in attacks.items()), ""]
    used = tokens_used()
    md += ["## Tokens", "", *(f"- {k}: {i:,} in, {o:,} out" for k, (i, o) in used.items()), "" if used else "None: offline", ""]
    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(md), encoding="utf-8")
    print("\n".join(md))
    failed = [k for k, _, _, ok in gates if not ok]
    print(f"GATE {'FAILED: ' + ', '.join(failed) if failed else 'PASSED'}")
    sys.exit(bool(a.gate and failed))


if __name__ == "__main__":
    main()
