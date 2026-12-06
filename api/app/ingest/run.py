"""Full catalog and policy sync for one connected store.

    uv run python -m app.ingest.run your-store.myshopify.com

It runs once in the background after an install, so a new store is searchable without waiting
for product webhooks. Run it from cron as well: Shopify sends no webhook when a policy changes,
and a re-sync repairs anything a missed webhook left behind. Unchanged content costs no
embedding calls (decision 7).
"""

import logging
import sys
from collections.abc import Sequence

from sqlalchemy import Engine, text

from app.connectors.shopify.client import ShopifyError, ShopifyReadClient
from app.crypto import get_cipher
from app.db import get_engine, tenant_connection
from app.ingest.sync import SyncStats, embed_missing, sync_store
from app.rag.embedder import Embedder, EmbeddingError, get_embedder

logger = logging.getLogger(__name__)


def sync_shop(engine: Engine, shop: str, embedder: Embedder) -> SyncStats | None:
    """Sync a connected store, then embed any chunks still missing a vector.

    Returns None when the store is not connected. Raises ShopifyError when Shopify fails.
    """
    with engine.connect() as conn:
        row = conn.execute(
            text(
                "SELECT tenant_id, access_token FROM stores "
                "WHERE shop_domain = :shop AND access_token IS NOT NULL"
            ),
            {"shop": shop},
        ).first()
    if row is None:
        return None
    client = ShopifyReadClient(shop, get_cipher().decrypt(row.access_token))
    try:
        stats = sync_store(engine, row.tenant_id, shop, client, embedder)
    finally:
        client.close()
    try:
        while True:
            with tenant_connection(engine, row.tenant_id) as conn:
                if not embed_missing(conn, embedder):
                    break
    except EmbeddingError:
        # Text search still finds these chunks; the next run fills the vectors.
        logger.warning("ingest.embedding_deferred", extra={"shop": shop})
    return stats


def sync_after_install(shop: str) -> None:
    """Background task for the install callback: log failures, never raise."""
    try:
        stats = sync_shop(get_engine(), shop, get_embedder())
    except Exception:
        logger.exception("ingest.initial_sync_failed", extra={"shop": shop})
        return
    logger.info(
        "ingest.initial_sync_done", extra={"shop": shop, "stats": vars(stats) if stats else None}
    )


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 1:
        print("usage: python -m app.ingest.run <shop-domain>", file=sys.stderr)
        return 2
    try:
        stats = sync_shop(get_engine(), args[0], get_embedder())
    except ShopifyError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if stats is None:
        print(f"error: {args[0]} is not connected", file=sys.stderr)
        return 1
    print(
        f"products: {stats.products_changed} changed, {stats.products_removed} removed; "
        f"policies: {stats.policies_changed} changed, {stats.policies_removed} removed"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
