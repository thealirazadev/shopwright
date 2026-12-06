import logging

import httpx
from fastapi import APIRouter, BackgroundTasks, HTTPException, Request
from fastapi.responses import RedirectResponse

from app.config import Settings, get_settings
from app.connectors.shopify import oauth
from app.connectors.shopify.service import complete_install
from app.crypto import get_cipher
from app.db import get_engine
from app.ingest.run import sync_after_install

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/connect/shopify", tags=["connectors"])


def _require_credentials(settings: Settings) -> None:
    if not settings.shopify_api_key or not settings.shopify_api_secret:
        raise HTTPException(status_code=503, detail="Shopify credentials are not configured")


@router.get("/install")
def install(shop: str) -> RedirectResponse:
    settings = get_settings()
    _require_credentials(settings)
    if not oauth.valid_shop_domain(shop):
        raise HTTPException(status_code=422, detail="invalid shop domain")
    url = oauth.build_authorize_url(
        shop=shop,
        api_key=settings.shopify_api_key,
        scopes=settings.shopify_scopes,
        redirect_uri=f"{settings.app_url}/connect/shopify/callback",
        state=oauth.sign_state(shop, settings.shopify_api_secret),
    )
    return RedirectResponse(url, status_code=307)


@router.get("/callback")
def callback(request: Request, background_tasks: BackgroundTasks) -> dict[str, str]:
    settings = get_settings()
    _require_credentials(settings)
    params = dict(request.query_params)
    shop = params.get("shop", "")
    if not oauth.valid_shop_domain(shop):
        raise HTTPException(status_code=422, detail="invalid shop domain")
    if not oauth.verify_authorize_callback(params, settings.shopify_api_secret):
        raise HTTPException(status_code=400, detail="hmac verification failed")
    if not oauth.verify_state(params.get("state", ""), shop, settings.shopify_api_secret):
        raise HTTPException(status_code=400, detail="state expired or invalid")
    code = params.get("code", "")
    if not code:
        raise HTTPException(status_code=400, detail="missing authorization code")

    try:
        access_token = oauth.exchange_code(
            shop, code, settings.shopify_api_key, settings.shopify_api_secret
        )
    except (httpx.HTTPError, ValueError) as exc:
        logger.error("shopify.token_exchange_failed", extra={"shop": shop, "error": str(exc)})
        raise HTTPException(
            status_code=502, detail="Shopify did not complete the install, please try again"
        ) from exc
    tenant_id = complete_install(
        get_engine(),
        get_cipher(),
        shop=shop,
        access_token=access_token,
        scopes=settings.shopify_scopes,
    )
    # The catalog is searchable only after a full sync; webhooks cover later changes.
    background_tasks.add_task(sync_after_install, shop)
    return {"status": "connected", "shop": shop, "tenant_id": str(tenant_id)}
