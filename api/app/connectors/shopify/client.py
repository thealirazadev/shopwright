"""Read-only Shopify Admin GraphQL client.

Only reads live here. Writes (refunds, cancellations) belong to a separate
client that the agent package is not allowed to import.
"""

import logging
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

logger = logging.getLogger(__name__)

API_VERSION = "2025-10"
RETRYABLE_STATUS = {429, 500, 502, 503, 504}
# Rejected before Shopify ran anything, so even a write can be sent again.
THROTTLED_STATUS = 429
# Failures that happen before the request leaves this process.
_NOT_SENT = (httpx.ConnectError, httpx.ConnectTimeout)

PRODUCTS_QUERY = """
query Products($cursor: String) {
  products(first: 50, after: $cursor) {
    pageInfo { hasNextPage endCursor }
    nodes {
      id title handle descriptionHtml status tracksInventory totalInventory
      priceRangeV2 { minVariantPrice { amount } maxVariantPrice { amount } }
    }
  }
}
"""

POLICIES_QUERY = "query { shop { shopPolicies { type title body url } } }"

ORDER_QUERY = """
query Order($q: String!) {
  orders(first: 1, query: $q) {
    nodes {
      id name email createdAt displayFinancialStatus displayFulfillmentStatus
      totalPriceSet { shopMoney { amount currencyCode } }
      lineItems(first: 50) { nodes { title quantity } }
      fulfillments(first: 10) { trackingInfo { company number url } }
    }
  }
}
"""


class ShopifyError(Exception):
    pass


@dataclass(frozen=True)
class ProductDoc:
    external_id: str
    title: str
    description_html: str
    handle: str
    price_min: Decimal | None
    price_max: Decimal | None
    available: bool

    @classmethod
    def from_graphql(cls, node: dict[str, Any]) -> "ProductDoc":
        prices = node.get("priceRangeV2") or {}
        in_stock = not node.get("tracksInventory") or (node.get("totalInventory") or 0) > 0
        return cls(
            external_id=node["id"],
            title=node["title"],
            description_html=node.get("descriptionHtml") or "",
            handle=node.get("handle") or "",
            price_min=_amount(prices.get("minVariantPrice")),
            price_max=_amount(prices.get("maxVariantPrice")),
            available=node.get("status") == "ACTIVE" and in_stock,
        )

    @classmethod
    def from_webhook(cls, payload: dict[str, Any]) -> "ProductDoc":
        variants = payload.get("variants") or []
        prices = [Decimal(str(v["price"])) for v in variants if v.get("price") is not None]
        in_stock = any(
            v.get("inventory_management") is None or (v.get("inventory_quantity") or 0) > 0
            for v in variants
        )
        return cls(
            external_id=payload["admin_graphql_api_id"],
            title=payload["title"],
            description_html=payload.get("body_html") or "",
            handle=payload.get("handle") or "",
            price_min=min(prices) if prices else None,
            price_max=max(prices) if prices else None,
            available=payload.get("status") == "active" and in_stock,
        )


@dataclass(frozen=True)
class PolicyDoc:
    kind: str
    title: str
    body_html: str
    url: str | None


@dataclass(frozen=True)
class OrderDoc:
    external_id: str
    number: str
    email: str
    created_at: str
    financial_status: str
    fulfillment_status: str
    total: str
    currency: str
    items: list[dict[str, Any]]
    tracking: list[dict[str, Any]]

    @classmethod
    def from_graphql(cls, node: dict[str, Any]) -> "OrderDoc":
        money = node["totalPriceSet"]["shopMoney"]
        return cls(
            external_id=node["id"],
            number=normalize_order_number(node["name"]),
            email=node.get("email") or "",
            created_at=node["createdAt"],
            financial_status=node.get("displayFinancialStatus") or "",
            fulfillment_status=node.get("displayFulfillmentStatus") or "",
            total=str(money["amount"]),
            currency=money["currencyCode"],
            items=[
                {"title": i["title"], "quantity": i["quantity"]} for i in node["lineItems"]["nodes"]
            ],
            tracking=[
                t for f in node.get("fulfillments") or [] for t in f.get("trackingInfo") or []
            ],
        )


def normalize_order_number(raw: str) -> str:
    return raw.strip().lstrip("#").strip()


def _retry_after_seconds(value: str | None) -> float | None:
    """Seconds to wait from a Retry-After header: delta-seconds or an HTTP date.

    Returns None when the header is missing or unreadable, so the caller falls back to its
    own backoff instead of failing the request over a header.
    """
    if not value:
        return None
    value = value.strip()
    try:
        seconds = float(value)
    except ValueError:
        try:
            when = parsedate_to_datetime(value)
        except (TypeError, ValueError):
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        seconds = (when - datetime.now(UTC)).total_seconds()
    if seconds != seconds:  # NaN
        return None
    return max(seconds, 0.0)


def _amount(money: dict[str, Any] | None) -> Decimal | None:
    if not money or money.get("amount") is None:
        return None
    return Decimal(str(money["amount"]))


class ShopifyReadClient:
    """Admin GraphQL access for one shop.

    ``timeout`` bounds each HTTP attempt, ``max_retries`` the attempts after the first, and
    ``max_delay`` any single wait between attempts, including a server-sent Retry-After, so a
    caller that has a shopper waiting can keep the worst case short.
    """

    def __init__(
        self,
        shop: str,
        access_token: str,
        *,
        http: httpx.Client | None = None,
        timeout: float = 20.0,
        max_retries: int = 4,
        max_delay: float = 30.0,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._url = f"https://{shop}/admin/api/{API_VERSION}/graphql.json"
        self._headers = {"X-Shopify-Access-Token": access_token}
        self._owns_http = http is None
        self._http = http or httpx.Client(timeout=timeout)
        self._max_retries = max_retries
        self._max_delay = max_delay
        self._sleep = sleep

    def close(self) -> None:
        """Release the connection pool, unless the caller passed in its own client."""
        if self._owns_http:
            self._http.close()

    def _wait(self, attempt: int, retry_after: str | None = None) -> None:
        delay = _retry_after_seconds(retry_after)
        if delay is None:
            delay = 0.5 * 2**attempt
        self._sleep(min(delay, self._max_delay))

    def _query(
        self, query: str, variables: dict[str, Any] | None = None, *, idempotent: bool = True
    ) -> dict[str, Any]:
        """Run one GraphQL request, retrying throttling, 5xx, and network errors with backoff.

        Pass ``idempotent=False`` for mutations: they are then retried only when Shopify
        certainly did not run them (throttled, or the connection never opened), because a
        timeout or a 5xx after the request was sent may hide a write that went through.
        """
        for attempt in range(self._max_retries + 1):
            last = attempt == self._max_retries
            try:
                response = self._http.post(
                    self._url,
                    headers=self._headers,
                    json={"query": query, "variables": variables or {}},
                )
            except httpx.TransportError as exc:
                logger.warning("shopify.transport_error", extra={"attempt": attempt})
                if last or not (idempotent or isinstance(exc, _NOT_SENT)):
                    raise ShopifyError("Shopify is unreachable") from exc
                self._wait(attempt)
                continue

            status = response.status_code
            retryable = status == THROTTLED_STATUS or (idempotent and status in RETRYABLE_STATUS)
            if retryable and not last:
                self._wait(attempt, response.headers.get("Retry-After"))
                continue
            if status != 200:
                raise ShopifyError(f"Shopify returned HTTP {status}")

            try:
                body = response.json()
            except ValueError as exc:
                raise ShopifyError("Shopify returned a response that is not JSON") from exc
            if not isinstance(body, dict):
                raise ShopifyError("Shopify returned an unexpected response")
            errors = body.get("errors") or []
            throttled = any((e.get("extensions") or {}).get("code") == "THROTTLED" for e in errors)
            if throttled and not last:
                self._wait(attempt)
                continue
            if throttled:
                break
            if errors:
                raise ShopifyError(f"Shopify GraphQL error: {errors[0].get('message')}")
            data = body.get("data")
            if not isinstance(data, dict):
                raise ShopifyError("Shopify returned no data")
            return data
        raise ShopifyError("Shopify kept throttling the request")

    def iter_products(self) -> Iterator[ProductDoc]:
        cursor: str | None = None
        while True:
            page = self._query(PRODUCTS_QUERY, {"cursor": cursor})["products"]
            for node in page["nodes"]:
                yield ProductDoc.from_graphql(node)
            if not page["pageInfo"]["hasNextPage"]:
                return
            cursor = page["pageInfo"]["endCursor"]

    def list_policies(self) -> list[PolicyDoc]:
        policies = self._query(POLICIES_QUERY)["shop"]["shopPolicies"]
        return [
            PolicyDoc(
                kind=p["type"], title=p["title"], body_html=p.get("body") or "", url=p.get("url")
            )
            for p in policies
            if p.get("body")
        ]

    def find_order(self, order_number: str) -> OrderDoc | None:
        number = normalize_order_number(order_number)
        if not number.isalnum():
            return None
        nodes = self._query(ORDER_QUERY, {"q": f"name:#{number}"})["orders"]["nodes"]
        if not nodes:
            return None
        order = OrderDoc.from_graphql(nodes[0])
        # Search is not an exact lookup; never hand back a different order than was asked for.
        return order if order.number.casefold() == number.casefold() else None
