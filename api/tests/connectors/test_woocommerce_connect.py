import json
from collections.abc import Iterator
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

from app.config import get_settings
from app.connectors.shopify.oauth import sign_state
from app.connectors.woocommerce import connect, router
from app.connectors.woocommerce.write import WooCommerceWriteClient
from app.crypto import TokenCipher
from app.main import app

SECRET = "woo-connect-secret"
STORE = "woo-route.example.com/shop"
KEY = Fernet.generate_key().decode()


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://Shop.Example.com", "shop.example.com"),
        ("https://shop.example.com/store/", "shop.example.com/store"),
        ("http://shop.example.com", None),
        ("https://shop.example.com:8443", None),
        ("https://user:pw@shop.example.com", None),
        ("https://:pw@shop.example.com", None),
        ("https://shop.example.com/?x=1", None),
        ("https://10.0.0.5", None),
        ("https://[::1]", None),
        ("https://localhost", None),
        ("https://printer.local", None),
        ("https://metadata.google.internal", None),
        ("https://acme.myshopify.com", None),
        ("https://shop.example.com/../etc", None),
        ("https://shop.example.com:99999", None),
        ("not a url", None),
    ],
)
def test_store_id_accepts_only_plain_public_https_addresses(url: str, expected: str | None) -> None:
    assert connect.store_id(url) == expected


def test_authorize_url_asks_the_store_for_a_read_write_key() -> None:
    url = urlsplit(connect.authorize_url(STORE, "https://app.example.com", "state1"))
    query = {k: v[0] for k, v in parse_qs(url.query).items()}

    assert f"{url.netloc}{url.path}" == f"{STORE}/wc-auth/v1/authorize"
    assert query["scope"] == "read_write"
    assert query["user_id"] == "state1"
    assert query["callback_url"] == (
        "https://app.example.com/connect/woocommerce/callback?store=woo-route.example.com%2Fshop"
    )


CONNECTED: list[tuple[str, str, str]] = []


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    CONNECTED.clear()
    monkeypatch.setattr(router, "finish_connect", lambda *args: CONNECTED.append(args))
    monkeypatch.setenv("WOOCOMMERCE_CONNECT_SECRET", SECRET)
    monkeypatch.setenv("APP_URL", "https://app.example.com")
    get_settings.cache_clear()
    yield TestClient(app, follow_redirects=False)
    get_settings.cache_clear()


def grant(**overrides: str) -> dict[str, object]:
    body: dict[str, object] = {
        "key_id": 1,
        "user_id": sign_state(STORE, SECRET),
        "consumer_key": "ck_new",
        "consumer_secret": "cs_new",
        "key_permissions": "read_write",
    }
    return {**body, **overrides}


def test_install_redirects_to_the_store_with_signed_state(client: TestClient) -> None:
    response = client.get("/connect/woocommerce/install", params={"store": f"https://{STORE}"})

    assert response.status_code == 307
    assert response.headers["location"].startswith(f"https://{STORE}/wc-auth/v1/authorize?")


def test_install_rejects_a_private_address(client: TestClient) -> None:
    response = client.get("/connect/woocommerce/install", params={"store": "https://10.0.0.1"})
    assert response.status_code == 422


@pytest.mark.parametrize(
    ("env", "value"), [("WOOCOMMERCE_CONNECT_SECRET", ""), ("APP_URL", "http://localhost")]
)
def test_connect_is_unavailable_until_configured(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, env: str, value: str
) -> None:
    monkeypatch.setenv(env, value)
    get_settings.cache_clear()
    response = client.get("/connect/woocommerce/install", params={"store": f"https://{STORE}"})
    assert response.status_code == 503


def test_callback_hands_the_key_on_and_answers_at_once(client: TestClient) -> None:
    response = client.post("/connect/woocommerce/callback", params={"store": STORE}, json=grant())

    assert response.status_code == 200
    assert response.json() == {"status": "accepted", "shop": STORE}
    assert CONNECTED == [(STORE, "ck_new", "cs_new")]


@pytest.mark.parametrize(
    "body",
    [
        grant(user_id=sign_state("other.example.com", SECRET)),
        grant(user_id="1.forged"),
        grant(key_permissions="read"),
    ],
    ids=["other-store", "forged-state", "read-only"],
)
def test_callback_refuses_a_grant_it_did_not_ask_for(
    client: TestClient, body: dict[str, object]
) -> None:
    response = client.post("/connect/woocommerce/callback", params={"store": STORE}, json=body)
    assert response.status_code == 400
    assert CONNECTED == []


def test_finish_connect_saves_the_key_only_after_the_store_accepts_it(
    monkeypatch: pytest.MonkeyPatch, admin_engine: Engine
) -> None:
    hooks: list[tuple[str, str]] = []
    synced: list[str] = []

    class Store:
        def __init__(self, url: str, key: str, secret: str) -> None:
            assert (url, key, secret) == (f"https://{STORE}", "ck_new", "cs_new")

        def replace_webhooks(self, delivery_url: str, secret: str) -> None:
            hooks.append((delivery_url, secret))

        def close(self) -> None:
            pass

    monkeypatch.setenv("APP_URL", "https://app.example.com")
    get_settings.cache_clear()
    monkeypatch.setattr(router, "get_cipher", lambda: TokenCipher(KEY))
    monkeypatch.setattr(router, "WooCommerceWriteClient", Store)
    monkeypatch.setattr(router, "get_engine", lambda: admin_engine)
    monkeypatch.setattr(router, "sync_after_install", synced.append)

    router.finish_connect(STORE, "ck_new", "cs_new")
    get_settings.cache_clear()

    with admin_engine.connect() as conn:
        row = conn.execute(
            text(
                "SELECT s.access_token, t.platform FROM stores s"
                " JOIN tenants t ON t.id = s.tenant_id WHERE s.shop_domain = :s"
            ),
            {"s": STORE},
        ).one()
    saved = json.loads(TokenCipher(KEY).decrypt(row[0]))
    assert row[1] == "woocommerce"
    assert saved["consumer_key"] == "ck_new"
    assert hooks == [
        (connect.webhook_url("https://app.example.com", STORE), saved["webhook_secret"])
    ]
    assert synced == [STORE]


def test_finish_connect_saves_nothing_when_the_store_refuses_the_key(
    monkeypatch: pytest.MonkeyPatch, admin_engine: Engine
) -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401)

    monkeypatch.setattr(
        router,
        "WooCommerceWriteClient",
        lambda *args: WooCommerceWriteClient(
            *args, http=httpx.Client(transport=httpx.MockTransport(refuse))
        ),
    )
    monkeypatch.setattr(router, "get_engine", lambda: admin_engine)
    monkeypatch.setattr(router, "sync_after_install", pytest.fail)

    router.finish_connect("refused.example.com", "ck_bad", "cs_bad")

    with admin_engine.connect() as conn:
        count = conn.execute(
            text("SELECT count(*) FROM stores WHERE shop_domain = 'refused.example.com'")
        ).scalar_one()
    assert count == 0
