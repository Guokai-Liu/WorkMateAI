"""Injectable question/document embeddings from a simulated Bailian response.

V1.4 does not compute vectors directly in the application path: the OpenAI
compatible SDK serializes an embeddings request, a strict in-memory
MockTransport returns a response, and this adapter validates that response.
"""

from __future__ import annotations

import json
import math
from contextvars import ContextVar
from dataclasses import dataclass
from hashlib import shake_256
from typing import Protocol

import httpx2
from openai import AsyncOpenAI

DIMENSION = 1024
EMBEDDING_MODEL = "qwen3.7-text-embedding"
LABEL = "模拟百炼 Embedding 响应 · qwen3.7-text-embedding · 1024 维"
BASE_URL = "https://ws-fictional.cn-beijing.maas.aliyuncs.com/compatible-mode/v1"
API_KEY = "offline-only-fictional"


@dataclass
class EmbeddingMeter:
    """Task-local counters; never derived from another task's shared object."""

    requests: int = 0
    usage_known: bool = True
    prompt_tokens: int = 0
    total_tokens: int = 0

    def snapshot(self) -> dict:
        return {
            "requests": self.requests,
            "prompt_tokens": self.prompt_tokens if self.usage_known else None,
            "total_tokens": self.total_tokens if self.usage_known else None,
            "usage_known": self.usage_known,
        }


embedding_meter: ContextVar[EmbeddingMeter | None] = ContextVar(
    "workmate_embedding_meter", default=None
)


class EmbeddingPort(Protocol):
    dimension: int
    label: str

    async def embed_documents(self, texts: list[str]) -> tuple[tuple[float, ...], ...]: ...

    async def embed_question(self, text: str) -> tuple[float, ...]: ...


def _projection(text: str, dimension: int = DIMENSION) -> tuple[float, ...]:
    """Only the offline adapter's response fixture uses this feature hashing."""

    line = "".join(char.lower() for char in text if char.isalnum())
    terms = set(line) | {line[i : i + 2] for i in range(len(line) - 1)}
    vector = [0.0] * dimension
    for term in sorted(terms):
        digest = shake_256(term.encode("utf-8")).digest(dimension)
        vector = [left + right - 127.5 for left, right in zip(vector, digest, strict=True)]
    return tuple(vector)


def _mock_usage(texts: list[str]) -> dict:
    # Simulated wire values, not tokenizer counts or a real billing estimate.
    prompt = sum(max(1, len(text.encode("utf-8")) // 4) + 4 for text in texts)
    return {"prompt_tokens": prompt, "total_tokens": prompt}


def simulated_embedding_transport() -> httpx2.MockTransport:
    """Strict in-memory Bailian-compatible embeddings endpoint."""

    def reply(request: httpx2.Request) -> httpx2.Response:
        if request.method != "POST" or not request.url.path.endswith("/embeddings"):
            raise ValueError("embedding request path")
        body = json.loads(request.content)
        if set(body) != {"model", "input", "dimensions", "encoding_format"}:
            raise ValueError("embedding request shape")
        texts = body["input"]
        if (
            body["model"] != EMBEDDING_MODEL
            or body["dimensions"] != DIMENSION
            or body["encoding_format"] != "float"
            or type(texts) is not list
            or not texts
            or any(type(text) is not str or not text for text in texts)
        ):
            raise ValueError("embedding request values")
        data = [
            {"object": "embedding", "index": index, "embedding": list(_projection(text))}
            for index, text in enumerate(texts)
        ]
        return httpx2.Response(
            200,
            json={
                "object": "list",
                "model": EMBEDDING_MODEL,
                "data": data,
                "usage": _mock_usage(texts),
            },
        )

    return httpx2.MockTransport(reply)


class BailianEmbedding:
    """The only embeddings boundary; an in-memory MockTransport is mandatory."""

    dimension = DIMENSION
    label = LABEL

    def __init__(self, transport: httpx2.AsyncBaseTransport) -> None:
        if type(transport) is not httpx2.MockTransport:
            raise ValueError("V1.4 offline only: an in-memory MockTransport is required")
        self.client = AsyncOpenAI(
            api_key=API_KEY,
            base_url=BASE_URL,
            max_retries=0,
            timeout=30,
            http_client=httpx2.AsyncClient(
                transport=transport,
                trust_env=False,
                follow_redirects=False,
                timeout=30,
            ),
        )

    async def _embed(self, texts: list[str]) -> tuple[tuple[float, ...], ...]:
        if type(texts) is not list or not texts or any(type(text) is not str for text in texts):
            raise ValueError("embedding input must be a list of strings")
        meter = embedding_meter.get()
        if meter is not None:
            meter.requests += 1
        try:
            response = await self.client.embeddings.with_raw_response.create(
                model=EMBEDDING_MODEL,
                dimensions=DIMENSION,
                input=texts,
                encoding_format="float",
            )
            raw = response.http_response.json()
        except Exception:
            if meter is not None:
                meter.usage_known = False
            raise
        try:
            if type(raw) is not dict or raw.get("model") != EMBEDDING_MODEL:
                raise ValueError("embedding response model mismatch")
            data = raw.get("data")
            if type(data) is not list or len(data) != len(texts):
                raise ValueError("embedding response count mismatch")
            entries = []
            for item in data:
                if type(item) is not dict:
                    raise ValueError("embedding response item shape")
                index = item.get("index")
                embedding = item.get("embedding")
                if type(index) is not int or not 0 <= index < len(texts):
                    raise ValueError("embedding response index shape")
                if type(embedding) is not list or len(embedding) != DIMENSION:
                    raise ValueError("embedding vector dimension mismatch")
                if any(
                    type(value) not in (int, float) or not math.isfinite(value)
                    for value in embedding
                ):
                    raise ValueError("embedding vector has a non-number/non-finite value")
                if math.hypot(*embedding) == 0:
                    raise ValueError("embedding vector is zero")
                entries.append((index, tuple(float(value) for value in embedding)))
            if sorted(index for index, _vector in entries) != list(range(len(texts))):
                raise ValueError("embedding response index order or set is invalid")
            vectors = tuple(vector for _index, vector in sorted(entries))

            usage = raw.get("usage")
            prompt = usage.get("prompt_tokens") if type(usage) is dict else None
            total = usage.get("total_tokens") if type(usage) is dict else None
            if meter is not None:
                if type(prompt) is not int or type(total) is not int or prompt < 0 or total < 0:
                    meter.usage_known = False
                else:
                    meter.prompt_tokens += prompt
                    meter.total_tokens += total
            return vectors
        except Exception:
            if meter is not None:
                meter.usage_known = False
            raise

    async def embed_documents(self, texts: list[str]) -> tuple[tuple[float, ...], ...]:
        return await self._embed(texts)

    async def embed_question(self, text: str) -> tuple[float, ...]:
        if type(text) is not str or not text.strip():
            raise ValueError("question must be non-empty text")
        return (await self._embed([text]))[0]

    async def close(self) -> None:
        await self.client.close()
