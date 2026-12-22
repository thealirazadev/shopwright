"""One way to load a connected store's credentials and build the right client for it.

``stores`` and ``tenants`` are control-plane tables (ADR-003), read before any tenant context
exists. A store whose access was revoked (uninstall) has a NULL token and is not returned.
"""

import json
import uuid
from dataclasses import dataclass
from typing import Any, Protocol

from sqlalchemy import Connection, Engine, text

from app.connectors.documents import OrderDoc
from app.connectors.shopify.client import ShopifyReadClient
from app.connectors.woocommerce.client import WooCommerceClient
from app.crypto import TokenCipher


class StoreClient(Protocol):
    def find_order(self, order_number: str) -> OrderDoc | None: ...

    def close(self) -> None: ...


@dataclass(frozen=True)
class StoreAccess:
    tenant_id: uuid.UUID
    platform: str
    shop: str
    # Shopify: the access token. WooCommerce: JSON with the REST key and the webhook secret.
    credentials: str

    def woocommerce_key(self) -> dict[str, str]:
        data: dict[str, str] = json.loads(self.credentials)
        return data


def load_access(
    conn: Connection,
    cipher: TokenCipher,
    *,
    shop: str | None = None,
    tenant_id: uuid.UUID | None = None,
) -> StoreAccess | None:
    """The connected store with this domain or tenant, decrypted, or None."""
    if (shop is None) == (tenant_id is None):
        raise ValueError("pass exactly one of shop and tenant_id")
    column = "s.shop_domain" if shop is not None else "s.tenant_id"
    row = conn.execute(
        text(
            f"""
            SELECT s.tenant_id, t.platform, s.shop_domain, s.access_token
            FROM stores s JOIN tenants t ON t.id = s.tenant_id
            WHERE {column} = :value AND s.access_token IS NOT NULL
            """
        ),
        {"value": shop if shop is not None else tenant_id},
    ).first()
    if row is None:
        return None
    return StoreAccess(
        row.tenant_id, row.platform, row.shop_domain, cipher.decrypt(row.access_token)
    )


def is_installed(engine: Engine, tenant_id: uuid.UUID) -> bool:
    """Whether the tenant still has a connected store. Tokens outlive an uninstall (up to their
    expiry), so the APIs that take them check this too."""
    with engine.connect() as conn:
        found = conn.execute(
            text(
                "SELECT 1 FROM stores WHERE tenant_id = :tenant AND uninstalled_at IS NULL LIMIT 1"
            ),
            {"tenant": tenant_id},
        ).first()
    return found is not None


def read_client(access: StoreAccess, **budget: Any) -> ShopifyReadClient | WooCommerceClient:
    """A read client for the store. ``budget`` sets timeout, max_retries, and max_delay."""
    if access.platform == "woocommerce":
        key = access.woocommerce_key()
        return WooCommerceClient(
            f"https://{access.shop}", key["consumer_key"], key["consumer_secret"], **budget
        )
    return ShopifyReadClient(access.shop, access.credentials, **budget)


def complete_install(
    engine: Engine,
    cipher: TokenCipher,
    *,
    shop: str,
    access_token: str,
    scopes: str,
    platform: str = "shopify",
) -> uuid.UUID:
    """Persist a completed install: new tenant and store, or fresh credentials on reinstall.

    ``access_token`` is the credential as the platform's client reads it (see StoreAccess).
    """
    ciphertext = cipher.encrypt(access_token)
    with engine.begin() as conn:
        existing = conn.execute(
            text("SELECT tenant_id FROM stores WHERE shop_domain = :shop"), {"shop": shop}
        ).first()
        if existing is not None:
            tenant_id: uuid.UUID = existing[0]
            conn.execute(
                text(
                    """
                    UPDATE stores
                    SET access_token = :token, scopes = :scopes, uninstalled_at = NULL,
                        updated_at = now()
                    WHERE shop_domain = :shop
                    """
                ),
                {"token": ciphertext, "scopes": scopes, "shop": shop},
            )
            return tenant_id

        tenant_id = conn.execute(
            text("INSERT INTO tenants (name, platform) VALUES (:name, :platform) RETURNING id"),
            {"name": shop, "platform": platform},
        ).scalar_one()
        conn.execute(
            text(
                """
                INSERT INTO stores (tenant_id, shop_domain, access_token, scopes)
                VALUES (:tenant_id, :shop, :token, :scopes)
                """
            ),
            {"tenant_id": tenant_id, "shop": shop, "token": ciphertext, "scopes": scopes},
        )
        return tenant_id
