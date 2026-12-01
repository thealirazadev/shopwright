"""Find and erase one shopper's conversations, for Shopify's customer privacy webhooks.

Shopwright keeps no customer table. A shopper is identified in a conversation by the
email they gave to verify an order, so a conversation belongs to a customer when any of
its messages (shopper text or a tool call) contains their email address.
"""

import re
import uuid

from sqlalchemy import Connection, text


def email_pattern(email: str) -> str:
    """A case-insensitive Postgres regex for the whole address, never a substring of another.

    ``a@shop.co`` must not match ``aa@shop.co`` or ``a@shop.com``; a trailing full stop at the
    end of a sentence still matches.
    """
    return r"(?<![a-z0-9._%+-])" + re.escape(email.strip().lower()) + r"(?![a-z0-9-]|\.[a-z0-9])"


def customer_conversations(conn: Connection, tenant_id: uuid.UUID, email: str) -> list[uuid.UUID]:
    """One store's conversations that mention this email.

    RLS already scopes the connection to the store; the explicit tenant filter is defense in
    depth, because a role that bypasses RLS would otherwise match every store's shoppers.
    """
    if not email.strip():
        return []
    rows = conn.execute(
        text(
            "SELECT DISTINCT conversation_id FROM messages "
            "WHERE tenant_id = :t AND content::text ~* :pattern ORDER BY conversation_id"
        ),
        {"t": tenant_id, "pattern": email_pattern(email)},
    ).scalars()
    return list(rows)


def redact_customer(conn: Connection, tenant_id: uuid.UUID, email: str) -> int:
    """Delete the customer's conversations; messages, traces, and proposals cascade."""
    ids = customer_conversations(conn, tenant_id, email)
    if ids:
        conn.execute(
            text("DELETE FROM conversations WHERE tenant_id = :t AND id = ANY(:ids)"),
            {"t": tenant_id, "ids": ids},
        )
    return len(ids)
