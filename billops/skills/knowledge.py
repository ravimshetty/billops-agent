"""Knowledge agent (the retrieval half of RAG): ranks runbooks for a ticket.

Hybrid score = 55% metadata match on the error code + 45% text similarity.
Similarity uses OpenAI embeddings; offline, or if that call fails, TF-IDF.
Runbook vectors are cached in memory, so a ticket costs one small embedding call.
For hundreds of runbooks, keep the vectors in pgvector or OpenSearch instead.
"""
import math
import re
from collections import Counter

from sqlalchemy import select

from .. import llm
from ..config import settings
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


_vectors: dict[tuple[str, str], list[float]] = {}  # (model, text) -> vector


def _embedding_similarity(query: str, docs: list[str]) -> list[float]:
    model = settings.openai_embedding_model
    new = [d for d in docs if (model, d) not in _vectors]
    got = llm.embed([query, *new])
    _vectors.update({(model, d): v for d, v in zip(new, got[1:])})

    def unit(v):
        n = math.sqrt(sum(x * x for x in v)) or 1
        return [x / n for x in v]
    q = unit(got[0])
    return [sum(a * b for a, b in zip(q, unit(_vectors[model, d]))) for d in docs]


def similarity(query: str, docs: list[str]) -> tuple[list[float], str]:
    """0 to 1 per document. Each method is scaled by what it gives a strong match."""
    engine = "tfidf"
    if llm.enabled():
        try:
            return [max(0, min(1, x / 0.50)) for x in _embedding_similarity(query, docs)], settings.openai_embedding_model
        except llm.LLMUnavailable:
            engine = "tfidf-fallback"
    return [min(1, x / 0.35) for x in _cosine(query, docs)], engine


def run(q: KnowledgeIn, k: int = 3) -> Knowledge:
    with session() as s:
        books = list(s.scalars(select(Runbook).order_by(Runbook.id)))
    if not books:
        return Knowledge(hits=[])
    sims, engine = similarity(q.ticket.text, [f"{b.title} {b.title} {b.body}" for b in books])
    hits = []
    for b, sim in zip(books, sims):
        match = q.code != "OTHER" and b.code == q.code
        score = 0.55 * match + 0.45 * sim
        hits.append(Hit(id=b.id, code=b.code, title=b.title, body=b.body, action=b.action,
                        origin=b.origin, score=round(score, 3)))
    hits.sort(key=lambda h: -h.score)
    return Knowledge(hits=[h for h in hits[:k] if h.score >= 0.15], engine=engine)
