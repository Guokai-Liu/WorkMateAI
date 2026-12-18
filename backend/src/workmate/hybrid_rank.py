"""Deterministic offline rank fusion. No labels, question IDs or learned weights."""

import itertools
import math
import re
from collections import Counter

RRF_K = 60
RERANK_TOP = 5
RERANK_FUSION = 0.75
RERANK_OVERLAP = 0.25


def terms(text: str) -> list[str]:
    """Chinese unigrams/bigrams plus lowercase ASCII terms, same as V0.8 R1."""
    out = []
    for word in re.findall(r"[一-鿿]+|[a-z0-9]+", text.casefold()):
        if "一" <= word[0] <= "鿿":
            out.extend(word)
            out.extend(a + b for a, b in itertools.pairwise(word))
        else:
            out.append(word)
    return out


def lexical(query: str, passages: list[str]) -> list[float]:
    docs = [Counter(terms(p)) for p in passages]
    lengths = [sum(d.values()) for d in docs]
    average = sum(lengths) / len(docs) if docs else 0.0
    vocabulary = sorted(set(terms(query)))
    count = len(docs)
    frequency = {word: sum(word in doc for doc in docs) for word in vocabulary}
    return [
        sum(
            math.log1p((count - frequency[word] + 0.5) / (frequency[word] + 0.5))
            * doc[word]
            * 2.2
            / (doc[word] + 1.2 * (0.25 + 0.75 * length / (average or 1.0)))
            for word in vocabulary
            if doc[word]
        )
        for doc, length in zip(docs, lengths, strict=True)
    ]


def stable(row: dict) -> tuple:
    return (
        row.get("source_start", 0),
        row.get("source_end", 0),
        row["text_sha256"],
        row["ordinal"],
    )


def ordered(scores: list[float], rows: list[dict]) -> list[int]:
    return sorted(range(len(rows)), key=lambda index: (-scores[index], stable(rows[index])))


def fusion(*rankings: list[int]) -> list[float]:
    ranks = [{item: rank for rank, item in enumerate(order, 1)} for order in rankings]
    return [
        sum(1 / (RRF_K + rank[index]) for rank in ranks) * (RRF_K + 1) / len(ranks)
        for index in range(len(rankings[0]))
    ]


class RerankedScores(list):
    """Display scores plus an explicit order; the tail is not in that scale."""

    order: tuple[int, ...]


def rerank(question: str, rows: list[dict], scores: list[float]) -> RerankedScores:
    """Sort only the fused top five by overlap; keep the rest in fused order."""

    base = ordered(scores, rows)
    head, tail = base[:RERANK_TOP], base[RERANK_TOP:]
    adjusted = list(scores)
    query_terms = set(terms(question))
    for index in head:
        overlap = len(query_terms & set(terms(rows[index]["text"]))) / max(1, len(query_terms))
        adjusted[index] = RERANK_FUSION * adjusted[index] + RERANK_OVERLAP * overlap
    final_head = sorted(head, key=lambda index: (-adjusted[index], stable(rows[index])))
    result = RerankedScores(adjusted)
    result.order = tuple(final_head + tail)
    return result


def rerank_order(question: str, rows: list[dict], scores: list[float]) -> list[int]:
    return list(rerank(question, rows, scores).order)


def top(
    rows: list[dict], scores: list[float], k: int, order: list[int] | None = None
) -> list[tuple[float, dict]]:
    explicit = order if order is not None else getattr(scores, "order", None)
    order = list(explicit) if explicit is not None else ordered(scores, rows)
    seen = set()
    result = []
    for index in order:
        row = rows[index]
        if row["text_sha256"] in seen:
            continue
        seen.add(row["text_sha256"])
        result.append((scores[index], row))
        if len(result) == k:
            break
    return result
