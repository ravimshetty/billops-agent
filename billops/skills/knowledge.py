"""Knowledge agent (the retrieval half of RAG): ranks runbooks for a ticket.

Hybrid score = 55% metadata match on the error code + 45% TF-IDF cosine
similarity. Small enough to run in memory; swap `_cosine` for OpenSearch or
pgvector when the runbook library grows.
"""
import math
import re
from collections import Counter

from sqlalchemy import select

from ..db import Runbook, session
from ..schemas import Hit, Knowledge, KnowledgeIn

STOP = set("a an and are as at be by for from has have in is it its of on or that the this to was were "
           "with not no after before then than when if error warn".split())


def tokens(text: str) -> list[str]:
    words = re.findall(r"[a-z][a-z0-9]+", text.lower())
    return [w[:-1] if w.endswith("s") and len(w) > 3 and not w.endswith("ss") else w
            for w in words if w not in STOP]


def _cosine(query: str, docs: list[str]) -> list[float]:
    bags = [Counter(tokens(d)) for d in docs]
    df = Counter(w for b in bags for w in b)
    idf = {w: math.log((1 + len(docs)) / (1 + n)) + 1 for w, n in df.items()}

    def vec(bag):
        v = {w: (1 + math.log(c)) * idf[w] for w, c in bag.items() if w in idf}
        norm = math.sqrt(sum(x * x for x in v.values())) or 1
        return {w: x / norm for w, x in v.items()}
    q = vec(Counter(tokens(query)))
    return [sum(q.get(w, 0) * x for w, x in vec(b).items()) for b in bags]


def run(q: KnowledgeIn, k: int = 3) -> Knowledge:
    with session() as s:
        books = list(s.scalars(select(Runbook).order_by(Runbook.id)))
    if not books:
        return Knowledge(hits=[])
    sims = _cosine(q.ticket.text, [f"{b.title} {b.title} {b.body}" for b in books])
    hits = []
    for b, sim in zip(books, sims):
        match = q.code != "OTHER" and b.code == q.code
        score = 0.55 * match + 0.45 * min(1, sim / 0.35)
        hits.append(Hit(id=b.id, code=b.code, title=b.title, body=b.body, action=b.action,
                        origin=b.origin, score=round(score, 3)))
    hits.sort(key=lambda h: -h.score)
    return Knowledge(hits=[h for h in hits[:k] if h.score >= 0.15])
