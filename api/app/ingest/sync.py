"""Keep products, policies, and their chunks in step with the store.

A source is re-chunked and re-embedded only when its content hash changes; a new link alone
is written to its chunks without embedding again. If the embedding call fails, chunks are
stored with a NULL embedding so text search still works, and embed_missing fills them in later.
Webhooks and the full sync store products with store_product, which calls the embedding API
before it opens a transaction.
"""

import logging
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol

from sqlalchemy import Connection, Engine, text

from app.connectors.documents import PolicyDoc, ProductDoc
from app.db import tenant_connection
from app.ingest.chunking import content_hash, html_to_text, product_text, split_text
from app.rag.embedder import Embedder, EmbeddingError, to_pgvector

logger = logging.getLogger(__name__)


class CatalogSource(Protocol):
    def iter_products(self) -> Iterable[ProductDoc]: ...

    def list_policies(self) -> list[PolicyDoc]: ...


@dataclass
class SyncStats:
    products_changed: int = 0
    products_removed: int = 0
    policies_changed: int = 0
    policies_removed: int = 0


@dataclass(frozen=True)
class Embedded:
    """A source's text split into chunks, with each chunk's vector (None until embed_missing)."""

    pieces: list[str]
    vectors: list[str | None]


def embed_text(body: str, embedder: Embedder, source: str) -> Embedded:
    """Split and embed ``body``. A failed embedding call stores the chunks without vectors."""
    pieces = split_text(body)
    try:
        vectors: list[str | None] = [
            to_pgvector(v) for v in embedder.embed(pieces, input_type="document")
        ]
    except EmbeddingError:
        logger.warning("ingest.embedding_deferred", extra={"source": source})
        vectors = [None] * len(pieces)
    return Embedded(pieces, vectors)


def _replace_chunks(
    conn: Connection,
    tenant_id: uuid.UUID,
    source_type: str,
    source_id: uuid.UUID,
    title: str,
    url: str | None,
    embedded: Embedded,
) -> None:
    conn.execute(
        text("DELETE FROM chunks WHERE source_type = :type AND source_id = :id"),
        {"type": source_type, "id": source_id},
    )
    for position, (piece, vector) in enumerate(zip(embedded.pieces, embedded.vectors, strict=True)):
        conn.execute(
            text(
                """
                INSERT INTO chunks
                    (tenant_id, source_type, source_id, position, title, url, content, embedding)
                VALUES (:tenant, :type, :source, :pos, :title, :url, :content,
                        CAST(:embedding AS vector))
                """
            ),
            {
                "tenant": tenant_id,
                "type": source_type,
                "source": source_id,
                "pos": position,
                "title": title,
                "url": url,
                "content": piece,
                "embedding": vector,
            },
        )


def upsert_product(
    conn: Connection,
    tenant_id: uuid.UUID,
    shop: str,
    doc: ProductDoc,
    embedder: Embedder,
    embedded: Embedded | None = None,
) -> bool:
    """Store one product; return True when its searchable content changed.

    ``embedded`` is the product's text already embedded (store_product does that before it
    opens a transaction); without it a changed product is embedded here.

    A product the store changed before the stored version (``doc.updated_at`` older than the
    stored ``store_updated_at``) is skipped. The check is part of the upsert, so two webhooks
    for one product racing each other cannot both win.
    """
    body = product_text(doc)
    digest = content_hash(body)
    _lock_product(conn, doc.external_id)
    if _removed_since(conn, doc.external_id, doc.updated_at):
        # The product was deleted or taken off sale after this change: it arrived late.
        logger.info("ingest.removed_product_skipped", extra={"external_id": doc.external_id})
        return False
    existing = conn.execute(
        text("SELECT id, content_hash FROM products WHERE external_id = :ext"),
        {"ext": doc.external_id},
    ).first()
    product_id: uuid.UUID | None = conn.execute(
        text(
            """
            INSERT INTO products (tenant_id, external_id, title, description, handle,
                                  price_min, price_max, available, content_hash,
                                  store_updated_at)
            VALUES (:tenant, :ext, :title, :description, :handle,
                    :price_min, :price_max, :available, :hash, :store_updated_at)
            ON CONFLICT (tenant_id, external_id) DO UPDATE SET
                title = EXCLUDED.title, description = EXCLUDED.description,
                handle = EXCLUDED.handle, price_min = EXCLUDED.price_min,
                price_max = EXCLUDED.price_max, available = EXCLUDED.available,
                content_hash = EXCLUDED.content_hash,
                store_updated_at = EXCLUDED.store_updated_at, updated_at = now()
            WHERE NOT coalesce(products.store_updated_at > EXCLUDED.store_updated_at, false)
            RETURNING id
            """
        ),
        {
            "tenant": tenant_id,
            "ext": doc.external_id,
            "title": doc.title,
            "description": doc.description_html,
            "handle": doc.handle,
            "price_min": doc.price_min,
            "price_max": doc.price_max,
            "available": doc.available,
            "hash": digest,
            "store_updated_at": doc.updated_at,
        },
    ).scalar()
    if product_id is None:
        # The stored product is newer: an older change arrived late (webhooks are unordered).
        logger.info("ingest.stale_product_skipped", extra={"external_id": doc.external_id})
        return False
    conn.execute(
        text(f"DELETE FROM product_removals WHERE {_THIS_TENANT} AND external_id = :ext"),
        {"ext": doc.external_id},
    )
    url = doc.url or (f"https://{shop}/products/{doc.handle}" if doc.handle else None)
    if existing is not None and existing.content_hash == digest:
        _relink_chunks(conn, "product", product_id, url)
        return False
    if embedded is None:
        embedded = embed_text(body, embedder, doc.external_id)
    _replace_chunks(conn, tenant_id, "product", product_id, doc.title, url, embedded)
    return True


def store_product(
    engine: Engine, tenant_id: uuid.UUID, shop: str, doc: ProductDoc, embedder: Embedder
) -> bool:
    """upsert_product with the embedding call outside any transaction.

    The embedding API can take seconds when it is slow or retrying; a webhook burst would
    otherwise hold that many pooled connections, which the chat endpoint shares, meanwhile.
    """
    body = product_text(doc)
    with tenant_connection(engine, tenant_id) as conn:
        stored = conn.execute(
            text("SELECT content_hash FROM products WHERE external_id = :ext"),
            {"ext": doc.external_id},
        ).scalar()
    embedded = None
    if stored != content_hash(body):
        embedded = embed_text(body, embedder, doc.external_id)
    with tenant_connection(engine, tenant_id) as conn:
        return upsert_product(conn, tenant_id, shop, doc, embedder, embedded)


def _relink_chunks(
    conn: Connection, source_type: str, source_id: uuid.UUID, url: str | None
) -> None:
    """Point unchanged chunks at the source's current link; the link is not in the hash."""
    conn.execute(
        text(
            "UPDATE chunks SET url = :url WHERE source_type = :type AND source_id = :id "
            "AND url IS DISTINCT FROM :url"
        ),
        {"url": url, "type": source_type, "id": source_id},
    )


# A product the store deleted for good: no later change to it can be newer than its removal.
REMOVED_FOREVER = datetime.max.replace(tzinfo=UTC)
# Row-level security already scopes product_removals; the explicit filter is defense in depth.
_THIS_TENANT_ID = "NULLIF(current_setting('app.tenant_id', true), '')::uuid"
_THIS_TENANT = f"tenant_id = {_THIS_TENANT_ID}"


def _lock_product(conn: Connection, external_id: str) -> None:
    """Serialize writes to one product, so a removal and an update racing each other cannot both
    win. The lock is the transaction's and is keyed by the tenant the connection is scoped to."""
    conn.execute(
        text(
            "SELECT pg_advisory_xact_lock(hashtextextended("
            "coalesce(current_setting('app.tenant_id', true), '') || ':' || :ext, 0))"
        ),
        {"ext": external_id},
    )


def _removed_since(conn: Connection, external_id: str, updated_at: datetime | None) -> bool:
    """Whether the product was removed at or after ``updated_at``.

    An undated change is only refused for a product deleted for good, the same rule migration
    0011 applies to undated updates: unknown means the change applies.
    """
    return (
        conn.execute(
            text(
                f"SELECT 1 FROM product_removals WHERE {_THIS_TENANT} AND external_id = :ext "
                "AND (removed_at = :forever OR removed_at >= CAST(:updated_at AS timestamptz))"
            ),
            {"ext": external_id, "forever": REMOVED_FOREVER, "updated_at": updated_at},
        ).first()
        is not None
    )


def delete_product(
    conn: Connection,
    external_id: str,
    updated_at: datetime | None = None,
    *,
    removed_at: datetime | None = None,
) -> None:
    """Remove a product and its chunks.

    With ``updated_at`` (a product taken off sale, not deleted), a stored product the store
    changed after that time is kept: the removal is an older change that arrived late.

    With ``removed_at``, the removal is remembered once the product is gone, so a create or
    update dated at or before that time that arrives later is skipped instead of putting the
    product back (``REMOVED_FOREVER`` for a product deleted for good). The full sync passes
    neither: it does not know when the store stopped listing a product.
    """
    _lock_product(conn, external_id)
    product_id = conn.execute(
        text(
            "DELETE FROM products WHERE external_id = :ext "
            "AND (CAST(:updated_at AS timestamptz) IS NULL OR store_updated_at IS NULL "
            "OR store_updated_at <= :updated_at) RETURNING id"
        ),
        {"ext": external_id, "updated_at": updated_at},
    ).scalar()
    if product_id is not None:
        conn.execute(
            text("DELETE FROM chunks WHERE source_type = 'product' AND source_id = :id"),
            {"id": product_id},
        )
    if removed_at is None:
        return
    kept = conn.execute(
        text("SELECT 1 FROM products WHERE external_id = :ext"), {"ext": external_id}
    ).first()
    if kept is None:
        conn.execute(
            text(
                f"""
                INSERT INTO product_removals (tenant_id, external_id, removed_at)
                VALUES ({_THIS_TENANT_ID}, :ext, :at)
                ON CONFLICT (tenant_id, external_id) DO UPDATE
                SET removed_at = greatest(product_removals.removed_at, EXCLUDED.removed_at)
                """
            ),
            {"ext": external_id, "at": removed_at},
        )


def delete_policy(conn: Connection, kind: str) -> None:
    policy_id = conn.execute(
        text("DELETE FROM policies WHERE kind = :kind RETURNING id"), {"kind": kind}
    ).scalar()
    if policy_id is not None:
        conn.execute(
            text("DELETE FROM chunks WHERE source_type = 'policy' AND source_id = :id"),
            {"id": policy_id},
        )


def upsert_policy(
    conn: Connection, tenant_id: uuid.UUID, doc: PolicyDoc, embedder: Embedder
) -> bool:
    body = html_to_text(doc.body_html)
    digest = content_hash(f"{doc.title}\n{body}")
    existing = conn.execute(
        text("SELECT id, content_hash, url FROM policies WHERE kind = :kind"), {"kind": doc.kind}
    ).first()
    if existing is not None and existing.content_hash == digest:
        if existing.url != doc.url:
            conn.execute(
                text("UPDATE policies SET url = :url, updated_at = now() WHERE id = :id"),
                {"url": doc.url, "id": existing.id},
            )
            _relink_chunks(conn, "policy", existing.id, doc.url)
        return False
    policy_id: uuid.UUID = conn.execute(
        text(
            """
            INSERT INTO policies (tenant_id, kind, title, body, url, content_hash)
            VALUES (:tenant, :kind, :title, :body, :url, :hash)
            ON CONFLICT (tenant_id, kind) DO UPDATE SET
                title = EXCLUDED.title, body = EXCLUDED.body, url = EXCLUDED.url,
                content_hash = EXCLUDED.content_hash, updated_at = now()
            RETURNING id
            """
        ),
        {
            "tenant": tenant_id,
            "kind": doc.kind,
            "title": doc.title,
            "body": body,
            "url": doc.url,
            "hash": digest,
        },
    ).scalar_one()
    embedded = embed_text(body, embedder, doc.kind)
    _replace_chunks(conn, tenant_id, "policy", policy_id, doc.title, doc.url, embedded)
    return True


def sync_store(
    engine: Engine,
    tenant_id: uuid.UUID,
    shop: str,
    client: CatalogSource,
    embedder: Embedder,
) -> SyncStats:
    """Full sync. Each product commits on its own so one bad item cannot undo the rest.

    Products and policies the store no longer returns are removed, chunks included, so the
    agent cannot keep citing a policy the merchant deleted or emptied.
    """
    stats = SyncStats()
    seen: set[str] = set()
    for doc in client.iter_products():
        seen.add(doc.external_id)
        stats.products_changed += store_product(engine, tenant_id, shop, doc, embedder)

    with tenant_connection(engine, tenant_id) as conn:
        stored = conn.execute(text("SELECT external_id FROM products")).scalars().all()
        for external_id in set(stored) - seen:
            delete_product(conn, external_id)
            stats.products_removed += 1

    policies = client.list_policies()
    for policy in policies:
        with tenant_connection(engine, tenant_id) as conn:
            stats.policies_changed += upsert_policy(conn, tenant_id, policy, embedder)

    current_kinds = {policy.kind for policy in policies}
    with tenant_connection(engine, tenant_id) as conn:
        stored_kinds = conn.execute(text("SELECT kind FROM policies")).scalars().all()
        for kind in set(stored_kinds) - current_kinds:
            delete_policy(conn, kind)
            stats.policies_removed += 1
    return stats


def fill_missing_embeddings(
    engine: Engine, tenant_id: uuid.UUID, embedder: Embedder, limit: int = 256
) -> int:
    """embed_missing with the embedding call outside any transaction; returns vectors written.

    The chunks are read in one short transaction and written in another, so a slow or retrying
    embedding API holds no pooled connection meanwhile. A chunk replaced in between (chunks are
    deleted and inserted, never edited) is left alone, and its replacement is embedded later.
    """
    with tenant_connection(engine, tenant_id) as conn:
        rows = conn.execute(
            text("SELECT id, content FROM chunks WHERE embedding IS NULL LIMIT :limit"),
            {"limit": limit},
        ).all()
    if not rows:
        return 0
    vectors = embedder.embed([row.content for row in rows], input_type="document")
    written = 0
    with tenant_connection(engine, tenant_id) as conn:
        for row, vector in zip(rows, vectors, strict=True):
            written += conn.execute(
                text(
                    "UPDATE chunks SET embedding = CAST(:v AS vector) "
                    "WHERE id = :id AND embedding IS NULL"
                ),
                {"v": to_pgvector(vector), "id": row.id},
            ).rowcount
    return written


def embed_missing(conn: Connection, embedder: Embedder, limit: int = 256) -> int:
    """Embed chunks stored without a vector. Returns how many were filled."""
    rows = conn.execute(
        text("SELECT id, content FROM chunks WHERE embedding IS NULL LIMIT :limit"),
        {"limit": limit},
    ).all()
    if not rows:
        return 0
    vectors = embedder.embed([row.content for row in rows], input_type="document")
    for row, vector in zip(rows, vectors, strict=True):
        conn.execute(
            text("UPDATE chunks SET embedding = CAST(:v AS vector) WHERE id = :id"),
            {"v": to_pgvector(vector), "id": row.id},
        )
    return len(rows)
