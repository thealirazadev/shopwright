"""Merchant decisions on agent proposals. The only path to a write on the store.

Approval is one conditional update (pending -> approved), so two clicks or two
tabs approve once. Cancellations then run through the store's write client; a
WooCommerce store cancels only unpaid orders, since WooCommerce does not refund on
cancel. Refunds and returns are recorded as approved for the merchant to complete in
their store admin: amounts and restocking need a person's judgement in v1.
"""

import logging
import uuid
from typing import Any, Protocol

from sqlalchemy import Connection, text

from app.connectors.documents import StoreError

logger = logging.getLogger(__name__)


class OrderWriter(Protocol):
    def cancel_order(self, order_id: str) -> None: ...

    def find_order_id(self, order_number: str) -> str | None: ...


class ProposalNotPending(Exception):
    pass


def list_proposals(conn: Connection, status: str = "pending") -> list[dict[str, Any]]:
    rows = conn.execute(
        text(
            """
            SELECT id, conversation_id, kind, order_ref, reason, policy_sources, status,
                   decided_by, decided_at, execution_error, created_at
            FROM action_proposals WHERE status = :status ORDER BY created_at
            """
        ),
        {"status": status},
    ).mappings()
    return [dict(row) for row in rows]


def reject(conn: Connection, proposal_id: uuid.UUID, decided_by: str) -> None:
    updated = conn.execute(
        text(
            """
            UPDATE action_proposals
            SET status = 'rejected', decided_by = :by, decided_at = now()
            WHERE id = :id AND status = 'pending'
            """
        ),
        {"id": proposal_id, "by": decided_by},
    ).rowcount
    if not updated:
        raise ProposalNotPending(str(proposal_id))


def approve(
    conn: Connection, proposal_id: uuid.UUID, decided_by: str, writer: OrderWriter
) -> tuple[str, str | None]:
    """Approve once, then execute. Returns the final status and, if it failed, the error."""
    row = conn.execute(
        text(
            """
            UPDATE action_proposals
            SET status = 'approved', decided_by = :by, decided_at = now()
            WHERE id = :id AND status = 'pending'
            RETURNING kind, order_ref
            """
        ),
        {"id": proposal_id, "by": decided_by},
    ).first()
    if row is None:
        raise ProposalNotPending(str(proposal_id))
    if row.kind != "cancel":
        return "approved", None

    try:
        order_id = writer.find_order_id(row.order_ref)
        if order_id is None:
            raise StoreError("order not found")
        writer.cancel_order(order_id)
    except StoreError as exc:
        logger.warning("actions.execute_failed", extra={"proposal_id": str(proposal_id)})
        error = str(exc)[:500]
        conn.execute(
            text(
                "UPDATE action_proposals SET status = 'failed', execution_error = :err "
                "WHERE id = :id"
            ),
            {"id": proposal_id, "err": error},
        )
        return "failed", error
    conn.execute(
        text("UPDATE action_proposals SET status = 'executed' WHERE id = :id"),
        {"id": proposal_id},
    )
    return "executed", None
