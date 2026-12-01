from collections.abc import Callable

import httpx
import pytest

from app.connectors.shopify.client import ShopifyError
from app.connectors.shopify.write import ShopifyWriteClient

ACCEPTED: dict[str, object] = {"data": {"orderCancel": {"userErrors": []}}}


def writer(errors: list[dict[str, str]]) -> ShopifyWriteClient:
    response = {"data": {"orderCancel": {"userErrors": errors}}}
    return ShopifyWriteClient(
        "demo.myshopify.com",
        "shpat_test",
        http=httpx.Client(
            transport=httpx.MockTransport(lambda r: httpx.Response(200, json=response))
        ),
        sleep=lambda _: None,
    )


def scripted_writer(
    *steps: httpx.Response | Exception,
) -> tuple[ShopifyWriteClient, Callable[[], int]]:
    """A write client whose requests get ``steps`` in order; returns it and a call counter."""
    calls: list[httpx.Request] = []
    queue = list(steps)

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        step = queue.pop(0)
        if isinstance(step, Exception):
            raise step
        return step

    client = ShopifyWriteClient(
        "demo.myshopify.com",
        "shpat_test",
        http=httpx.Client(transport=httpx.MockTransport(respond)),
        sleep=lambda _: None,
    )
    return client, lambda: len(calls)


def test_a_cancellation_shopify_accepts_returns_quietly() -> None:
    writer([]).cancel_order("gid://shopify/Order/1")


def test_a_cancellation_shopify_refuses_raises_its_message() -> None:
    with pytest.raises(ShopifyError, match="already cancelled"):
        writer([{"field": "orderId", "message": "already cancelled"}]).cancel_order("gid://1")


def test_a_throttled_cancellation_is_sent_again() -> None:
    client, calls = scripted_writer(
        httpx.Response(429, headers={"Retry-After": "1"}), httpx.Response(200, json=ACCEPTED)
    )

    client.cancel_order("gid://shopify/Order/1")

    assert calls() == 2


def test_a_cancellation_that_never_connected_is_sent_again() -> None:
    client, calls = scripted_writer(
        httpx.ConnectError("refused"), httpx.Response(200, json=ACCEPTED)
    )

    client.cancel_order("gid://shopify/Order/1")

    assert calls() == 2


@pytest.mark.parametrize(
    "failure",
    [
        httpx.Response(502),
        httpx.Response(504),
        httpx.ReadTimeout("no reply"),
        httpx.RemoteProtocolError("connection dropped"),
    ],
    ids=["502", "504", "read-timeout", "dropped"],
)
def test_a_cancellation_that_may_have_run_is_not_sent_twice(
    failure: httpx.Response | Exception,
) -> None:
    # Shopify may have cancelled (and refunded) already; a second call would report
    # "already cancelled" and mark a successful cancellation as failed.
    client, calls = scripted_writer(failure, httpx.Response(200, json=ACCEPTED))

    with pytest.raises(ShopifyError):
        client.cancel_order("gid://shopify/Order/1")

    assert calls() == 1
