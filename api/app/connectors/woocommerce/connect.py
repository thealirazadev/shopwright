"""Connecting a WooCommerce store through WooCommerce's own key request (``/wc-auth/v1``).

The store owner approves a read/write REST key on their own admin screen; WooCommerce then
POSTs the key to our callback. A store is identified by its host plus any path WordPress
lives under (``shop.example.com/store``), which is also its row in ``stores.shop_domain``.
"""

import re
from urllib.parse import quote, urlencode, urlsplit

_HOST = re.compile(r"(?=.{4,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")
_SEGMENT = re.compile(r"[A-Za-z0-9_~-][A-Za-z0-9._~-]{0,99}")
# Names that never belong to a public store: private suffixes, and Shopify's own domain,
# which stays the Shopify connector's.
_NOT_PUBLIC = (".local", ".localhost", ".internal", ".home.arpa", ".myshopify.com")


def valid_store_id(value: str) -> bool:
    host, _, path = value.partition("/")
    if not _HOST.fullmatch(host) or host.endswith(_NOT_PUBLIC):
        return False
    return not path or all(_SEGMENT.fullmatch(part) for part in path.split("/"))


def store_id(url: str) -> str | None:
    """The store id for the store's HTTPS address, or None when it is not a plain public one.

    An address with credentials, a port, a query, or an IP literal is refused, so a connect
    request cannot point the server's own requests somewhere a store would not be.
    """
    try:
        parts = urlsplit(url.strip())
        port = parts.port
    except ValueError:
        return None
    if parts.scheme != "https" or port or "@" in parts.netloc or parts.query or parts.fragment:
        return None
    path = parts.path.strip("/")
    candidate = f"{parts.hostname or ''}/{path}" if path else parts.hostname or ""
    return candidate if valid_store_id(candidate) else None


def webhook_url(app_url: str, store: str) -> str:
    return f"{app_url}/webhooks/woocommerce?store={quote(store, safe='')}"


def authorize_url(store: str, app_url: str, state: str) -> str:
    query = urlencode(
        {
            "app_name": "Shopwright",
            "scope": "read_write",
            "user_id": state,
            "return_url": f"https://{store}/wp-admin/admin.php?page=shopwright",
            "callback_url": f"{app_url}/connect/woocommerce/callback?store={quote(store, safe='')}",
        }
    )
    return f"https://{store}/wc-auth/v1/authorize?{query}"
