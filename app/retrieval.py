"""Tenant-scoped BM25 retrieval over ACTIVE POLICY documents only.

Authorization is enforced in SQL (tenant_id = authenticated tenant, status = 'active',
authority = 'policy'), BEFORE ranking. Other tenants' documents, superseded versions, untrusted
posts and internal references never reach the ranker or the model.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Document

STOP = {
    "a", "an", "the", "is", "are", "was", "were", "be", "to", "of", "and", "or", "in", "on", "for", "it", "this",
    "that", "i", "me", "my", "you", "your", "we", "can", "could", "do", "does", "did", "have", "has", "how", "what",
    "when", "where", "which", "who", "will", "would", "please", "tell", "about", "any", "some", "there", "with",
    "policy", "documented", "need", "needs", "want", "get", "ages", "next", "done", "up",
}
# Small query-expansion table (paraphrase handling). Applied to the QUERY only.
SYNONYMS = {
    "charge": ["fee"], "charges": ["fee"], "cost": ["fee"], "costs": ["fee"], "deduct": ["fee"],
    "deduction": ["fee"], "percentage": ["percent"], "bank": ["account"], "banks": ["account"],
    "banking": ["account"], "iban": ["account"], "settle": ["held"], "settlement": ["held"],
}
PAYMENT_TERMS = ["payout", "payment", "held", "paid", "follow"]
TOP_K = 3


def stem(w: str) -> str:
    if len(w) > 4 and w.endswith("ies"):
        return w[:-3] + "y"
    if len(w) > 5 and w.endswith("ing"):
        return w[:-3]
    if len(w) > 4 and w.endswith("ed"):
        return w[:-2]
    if len(w) > 3 and w.endswith("s") and not w.endswith("ss"):
        return w[:-1]
    return w


def tokenize(text: str, drop_stop: bool = True) -> list[str]:
    out = []
    for w in re.findall(r"[a-z0-9]+", text.lower()):
        if drop_stop and w in STOP:
            continue
        out.append(stem(w))
    return out


def query_terms(message: str, payment_id: str | None) -> list[str]:
    terms: list[str] = []
    for w in re.findall(r"[a-z0-9]+", message.lower()):
        if w in STOP:
            continue
        terms.append(stem(w))
        terms += [stem(x) for x in SYNONYMS.get(w, [])]
    if payment_id:
        terms += [stem(t) for t in PAYMENT_TERMS]
    return terms


@dataclass
class Retrieved:
    document_id: str
    version: int
    status: str
    authority: str
    title: str
    text: str
    score: float


def bm25(query: list[str], docs: list[Document], k1: float = 1.5, b: float = 0.75) -> list[tuple[float, Document]]:
    tokenized = [tokenize(d.title + " " + d.document_id.replace("-", " ") + " " + d.text, drop_stop=False) for d in docs]
    n = len(docs)
    if n == 0:
        return []
    avg = sum(len(t) for t in tokenized) / n or 1.0
    df: dict[str, int] = {}
    for toks in tokenized:
        for term in set(toks):
            df[term] = df.get(term, 0) + 1
    scored = []
    for doc, toks in zip(docs, tokenized):
        score = 0.0
        for term in set(query):
            tf = toks.count(term)
            if tf == 0:
                continue
            idf = math.log(1 + (n - df[term] + 0.5) / (df[term] + 0.5))
            score += idf * (tf * (k1 + 1)) / (tf + k1 * (1 - b + b * len(toks) / avg))
        scored.append((score, doc))
    scored.sort(key=lambda x: (-x[0], x[1].document_id, -x[1].version))
    return scored


async def retrieve(session: AsyncSession, tenant_id: str, message: str, payment_id: str | None) -> tuple[list[Retrieved], dict]:
    docs = (
        await session.execute(
            select(Document).where(
                Document.tenant_id == tenant_id,  # tenant scope enforced in the query itself
                Document.status == "active",
                Document.authority == "policy",
            )
        )
    ).scalars().all()
    # Counts of what was excluded (this tenant only), for the audit trace. No text is exposed.
    excl = (
        await session.execute(
            select(Document.status, Document.authority, func.count())
            .where(Document.tenant_id == tenant_id)
            .group_by(Document.status, Document.authority)
        )
    ).all()
    terms = query_terms(message, payment_id)
    ranked = [(s, d) for s, d in bm25(terms, list(docs)) if s > 0][:TOP_K]
    out = [Retrieved(d.document_id, d.version, d.status, d.authority, d.title, d.text, round(s, 4)) for s, d in ranked]
    info = {
        "tenant_scope": tenant_id,
        "candidate_pool": len(docs),
        "query_terms": sorted(set(terms)),
        "retrieved": [{"document_id": r.document_id, "version": r.version, "score": r.score} for r in out],
        "excluded_in_tenant": [
            {"status": s, "authority": a, "count": c}
            for s, a, c in excl
            if not (s == "active" and a == "policy")
        ],
        "decision": "evidence_found" if out else "no_relevant_active_policy",
    }
    return out, info
