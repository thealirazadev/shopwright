import base64
import hashlib
import hmac
import json
import uuid
from collections.abc import Iterator
from datetime import datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

from app.config import get_settings
from app.main import app

pytestmark = pytest.mark.usefixtures("clean_catalog")

SECRET = "webhook-test-secret"
SHOP = "webhook-test.myshopify.com"

PAYLOAD = {
    "id": 42,
    "admin_graphql_api_id": "gid://shopify/Product/42",
    "title": "Rain Jacket",
    "body_html": "<p>Waterproof and packable.</p>",
    "handle": "rain-jacket",
    "status": "active",
    "variants": [{"price": "89.00", "inventory_management": None}],
}


@pytest.fixture
def client(
    monkeypatch: pytest.MonkeyPatch, admin_engine: Engine, tenants: tuple[uuid.UUID, uuid.UUID]
) -> Iterator[TestClient]:
    monkeypatch.setenv("SHOPIFY_API_SECRET", SECRET)
    get_settings.cache_clear()
    with admin_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO stores (tenant_id, shop_domain, access_token) "
                "VALUES (:t, :s, 'x') ON CONFLICT (shop_domain) DO NOTHING"
            ),
            {"t": tenants[0], "s": SHOP},
        )
    yield TestClient(app)
    get_settings.cache_clear()


def post(client: TestClient, topic: str, payload: dict[str, object], secret: str = SECRET) -> int:
    body = json.dumps(payload).encode()
    signature = base64.b64encode(hmac.new(secret.encode(), body, hashlib.sha256).digest())
    response = client.post(
        "/webhooks/shopify",
        content=body,
        headers={
            "X-Shopify-Hmac-Sha256": signature.decode(),
            "X-Shopify-Topic": topic,
            "X-Shopify-Shop-Domain": SHOP,
        },
    )
    return int(response.status_code)


def titles(admin_engine: Engine) -> list[str]:
    with admin_engine.connect() as conn:
        return list(conn.execute(text("SELECT title FROM chunks ORDER BY title")).scalars())


def test_valid_webhook_updates_the_catalog(client: TestClient, admin_engine: Engine) -> None:
    assert post(client, "products/create", PAYLOAD) == 200
    assert titles(admin_engine) == ["Rain Jacket"]

    assert post(client, "products/delete", {"id": 42}) == 200
    assert titles(admin_engine) == []


@pytest.mark.parametrize("status", ["draft", "archived"])
def test_a_product_taken_off_sale_is_removed(
    client: TestClient, admin_engine: Engine, status: str
) -> None:
    post(client, "products/create", PAYLOAD)
    assert post(client, "products/update", {**PAYLOAD, "status": status}) == 200
    assert titles(admin_engine) == []


def test_a_draft_product_is_never_indexed(client: TestClient, admin_engine: Engine) -> None:
    assert post(client, "products/create", {**PAYLOAD, "status": "draft"}) == 200
    assert titles(admin_engine) == []


def test_bad_signature_is_rejected(client: TestClient, admin_engine: Engine) -> None:
    assert post(client, "products/create", PAYLOAD, secret="wrong") == 401
    assert titles(admin_engine) == []


def test_a_signature_with_non_ascii_characters_is_rejected(client: TestClient) -> None:
    response = client.post(
        "/webhooks/shopify",
        content=json.dumps(PAYLOAD).encode(),
        headers=[
            (b"X-Shopify-Hmac-Sha256", "sïgnature".encode("latin-1")),
            (b"X-Shopify-Topic", b"products/create"),
            (b"X-Shopify-Shop-Domain", SHOP.encode()),
        ],
    )

    assert response.status_code == 401


def test_unrelated_topics_are_ignored(client: TestClient, admin_engine: Engine) -> None:
    assert post(client, "orders/create", {"id": 1}) == 200
    assert titles(admin_engine) == []


def stored(admin_engine: Engine) -> list[tuple[object, ...]]:
    with admin_engine.connect() as conn:
        rows = conn.execute(text("SELECT title, store_updated_at FROM products")).all()
    return [tuple(r) for r in rows]


def at(stamp: str) -> datetime:
    return datetime.fromisoformat(stamp)


def test_an_update_older_than_the_stored_product_is_skipped(
    client: TestClient, admin_engine: Engine
) -> None:
    newer = {**PAYLOAD, "title": "Storm Jacket", "updated_at": "2026-12-01T10:05:00-05:00"}
    older = {**PAYLOAD, "title": "Rain Jacket", "updated_at": "2026-12-01T10:00:00-05:00"}

    assert post(client, "products/update", newer) == 200
    # Shopify does not promise delivery order: the earlier edit arrives last.
    assert post(client, "products/update", older) == 200

    assert stored(admin_engine) == [("Storm Jacket", at("2026-12-01T15:05:00+00:00"))]
    assert titles(admin_engine) == ["Storm Jacket"]


def test_a_late_draft_webhook_does_not_remove_a_newer_active_product(
    client: TestClient, admin_engine: Engine
) -> None:
    active = {**PAYLOAD, "updated_at": "2026-12-01T12:00:00Z"}
    draft = {**PAYLOAD, "status": "draft", "updated_at": "2026-12-01T11:00:00Z"}

    post(client, "products/update", active)
    post(client, "products/update", draft)

    assert titles(admin_engine) == ["Rain Jacket"]


def test_newer_and_undated_updates_still_apply(client: TestClient, admin_engine: Engine) -> None:
    post(client, "products/update", {**PAYLOAD, "updated_at": "2026-12-01T10:00:00Z"})
    post(client, "products/update", {**PAYLOAD, "title": "B", "updated_at": "2026-12-01T10:00:01Z"})
    assert stored(admin_engine) == [("B", at("2026-12-01T10:00:01+00:00"))]

    post(client, "products/update", {**PAYLOAD, "title": "C"})
    assert stored(admin_engine) == [("C", None)]

    post(client, "products/update", {**PAYLOAD, "status": "archived", "updated_at": "bad"})
    assert stored(admin_engine) == []
