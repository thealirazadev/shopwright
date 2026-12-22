"""Merchant approvals API, authenticated with merchant-role tokens."""

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, HTTPException

from app.actions import service
from app.chat import tokens
from app.config import get_settings
from app.connectors.documents import normalize_order_number
from app.connectors.shopify.write import ShopifyWriteClient
from app.connectors.stores import is_installed, load_access
from app.connectors.woocommerce.write import WooCommerceWriteClient
from app.crypto import get_cipher
from app.db import get_engine, tenant_connection

router = APIRouter(prefix="/v1/admin", tags=["approvals"])


def merchant_tenant(authorization: Annotated[str, Header()] = "") -> uuid.UUID:
    token = authorization.removeprefix("Bearer ").strip()
    try:
        tenant_id = tokens.verify(token, get_settings().widget_token_secret, role="merchant")
    except tokens.TokenError as exc:
        raise HTTPException(status_code=401, detail="invalid merchant token") from exc
    # An uninstalled store's merchant token no longer opens its conversations or proposals.
    if not is_installed(get_engine(), tenant_id):
        raise HTTPException(status_code=401, detail="invalid merchant token")
    return tenant_id


class StoreWriter:
    """Write access for one store, built from its encrypted credentials."""

    def __init__(self, tenant_id: uuid.UUID) -> None:
        with get_engine().connect() as conn:
            access = load_access(conn, get_cipher(), tenant_id=tenant_id)
        if access is None:
            raise HTTPException(status_code=409, detail="store is not connected")
        self._client: ShopifyWriteClient | WooCommerceWriteClient
        if access.platform == "woocommerce":
            key = access.woocommerce_key()
            self._client = WooCommerceWriteClient(
                f"https://{access.shop}", key["consumer_key"], key["consumer_secret"]
            )
        else:
            self._client = ShopifyWriteClient(access.shop, access.credentials)

    def find_order_id(self, order_number: str) -> str | None:
        order = self._client.find_order(normalize_order_number(order_number))
        return order.external_id if order else None

    def cancel_order(self, order_id: str) -> None:
        self._client.cancel_order(order_id)

    def close(self) -> None:
        self._client.close()


def writer_factory() -> type[StoreWriter]:
    return StoreWriter


@router.get("/proposals")
def proposals(
    tenant_id: Annotated[uuid.UUID, Depends(merchant_tenant)], status: str = "pending"
) -> list[dict[str, Any]]:
    with tenant_connection(get_engine(), tenant_id) as conn:
        return service.list_proposals(conn, status)


@router.post("/proposals/{proposal_id}/approve")
def approve(
    proposal_id: uuid.UUID,
    tenant_id: Annotated[uuid.UUID, Depends(merchant_tenant)],
    make_writer: Annotated[Any, Depends(writer_factory)],
) -> dict[str, str]:
    writer = make_writer(tenant_id)
    try:
        with tenant_connection(get_engine(), tenant_id) as conn:
            status, error = service.approve(conn, proposal_id, "merchant", writer)
    except service.ProposalNotPending as exc:
        raise HTTPException(status_code=409, detail="proposal is not pending") from exc
    finally:
        close = getattr(writer, "close", None)
        if callable(close):
            close()
    # A failed proposal leaves the pending queue, so the reply is where the merchant sees why.
    return {"status": status, "error": error} if error else {"status": status}


@router.post("/proposals/{proposal_id}/reject")
def reject(
    proposal_id: uuid.UUID, tenant_id: Annotated[uuid.UUID, Depends(merchant_tenant)]
) -> dict[str, str]:
    with tenant_connection(get_engine(), tenant_id) as conn:
        try:
            service.reject(conn, proposal_id, "merchant")
        except service.ProposalNotPending as exc:
            raise HTTPException(status_code=409, detail="proposal is not pending") from exc
    return {"status": "rejected"}
