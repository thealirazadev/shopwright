import json
from collections.abc import Callable

import httpx
import pytest

from app.connectors.woocommerce.client import WooCommerceError
from app.connectors.woocommerce.write import WooCommerceWriteClient

Handler = Callable[[httpx.Request], httpx.Response]


def client_with(handler: Handler, waits: list[float] | None = None) -> WooCommerceWriteClient:
    return WooCommerceWriteClient(
        "https://shop.example.com/store",
        "ck_test",
        "cs_test",
        http=httpx.Client(transport=httpx.MockTransport(handler)),
        sleep=(waits.append if waits is not None else lambda _: None),
    )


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


def order_store(order: dict[str, object], puts: list[dict[str, object]]) -> Handler:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/store/wp-json/wc/v3/orders/31"
        if request.method == "PUT":
            puts.append(json.loads(request.content))
            return httpx.Response(200, json={**order, "status": "cancelled"})
        return httpx.Response(200, json=order)

    return handler


def test_an_unpaid_order_is_cancelled() -> None:
    puts: list[dict[str, object]] = []
    order = {"id": 31, "status": "on-hold", "date_paid_gmt": None}

    client_with(order_store(order, puts)).cancel_order("31")

    assert puts == [{"status": "cancelled"}]


@pytest.mark.parametrize(
    "order",
    [
        {"id": 31, "status": "processing", "date_paid_gmt": "2026-11-02T10:01:00"},
        {"id": 31, "status": "pending", "date_paid_gmt": "2026-11-02T10:01:00"},
        {"id": 31, "status": "completed", "date_paid_gmt": None},
    ],
    ids=["paid", "paid-but-pending", "completed"],
)
def test_an_order_that_would_need_a_refund_is_left_to_the_merchant(
    order: dict[str, object],
) -> None:
    puts: list[dict[str, object]] = []

    with pytest.raises(WooCommerceError, match="refund it in WooCommerce"):
        client_with(order_store(order, puts)).cancel_order("31")
    assert puts == []
