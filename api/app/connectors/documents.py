"""What every store connector hands the rest of the app, whatever the platform.

Ingest, the agent's tools, and the approvals flow only see these types, so adding a platform
means writing a client that returns them, not touching the code that uses them.
"""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any


class StoreError(Exception):
    """The store could not be read or written: unreachable, refused, or an odd reply."""


@dataclass(frozen=True)
class ProductDoc:
    external_id: str
    title: str
    description_html: str
    handle: str
    price_min: Decimal | None
    price_max: Decimal | None
    available: bool
    # Storefront link. When missing, Shopify's /products/<handle> is built from the shop.
    url: str | None = None
    # When the store last changed the product. A change older than the stored one is skipped,
    # because webhooks can arrive out of order. None when the store does not say.
    updated_at: datetime | None = None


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


def normalize_order_number(raw: str) -> str:
    return raw.strip().lstrip("#").strip()
