"""app/uninstalled and the mandatory privacy webhooks (customers/*, shop/redact)."""

import base64
import hashlib
import hmac
import json
import logging
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from cryptography.fernet import Fernet
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

from app.actions.router import StoreWriter
from app.chat.privacy import redact_customer
from app.chat.router import StoreOrders
from app.config import get_settings
from app.connectors.shopify.service import mark_uninstalled, redact_shop
from app.connectors.stores import complete_install
from app.crypto import get_cipher
from app.db import tenant_connection
from app.main import app

pytestmark = pytest.mark.usefixtures("clean_catalog")

SECRET = "lifecycle-test-secret"
SHOP = "lifecycle-test.myshopify.com"
EMAIL = "Jo.Doe+shop@example.co"


@pytest.fixture
def store(admin_engine: Engine, monkeypatch: pytest.MonkeyPatch) -> Iterator[uuid.UUID]:
    """A tenant of its own: shop/redact deletes tenants, so never use the shared ones."""
    monkeypatch.setenv("SHOPIFY_API_SECRET", SECRET)
    monkeypatch.setenv("WIDGET_TOKEN_SECRET", "widget-secret")
    monkeypatch.setenv("TOKEN_ENCRYPTION_KEY", Fernet.generate_key().decode())
    get_settings.cache_clear()
    get_cipher.cache_clear()
    with admin_engine.begin() as conn:
        tenant_id: uuid.UUID = conn.execute(
            text("INSERT INTO tenants (name, platform) VALUES (:s, 'shopify') RETURNING id"),
            {"s": SHOP},
        ).scalar_one()
        conn.execute(
            text(
                "INSERT INTO stores (tenant_id, shop_domain, access_token) VALUES (:t, :s, :token)"
            ),
            {"t": tenant_id, "s": SHOP, "token": get_cipher().encrypt("shpat_live")},
        )
    yield tenant_id
    with admin_engine.begin() as conn:
        conn.execute(text("DELETE FROM tenants WHERE id = :t"), {"t": tenant_id})
    get_settings.cache_clear()
    get_cipher.cache_clear()


@pytest.fixture
def client(store: uuid.UUID) -> TestClient:
    return TestClient(app)


def post(
    client: TestClient,
    topic: str,
    payload: dict[str, Any],
    shop_header: str = SHOP,
    secret: str = SECRET,
) -> int:
    body = json.dumps(payload).encode()
    signature = base64.b64encode(hmac.new(secret.encode(), body, hashlib.sha256).digest())
    response = client.post(
        "/webhooks/shopify",
        content=body,
        headers={
            "X-Shopify-Hmac-Sha256": signature.decode(),
            "X-Shopify-Topic": topic,
            "X-Shopify-Shop-Domain": shop_header,
        },
    )
    return int(response.status_code)


def conversation(engine: Engine, tenant_id: uuid.UUID, *texts: str) -> uuid.UUID:
    """A conversation whose shopper messages are ``texts``, with a trace and a proposal."""
    with engine.begin() as conn:
        conversation_id: uuid.UUID = conn.execute(
            text("INSERT INTO conversations (tenant_id) VALUES (:t) RETURNING id"),
            {"t": tenant_id},
        ).scalar_one()
        for body in texts:
            conn.execute(
                text(
                    "INSERT INTO messages (tenant_id, conversation_id, role, content) "
                    "VALUES (:t, :c, 'user', CAST(:content AS jsonb))"
                ),
                {"t": tenant_id, "c": conversation_id, "content": json.dumps(body)},
            )
        conn.execute(
            text(
                "INSERT INTO traces (tenant_id, conversation_id, turn, kind, name, latency_ms) "
                "VALUES (:t, :c, 0, 'model', 'test', 1)"
            ),
            {"t": tenant_id, "c": conversation_id},
        )
        conn.execute(
            text(
                "INSERT INTO action_proposals (tenant_id, conversation_id, kind, order_ref, reason)"
                " VALUES (:t, :c, 'refund', '1001', 'damaged')"
            ),
            {"t": tenant_id, "c": conversation_id},
        )
    return conversation_id


def conversation_ids(engine: Engine) -> set[uuid.UUID]:
    with engine.connect() as conn:
        return set(conn.execute(text("SELECT id FROM conversations")).scalars())


def store_row(engine: Engine) -> Any:
    with engine.connect() as conn:
        return conn.execute(
            text("SELECT access_token, uninstalled_at FROM stores WHERE shop_domain = :s"),
            {"s": SHOP},
        ).first()


def test_uninstall_drops_the_token_and_closes_the_store(
    client: TestClient, admin_engine: Engine, store: uuid.UUID
) -> None:
    assert post(client, "app/uninstalled", {"id": 1, "myshopify_domain": SHOP}) == 200

    row = store_row(admin_engine)
    assert row.access_token is None
    assert row.uninstalled_at is not None
    # No new widget sessions, no order lookups, no merchant writes with the revoked token.
    assert client.post("/v1/widget/session", json={"shop": SHOP}).status_code == 404
    assert StoreOrders(store).find_order("1001") is None
    with pytest.raises(HTTPException) as exc:
        StoreWriter(store)
    assert exc.value.status_code == 409


def test_reinstall_after_uninstall_reopens_the_store(
    admin_engine: Engine, store: uuid.UUID
) -> None:
    assert mark_uninstalled(admin_engine, SHOP) is True
    tenant_id = complete_install(
        admin_engine, get_cipher(), shop=SHOP, access_token="shpat_new", scopes="read_products"
    )

    row = store_row(admin_engine)
    assert tenant_id == store
    assert row.uninstalled_at is None
    assert get_cipher().decrypt(row.access_token) == "shpat_new"


def test_shop_redact_keeps_an_installed_store(
    client: TestClient, admin_engine: Engine, store: uuid.UUID
) -> None:
    kept = conversation(admin_engine, store, "hello")

    assert post(client, "shop/redact", {"shop_id": 1, "shop_domain": SHOP}) == 200

    assert kept in conversation_ids(admin_engine)
    assert store_row(admin_engine) is not None


def test_shop_redact_erases_an_uninstalled_store_as_the_app_role(
    app_engine: Engine,
    admin_engine: Engine,
    store: uuid.UUID,
    tenants: tuple[uuid.UUID, uuid.UUID],
) -> None:
    erased = conversation(admin_engine, store, "hello")
    other = conversation(admin_engine, tenants[0], "hello")
    with admin_engine.begin() as conn:
        conn.execute(
            text("INSERT INTO products (tenant_id, external_id, title) VALUES (:t, 'p1', 'Tee')"),
            {"t": store},
        )
    mark_uninstalled(admin_engine, SHOP)

    # The application role runs under RLS; the cascade from tenants must still reach every row.
    assert redact_shop(app_engine, SHOP) == store

    assert store_row(admin_engine) is None
    assert conversation_ids(admin_engine) == {other}
    assert erased not in conversation_ids(admin_engine)
    with admin_engine.connect() as conn:
        for table in ("products", "messages", "traces", "action_proposals"):
            count = conn.execute(
                text(f"SELECT count(*) FROM {table} WHERE tenant_id = :t"), {"t": store}
            ).scalar_one()
            assert count == 0, table


def test_customer_redact_deletes_only_that_customers_conversations(
    client: TestClient,
    admin_engine: Engine,
    store: uuid.UUID,
    tenants: tuple[uuid.UUID, uuid.UUID],
) -> None:
    theirs = conversation(
        admin_engine, store, "where is my order?", "it's 1001, jo.doe+shop@EXAMPLE.co."
    )
    lookalikes = conversation(
        admin_engine, store, "xjo.doe+shop@example.co", "jo.doe+shop@example.com"
    )
    someone_else = conversation(admin_engine, store, "do you ship to Canada?")
    other_store = conversation(admin_engine, tenants[0], f"my email is {EMAIL}")

    payload = {
        "shop_id": 1,
        "shop_domain": SHOP,
        "customer": {"id": 7, "email": EMAIL},
        "orders_to_redact": [1001],
    }
    assert post(client, "customers/redact", payload) == 200

    remaining = conversation_ids(admin_engine)
    assert theirs not in remaining
    assert {lookalikes, someone_else, other_store} <= remaining
    with admin_engine.connect() as conn:
        orphans = conn.execute(
            text("SELECT count(*) FROM messages WHERE conversation_id = :c"), {"c": theirs}
        ).scalar_one()
    assert orphans == 0


def test_customer_redact_runs_under_rls(
    app_engine: Engine,
    admin_engine: Engine,
    store: uuid.UUID,
    tenants: tuple[uuid.UUID, uuid.UUID],
) -> None:
    mine = conversation(admin_engine, store, f"email: {EMAIL}")
    other_store = conversation(admin_engine, tenants[0], f"email: {EMAIL}")

    with tenant_connection(app_engine, store) as conn:
        assert redact_customer(conn, store, EMAIL) == 1
        assert redact_customer(conn, store, "  ") == 0

    remaining = conversation_ids(admin_engine)
    assert mine not in remaining
    assert other_store in remaining


def test_data_request_reports_conversations_without_deleting(
    client: TestClient,
    admin_engine: Engine,
    store: uuid.UUID,
    caplog: pytest.LogCaptureFixture,
) -> None:
    theirs = conversation(admin_engine, store, f"email: {EMAIL}")
    payload = {
        "shop_id": 1,
        "shop_domain": SHOP,
        "customer": {"id": 7, "email": EMAIL},
        "data_request": {"id": 99},
    }
    with caplog.at_level(logging.INFO, logger="app.ingest.webhooks"):
        assert post(client, "customers/data_request", payload) == 200

    assert theirs in conversation_ids(admin_engine)
    record = next(r for r in caplog.records if r.getMessage() == "webhook.customer_data_request")
    assert getattr(record, "conversation_ids", None) == [str(theirs)]
    assert getattr(record, "data_request_id", None) == 99
    assert EMAIL.lower() not in caplog.text.lower()


def test_destructive_topics_trust_the_signed_shop_not_the_header(
    client: TestClient, admin_engine: Engine, store: uuid.UUID
) -> None:
    kept = conversation(admin_engine, store, f"email: {EMAIL}")
    payload = {"shop_domain": "other.myshopify.com", "customer": {"email": EMAIL}}

    assert post(client, "customers/redact", payload) == 400
    assert post(client, "app/uninstalled", {"id": 1}) == 400
    assert post(client, "shop/redact", [SHOP]) == 400  # type: ignore[arg-type]
    assert post(client, "app/uninstalled", {"myshopify_domain": SHOP}, secret="wrong") == 401

    assert kept in conversation_ids(admin_engine)
    assert store_row(admin_engine).access_token is not None


def test_privacy_webhooks_for_an_unknown_shop_are_acknowledged(client: TestClient) -> None:
    shop = "never-installed.myshopify.com"
    payload = {"shop_domain": shop, "customer": {"email": EMAIL}}
    assert post(client, "customers/redact", payload, shop_header=shop) == 200
    assert post(client, "customers/data_request", payload, shop_header=shop) == 200
    assert post(client, "shop/redact", {"shop_domain": shop}, shop_header=shop) == 200
    assert post(client, "app/uninstalled", {"myshopify_domain": shop}, shop_header=shop) == 200
