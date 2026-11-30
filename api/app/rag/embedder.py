import hashlib
import logging
import math
import re
import time
from collections.abc import Callable, Sequence
from functools import lru_cache
from typing import Any, Literal, Protocol

import httpx

from app.config import get_settings

logger = logging.getLogger(__name__)

EMBEDDING_DIM = 1024
InputType = Literal["document", "query"]


class EmbeddingError(Exception):
    pass


class Embedder(Protocol):
    def embed(self, texts: Sequence[str], *, input_type: InputType) -> list[list[float]]: ...


class VoyageEmbedder:
    """Voyage AI embeddings over plain HTTP.

    Embedding is idempotent, so rate limits (429), server errors, and network failures are
    retried with exponential backoff. The budget is small on purpose: a query embedding runs
    while a shopper waits, and retrieval falls back to full-text search when it fails.
    """

    url = "https://api.voyageai.com/v1/embeddings"
    batch_size = 128
    retry_status = frozenset({429, 500, 502, 503, 504})

    def __init__(
        self,
        api_key: str,
        model: str,
        http: httpx.Client | None = None,
        *,
        timeout: float = 15.0,
        max_retries: int = 2,
        max_delay: float = 4.0,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._headers = {"Authorization": f"Bearer {api_key}"}
        self._model = model
        self._http = http or httpx.Client(timeout=timeout)
        self._max_retries = max_retries
        self._max_delay = max_delay
        self._sleep = sleep

    def embed(self, texts: Sequence[str], *, input_type: InputType) -> list[list[float]]:
        vectors: list[list[float]] = []
        for start in range(0, len(texts), self.batch_size):
            batch = list(texts[start : start + self.batch_size])
            vectors.extend(_parse(self._post(batch, input_type), len(batch)))
        return vectors

    def _post(self, batch: list[str], input_type: InputType) -> httpx.Response:
        payload = {
            "input": batch,
            "model": self._model,
            "input_type": input_type,
            "output_dimension": EMBEDDING_DIM,
        }
        for attempt in range(self._max_retries + 1):
            last = attempt == self._max_retries
            try:
                response = self._http.post(self.url, headers=self._headers, json=payload)
            except httpx.HTTPError as exc:
                if last:
                    raise EmbeddingError("embedding API unreachable") from exc
                self._backoff(attempt, None)
                continue
            if response.status_code in self.retry_status and not last:
                self._backoff(attempt, response.headers.get("Retry-After"))
                continue
            if response.status_code != 200:
                raise EmbeddingError(f"embedding API returned HTTP {response.status_code}")
            return response
        raise AssertionError("unreachable")  # pragma: no cover

    def _backoff(self, attempt: int, retry_after: str | None) -> None:
        logger.warning("embedder.retry", extra={"attempt": attempt})
        try:
            delay = float(retry_after) if retry_after else 0.5 * 2**attempt
        except ValueError:
            delay = 0.5 * 2**attempt
        if not delay >= 0:  # negative or NaN
            delay = 0.5 * 2**attempt
        self._sleep(min(delay, self._max_delay))


def _parse(response: httpx.Response, expected: int) -> list[list[float]]:
    """Vectors from an embeddings response, in input order, or EmbeddingError.

    A short or misshapen reply would otherwise surface far from here: as a zip error that
    aborts a sync, or as a database error inserting a vector of the wrong size.
    """
    try:
        body: Any = response.json()
    except ValueError as exc:
        raise EmbeddingError("embedding API returned a body that is not JSON") from exc
    data = body.get("data") if isinstance(body, dict) else None
    if not isinstance(data, list) or len(data) != expected:
        raise EmbeddingError("embedding API returned the wrong number of vectors")
    by_index: dict[int, list[float]] = {}
    for item in data:
        index = item.get("index") if isinstance(item, dict) else None
        vector = item.get("embedding") if isinstance(item, dict) else None
        if (
            not isinstance(index, int)
            or not 0 <= index < expected
            or index in by_index
            or not isinstance(vector, list)
            or len(vector) != EMBEDDING_DIM
            or not all(isinstance(v, int | float) and math.isfinite(v) for v in vector)
        ):
            raise EmbeddingError("embedding API returned a malformed vector")
        by_index[index] = [float(v) for v in vector]
    return [by_index[i] for i in range(expected)]


class HashingEmbedder:
    """Deterministic bag-of-words embedder for tests and local runs without an API key."""

    def embed(self, texts: Sequence[str], *, input_type: InputType) -> list[list[float]]:
        return [self._vector(text) for text in texts]

    @staticmethod
    def _vector(text: str) -> list[float]:
        vector = [0.0] * EMBEDDING_DIM
        for word in re.findall(r"[a-z0-9]+", text.lower()):
            digest = hashlib.sha1(word.encode()).digest()
            vector[int.from_bytes(digest[:4], "big") % EMBEDDING_DIM] += 1.0
        norm = math.sqrt(sum(v * v for v in vector)) or 1.0
        return [v / norm for v in vector]


def get_embedder() -> Embedder:
    settings = get_settings()
    if settings.voyage_api_key:
        return _voyage(settings.voyage_api_key, settings.embedding_model)
    logger.warning("embedder.hashing_fallback")
    return HashingEmbedder()


@lru_cache(maxsize=4)
def _voyage(api_key: str, model: str) -> VoyageEmbedder:
    # One client per key and model, shared by every request: get_embedder is a per-request
    # dependency, and a new client each time left a connection pool behind per chat message.
    return VoyageEmbedder(api_key, model)


def to_pgvector(vector: Sequence[float]) -> str:
    return "[" + ",".join(f"{v:.6f}" for v in vector) + "]"
