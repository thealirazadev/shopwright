"""WooCommerce REST client (wc/v3), authenticated with the store's REST API key.

It reads products, policies, and orders, and sets up the product webhooks when a store
connects; it changes no order. Products and orders come from WooCommerce's own API.
WooCommerce has no API for store policies, so the Shopwright plugin serves them at
``shopwright/v1/policies`` behind the same key. The store must be on HTTPS: WooCommerce
only accepts a key over Basic auth there.
"""

import logging
import re
import time
from collections.abc import Callable, Iterator
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx

from app.connectors.documents import (
    OrderDoc,
    PolicyDoc,
    ProductDoc,
    StoreError,
    normalize_order_number,
)
from app.connectors.http import retry_after_seconds

logger = logging.getLogger(__name__)

PAGE_SIZE = 100
RETRYABLE_STATUS = {429, 500, 502, 503, 504}
WEBHOOK_TOPICS = ("product.created", "product.updated", "product.deleted")
# Failures that happen before the request leaves this process.
_NOT_SENT = (httpx.ConnectError, httpx.ConnectTimeout)
_ORDER_NUMBER = re.compile(r"[A-Za-z0-9-]{1,40}")


class WooCommerceError(StoreError):
    pass


def listed(item: dict[str, Any]) -> bool:
    """Whether shoppers can find the product: published and not hidden from the catalog."""
    return item.get("status") == "publish" and item.get("catalog_visibility") != "hidden"


def product_from_rest(item: dict[str, Any]) -> ProductDoc:
    price = _decimal(item.get("price"))
    # A variable product's "price" is its cheapest variation; the dearest needs another call.
    variable = item.get("type") == "variable"
    description = "\n".join(
        part for part in (item.get("short_description"), item.get("description")) if part
    )
    return ProductDoc(
        external_id=f"wc:product:{item['id']}",
        title=item.get("name") or "",
        description_html=description,
        handle=item.get("slug") or "",
        price_min=price,
        price_max=None if variable else price,
        available=item.get("status") == "publish"
        and bool(item.get("purchasable"))
        and item.get("stock_status") != "outofstock",
        url=item.get("permalink") or None,
    )


def order_from_rest(item: dict[str, Any]) -> OrderDoc:
    status = item.get("status") or ""
    paid = "refunded" if status == "refunded" else "paid" if item.get("date_paid_gmt") else "unpaid"
    created = item.get("date_created_gmt") or ""
    return OrderDoc(
        external_id=str(item["id"]),
        number=normalize_order_number(str(item.get("number") or item["id"])),
        email=(item.get("billing") or {}).get("email") or "",
        created_at=f"{created}Z" if created and not created.endswith("Z") else created,
        financial_status=paid,
        fulfillment_status=status,
        total=str(item.get("total") or "0"),
        currency=item.get("currency") or "",
        items=[
            {"title": line.get("name") or "", "quantity": line.get("quantity") or 0}
            for line in item.get("line_items") or []
        ],
        # Core WooCommerce stores no tracking numbers; extensions keep them in their own APIs.
        tracking=[],
    )


def _decimal(value: object) -> Decimal | None:
    try:
        return Decimal(str(value)) if value not in (None, "") else None
    except InvalidOperation:
        return None


class WooCommerceClient:
    """WooCommerce access for one store, with the same retry budget knobs as the Shopify client."""

    def __init__(
        self,
        store_url: str,
        consumer_key: str,
        consumer_secret: str,
        *,
        http: httpx.Client | None = None,
        timeout: float = 20.0,
        max_retries: int = 4,
        max_delay: float = 30.0,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._base = store_url.rstrip("/") + "/wp-json"
        self._auth = httpx.BasicAuth(consumer_key, consumer_secret)
        self._owns_http = http is None
        self._http = http or httpx.Client(timeout=timeout)
        self._max_retries = max_retries
        self._max_delay = max_delay
        self._sleep = sleep

    def close(self) -> None:
        if self._owns_http:
            self._http.close()

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        idempotent: bool = True,
        **kwargs: Any,
    ) -> httpx.Response:
        """Send one request, retrying throttling, 5xx, and network errors with backoff.

        Pass ``idempotent=False`` for a POST: it is then retried only when the store certainly
        did not run it (throttled, or the connection never opened). 404 is returned to the
        caller; other errors raise.
        """
        for attempt in range(self._max_retries + 1):
            last = attempt == self._max_retries
            try:
                response = self._http.request(
                    method, self._base + path, params=params, auth=self._auth, **kwargs
                )
            except httpx.TransportError as exc:
                logger.warning("woocommerce.transport_error", extra={"attempt": attempt})
                if last or not (idempotent or isinstance(exc, _NOT_SENT)):
                    raise WooCommerceError("the store is unreachable") from exc
                self._wait(attempt)
                continue
            status = response.status_code
            retryable = status == 429 or (idempotent and status in RETRYABLE_STATUS)
            if retryable and not last:
                self._wait(attempt, response.headers.get("Retry-After"))
                continue
            if response.status_code in (401, 403):
                raise WooCommerceError("the store refused the API key")
            if response.status_code != 404 and not response.is_success:
                raise WooCommerceError(f"the store returned HTTP {response.status_code}")
            return response
        raise WooCommerceError("the store kept failing the request")  # pragma: no cover

    def _wait(self, attempt: int, retry_after: str | None = None) -> None:
        delay = retry_after_seconds(retry_after)
        if delay is None:
            delay = 0.5 * 2**attempt
        self._sleep(min(delay, self._max_delay))

    def _json(self, response: httpx.Response) -> Any:
        if response.status_code == 404:
            raise WooCommerceError(f"the store has no {response.request.url.path}")
        try:
            return response.json()
        except ValueError as exc:
            raise WooCommerceError("the store returned a response that is not JSON") from exc

    def iter_products(self) -> Iterator[ProductDoc]:
        page = 1
        while True:
            params = {"status": "publish", "per_page": PAGE_SIZE, "page": page}
            response = self._request("GET", "/wc/v3/products", params=params)
            items = self._json(response)
            if not isinstance(items, list):
                raise WooCommerceError("the store returned an unexpected product list")
            for item in items:
                if listed(item):
                    yield product_from_rest(item)
            if page >= int(response.headers.get("X-WP-TotalPages") or 1) or not items:
                return
            page += 1

    def list_policies(self) -> list[PolicyDoc]:
        items = self._json(self._request("GET", "/shopwright/v1/policies"))
        if not isinstance(items, list):
            raise WooCommerceError("the store returned an unexpected policy list")
        return [
            PolicyDoc(
                kind=str(p["kind"]),
                title=str(p.get("title") or ""),
                body_html=str(p["body_html"]),
                url=p.get("url") or None,
            )
            for p in items
            if isinstance(p, dict) and p.get("kind") and p.get("body_html")
        ]

    def replace_webhooks(self, delivery_url: str, secret: str) -> None:
        """Point the store's product webhooks at ``delivery_url``, signed with ``secret``.

        Hooks left from an earlier connect go first, so a reconnect never leaves two sets.
        """
        hooks = self._json(self._request("GET", "/wc/v3/webhooks", params={"per_page": 100}))
        for hook in hooks if isinstance(hooks, list) else []:
            if isinstance(hook, dict) and hook.get("delivery_url") == delivery_url:
                self._request("DELETE", f"/wc/v3/webhooks/{hook['id']}", params={"force": "true"})
        for topic in WEBHOOK_TOPICS:
            hook_body = {
                "name": f"Shopwright {topic}",
                "topic": topic,
                "delivery_url": delivery_url,
                "secret": secret,
                "status": "active",
            }
            self._request("POST", "/wc/v3/webhooks", json=hook_body, idempotent=False)

    def find_order(self, order_number: str) -> OrderDoc | None:
        number = normalize_order_number(order_number)
        if not _ORDER_NUMBER.fullmatch(number):
            return None
        # The order number is the order id unless a numbering plugin changed it: try the direct
        # read first, then search, and accept only an exact number match either way.
        if number.isdigit():
            response = self._request("GET", f"/wc/v3/orders/{number}")
            if response.status_code != 404:
                order = _matching([self._json(response)], number)
                if order is not None:
                    return order
        params = {"search": number, "per_page": 10}
        found = self._json(self._request("GET", "/wc/v3/orders", params=params))
        return _matching(found if isinstance(found, list) else [], number)


def _matching(items: list[Any], number: str) -> OrderDoc | None:
    for item in items:
        if isinstance(item, dict) and str(item.get("number")).casefold() == number.casefold():
            return order_from_rest(item)
    return None
