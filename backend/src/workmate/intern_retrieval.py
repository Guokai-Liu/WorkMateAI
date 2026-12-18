"""V1.4 question-vector hybrid retrieval on a separate 1024-d Qdrant index.

The V1.2 anchor-centroid/16-d path is untouched. This path embeds both the
authorized chunks and the actual question text through the injected port.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass
from threading import RLock

from . import hybrid_rank, retrieval
from .db import visible_read
from .intern_embeddings import EmbeddingPort

COLLECTION = "workmate_intern_v13_1024"
STRATEGY = "question-vector+bm25+rrf+top5-rerank"
TOP_K = retrieval.TOP_K


@dataclass(frozen=True)
class Snapshot:
    source: object  # policy_rules.Source, pinned by the caller's current-policy read
    chunks: tuple[dict, ...]
    source_key: str
    signature: str


def load_snapshot(engine, owner, source) -> Snapshot:
    """Resolve chunks only for the same current allowed policy/version."""

    with visible_read(engine) as db:
        allowed = retrieval.allowed(db, owner.employee)
        matches = [
            item
            for item in allowed
            if item["id"] == source.version and item["generation"] == source.generation
        ]
        if len(matches) != 1:
            raise ValueError("source no longer allowed")
        chunks = retrieval.passages(db, matches[0])
    if len(chunks) != len(source.spans) or any(
        chunk["text"] != source.text[left:right]
        for chunk, (left, right) in zip(chunks, source.spans, strict=True)
    ):
        raise ValueError("source/chunk mismatch")
    key = f"{source.version}:{source.generation}"
    material = [
        "intern-v13-question-vector-v1",
        source.version,
        source.revision,
        source.generation,
        source.manifest,
        source.sha,
        [chunk["text_sha256"] for chunk in chunks],
    ]
    signature = hashlib.sha256(
        json.dumps(material, ensure_ascii=False, separators=(",", ":")).encode()
    ).hexdigest()
    return Snapshot(source, tuple(chunks), key, signature)


class InternIndex:
    """A separate in-memory Qdrant collection for the injected embedding space."""

    def __init__(self, embedder: EmbeddingPort) -> None:
        from qdrant_client import QdrantClient

        if type(getattr(embedder, "dimension", None)) is not int:
            raise ValueError("embedder dimension required")
        if not 1 <= embedder.dimension <= 4096:
            raise ValueError("invalid embedder dimension")
        if not isinstance(getattr(embedder, "label", ""), str):
            raise TypeError("embedder label required")
        self.embedder = embedder
        self.client = QdrantClient(":memory:", force_disable_check_same_thread=True)
        self.lock = RLock()
        self.signature: str | None = None

    def close(self) -> None:
        with self.lock:
            self.client.close()

    def clear(self) -> None:
        with self.lock:
            if self.client.collection_exists(COLLECTION):
                self.client.delete_collection(COLLECTION)
            self.signature = None

    async def sync(self, snapshot: Snapshot) -> None:
        from qdrant_client import models

        if self.signature == snapshot.signature:
            return
        vectors = await self.embedder.embed_documents([chunk["text"] for chunk in snapshot.chunks])
        if len(vectors) != len(snapshot.chunks) or any(
            len(vector) != self.embedder.dimension for vector in vectors
        ):
            raise ValueError("embedding dimension mismatch")
        with self.lock:
            if self.signature == snapshot.signature:
                return
            if self.client.collection_exists(COLLECTION):
                self.client.delete_collection(COLLECTION)
            self.client.create_collection(
                COLLECTION,
                vectors_config=models.VectorParams(
                    size=self.embedder.dimension,
                    distance=models.Distance.COSINE,
                ),
            )
            points = [
                models.PointStruct(
                    id=str(uuid.UUID(hex=chunk["id"])),
                    vector=list(vector),
                    payload={
                        "source_key": snapshot.source_key,
                        "chunk_id": chunk["id"],
                        "ordinal": chunk["ordinal"],
                        "version_id": chunk["version_id"],
                        "generation": chunk["generation"],
                        "text_sha256": chunk["text_sha256"],
                    },
                )
                for chunk, vector in zip(snapshot.chunks, vectors, strict=True)
            ]
            if points:
                self.client.upsert(COLLECTION, points=points)
            if self.client.count(COLLECTION).count != len(points):
                raise RuntimeError("intern index count")
            self.signature = snapshot.signature

    async def vector_scores(self, snapshot: Snapshot, question: str) -> list[float]:
        from qdrant_client import models

        vector = await self.embedder.embed_question(question)
        if len(vector) != self.embedder.dimension:
            raise ValueError("question embedding dimension mismatch")
        await self.sync(snapshot)
        with self.lock:
            response = self.client.query_points(
                COLLECTION,
                query=list(vector),
                query_filter=models.Filter(
                    must=[
                        models.FieldCondition(
                            key="source_key",
                            match=models.MatchValue(value=snapshot.source_key),
                        )
                    ]
                ),
                limit=len(snapshot.chunks),
                with_payload=True,
            )
        found = {point.payload["chunk_id"]: float(point.score) for point in response.points}
        if len(found) != len(snapshot.chunks) or any(
            chunk["id"] not in found for chunk in snapshot.chunks
        ):
            raise RuntimeError("intern index incomplete")
        return [round(found[chunk["id"]], 6) for chunk in snapshot.chunks]


async def search(
    engine,
    owner,
    source,
    question: str,
    embedder: EmbeddingPort,
    index: InternIndex,
    *,
    k: int = TOP_K,
) -> dict:
    """Question-text vector + BM25 + RRF + top-five rerank over one pinned source."""

    kind = retrieval.topic(question)
    snapshot = load_snapshot(engine, owner, source)
    if kind != "device" or not retrieval.anchors(kind, list(snapshot.chunks)):
        return {
            "status": "low_relevance",
            "topic": kind,
            "candidates": [],
            "embedding": {"label": embedder.label, "dimension": embedder.dimension},
            "strategy": STRATEGY,
        }
    if not 1 <= k <= 10:
        raise ValueError("invalid intern retrieval budget")
    chunks = list(snapshot.chunks)
    vectors = await index.vector_scores(snapshot, question)
    words = hybrid_rank.lexical(question, [chunk["text"] for chunk in chunks])
    fused = hybrid_rank.fusion(
        hybrid_rank.ordered(vectors, chunks),
        hybrid_rank.ordered(words, chunks),
    )
    scores = hybrid_rank.rerank(question, chunks, fused)
    top = hybrid_rank.top(chunks, scores, k)
    if not top or top[0][0] < 0.15:
        return {
            "status": "low_relevance",
            "topic": kind,
            "candidates": [],
            "embedding": {"label": embedder.label, "dimension": embedder.dimension},
            "strategy": STRATEGY,
        }
    candidates = [
        {
            "chunk_id": chunk["id"],
            "ordinal": chunk["ordinal"],
            "headings": json.loads(chunk["headings"]),
            "text": chunk["text"],
            "score": round(float(score), 6),
        }
        for score, chunk in top
    ]
    return {
        "status": "ok",
        "topic": kind,
        "version_id": source.version,
        "revision": source.revision,
        "generation": source.generation,
        "format": source.format,
        "candidates": candidates,
        "embedding": {"label": embedder.label, "dimension": embedder.dimension},
        "strategy": STRATEGY,
        "ranked_ordinals": [chunk["ordinal"] for _score, chunk in top],
        "scores": [round(float(score), 6) for score, _chunk in top],
    }
