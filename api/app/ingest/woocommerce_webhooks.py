"""WooCommerce product webhooks, set up by the connect flow (one set per store).

Each store signs its deliveries with its own secret, saved with its key, so the store is
looked up before the signature can be checked. A product that is no longer published or is
hidden from the catalog is removed, the same as a deleted one. Deliveries for a variation are
not catalog products (``listed``) and change nothing. WooCommerce does not promise delivery
order either, so a change older than the stored product (``date_modified_gmt``), or than the
product's removal, is skipped.
"""

import json
import logging
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool

from app.connectors.stores import StoreAccess, load_access
from app.connectors.woocommerce.client import listed, modified_at, product_from_rest
from app.connectors.woocommerce.connect import valid_store_id
from app.connectors.woocommerce.write import WEBHOOK_TOPICS
from app.crypto import get_cipher
from app.db import get_engine, tenant_connection
from app.ingest.sync import delete_product, store_product
from app.ingest.webhooks import verify_webhook
from app.rag.embedder import get_embedder

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/webhooks/woocommerce", tags=["webhooks"])


def _store(store: str) -> StoreAccess | None:
    if not valid_store_id(store):
        return None
    with get_engine().connect() as conn:
        access = load_access(conn, get_cipher(), shop=store)
    return access if access is not None and access.platform == "woocommerce" else None


def _apply(access: StoreAccess, topic: str, payload: dict[str, Any]) -> None:
    if payload.get("type") == "variation":
        return
    engine = get_engine()
    external_id = f"wc:product:{payload['id']}"
    if topic == "product.deleted":
        # A trashed product can be restored, which changes its date_modified_gmt, so the
        # removal is dated now rather than final: only changes made before it are refused.
        with tenant_connection(engine, access.tenant_id) as conn:
            delete_product(conn, external_id, removed_at=datetime.now(UTC))
    elif not listed(payload):
        # Off the catalog: removed, unless the stored product is a newer change than this one.
        changed = modified_at(payload)
        with tenant_connection(engine, access.tenant_id) as conn:
            delete_product(conn, external_id, changed, removed_at=changed)
    else:
        doc = product_from_rest(payload)
        store_product(engine, access.tenant_id, access.shop, doc, get_embedder())


@router.post("")
async def receive(request: Request, store: str) -> dict[str, str]:
    topic = request.headers.get("X-WC-Webhook-Topic")
    if topic is None:
        # WooCommerce pings a new webhook, unsigned, and keeps it only if the ping succeeds.
        return {"status": "ignored"}
    raw_body = await request.body()
    access = await run_in_threadpool(_store, store)
    signature = request.headers.get("X-WC-Webhook-Signature", "")
    secret = access.woocommerce_key()["webhook_secret"] if access is not None else ""
    if access is None or not verify_webhook(raw_body, signature, secret):
        raise HTTPException(status_code=401, detail="invalid webhook signature")
    if topic not in WEBHOOK_TOPICS:
        return {"status": "ignored"}
    try:
        payload = json.loads(raw_body)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="invalid json") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("id"), int):
        raise HTTPException(status_code=400, detail="invalid payload")
    await run_in_threadpool(_apply, access, topic, payload)
    return {"status": "ok"}
