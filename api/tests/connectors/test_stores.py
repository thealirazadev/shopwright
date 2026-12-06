import json
import uuid
from collections.abc import Iterator

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import Engine, text

from app.connectors.shopify.client import ShopifyReadClient
from app.connectors.stores import load_access, read_client
from app.connectors.woocommerce.client import WooCommerceClient
from app.crypto import TokenCipher

CIPHER = TokenCipher(Fernet.generate_key().decode())
WOO_KEY = {"consumer_key": "ck_1", "consumer_secret": "cs_1", "webhook_secret": "wh"}


@pytest.fixture
def stores(admin_engine: Engine) -> Iterator[tuple[uuid.UUID, uuid.UUID]]:
    with admin_engine.begin() as conn:
        shopify, woo = (
            conn.execute(
                text("INSERT INTO tenants (name, platform) VALUES (:n, :p) RETURNING id"),
                {"n": name, "p": platform},
            ).scalar_one()
            for name, platform in (("access-s", "shopify"), ("access-w", "woocommerce"))
        )
        conn.execute(
            text(
                "INSERT INTO stores (tenant_id, shop_domain, access_token) VALUES "
                "(:s, 'access.myshopify.com', :st), (:w, 'shop.example.com/store', :wt)"
            ),
            {
                "s": shopify,
                "st": CIPHER.encrypt("shpat_x"),
                "w": woo,
                "wt": CIPHER.encrypt(json.dumps(WOO_KEY)),
            },
        )
    yield shopify, woo
    with admin_engine.begin() as conn:
        conn.execute(text("DELETE FROM tenants WHERE id IN (:s, :w)"), {"s": shopify, "w": woo})


def test_loads_either_platform_by_domain_or_tenant(
    app_engine: Engine, stores: tuple[uuid.UUID, uuid.UUID]
) -> None:
    shopify, woo = stores
    with app_engine.connect() as conn:
        by_shop = load_access(conn, CIPHER, shop="access.myshopify.com")
        by_tenant = load_access(conn, CIPHER, tenant_id=woo)

    assert by_shop is not None and (by_shop.tenant_id, by_shop.platform) == (shopify, "shopify")
    assert by_shop.credentials == "shpat_x"
    assert by_tenant is not None and by_tenant.shop == "shop.example.com/store"
    assert by_tenant.woocommerce_key() == WOO_KEY


def test_revoked_and_unknown_stores_load_nothing(
    admin_engine: Engine, stores: tuple[uuid.UUID, uuid.UUID]
) -> None:
    with admin_engine.begin() as conn:
        conn.execute(
            text("UPDATE stores SET access_token = NULL WHERE tenant_id = :w"), {"w": stores[1]}
        )
        assert load_access(conn, CIPHER, tenant_id=stores[1]) is None
        assert load_access(conn, CIPHER, shop="nope.myshopify.com") is None
        with pytest.raises(ValueError):
            load_access(conn, CIPHER)
        with pytest.raises(ValueError):
            load_access(conn, CIPHER, shop="a", tenant_id=stores[0])


def test_read_client_matches_the_platform(
    app_engine: Engine, stores: tuple[uuid.UUID, uuid.UUID]
) -> None:
    with app_engine.connect() as conn:
        shopify = load_access(conn, CIPHER, tenant_id=stores[0])
        woo = load_access(conn, CIPHER, tenant_id=stores[1])
    assert shopify is not None and woo is not None

    shopify_client, woo_client = read_client(shopify), read_client(woo, timeout=5.0)
    try:
        assert isinstance(shopify_client, ShopifyReadClient)
        assert isinstance(woo_client, WooCommerceClient)
        assert woo_client._base == "https://shop.example.com/store/wp-json"
    finally:
        shopify_client.close()
        woo_client.close()
