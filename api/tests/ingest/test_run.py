import logging
import uuid
from collections.abc import Iterator, Sequence
from typing import ClassVar

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import Engine, text

from app.connectors.documents import PolicyDoc, ProductDoc
from app.connectors.shopify.client import ShopifyError
from app.crypto import TokenCipher
from app.db import tenant_connection
from app.ingest import run
from app.rag.embedder import EmbeddingError, HashingEmbedder, InputType

pytestmark = pytest.mark.usefixtures("clean_catalog")

SHOP = "run-test.myshopify.com"
CIPHER = TokenCipher(Fernet.generate_key().decode())


class FakeShopify:
    instances: ClassVar[list["FakeShopify"]] = []
    fail: ClassVar[bool] = False

    def __init__(self, shop: str, token: str) -> None:
        self.token = token
        self.closed = False
        FakeShopify.instances.append(self)

    def iter_products(self) -> Iterator[ProductDoc]:
        if FakeShopify.fail:
            raise ShopifyError("Shopify is unreachable")
        yield ProductDoc(
            "gid://shopify/Product/1", "Tee", "<p>Cotton tee.</p>", "tee", None, None, True
        )

    def list_policies(self) -> list[PolicyDoc]:
        return [PolicyDoc("REFUND_POLICY", "Refunds", "<p>30 days.</p>", None)]

    def close(self) -> None:
        self.closed = True


class DownEmbedder(HashingEmbedder):
    def embed(self, texts: Sequence[str], *, input_type: InputType) -> list[list[float]]:
        raise EmbeddingError("down")


@pytest.fixture
def store(
    monkeypatch: pytest.MonkeyPatch, admin_engine: Engine, tenants: tuple[uuid.UUID, uuid.UUID]
) -> Iterator[uuid.UUID]:
    monkeypatch.setattr(
        run, "read_client", lambda access: FakeShopify(access.shop, access.credentials)
    )
    monkeypatch.setattr(run, "get_cipher", lambda: CIPHER)
    FakeShopify.instances, FakeShopify.fail = [], False
    with admin_engine.begin() as conn:
        conn.execute(text("DELETE FROM stores WHERE shop_domain = :s"), {"s": SHOP})
        conn.execute(
            text("INSERT INTO stores (tenant_id, shop_domain, access_token) VALUES (:t, :s, :k)"),
            {"t": tenants[0], "s": SHOP, "k": CIPHER.encrypt("shpat_run")},
        )
    yield tenants[0]
    with admin_engine.begin() as conn:
        conn.execute(text("DELETE FROM stores WHERE shop_domain = :s"), {"s": SHOP})


def embedded(engine: Engine, tenant: uuid.UUID) -> list[bool]:
    with tenant_connection(engine, tenant) as conn:
        return list(conn.execute(text("SELECT embedding IS NOT NULL FROM chunks")).scalars())


def test_sync_shop_fills_the_catalog_with_the_stored_token(
    app_engine: Engine, store: uuid.UUID
) -> None:
    stats = run.sync_shop(app_engine, SHOP, HashingEmbedder())

    assert stats is not None
    assert (stats.products_changed, stats.policies_changed) == (1, 1)
    assert FakeShopify.instances[0].token == "shpat_run"
    assert FakeShopify.instances[0].closed
    assert embedded(app_engine, store) == [True, True]


def test_an_embedding_outage_keeps_the_text(app_engine: Engine, store: uuid.UUID) -> None:
    assert run.sync_shop(app_engine, SHOP, DownEmbedder()) is not None
    assert embedded(app_engine, store) == [False, False]


def test_unknown_or_uninstalled_stores_are_not_synced(app_engine: Engine, store: uuid.UUID) -> None:
    assert run.sync_shop(app_engine, "other.myshopify.com", HashingEmbedder()) is None
    with app_engine.begin() as conn:
        conn.execute(
            text("UPDATE stores SET access_token = NULL WHERE shop_domain = :s"), {"s": SHOP}
        )
    assert run.sync_shop(app_engine, SHOP, HashingEmbedder()) is None
    assert FakeShopify.instances == []


def test_cli_reports_counts_and_failures(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    app_engine: Engine,
    store: uuid.UUID,
) -> None:
    monkeypatch.setattr(run, "get_engine", lambda: app_engine)
    monkeypatch.setattr(run, "get_embedder", HashingEmbedder)

    assert run.main([SHOP]) == 0
    assert "products: 1 changed, 0 removed; policies: 1 changed" in capsys.readouterr().out
    assert run.main(["missing.myshopify.com"]) == 1
    assert "is not connected" in capsys.readouterr().err
    FakeShopify.fail = True
    assert run.main([SHOP]) == 1
    assert "unreachable" in capsys.readouterr().err
    assert run.main([]) == 2
    assert FakeShopify.instances[-1].closed


def test_sync_after_install_logs_instead_of_raising(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    app_engine: Engine,
    store: uuid.UUID,
) -> None:
    monkeypatch.setattr(run, "get_engine", lambda: app_engine)
    monkeypatch.setattr(run, "get_embedder", HashingEmbedder)
    caplog.set_level(logging.INFO, logger="app.ingest.run")

    run.sync_after_install(SHOP)
    FakeShopify.fail = True
    run.sync_after_install(SHOP)

    messages = [record.getMessage() for record in caplog.records]
    assert "ingest.initial_sync_done" in messages
    assert "ingest.initial_sync_failed" in messages
