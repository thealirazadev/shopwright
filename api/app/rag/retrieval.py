"""Hybrid retrieval: vector similarity plus full-text rank, merged with reciprocal rank fusion.

The caller passes a tenant-scoped connection, so RLS limits every query to one store.
"""

import logging
import unicodedata
import uuid
from dataclasses import dataclass

from sqlalchemy import Connection, text

from app.rag.embedder import Embedder, EmbeddingError, to_pgvector

logger = logging.getLogger(__name__)

RRF_K = 60
CANDIDATES = 20


@dataclass(frozen=True)
class Hit:
    chunk_id: uuid.UUID
    source_type: str
    source_id: uuid.UUID
    title: str
    url: str | None
    content: str
    score: float


def _words(query: str) -> list[str]:
    """Runs of letters and digits in any script, with their combining marks.

    Everything else splits words, tsquery operators included, so the terms are always safe to
    pass to to_tsquery.
    """
    words: list[str] = []
    current = ""
    for char in unicodedata.normalize("NFC", query.lower()):
        if char.isalnum() or (current and unicodedata.category(char).startswith("M")):
            current += char
        elif current:
            words.append(current)
            current = ""
    return [*words, current] if current else words


def _or_query(query: str) -> str:
    """Any-word match: a shopper's question rarely contains every word of the answer.

    Words keep their accents and non-Latin letters, as to_tsvector does for the chunks, so
    "größe" or "café" matches the same word in a product instead of "gr" or "caf".
    """
    return " | ".join(_words(query))


def embed_query(query: str, embedder: Embedder) -> list[float] | None:
    """The query's vector, or None when the embedding API fails and only text search runs.

    Call it before opening the connection for ``search``: the embedding API can take seconds,
    and a shopper's turn should not hold a pooled connection in a transaction meanwhile.
    """
    try:
        return embedder.embed([query], input_type="query")[0]
    except EmbeddingError:
        logger.warning("retrieval.vector_skipped")
        return None


def search(
    conn: Connection,
    query: str,
    vector: list[float] | None,
    *,
    limit: int = 5,
    source_type: str | None = None,
) -> list[Hit]:
    """Rank chunks for ``query``; ``vector`` is its embedding from embed_query, if any."""
    type_filter = "AND source_type = :type" if source_type else ""
    params: dict[str, object] = {"type": source_type, "k": CANDIDATES}
    rankings: list[list[uuid.UUID]] = []

    if vector is not None:
        rankings.append(
            list(
                conn.execute(
                    text(
                        f"""
                        SELECT id FROM chunks
                        WHERE embedding IS NOT NULL {type_filter}
                        ORDER BY embedding <=> CAST(:vector AS vector)
                        LIMIT :k
                        """
                    ),
                    {**params, "vector": to_pgvector(vector)},
                ).scalars()
            )
        )

    terms = _or_query(query)
    if terms:
        rankings.append(
            list(
                conn.execute(
                    text(
                        f"""
                        SELECT id FROM chunks
                        WHERE tsv @@ to_tsquery('english', :terms) {type_filter}
                        ORDER BY ts_rank(tsv, to_tsquery('english', :terms)) DESC
                        LIMIT :k
                        """
                    ),
                    {**params, "terms": terms},
                ).scalars()
            )
        )

    scores: dict[uuid.UUID, float] = {}
    for ranking in rankings:
        for rank, chunk_id in enumerate(ranking):
            scores[chunk_id] = scores.get(chunk_id, 0.0) + 1.0 / (RRF_K + rank + 1)
    top = sorted(scores, key=lambda chunk_id: scores[chunk_id], reverse=True)[:limit]
    if not top:
        return []

    rows = {
        row.id: row
        for row in conn.execute(
            text(
                "SELECT id, source_type, source_id, title, url, content FROM chunks "
                "WHERE id = ANY(:ids)"
            ),
            {"ids": top},
        )
    }
    return [
        Hit(
            chunk_id=chunk_id,
            source_type=rows[chunk_id].source_type,
            source_id=rows[chunk_id].source_id,
            title=rows[chunk_id].title,
            url=rows[chunk_id].url,
            content=rows[chunk_id].content,
            score=scores[chunk_id],
        )
        for chunk_id in top
        if chunk_id in rows
    ]
