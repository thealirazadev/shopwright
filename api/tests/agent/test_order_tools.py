import json
import threading
import uuid
from collections.abc import Iterator
from dataclasses import replace

import pytest
from sqlalchemy import Engine, text

from app.agent.tools import (
    MAX_VERIFY_ATTEMPTS,
    ToolContext,
    ToolInputError,
    lock_proposals,
    run_tool,
)
from app.connectors.documents import OrderDoc
from app.db import tenant_connection
from app.rag.embedder import HashingEmbedder

pytestmark = pytest.mark.usefixtures("clean_catalog")

ORDER = OrderDoc(
    external_id="gid://shopify/Order/9",
    number="1042",
    email="sam@example.com",
    created_at="2026-11-01T10:00:00Z",
    financial_status="PAID",
    fulfillment_status="FULFILLED",
    total="45.00",
    currency="USD",
    items=[{"title": "Leather Wallet", "quantity": 1}],
    tracking=[{"company": "UPS", "number": "1Z999", "url": None}],
)


class FakeOrders:
    def find_order(self, order_number: str) -> OrderDoc | None:
        return ORDER if order_number == "1042" else None


@pytest.fixture
def ctx(app_engine: Engine, tenants: tuple[uuid.UUID, uuid.UUID]) -> Iterator[ToolContext]:
    tenant = tenants[0]
    with tenant_connection(app_engine, tenant) as conn:
        conversation = conn.execute(
            text("INSERT INTO conversations (tenant_id) VALUES (:t) RETURNING id"), {"t": tenant}
        ).scalar_one()
        yield ToolContext(
            conn,
            HashingEmbedder(),
            orders=FakeOrders(),
            conversation_id=conversation,
            tenant_id=tenant,
        )


def call(ctx: ToolContext, name: str, **args: str) -> dict[str, object]:
    result: dict[str, object] = json.loads(run_tool(ctx, name, args))
    return result


def test_wrong_email_and_unknown_order_look_the_same(ctx: ToolContext) -> None:
    wrong_email = call(ctx, "verify_customer", order_number="#1042", email="eve@example.com")
    no_order = call(ctx, "verify_customer", order_number="9999", email="sam@example.com")

    assert (
        wrong_email
        == no_order
        == {
            "verified": False,
            "message": "Those details did not match an order.",
        }
    )
    assert ctx.verified_orders == set()


def test_an_order_without_an_email_never_verifies(ctx: ToolContext) -> None:
    no_email = replace(ORDER, number="2001", email="")

    class NoEmailOrders:
        def find_order(self, order_number: str) -> OrderDoc | None:
            return no_email if order_number == "2001" else None

    ctx.orders = NoEmailOrders()

    assert not call(ctx, "verify_customer", order_number="2001", email="")["verified"]
    assert not call(ctx, "verify_customer", order_number="2001", email="  ")["verified"]
    assert ctx.verified_orders == set()


def test_order_data_requires_verification_in_this_conversation(ctx: ToolContext) -> None:
    with pytest.raises(ToolInputError, match="not verified"):
        run_tool(ctx, "get_order", {"order_number": "1042"})

    assert call(ctx, "verify_customer", order_number="#1042", email=" Sam@Example.com ")["verified"]
    order = call(ctx, "get_order", order_number="1042")

    assert order["fulfillment_status"] == "FULFILLED"
    assert "email" not in order


def test_verification_attempts_are_capped(ctx: ToolContext) -> None:
    for _ in range(MAX_VERIFY_ATTEMPTS):
        call(ctx, "verify_customer", order_number="1042", email="guess@example.com")

    with pytest.raises(ToolInputError, match="too many"):
        run_tool(ctx, "verify_customer", {"order_number": "1042", "email": "sam@example.com"})


def test_proposals_need_a_verified_order_and_only_record_a_request(
    ctx: ToolContext, admin_engine: Engine
) -> None:
    args = {"kind": "refund", "order_number": "1042", "reason": "arrived damaged"}
    with pytest.raises(ToolInputError, match="not verified"):
        run_tool(ctx, "propose_action", args)

    call(ctx, "verify_customer", order_number="1042", email="sam@example.com")
    result = json.loads(run_tool(ctx, "propose_action", args))

    assert result["status"] == "pending_review"
    conn = ctx.conn
    assert conn is not None
    row = conn.execute(text("SELECT kind, order_ref, status FROM action_proposals")).one()
    assert tuple(row) == ("refund", "1042", "pending")


def test_a_repeated_request_for_the_same_order_is_recorded_once(ctx: ToolContext) -> None:
    call(ctx, "verify_customer", order_number="1042", email="sam@example.com")
    refund = {"kind": "refund", "order_number": "1042", "reason": "arrived damaged"}

    first = call(ctx, "propose_action", **refund)
    again = call(ctx, "propose_action", **{**refund, "reason": "still waiting"})
    cancel = call(ctx, "propose_action", **{**refund, "kind": "cancel"})

    assert first["status"] == again["status"] == cancel["status"] == "pending_review"
    assert "already waiting" in str(again["message"])
    conn = ctx.conn
    assert conn is not None
    rows = conn.execute(text("SELECT kind, reason FROM action_proposals ORDER BY kind")).all()
    assert [tuple(r) for r in rows] == [
        ("cancel", "arrived damaged"),
        ("refund", "arrived damaged"),
    ]


def test_two_conversations_asking_at_once_record_one_request(
    app_engine: Engine, tenants: tuple[uuid.UUID, uuid.UUID]
) -> None:
    tenant = tenants[0]
    refund = {"kind": "refund", "order_number": "1042", "reason": "arrived damaged"}
    with tenant_connection(app_engine, tenant) as conn:
        conversation = conn.execute(
            text("INSERT INTO conversations (tenant_id) VALUES (:t) RETURNING id"), {"t": tenant}
        ).scalar_one()
    ctx = ToolContext(
        None,
        HashingEmbedder(),
        connect=lambda: tenant_connection(app_engine, tenant),
        orders=FakeOrders(),
        conversation_id=conversation,
        tenant_id=tenant,
        verified_orders={"1042"},
    )
    result: dict[str, str] = {}

    # Another conversation is mid-way through recording the same request, not yet committed.
    with tenant_connection(app_engine, tenant) as other:
        lock_proposals(other, tenant, "refund", "1042")
        other.execute(
            text(
                "INSERT INTO action_proposals (tenant_id, conversation_id, kind, order_ref, "
                "reason, policy_sources) VALUES (:t, :c, 'refund', '1042', 'first', '[]')"
            ),
            {"t": tenant, "c": conversation},
        )
        worker = threading.Thread(
            target=lambda: result.update(json.loads(run_tool(ctx, "propose_action", refund)))
        )
        worker.start()
        worker.join(timeout=1)
        assert worker.is_alive(), "the second request must wait for the first to commit"
    worker.join(timeout=10)

    assert "already waiting" in result["message"]
    with tenant_connection(app_engine, tenant) as conn:
        reasons = conn.execute(text("SELECT reason FROM action_proposals")).scalars().all()
    assert reasons == ["first"]
