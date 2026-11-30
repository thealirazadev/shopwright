"""Store lifecycle: install, uninstall, and erasure of a store's data."""

import uuid

from sqlalchemy import Engine, text

from app.crypto import TokenCipher


def complete_install(
    engine: Engine, cipher: TokenCipher, *, shop: str, access_token: str, scopes: str
) -> uuid.UUID:
    """Persist a completed install: new tenant + store, or refreshed token on reinstall."""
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
            text("INSERT INTO tenants (name, platform) VALUES (:name, 'shopify') RETURNING id"),
            {"name": shop},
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


def mark_uninstalled(engine: Engine, shop: str) -> bool:
    """Drop a store's access token on app/uninstalled. Return False for an unknown shop.

    The row stays, so shop/redact can still find the tenant; nothing reads a NULL token.
    """
    with engine.begin() as conn:
        updated = conn.execute(
            text(
                """
                UPDATE stores
                SET access_token = NULL, uninstalled_at = coalesce(uninstalled_at, now()),
                    updated_at = now()
                WHERE shop_domain = :shop
                """
            ),
            {"shop": shop},
        ).rowcount
    return bool(updated)


def redact_shop(engine: Engine, shop: str) -> uuid.UUID | None:
    """Erase every row a store owns, on shop/redact. Return the erased tenant, if any.

    Only an uninstalled store is erased: Shopify sends shop/redact 48 hours after an
    uninstall, and a store that has been reinstalled since must keep its data. Deleting the
    tenant cascades to the store, catalog, chunks, conversations, traces, and proposals.
    """
    with engine.begin() as conn:
        tenant_id: uuid.UUID | None = conn.execute(
            text(
                """
                DELETE FROM tenants WHERE id = (
                    SELECT tenant_id FROM stores
                    WHERE shop_domain = :shop AND uninstalled_at IS NOT NULL
                )
                RETURNING id
                """
            ),
            {"shop": shop},
        ).scalar()
    return tenant_id
