import base64
import hashlib
import hmac
import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

from app.connectors.stores import complete_install
from app.crypto import TokenCipher
from app.ingest import woocommerce_webhooks
from app.main import app

pytestmark = pytest.mark.usefixtures("clean_catalog")

STORE = "woo-hooks.example.com"
SECRET = "woo-hook-secret"
CIPHER = TokenCipher(Fernet.generate_key().decode())


def product(**fields: object) -> dict[str, object]:
    return {
        "id": 42,
        "name": "Rain Jacket",
        "slug": "rain-jacket",
        "permalink": f"https://{STORE}/product/rain-jacket/",
        "status": "publish",
        "catalog_visibility": "visible",
        "purchasable": True,
        "stock_status": "instock",
        "price": "89.00",
        "description": "<p>Waterproof and packable.</p>",
        **fields,
    }


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch, admin_engine: Engine) -> Iterator[TestClient]:
    credentials = {"consumer_key": "ck", "consumer_secret": "cs", "webhook_secret": SECRET}
    complete_install(
        admin_engine,
        CIPHER,
        shop=STORE,
        access_token=json.dumps(credentials),
        scopes="read_write",
        platform="woocommerce",
    )
    monkeypatch.setattr(woocommerce_webhooks, "get_cipher", lambda: CIPHER)
    yield TestClient(app)


def post(
    client: TestClient,
    topic: str | None,
    payload: dict[str, object],
    secret: str = SECRET,
    store: str = STORE,
) -> int:
    body = json.dumps(payload).encode()
    signature = base64.b64encode(hmac.new(secret.encode(), body, hashlib.sha256).digest())
    headers = {"X-WC-Webhook-Signature": signature.decode()}
    if topic is not None:
        headers["X-WC-Webhook-Topic"] = topic
    response = client.post(
        "/webhooks/woocommerce", params={"store": store}, content=body, headers=headers
    )
    return int(response.status_code)


def titles(admin_engine: Engine) -> list[str]:
    with admin_engine.connect() as conn:
        return list(conn.execute(text("SELECT title FROM chunks ORDER BY title")).scalars())


def test_product_changes_reach_the_catalog(client: TestClient, admin_engine: Engine) -> None:
    assert post(client, "product.created", product()) == 200
    assert titles(admin_engine) == ["Rain Jacket"]

    assert post(client, "product.deleted", {"id": 42}) == 200
    assert titles(admin_engine) == []


@pytest.mark.parametrize("change", [{"status": "draft"}, {"catalog_visibility": "hidden"}])
def test_a_product_shoppers_can_no_longer_find_is_removed(
    client: TestClient, admin_engine: Engine, change: dict[str, object]
) -> None:
    post(client, "product.created", product())
    assert post(client, "product.updated", product(**change)) == 200
    assert titles(admin_engine) == []


def test_a_variation_is_not_listed_as_a_product_of_its_own(
    client: TestClient, admin_engine: Engine
) -> None:
    # WooCommerce sends product.created and product.updated for each variation too, with the
    # variation as the payload. Its parent is the product shoppers find in the catalog.
    post(client, "product.created", product(type="variable", price="40.00"))
    variation = product(id=43, type="variation", parent_id=42, name="Rain Jacket - Large")

    assert post(client, "product.updated", variation) == 200
    assert titles(admin_engine) == ["Rain Jacket"]


@pytest.mark.parametrize(
    ("kwargs", "status"),
    [
        ({"secret": "wrong"}, 401),
        ({"store": "unknown.example.com"}, 401),
        ({"store": "10.0.0.1"}, 401),
    ],
    ids=["bad-signature", "unknown-store", "invalid-store"],
)
def test_unverified_deliveries_are_refused(
    client: TestClient, admin_engine: Engine, kwargs: dict[str, str], status: int
) -> None:
    assert post(client, "product.created", product(), **kwargs) == status
    assert titles(admin_engine) == []


def test_ping_and_other_topics_are_acknowledged_and_ignored(
    client: TestClient, admin_engine: Engine
) -> None:
    assert post(client, None, {"webhook_id": 5}, secret="unsigned") == 200
    assert post(client, "order.created", {"id": 1}) == 200
    assert titles(admin_engine) == []


def test_a_malformed_payload_is_rejected(client: TestClient) -> None:
    assert post(client, "product.updated", {"name": "no id"}) == 400


def stored(admin_engine: Engine) -> list[tuple[object, ...]]:
    with admin_engine.connect() as conn:
        rows = conn.execute(text("SELECT title, store_updated_at FROM products")).all()
    return [tuple(r) for r in rows]


def test_an_update_older_than_the_stored_product_is_skipped(
    client: TestClient, admin_engine: Engine
) -> None:
    post(
        client,
        "product.updated",
        product(name="Storm Jacket", date_modified_gmt="2026-12-01T10:05:00"),
    )
    # WooCommerce queues its deliveries, so the earlier edit can arrive last.
    post(client, "product.updated", product(date_modified_gmt="2026-12-01T10:00:00"))

    assert stored(admin_engine) == [("Storm Jacket", datetime(2026, 12, 1, 10, 5, tzinfo=UTC))]


def test_a_late_update_does_not_bring_back_a_deleted_product(
    client: TestClient, admin_engine: Engine
) -> None:
    post(client, "product.created", product(date_modified_gmt="2026-12-01T10:00:00"))
    post(client, "product.deleted", {"id": 42})
    assert post(client, "product.updated", product(date_modified_gmt="2026-12-01T10:01:00")) == 200
    assert titles(admin_engine) == []

    # Restored from the trash: WordPress dates the restore, which is newer than the delete.
    restored = (datetime.now(UTC) + timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%S")
    post(client, "product.updated", product(date_modified_gmt=restored))
    assert titles(admin_engine) == ["Rain Jacket"]


def test_a_late_draft_does_not_remove_a_newer_published_product(
    client: TestClient, admin_engine: Engine
) -> None:
    post(client, "product.updated", product(date_modified_gmt="2026-12-01T12:00:00"))
    post(
        client, "product.updated", product(status="draft", date_modified_gmt="2026-12-01T11:00:00")
    )

    assert titles(admin_engine) == ["Rain Jacket"]
