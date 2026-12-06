import base64
import json
from collections.abc import Callable
from decimal import Decimal

import httpx
import pytest

from app.connectors.woocommerce.client import WooCommerceClient, WooCommerceError

STORE = "https://shop.example.com/store"
Handler = Callable[[httpx.Request], httpx.Response]


def client_with(handler: Handler, waits: list[float] | None = None) -> WooCommerceClient:
    return WooCommerceClient(
        STORE,
        "ck_test",
        "cs_test",
        http=httpx.Client(transport=httpx.MockTransport(handler)),
        sleep=(waits.append if waits is not None else lambda _: None),
    )


def product(n: int, **fields: object) -> dict[str, object]:
    return {
        "id": n,
        "name": f"Mug {n}",
        "slug": f"mug-{n}",
        "permalink": f"{STORE}/product/mug-{n}/",
        "type": "simple",
        "status": "publish",
        "catalog_visibility": "visible",
        "purchasable": True,
        "stock_status": "instock",
        "price": "12.50",
        "short_description": "<p>Stoneware.</p>",
        "description": "<p>Holds 350 ml.</p>",
        **fields,
    }


def order(n: int, number: str | None = None, **fields: object) -> dict[str, object]:
    return {
        "id": n,
        "number": number or str(n),
        "status": "processing",
        "currency": "EUR",
        "total": "25.00",
        "date_created_gmt": "2026-11-02T10:00:00",
        "date_paid_gmt": "2026-11-02T10:01:00",
        "billing": {"email": "ana@example.com"},
        "line_items": [{"name": "Mug", "quantity": 2}],
        **fields,
    }


def test_products_are_paged_mapped_and_hidden_ones_skipped() -> None:
    pages: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/store/wp-json/wc/v3/products"
        expected = base64.b64encode(b"ck_test:cs_test").decode()
        assert request.headers["Authorization"] == f"Basic {expected}"
        assert request.url.params["status"] == "publish"
        pages.append(request.url.params.get("page"))
        headers = {"X-WP-TotalPages": "2"}
        if request.url.params["page"] == "1":
            return httpx.Response(
                200, json=[product(1), product(2, catalog_visibility="hidden")], headers=headers
            )
        return httpx.Response(
            200, json=[product(3, type="variable", stock_status="outofstock")], headers=headers
        )

    docs = list(client_with(handler).iter_products())

    assert pages == ["1", "2"]
    assert [d.external_id for d in docs] == ["wc:product:1", "wc:product:3"]
    first, variable = docs
    assert first.url == f"{STORE}/product/mug-1/"
    assert (first.price_min, first.price_max, first.available) == (
        Decimal("12.50"),
        Decimal("12.50"),
        True,
    )
    assert "Stoneware." in first.description_html and "350 ml" in first.description_html
    assert (variable.price_max, variable.available) == (None, False)


def test_unpriced_products_have_no_price() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[product(1, price="", purchasable=False)])

    (doc,) = client_with(handler).iter_products()
    assert (doc.price_min, doc.available) == (None, False)


def test_policies_come_from_the_plugin_endpoint() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/store/wp-json/shopwright/v1/policies"
        return httpx.Response(
            200,
            json=[
                {"kind": "refund", "title": "Refunds", "body_html": "<p>30 days</p>", "url": "u"},
                {"kind": "terms", "title": "Terms", "body_html": ""},
                "junk",
            ],
        )

    (policy,) = client_with(handler).list_policies()
    assert (policy.kind, policy.title, policy.url) == ("refund", "Refunds", "u")


def test_a_store_without_the_plugin_fails_instead_of_wiping_policies() -> None:
    with pytest.raises(WooCommerceError, match="has no"):
        client_with(lambda r: httpx.Response(404, json={})).list_policies()


def test_order_by_id_is_mapped() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/store/wp-json/wc/v3/orders/1042"
        return httpx.Response(200, json=order(1042))

    found = client_with(handler).find_order("#1042")

    assert found is not None
    assert (found.number, found.email, found.created_at) == (
        "1042",
        "ana@example.com",
        "2026-11-02T10:00:00Z",
    )
    assert (found.financial_status, found.fulfillment_status) == ("paid", "processing")
    assert (found.total, found.currency, found.items) == (
        "25.00",
        "EUR",
        [{"title": "Mug", "quantity": 2}],
    )


def test_custom_order_numbers_are_found_by_exact_search() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/orders/7"):
            return httpx.Response(200, json=order(7, "WC-9"))
        assert request.url.params["search"] in ("7", "WC-77")
        return httpx.Response(200, json=[order(70, "WC-770"), order(12, "7", date_paid_gmt=None)])

    by_number = client_with(handler).find_order("7")
    assert by_number is not None and by_number.external_id == "12"
    assert by_number.financial_status == "unpaid"
    assert client_with(handler).find_order("WC-77") is None


def test_missing_and_malformed_order_numbers() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return (
            httpx.Response(404, json={})
            if "/orders/" in request.url.path
            else httpx.Response(200, json=[])
        )

    client = client_with(handler)
    assert client.find_order("55") is None
    assert client.find_order("1 OR 1=1") is None
    assert calls == ["/store/wp-json/wc/v3/orders/55", "/store/wp-json/wc/v3/orders"]


def test_refunded_orders_say_so() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=order(5, status="refunded"))

    found = client_with(handler).find_order("5")
    assert found is not None and found.financial_status == "refunded"


def test_throttling_and_outages_are_retried_with_backoff() -> None:
    responses = iter(
        [
            httpx.Response(429, headers={"Retry-After": "3"}),
            httpx.Response(503),
            httpx.Response(200, json=[]),
        ]
    )
    waits: list[float] = []

    assert list(client_with(lambda r: next(responses), waits).iter_products()) == []
    assert waits == [3.0, 1.0]


@pytest.mark.parametrize(
    ("response", "message"),
    [
        (httpx.Response(401, json={}), "refused the API key"),
        (httpx.Response(400, json={}), "HTTP 400"),
        (httpx.Response(200, text="<html>"), "not JSON"),
        (httpx.Response(200, json={"code": "x"}), "unexpected product list"),
        (httpx.Response(502), "HTTP 502"),
    ],
)
def test_failures_raise_store_errors(response: httpx.Response, message: str) -> None:
    with pytest.raises(WooCommerceError, match=message):
        list(client_with(lambda r: response).iter_products())


def test_an_unreachable_store_raises_after_retries() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    waits: list[float] = []
    with pytest.raises(WooCommerceError, match="unreachable"):
        client_with(handler, waits).list_policies()
    assert len(waits) == 4


HOOKS_URL = "https://app.example.com/webhooks/woocommerce?store=shop.example.com/store"


def test_replace_webhooks_drops_earlier_hooks_and_adds_one_per_topic() -> None:
    calls: list[tuple[str, str]] = []
    created: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        if request.method == "GET":
            return httpx.Response(
                200,
                json=[
                    {"id": 7, "delivery_url": HOOKS_URL},
                    {"id": 8, "delivery_url": "https://other.example.com/hook"},
                ],
            )
        if request.method == "DELETE":
            assert request.url.params["force"] == "true"
            return httpx.Response(200, json={"id": 7})
        created.append(json.loads(request.content))
        return httpx.Response(201, json={"id": 9})

    client_with(handler).replace_webhooks(HOOKS_URL, "s3cret")

    assert ("DELETE", "/store/wp-json/wc/v3/webhooks/7") in calls
    assert ("DELETE", "/store/wp-json/wc/v3/webhooks/8") not in calls
    assert [hook["topic"] for hook in created] == [
        "product.created",
        "product.updated",
        "product.deleted",
    ]
    assert all(h["delivery_url"] == HOOKS_URL and h["secret"] == "s3cret" for h in created)


@pytest.mark.parametrize(
    "failure",
    [
        lambda request: httpx.Response(503),
        lambda request: (_ for _ in ()).throw(httpx.ReadTimeout("slow", request=request)),
    ],
    ids=["503", "read-timeout"],
)
def test_webhook_creation_is_not_retried_once_it_may_have_run(failure: Handler) -> None:
    posts: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json=[])
        posts.append(1)
        return failure(request)

    with pytest.raises(WooCommerceError):
        client_with(handler).replace_webhooks(HOOKS_URL, "s3cret")
    assert posts == [1]


def test_webhook_creation_is_retried_when_throttled() -> None:
    replies = iter([httpx.Response(429, headers={"Retry-After": "2"})])
    waits: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json=[])
        return next(replies, httpx.Response(201, json={}))

    client_with(handler, waits).replace_webhooks(HOOKS_URL, "s3cret")
    assert waits == [2.0]
