import uuid
from collections.abc import Iterator, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from sqlalchemy import Engine, create_engine, text

from app.connectors.documents import PolicyDoc, ProductDoc
from app.db import tenant_connection
from app.ingest.sync import (
    embed_missing,
    fill_missing_embeddings,
    store_product,
    sync_store,
    upsert_policy,
    upsert_product,
)
from app.rag.embedder import EmbeddingError, HashingEmbedder, InputType

pytestmark = pytest.mark.usefixtures("clean_catalog")

SHOP = "demo.myshopify.com"


class CountingEmbedder(HashingEmbedder):
    def __init__(self, fail: bool = False) -> None:
        self.calls = 0
        self.fail = fail

    def embed(self, texts: Sequence[str], *, input_type: InputType) -> list[list[float]]:
        self.calls += 1
        if self.fail:
            raise EmbeddingError("down")
        return super().embed(texts, input_type=input_type)


def product(n: int, description: str = "Soft cotton tee.") -> ProductDoc:
    return ProductDoc(
        external_id=f"gid://shopify/Product/{n}",
        title=f"Tee {n}",
        description_html=f"<p>{description}</p>",
        handle=f"tee-{n}",
        price_min=Decimal("20.00"),
        price_max=Decimal("20.00"),
        available=True,
    )


def chunk_rows(engine: Engine, tenant: uuid.UUID) -> list[tuple[str, bool]]:
    with tenant_connection(engine, tenant) as conn:
        rows = conn.execute(text("SELECT content, embedding IS NOT NULL FROM chunks")).all()
    return [(row[0], row[1]) for row in rows]


def test_unchanged_content_is_not_re_embedded(
    app_engine: Engine, tenants: tuple[uuid.UUID, uuid.UUID]
) -> None:
    tenant = tenants[0]
    embedder = CountingEmbedder()

    with tenant_connection(app_engine, tenant) as conn:
        assert upsert_product(conn, tenant, SHOP, product(1), embedder) is True
    with tenant_connection(app_engine, tenant) as conn:
        assert upsert_product(conn, tenant, SHOP, product(1), embedder) is False

    assert embedder.calls == 1
    assert [embedded for _, embedded in chunk_rows(app_engine, tenant)] == [True]


class PoolWatchingEmbedder(CountingEmbedder):
    def __init__(self, engine: Engine) -> None:
        super().__init__()
        self.engine = engine
        self.checked_out: list[int] = []

    def embed(self, texts: Sequence[str], *, input_type: InputType) -> list[list[float]]:
        self.checked_out.append(self.engine.pool.checkedout())  # type: ignore[attr-defined]
        return super().embed(texts, input_type=input_type)


def test_store_product_embeds_with_no_connection_held(
    app_engine: Engine, tenants: tuple[uuid.UUID, uuid.UUID]
) -> None:
    tenant = tenants[0]
    engine = create_engine(app_engine.url)
    embedder = PoolWatchingEmbedder(engine)
    try:
        assert store_product(engine, tenant, SHOP, product(1), embedder) is True
        assert store_product(engine, tenant, SHOP, product(1), embedder) is False
        assert store_product(engine, tenant, SHOP, product(1, "Heavyweight."), embedder) is True
    finally:
        engine.dispose()

    assert embedder.checked_out == [0, 0]
    assert len(chunk_rows(app_engine, tenant)) == 1


def test_changed_content_replaces_its_chunks(
    app_engine: Engine, tenants: tuple[uuid.UUID, uuid.UUID]
) -> None:
    tenant = tenants[0]
    embedder = CountingEmbedder()
    with tenant_connection(app_engine, tenant) as conn:
        upsert_product(conn, tenant, SHOP, product(1), embedder)
        upsert_product(conn, tenant, SHOP, product(1, "Heavyweight organic cotton."), embedder)

    contents = [content for content, _ in chunk_rows(app_engine, tenant)]
    assert len(contents) == 1
    assert "Heavyweight organic cotton." in contents[0]


def test_embedding_outage_keeps_text_and_fills_vectors_later(
    app_engine: Engine, tenants: tuple[uuid.UUID, uuid.UUID]
) -> None:
    tenant = tenants[0]
    with tenant_connection(app_engine, tenant) as conn:
        upsert_product(conn, tenant, SHOP, product(1), CountingEmbedder(fail=True))
    assert [embedded for _, embedded in chunk_rows(app_engine, tenant)] == [False]

    with tenant_connection(app_engine, tenant) as conn:
        assert embed_missing(conn, HashingEmbedder()) == 1

    assert [embedded for _, embedded in chunk_rows(app_engine, tenant)] == [True]


def test_policies_are_chunked_with_their_url(
    app_engine: Engine, tenants: tuple[uuid.UUID, uuid.UUID]
) -> None:
    tenant = tenants[0]
    policy = PolicyDoc(
        kind="REFUND_POLICY",
        title="Refund policy",
        body_html="<p>Returns accepted within 30 days.</p>",
        url="https://demo.myshopify.com/policies/refund-policy",
    )
    with tenant_connection(app_engine, tenant) as conn:
        assert upsert_policy(conn, tenant, policy, HashingEmbedder()) is True
        assert upsert_policy(conn, tenant, policy, HashingEmbedder()) is False
        url = conn.execute(text("SELECT url FROM chunks WHERE source_type = 'policy'")).scalar()

    assert url == policy.url


def chunk_urls(engine: Engine, tenant: uuid.UUID, source_type: str) -> list[str | None]:
    with tenant_connection(engine, tenant) as conn:
        rows = conn.execute(
            text("SELECT url FROM chunks WHERE source_type = :type"), {"type": source_type}
        )
        return list(rows.scalars())


def test_a_new_product_link_reaches_its_chunks_without_re_embedding(
    app_engine: Engine, tenants: tuple[uuid.UUID, uuid.UUID]
) -> None:
    # A renamed handle or a new permalink base changes only the link shoppers are sent to.
    tenant = tenants[0]
    embedder = CountingEmbedder()
    with tenant_connection(app_engine, tenant) as conn:
        upsert_product(conn, tenant, SHOP, product(1), embedder)
    with tenant_connection(app_engine, tenant) as conn:
        moved = replace(product(1), handle="organic-tee")
        assert upsert_product(conn, tenant, SHOP, moved, embedder) is False

    assert chunk_urls(app_engine, tenant, "product") == [f"https://{SHOP}/products/organic-tee"]
    assert embedder.calls == 1


def test_a_new_policy_link_reaches_its_chunks_without_re_embedding(
    app_engine: Engine, tenants: tuple[uuid.UUID, uuid.UUID]
) -> None:
    tenant = tenants[0]
    embedder = CountingEmbedder()
    old = policy("REFUND_POLICY", "Returns accepted within 30 days.")
    new = replace(old, url=f"https://{SHOP}/pages/returns")
    with tenant_connection(app_engine, tenant) as conn:
        upsert_policy(conn, tenant, old, embedder)
    with tenant_connection(app_engine, tenant) as conn:
        assert upsert_policy(conn, tenant, new, embedder) is False
        stored = conn.execute(text("SELECT url FROM policies")).scalar()

    assert stored == new.url
    assert chunk_urls(app_engine, tenant, "policy") == [new.url]
    assert embedder.calls == 1


class FakeClient:
    def __init__(self, products: list[ProductDoc], policies: list[PolicyDoc] | None = None) -> None:
        self.products = products
        self.policies = policies or []

    def iter_products(self) -> Iterator[ProductDoc]:
        yield from self.products

    def list_policies(self) -> list[PolicyDoc]:
        return self.policies


def policy(kind: str, body: str) -> PolicyDoc:
    slug = kind.lower().replace("_", "-")
    title = kind.replace("_", " ").capitalize()
    return PolicyDoc(
        kind=kind, title=title, body_html=f"<p>{body}</p>", url=f"https://{SHOP}/{slug}"
    )


def test_full_sync_removes_products_gone_from_the_store(
    app_engine: Engine, tenants: tuple[uuid.UUID, uuid.UUID]
) -> None:
    tenant = tenants[0]
    first = sync_store(
        app_engine, tenant, SHOP, FakeClient([product(1), product(2)]), HashingEmbedder()
    )
    second = sync_store(app_engine, tenant, SHOP, FakeClient([product(2)]), HashingEmbedder())

    assert (first.products_changed, second.products_changed, second.products_removed) == (2, 0, 1)
    contents = [content for content, _ in chunk_rows(app_engine, tenant)]
    assert len(contents) == 1
    assert contents[0].startswith("Tee 2")


def test_full_sync_removes_policies_gone_from_the_store(
    app_engine: Engine, tenants: tuple[uuid.UUID, uuid.UUID]
) -> None:
    tenant, other = tenants
    refund = policy("REFUND_POLICY", "Returns accepted within 30 days.")
    shipping = policy("SHIPPING_POLICY", "Ships in two days.")
    sync_store(app_engine, other, SHOP, FakeClient([], [refund]), HashingEmbedder())
    first = sync_store(
        app_engine, tenant, SHOP, FakeClient([], [refund, shipping]), HashingEmbedder()
    )
    # The merchant deletes the refund policy (or empties it, which list_policies drops).
    second = sync_store(app_engine, tenant, SHOP, FakeClient([], [shipping]), HashingEmbedder())

    assert (first.policies_changed, first.policies_removed) == (2, 0)
    assert (second.policies_changed, second.policies_removed) == (0, 1)
    with tenant_connection(app_engine, tenant) as conn:
        kinds = conn.execute(text("SELECT kind FROM policies")).scalars().all()
        chunk_titles = (
            conn.execute(text("SELECT DISTINCT title FROM chunks WHERE source_type = 'policy'"))
            .scalars()
            .all()
        )
    assert kinds == ["SHIPPING_POLICY"]
    assert chunk_titles == ["Shipping policy"]
    # Another store's copy of the same policy kind is untouched.
    with tenant_connection(app_engine, other) as conn:
        assert conn.execute(text("SELECT kind FROM policies")).scalars().all() == ["REFUND_POLICY"]


def test_a_full_sync_snapshot_older_than_a_webhook_keeps_the_newer_product(
    app_engine: Engine, tenants: tuple[uuid.UUID, uuid.UUID]
) -> None:
    tenant = tenants[0]
    embedder = CountingEmbedder()
    newer = replace(product(1, "Edited after the sync read it."), updated_at=at(10, 5))
    snapshot = replace(product(1), updated_at=at(10, 0))
    with tenant_connection(app_engine, tenant) as conn:
        assert upsert_product(conn, tenant, SHOP, newer, embedder) is True
        assert upsert_product(conn, tenant, SHOP, snapshot, embedder) is False

    contents = [content for content, _ in chunk_rows(app_engine, tenant)]
    assert "Edited after the sync read it." in contents[0]
    assert embedder.calls == 1


def at(hour: int, minute: int) -> datetime:
    return datetime(2026, 12, 1, hour, minute, tzinfo=UTC)


def test_missing_vectors_are_filled_without_a_transaction_open(
    app_engine: Engine, tenants: tuple[uuid.UUID, uuid.UUID]
) -> None:
    tenant = tenants[0]
    with tenant_connection(app_engine, tenant) as conn:
        upsert_product(conn, tenant, SHOP, product(1), CountingEmbedder(fail=True))
        upsert_product(conn, tenant, SHOP, product(2), CountingEmbedder(fail=True))

    checked_out: list[int] = []

    class Watching(HashingEmbedder):
        """Records how many connections the pool had checked out while it embedded."""

        def embed(self, texts: Sequence[str], *, input_type: InputType) -> list[list[float]]:
            checked_out.append(app_engine.pool.checkedout())  # type: ignore[attr-defined]
            return super().embed(texts, input_type=input_type)

    embedder = Watching()
    assert fill_missing_embeddings(app_engine, tenant, embedder) == 2
    assert fill_missing_embeddings(app_engine, tenant, embedder) == 0

    assert checked_out == [0]
    assert [embedded for _, embedded in chunk_rows(app_engine, tenant)] == [True, True]
