"""WooCommerce write calls. Imported by the connect flow and app.actions, never by the agent.

tests/agent/test_boundaries.py fails if anything under app/agent or app/chat imports this
module, so the agent cannot change a store even if prompted to.
"""

from app.connectors.woocommerce.client import WooCommerceClient, WooCommerceError

WEBHOOK_TOPICS = ("product.created", "product.updated", "product.deleted")
# Statuses WooCommerce allows a cancel from without taking money back.
_UNPAID = {"pending", "on-hold", "checkout-draft"}


class WooCommerceWriteClient(WooCommerceClient):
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

    def cancel_order(self, order_id: str) -> None:
        """Cancel an unpaid order; WooCommerce puts its stock back.

        WooCommerce does not refund on cancel, so a paid order is refused: the merchant
        cancels and refunds it in WooCommerce, where the payment gateway is.
        """
        order = self._json(self._request("GET", f"/wc/v3/orders/{order_id}"))
        status = order.get("status") if isinstance(order, dict) else None
        if status not in _UNPAID or order.get("date_paid_gmt"):
            raise WooCommerceError(
                f"the order is {status or 'unknown'}: cancel and refund it in WooCommerce"
            )
        self._request(
            "PUT", f"/wc/v3/orders/{order_id}", json={"status": "cancelled"}, idempotent=False
        )
