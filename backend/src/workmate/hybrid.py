"""Optional offline hybrid retrieval. SQLite/publication remains the authority."""

from __future__ import annotations

import hashlib
import json
import math
import struct
import uuid
from threading import RLock

from . import hybrid_rank, retrieval
from .db import transaction
from .store import row

COLLECTION = "workmate_hybrid_v1"
METHODS = ("bm25", "vector", "fusion", "rerank")


class HybridIndex:
    """A small local Qdrant collection rebuilt from the current allowed snapshot."""

    def __init__(self):
        from qdrant_client import QdrantClient, models

        self.models = models
        self.client = QdrantClient(":memory:", force_disable_check_same_thread=True)
        self.lock = RLock()
        self.signature: str | None = None

    def close(self) -> None:
        with self.lock:
            self.client.close()

    def _signature(self, sources: list[dict]) -> str:
        material = [
            [source["id"], source["generation"], source["manifest"], source["raw_sha256"]]
            for source in sorted(sources, key=lambda item: item["id"])
        ]
        return hashlib.sha256(json.dumps(material, separators=(",", ":")).encode()).hexdigest()

    def _delete(self) -> None:
        if self.client.collection_exists(COLLECTION):
            self.client.delete_collection(COLLECTION)

    def clear(self) -> None:
        with self.lock:
            self._delete()
            self.signature = None

    def sync(
        self, sources: list[dict], rows_by_key: dict[str, list[dict]], *, force: bool = False
    ) -> None:
        signature = self._signature(sources)
        with self.lock:
            if not force and signature == self.signature:
                return
            self._delete()
            self.signature = None
            if not sources:
                return
            self.client.create_collection(
                COLLECTION,
                vectors_config=self.models.VectorParams(
                    size=16, distance=self.models.Distance.COSINE
                ),
            )
            points = []
            for key, rows in rows_by_key.items():
                for item in rows:
                    points.append(
                        self.models.PointStruct(
                            id=str(uuid.UUID(hex=item["id"])),
                            vector=list(struct.unpack("<16d", item["vector"])),
                            payload={
                                "source_key": key,
                                "chunk_id": item["id"],
                                "ordinal": item["ordinal"],
                                "version_id": item["version_id"],
                                "generation": item["generation"],
                                "text_sha256": item["text_sha256"],
                            },
                        )
                    )
            if points:
                self.client.upsert(COLLECTION, points=points)
            if self.client.count(COLLECTION).count != len(points):
                raise RuntimeError("hybrid index count")
            self.signature = signature

    def vector_scores(
        self, source_key: str, rows: list[dict], query: tuple[float, ...]
    ) -> list[float]:
        response = self.client.query_points(
            COLLECTION,
            query=list(query),
            query_filter=self.models.Filter(
                must=[
                    self.models.FieldCondition(
                        key="source_key",
                        match=self.models.MatchAny(any=[source_key]),
                    )
                ]
            ),
            limit=len(rows),
            with_payload=True,
        )
        found = {point.payload["chunk_id"]: point.score for point in response.points}
        if len(found) != len(rows) or any(row["id"] not in found for row in rows):
            raise RuntimeError("hybrid index incomplete")
        return [float(found[row["id"]]) for row in rows]


def _source_key(source: dict) -> str:
    return f"{source['id']}:{source['generation']}"


def _rank_scores(
    index: HybridIndex,
    method: str,
    question: str,
    query: tuple[float, ...],
    key: str,
    chunks: list[dict],
    sources: list[dict],
    rows_by_key: dict[str, list[dict]],
) -> list[float]:
    if method == "bm25":
        return hybrid_rank.lexical(question, [row["text"] for row in chunks])

    def vector() -> list[float]:
        try:
            with index.lock:
                index.sync(sources, rows_by_key)
                return index.vector_scores(key, chunks, query)
        except Exception:  # noqa: BLE001 - rebuild from current SQLite authority once, never old rows
            with index.lock:
                index.sync(sources, rows_by_key, force=True)
                return index.vector_scores(key, chunks, query)

    # Local Qdrant cosine scores can differ in the last float bits between
    # identical queries. A fixed display/ordering precision keeps the commit
    # recheck and the initial selection the same object.
    vectors = [round(score, 6) for score in vector()]
    if method == "vector":
        return vectors
    words = hybrid_rank.lexical(question, [row["text"] for row in chunks])
    fused = hybrid_rank.fusion(
        hybrid_rank.ordered(vectors, chunks), hybrid_rank.ordered(words, chunks)
    )
    return hybrid_rank.rerank(question, chunks, fused) if method == "rerank" else fused


def select(
    db,
    sources: list[dict],
    question: str,
    index: HybridIndex,
    *,
    k: int = retrieval.TOP_K,
    budget: int = retrieval.BUDGET,
    method: str = "rerank",
) -> retrieval.Selection:
    kind = retrieval.topic(question)
    if not sources:
        index.clear()
        return retrieval.Selection("no_evidence", kind)
    if not 1 <= k <= 10 or not 0 < budget <= retrieval.BUDGET:
        raise ValueError("invalid retrieval budget")
    if method not in METHODS:
        raise ValueError("invalid hybrid method")
    if kind == "unsupported":
        return retrieval.Selection("low_relevance", kind)

    all_rows: dict[str, list[dict]] = {}
    matches = []
    for source in sources:
        chunks = retrieval.passages(db, source)
        key = _source_key(source)
        all_rows[key] = chunks
        relevant = retrieval.anchors(kind, chunks)
        if relevant:
            matches.append((source, chunks, relevant, key))
    if not matches:
        return retrieval.Selection("low_relevance", kind)
    if len({source["raw_sha256"] for source, _chunks, _relevant, _key in matches}) > 1:
        return retrieval.Selection("conflict", kind)
    source, chunks, relevant, key = matches[0]
    vectors = [struct.unpack("<16d", chunk["vector"]) for chunk in relevant]
    query = retrieval.unit(tuple(map(math.fsum, zip(*vectors, strict=True))))
    scores = _rank_scores(index, method, question, query, key, chunks, sources, all_rows)
    top = hybrid_rank.top(chunks, scores, k)
    if not top or top[0][0] < 0.15:
        return retrieval.Selection("low_relevance", kind)

    hits = []
    seen = set()

    def add(score: float, chunk: dict, neighbor: bool) -> bool:
        nonlocal budget
        if chunk["text_sha256"] in seen:
            return True
        size = len(chunk["text"].encode()) + 64
        if size > budget:
            return False
        budget -= size
        seen.add(chunk["text_sha256"])
        hits.append(
            retrieval.Hit(
                chunk["version_id"],
                chunk["generation"],
                chunk["id"],
                chunk["ordinal"],
                chunk["text"],
                tuple(json.loads(chunk["headings"])),
                score,
                neighbor,
            )
        )
        return True

    for score, chunk in top:
        if not add(score, chunk, False):
            return retrieval.Selection("insufficient", kind)
    for _score, chunk in top:
        for offset in (chunk["ordinal"] - 2, chunk["ordinal"]):
            if 0 <= offset < len(chunks) and not add(
                retrieval.cosine(query, chunks[offset]["vector"]), chunks[offset], True
            ):
                return retrieval.Selection("insufficient", kind)
    return retrieval.Selection("ok", kind, tuple(hits), len(chunks))


def retrieve(
    engine, owner: str, question: str, index: HybridIndex, **options
) -> retrieval.Selection:
    try:
        with transaction(engine) as db:
            scope = retrieval.allowed(db, owner)
            result = select(db, scope, question, index, **options)
        with transaction(engine) as db:
            if retrieval.allowed(db, owner) != scope:
                return retrieval.Selection("no_evidence", result.topic)
        return result
    except Exception:  # noqa: BLE001 - any index failure must not release old evidence
        return retrieval.Selection("unavailable", retrieval.topic(question))


def _selection_format(db, owner: str, selection: retrieval.Selection) -> str | None:
    if selection.reason != "ok" or selection.topic != "device" or not selection.hits:
        return None
    versions = {(hit.vid, hit.generation) for hit in selection.hits}
    if len(versions) != 1:
        return None
    allowed = {(source["id"], source["generation"]) for source in retrieval.allowed(db, owner)}
    if not versions <= allowed:
        return None
    vid, _generation = next(iter(versions))
    version = row(db, "SELECT format FROM document_version WHERE id=?", vid)
    if version and version["format"] in ("pdf", "docx"):
        return version["format"]
    return None


def _load_policy_source(db, source: dict):
    from hashlib import sha256

    from . import document_api, policy_api
    from . import policy_rules as rules

    version = row(
        db,
        """SELECT revision,byte_count,chunk_count,format,filename,rule
           FROM document_version WHERE id=?""",
        source["id"],
    )
    if not version or version["format"] not in ("pdf", "docx"):
        raise ValueError
    chunks = retrieval.passages(db, source)
    raw = row(db, "SELECT content FROM document_original WHERE version_id=?", source["id"])
    if (
        not raw
        or len(raw["content"]) != version["byte_count"]
        or sha256(raw["content"]).hexdigest() != source["raw_sha256"]
    ):
        raise ValueError
    parsed = document_api.parse(version["filename"], raw["content"])
    if parsed.get("rule") != version["rule"]:
        raise ValueError
    text = parsed.get("text")
    if type(text) is not str or len(text.encode()) > policy_api.STRUCTURED_BYTES:
        raise ValueError
    policy_api._parsed_chunks(chunks, parsed.get("chunks", []), text, version["chunk_count"])
    blocks = policy_api._policy_blocks(parsed, text, version["format"])
    spans = tuple((chunk["start"], chunk["end"]) for chunk in chunks)
    material = rules.Source(
        source["id"],
        version["revision"],
        source["generation"],
        source["raw_sha256"],
        source["manifest"],
        text,
        spans,
        format=version["format"],
        blocks=blocks,
    )
    return material, version, chunks


def _structured_text(facts: list[dict]) -> str:
    intro = "**年限只是申请条件之一，不能据此保证换机。** 个人资格还需核实。"
    return (
        intro
        + "\n\n"
        + "\n\n".join(f"{number}. {fact['quote']}" for number, fact in enumerate(facts, 1))
    )


def _structured_claims(source, chunks: list[dict]):
    from . import evidence
    from . import policy_rules as rules

    facts = rules._structured_facts(source)
    claims = []
    for fact in facts:
        ordinal = fact["ordinal"]
        left, right = source.spans[ordinal - 1]
        start = fact["start"] - left
        chunk = chunks[ordinal - 1]
        if (
            not 0 <= start
            or start + len(fact["quote"]) > len(chunk["text"])
            or chunk["text"][start : start + len(fact["quote"])] != fact["quote"]
            or not (left <= fact["start"] < fact["end"] <= right)
        ):
            raise ValueError
        claims.append(
            evidence.Claim(
                source.version,
                source.generation,
                chunk["id"],
                start,
                fact["quote"],
                fact["quote"],
            )
        )
    return tuple(claims), _structured_text(facts)


def _structured_selection(db, owner: str, selection: retrieval.Selection):
    fmt = _selection_format(db, owner, selection)
    if fmt is None:
        return None
    vid, generation = next(iter({(hit.vid, hit.generation) for hit in selection.hits}))
    source = next(
        (
            item
            for item in retrieval.allowed(db, owner)
            if item["id"] == vid and item["generation"] == generation
        ),
        None,
    )
    if source is None:
        return None
    material, _version, chunks = _load_policy_source(db, source)
    if selection.source_size != len(material.spans):
        return None
    if {hit.ordinal for hit in selection.hits} != set(range(1, len(material.spans) + 1)):
        return None
    return material, chunks


def propose(engine, owner: str, selection: retrieval.Selection, question: str):
    if selection.reason != "ok":
        return ()
    try:
        from . import evidence

        with transaction(engine) as db:
            fmt = _selection_format(db, owner, selection)
            if fmt is None:
                return evidence.propose(selection, question)
            structured = _structured_selection(db, owner, selection)
        if structured is None:
            return None
        claims, _text = _structured_claims(*structured)
        return claims
    except Exception:  # noqa: BLE001 - incomplete structured evidence must refuse, not guess
        return None


def verify(
    db, owner: str, selection: retrieval.Selection, draft, *, question: str
) -> tuple[str, str]:
    from . import evidence

    if selection.reason != "ok":
        return evidence.verify(selection, draft, question=question, include_calendar=True)
    try:
        fmt = _selection_format(db, owner, selection)
        if fmt is None:
            return evidence.verify(selection, draft, question=question, include_calendar=True)
        if retrieval.topic(question) != "device":
            return "invalid", evidence.REFUSALS["invalid"]
        structured = _structured_selection(db, owner, selection)
        if structured is None:
            return "insufficient", evidence.REFUSALS["insufficient"]
        claims, text = _structured_claims(*structured)
        if tuple(draft) != claims:
            return "invalid", evidence.REFUSALS["invalid"]
        return "ok", text
    except Exception:  # noqa: BLE001 - failed structured proof is a refusal
        return "invalid", evidence.REFUSALS["invalid"]


def original_proof(db, owner: str, result: dict, anchors: list[list]) -> bool:
    from . import retrieval as search

    try:
        if result["reason"] != "ok" or search.topic(result["query"]) != "device" or not anchors:
            return False
        versions = {(anchor[3], anchor[4]) for anchor in anchors}
        if len(versions) != 1:
            return False
        vid, generation = next(iter(versions))
        allowed = {
            (source["id"], source["generation"]): source for source in search.allowed(db, owner)
        }
        source = allowed.get((vid, generation))
        if source is None:
            return False
        version = row(db, "SELECT format FROM document_version WHERE id=?", vid)
        if not version or version["format"] not in ("pdf", "docx"):
            return False
        material, _version, chunks = _load_policy_source(db, source)
        claims, text = _structured_claims(material, chunks)
        if len(anchors) != len(claims) or result.get("claim_count") != len(claims):
            return False
        if result["text"] != text:
            return False
        by_id = {chunk["id"]: chunk for chunk in chunks}
        for number, (anchor, claim) in enumerate(zip(anchors, claims, strict=True), 1):
            chunk = by_id.get(claim.chunk_id)
            if chunk is None:
                return False
            expected = [
                number,
                vid,
                generation,
                claim.chunk_id,
                chunk["ordinal"],
                claim.start,
                claim.start + len(claim.quote),
                chunk["text_sha256"],
            ]
            if anchor[2:] != expected:
                return False
        return True
    except Exception:  # noqa: BLE001 - any failed original proof hides the answer
        return False


async def answer(engine, rid: str, index: HybridIndex, signal, finish, timeout: float) -> None:
    import asyncio
    import time

    from . import knowledge, telemetry

    deadline = time.monotonic() + timeout
    task = await asyncio.to_thread(knowledge.prepare, engine, rid)
    if not task:
        return
    owner, query = task
    selection = await telemetry.measured(
        "retrieval",
        asyncio.to_thread(retrieve, engine, owner, query, index, method="rerank"),
    )
    if signal.is_set():
        return
    draft = ()
    if selection.reason == "ok":
        draft = await asyncio.to_thread(propose, engine, owner, selection, query)
        if draft is None:
            selection = retrieval.Selection("insufficient", selection.topic)
            draft = ()
    if signal.is_set():
        return

    def current(db, sources, user_question):
        return select(db, sources, user_question, index, method="rerank")

    def check(db, selection_, draft_, *, question):
        return verify(db, owner, selection_, draft_, question=question)

    await asyncio.to_thread(
        knowledge.commit,
        engine,
        rid,
        owner,
        query,
        selection,
        draft,
        finish,
        deadline,
        select=current,
        verify=check,
    )


def source_location(db, card: dict) -> dict | None:
    """Resolve a verified citation span to the original PDF page or DOCX block."""

    from hashlib import sha256

    from . import document_api

    version = row(
        db,
        "SELECT format,filename,rule,raw_sha256 FROM document_version WHERE id=?",
        card["version_id"],
    )
    raw = row(db, "SELECT content FROM document_original WHERE version_id=?", card["version_id"])
    if (
        not version
        or version["format"] not in ("pdf", "docx")
        or not raw
        or sha256(raw["content"]).hexdigest() != version["raw_sha256"]
    ):
        return None
    try:
        parsed = document_api.parse(version["filename"], raw["content"])
    except Exception:  # noqa: BLE001 - a failed reparse cannot claim an original location
        return None
    if parsed.get("rule") != version["rule"]:
        return None
    text = parsed.get("text")
    chunk = row(
        db,
        """SELECT ordinal,start,end,text,text_sha256 FROM chunk
           WHERE version_id=? AND id=?""",
        card["version_id"],
        card["chunk_id"],
    )
    if type(text) is not str or not chunk:
        return None
    parsed_chunks = parsed.get("chunks", [])
    if chunk["ordinal"] > len(parsed_chunks):
        return None
    source = parsed_chunks[chunk["ordinal"] - 1]
    if (
        source.get("ordinal") != chunk["ordinal"]
        or source.get("text") != chunk["text"]
        or source.get("text_sha256") != chunk["text_sha256"]
        or source.get("span", {}).get("start") != chunk["start"]
        or source.get("span", {}).get("end") != chunk["end"]
    ):
        return None
    start = chunk["start"] + card["start"]
    end = chunk["start"] + card["end"]
    if not 0 <= start < end <= len(text):
        return None
    blocks = parsed.get("blocks", [])
    if version["format"] == "pdf":
        pages = sorted(
            {
                int(block["location"]["page"])
                for block in blocks
                if block["span"]["start"] < end
                and start < block["span"]["end"]
                and block.get("location", {}).get("format") == "pdf"
            }
        )
        if not pages:
            return None
        location = {"format": "pdf", "page": pages[0]}
        if pages[-1] != pages[0]:
            location["page_end"] = pages[-1]
        return location
    containing = [
        block for block in blocks if block["span"]["start"] <= start and end <= block["span"]["end"]
    ]
    return dict(containing[0]["location"]) if len(containing) == 1 else None


def install_hybrid(app) -> None:
    """Install the opt-in offline mode. The V1.0 entry and provider are untouched."""

    if hasattr(app.state, "hybrid_index") or app.state.runner.rag is not None:
        raise ValueError("offline only")
    if app.state.runner.provider.identity[0] != "mock":
        raise ValueError("offline only")
    try:
        index = HybridIndex()
    except ImportError as exc:
        raise RuntimeError("installing qdrant-client is required for hybrid mode") from exc
    app.state.hybrid_index = index
    app.state.runner.hybrid = index
