import json
import logging
import secrets

from fastapi import APIRouter, BackgroundTasks, HTTPException
from fastapi.responses import RedirectResponse
from pydantic import BaseModel

from app.config import Settings, get_settings
from app.connectors.documents import StoreError
from app.connectors.shopify.oauth import sign_state, verify_state
from app.connectors.stores import complete_install
from app.connectors.woocommerce import connect
from app.connectors.woocommerce.write import WooCommerceWriteClient
from app.crypto import get_cipher
from app.db import get_engine
from app.ingest.run import sync_after_install

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/connect/woocommerce", tags=["connectors"])


class KeyGrant(BaseModel):
    """What WooCommerce POSTs once the store owner approves the key."""

    user_id: str
    consumer_key: str
    consumer_secret: str
    key_permissions: str


def _connect_secret(settings: Settings) -> str:
    if not settings.woocommerce_connect_secret:
        raise HTTPException(status_code=503, detail="WooCommerce connect is not configured")
    # WooCommerce posts the key only to an HTTPS callback.
    if not settings.app_url.startswith("https://"):
        raise HTTPException(status_code=503, detail="APP_URL must be HTTPS for WooCommerce")
    return settings.woocommerce_connect_secret


@router.get("/install")
def install(store: str) -> RedirectResponse:
    settings = get_settings()
    secret = _connect_secret(settings)
    store_id = connect.store_id(store)
    if store_id is None:
        raise HTTPException(status_code=422, detail="store must be a public HTTPS address")
    state = sign_state(store_id, secret)
    return RedirectResponse(connect.authorize_url(store_id, settings.app_url, state), 307)


@router.post("/callback")
def callback(store: str, grant: KeyGrant, background_tasks: BackgroundTasks) -> dict[str, str]:
    # Any answer but 200 makes WooCommerce revoke the key it just created.
    secret = _connect_secret(get_settings())
    if not connect.valid_store_id(store):
        raise HTTPException(status_code=422, detail="invalid store")
    if not verify_state(grant.user_id, store, secret):
        raise HTTPException(status_code=400, detail="state expired or invalid")
    if grant.key_permissions != "read_write":
        raise HTTPException(status_code=400, detail="the key must be read/write")
    # Anyone can get a valid state from /install, so the key is trusted only once the store
    # itself accepts it. The store is still waiting on this response, so that runs afterwards.
    background_tasks.add_task(finish_connect, store, grant.consumer_key, grant.consumer_secret)
    return {"status": "accepted", "shop": store}


def finish_connect(store: str, consumer_key: str, consumer_secret: str) -> None:
    """Set up the product webhooks with the new key, save the store, then sync its catalog.

    The webhook setup is the proof that the key works on this store: nothing is saved when it
    fails, so a forged callback cannot replace a connected store's key.
    """
    webhook_secret = secrets.token_urlsafe(32)
    client = WooCommerceWriteClient(f"https://{store}", consumer_key, consumer_secret)
    try:
        client.replace_webhooks(connect.webhook_url(get_settings().app_url, store), webhook_secret)
    except StoreError as exc:
        logger.error("woocommerce.connect_failed", extra={"shop": store, "error": str(exc)})
        return
    finally:
        client.close()
    credentials = {
        "consumer_key": consumer_key,
        "consumer_secret": consumer_secret,
        "webhook_secret": webhook_secret,
    }
    complete_install(
        get_engine(),
        get_cipher(),
        shop=store,
        access_token=json.dumps(credentials),
        scopes="read_write",
        platform="woocommerce",
    )
    logger.info("woocommerce.connected", extra={"shop": store})
    sync_after_install(store)
