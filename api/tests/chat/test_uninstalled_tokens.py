"""Tokens issued before a store uninstalled stop working, though they have not expired."""

import uuid
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

from app.chat import tokens
from app.config import get_settings
from app.connectors.shopify.service import mark_uninstalled
from app.main import app

SECRET = "uninstalled-secret"
SHOP = "gone-store.myshopify.com"


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setenv("WIDGET_TOKEN_SECRET", SECRET)
    get_settings.cache_clear()
    yield TestClient(app)
    get_settings.cache_clear()


@pytest.fixture
def tenant(admin_engine: Engine) -> Iterator[uuid.UUID]:
    with admin_engine.begin() as conn:
        tenant_id: uuid.UUID = conn.execute(
            text("INSERT INTO tenants (name, platform) VALUES (:s, 'shopify') RETURNING id"),
            {"s": SHOP},
        ).scalar_one()
        conn.execute(
            text("INSERT INTO stores (tenant_id, shop_domain, access_token) VALUES (:t, :s, 'x')"),
            {"t": tenant_id, "s": SHOP},
        )
    yield tenant_id
    with admin_engine.begin() as conn:
        conn.execute(text("DELETE FROM tenants WHERE id = :t"), {"t": tenant_id})


def bearer(tenant: uuid.UUID, role: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {tokens.issue(tenant, SECRET, role=role)}"}


def test_tokens_stop_working_once_the_store_uninstalls(
    client: TestClient, admin_engine: Engine, tenant: uuid.UUID
) -> None:
    widget, merchant = bearer(tenant, "widget"), bearer(tenant, "merchant")
    assert client.get("/v1/admin/proposals", headers=merchant).status_code == 200

    mark_uninstalled(admin_engine, SHOP)

    chat = client.post("/v1/chat", headers=widget, json={"message": "hello"})
    proposals = client.get("/v1/admin/proposals", headers=merchant)
    assert (chat.status_code, proposals.status_code) == (401, 401)


def test_tokens_of_an_erased_store_are_refused_rather_than_failing(
    client: TestClient, admin_engine: Engine, tenant: uuid.UUID
) -> None:
    widget = bearer(tenant, "widget")
    with admin_engine.begin() as conn:
        conn.execute(text("DELETE FROM tenants WHERE id = :t"), {"t": tenant})

    assert client.post("/v1/chat", headers=widget, json={"message": "hi"}).status_code == 401
