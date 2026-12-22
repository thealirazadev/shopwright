"""Shopify webhooks: product changes, uninstall, and the mandatory privacy topics.

Handled inline for now: one product per call is small. Move to the Redis queue
(ADR-001) if webhook latency or volume says so.

A product that is no longer active (draft or archived) is removed, the same as a deleted one.
Shopify does not deliver webhooks in order, so a create or update older than the stored
product (by the product's updated_at) is skipped instead of overwriting a newer change, and
one older than the product's removal is skipped instead of bringing it back.

Every topic is HMAC-verified against the app secret. For the topics that remove data,
the shop is taken from the signed body, not the unsigned X-Shopify-Shop-Domain header.
"""

import base64
import hashlib
import hmac
import json
import logging
import uuid
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from sqlalchemy import text

from app.chat.privacy import customer_conversations, redact_customer
from app.config import get_settings
from app.connectors.shopify.client import listed, product_from_webhook, webhook_updated_at
from app.connectors.shopify.service import mark_uninstalled, redact_shop
from app.db import get_engine, tenant_connection
from app.ingest.sync import REMOVED_FOREVER, delete_product, store_product
from app.rag.embedder import get_embedder

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/webhooks/shopify", tags=["webhooks"])

PRODUCT_TOPICS = {"products/create", "products/update", "products/delete"}
# Shopify requires every public app to answer these three (privacy law compliance).
PRIVACY_TOPICS = {"customers/data_request", "customers/redact", "shop/redact"}
LIFECYCLE_TOPICS = {"app/uninstalled", *PRIVACY_TOPICS}


def verify_webhook(raw_body: bytes, signature: str, secret: str) -> bool:
    digest = hmac.new(secret.encode(), raw_body, hashlib.sha256).digest()
    return hmac.compare_digest(base64.b64encode(digest), signature.encode())


def _tenant_for_shop(shop: str) -> uuid.UUID | None:
    # stores is control-plane (ADR-003): looked up before any tenant context exists.
    with get_engine().connect() as conn:
        tenant_id: uuid.UUID | None = conn.execute(
            text("SELECT tenant_id FROM stores WHERE shop_domain = :shop"), {"shop": shop}
        ).scalar()
    return tenant_id


def _apply(topic: str, shop: str, payload: dict[str, Any]) -> None:
    tenant_id = _tenant_for_shop(shop)
    if tenant_id is None:
        logger.info("webhook.unknown_shop", extra={"shop": shop})
        return
    engine = get_engine()
    if topic != "products/delete" and listed(payload):
        store_product(engine, tenant_id, shop, product_from_webhook(payload), get_embedder())
        return
    with tenant_connection(engine, tenant_id) as conn:
        external_id = f"gid://shopify/Product/{payload['id']}"
        if topic == "products/delete":
            # Shopify never reuses a deleted product's id, so nothing later can revive it.
            delete_product(conn, external_id, removed_at=REMOVED_FOREVER)
        else:
            # Off sale: removed, unless the stored product is a newer change than this one.
            changed = webhook_updated_at(payload)
            delete_product(conn, external_id, changed, removed_at=changed)


def _signed_shop(topic: str, payload: dict[str, Any]) -> str:
    # app/uninstalled carries the shop resource; the privacy topics carry shop_domain.
    key = "myshopify_domain" if topic == "app/uninstalled" else "shop_domain"
    value = payload.get(key)
    return value if isinstance(value, str) else ""


def _customer_email(payload: dict[str, Any]) -> str:
    customer = payload.get("customer")
    email = customer.get("email") if isinstance(customer, dict) else None
    return email if isinstance(email, str) else ""


def _apply_lifecycle(topic: str, shop: str, payload: dict[str, Any]) -> None:
    engine = get_engine()
    if topic == "app/uninstalled":
        found = mark_uninstalled(engine, shop)
        logger.info("webhook.app_uninstalled", extra={"shop": shop, "known": found})
        return
    if topic == "shop/redact":
        erased = redact_shop(engine, shop)
        # A shop that reinstalled since, or was never installed, keeps (or has) nothing.
        logger.info("webhook.shop_redact", extra={"shop": shop, "erased": erased is not None})
        return

    tenant_id = _tenant_for_shop(shop)
    if tenant_id is None:
        logger.info("webhook.unknown_shop", extra={"shop": shop, "topic": topic})
        return
    email = _customer_email(payload)
    with tenant_connection(engine, tenant_id) as conn:
        if topic == "customers/redact":
            removed = redact_customer(conn, tenant_id, email)
            logger.info("webhook.customer_redact", extra={"shop": shop, "conversations": removed})
        else:
            # Log ids only, never the email: the operator exports these for the merchant.
            ids = [str(i) for i in customer_conversations(conn, tenant_id, email)]
            request = payload.get("data_request")
            logger.info(
                "webhook.customer_data_request",
                extra={
                    "shop": shop,
                    "data_request_id": request.get("id") if isinstance(request, dict) else None,
                    "conversation_ids": ids,
                },
            )


@router.post("")
async def receive(request: Request) -> dict[str, str]:
    raw_body = await request.body()
    secret = get_settings().shopify_api_secret
    signature = request.headers.get("X-Shopify-Hmac-Sha256", "")
    if not secret or not verify_webhook(raw_body, signature, secret):
        raise HTTPException(status_code=401, detail="invalid webhook signature")

    topic = request.headers.get("X-Shopify-Topic", "")
    if topic not in PRODUCT_TOPICS and topic not in LIFECYCLE_TOPICS:
        return {"status": "ignored"}
    shop = request.headers.get("X-Shopify-Shop-Domain", "")
    try:
        payload = json.loads(raw_body)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="invalid json") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="invalid payload")
    if topic in LIFECYCLE_TOPICS:
        signed_shop = _signed_shop(topic, payload)
        if not signed_shop or signed_shop != shop:
            raise HTTPException(status_code=400, detail="shop does not match payload")
        await run_in_threadpool(_apply_lifecycle, topic, signed_shop, payload)
    else:
        await run_in_threadpool(_apply, topic, shop, payload)
    return {"status": "ok"}
