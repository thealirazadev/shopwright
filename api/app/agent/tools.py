"""Tools the agent may call.

They read, except handoff (flags the conversation) and propose_action (records a
proposal for a merchant to approve). Nothing here can change an order. The
tenant is fixed by the connection (RLS), never by tool input, and order access
is checked in code against the orders verified in this conversation.
"""

import json
import re
import uuid
from collections.abc import Callable, Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field
from typing import Any, Protocol

from sqlalchemy import Connection, text

from app.connectors.documents import OrderDoc, StoreError, normalize_order_number
from app.rag.embedder import Embedder
from app.rag.retrieval import Hit, embed_query, search


def _schema(properties: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


_QUERY = {"type": "string", "description": "What to look for, in the shopper's words"}

TOOLS: list[dict[str, Any]] = [
    {
        "name": "search_catalog",
        "description": "Search the store's products. Returns matching excerpts with source ids.",
        "input_schema": _schema({"query": _QUERY}),
    },
    {
        "name": "get_product",
        "description": "Current price and stock for one product, by the product_id from a search.",
        "input_schema": _schema({"product_id": {"type": "string"}}),
    },
    {
        "name": "search_policies",
        "description": "Search the store's policies: returns, refunds, shipping, privacy, terms.",
        "input_schema": _schema({"query": _QUERY}),
    },
    {
        "name": "verify_customer",
        "description": "Verify the shopper owns an order. Needs the order number and the email "
        "used on the order. Required before get_order or propose_action.",
        "input_schema": _schema({"order_number": {"type": "string"}, "email": {"type": "string"}}),
    },
    {
        "name": "get_order",
        "description": "Status, items, and tracking for an order verified in this conversation.",
        "input_schema": _schema({"order_number": {"type": "string"}}),
    },
    {
        "name": "propose_action",
        "description": "Ask the store team to refund, return, or cancel a verified order. This "
        "does not do it: a person reviews every request. Cite the policy that applies.",
        "input_schema": _schema(
            {
                "kind": {"type": "string", "enum": ["refund", "return", "cancel"]},
                "order_number": {"type": "string"},
                "reason": {"type": "string"},
                "policy_sources": {"type": "array", "items": {"type": "string"}},
            }
        ),
    },
    {
        "name": "handoff",
        "description": "Hand the conversation to a person. Use when asked, when unsure, or when "
        "the shopper is upset.",
        "input_schema": _schema({"reason": {"type": "string"}}),
    },
]


MAX_VERIFY_ATTEMPTS = 3
_LABEL = re.compile(r"S([1-9][0-9]*)")


@dataclass(frozen=True)
class Source:
    """A passage a tool showed the model, which the model may cite by its label."""

    title: str
    url: str | None
    content: str

    @classmethod
    def from_hit(cls, hit: Hit) -> "Source":
        return cls(title=hit.title, url=hit.url, content=hit.content)

    def same_passage(self, other: "Source") -> bool:
        # The model tells passages apart by what they say, so the same title and text is the
        # same source even if its link changed or an older turn did not record the link.
        return (self.title, self.content) == (other.title, other.content)


def restore_sources(history: Sequence[dict[str, Any]]) -> dict[str, Source]:
    """Rebuild the citation labels handed out in earlier turns of a conversation.

    Earlier search results stay in the transcript the model sees, labels and all, so a new
    turn must keep those labels: numbering again from S1 would give one label two meanings,
    and a citation of an earlier source would be dropped as invented.
    """
    sources: dict[str, Source] = {}
    for message in history:
        content = message.get("content")
        if message.get("role") != "user" or not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict) or block.get("type") != "tool_result":
                continue
            if block.get("is_error") or not isinstance(block.get("content"), str):
                continue
            try:
                payload = json.loads(block["content"])
            except ValueError:
                continue
            results = payload.get("results") if isinstance(payload, dict) else None
            for item in results if isinstance(results, list) else []:
                if not isinstance(item, dict):
                    continue
                label, title, text = item.get("source"), item.get("title"), item.get("content")
                url = item.get("url")
                if not (isinstance(label, str) and _LABEL.fullmatch(label)):
                    continue
                if isinstance(title, str) and isinstance(text, str) and label not in sources:
                    sources[label] = Source(title, url if isinstance(url, str) else None, text)
    return sources


class OrderSource(Protocol):
    def find_order(self, order_number: str) -> OrderDoc | None: ...


class VerifyLimiter(Protocol):
    """Limits verification attempts across conversations, per client (app.chat.verify_limit)."""

    def allow(self) -> bool:
        """Record one attempt; False, recording nothing, if the client is over its limit."""
        ...


@dataclass
class ToolContext:
    """What the tools of one turn can reach.

    Give either ``conn``, a connection already in a transaction that every tool call shares
    (each call then runs in a savepoint), or ``connect``, which opens a short tenant-scoped
    transaction. With ``connect`` nothing is held between or during model calls: each database
    read or write in a tool opens its own transaction and closes it straight away. The chat
    endpoint uses ``connect``, so a slow model reply never keeps a pooled connection busy.
    """

    conn: Connection | None
    embedder: Embedder
    orders: OrderSource | None = None
    verify_limiter: VerifyLimiter | None = None
    conversation_id: uuid.UUID | None = None
    tenant_id: uuid.UUID | None = None
    verified_orders: set[str] = field(default_factory=set)
    verify_attempts: int = 0
    sources: dict[str, Source] = field(default_factory=dict)
    handoff_reason: str | None = None
    proposals: list[uuid.UUID] = field(default_factory=list)
    connect: Callable[[], AbstractContextManager[Connection]] | None = None

    @contextmanager
    def tool_call(self) -> Iterator[None]:
        """The scope of one tool call: a savepoint on a shared connection, else nothing held."""
        if self.connect is None and self.conn is not None:
            with self.conn.begin_nested():
                yield
        else:
            yield

    @contextmanager
    def db(self) -> Iterator[Connection]:
        """A connection for one database read or write inside a tool."""
        if self.connect is not None:
            with self.connect() as conn:
                yield conn
        elif self.conn is not None:
            yield self.conn
        else:
            raise ToolInputError("the store's data is not available here; offer a handoff")

    def _verified(self, order_number: str) -> str:
        number = normalize_order_number(order_number)
        if number not in self.verified_orders:
            raise ToolInputError(
                "this order is not verified in this conversation; ask for the order number and "
                "email, then call verify_customer"
            )
        return number

    def _cite(self, hits: list[Hit]) -> list[dict[str, Any]]:
        items = []
        for hit in hits:
            source = Source.from_hit(hit)
            label = next((k for k, v in self.sources.items() if v.same_passage(source)), None)
            if label is None:
                label = self._next_label()
            self.sources[label] = source
            item: dict[str, Any] = {"source": label, "title": hit.title, "content": hit.content}
            if hit.url:
                item["url"] = hit.url
            if hit.source_type == "product":
                item["product_id"] = str(hit.source_id)
            items.append(item)
        return items

    def _next_label(self) -> str:
        numbers = [int(m.group(1)) for k in self.sources if (m := _LABEL.fullmatch(k))]
        return f"S{max(numbers, default=0) + 1}"


class ToolInputError(Exception):
    pass


def run_tool(ctx: ToolContext, name: str, args: dict[str, Any]) -> str:
    """Execute one tool call and return its result as JSON text for the model."""
    if name in ("search_catalog", "search_policies"):
        query = str(args["query"])
        vector = embed_query(query, ctx.embedder)
        source_type = "product" if name == "search_catalog" else "policy"
        with ctx.db() as conn:
            hits = search(conn, query, vector, source_type=source_type)
        return json.dumps({"results": ctx._cite(hits)})
    if name == "get_product":
        try:
            product_id = uuid.UUID(str(args["product_id"]))
        except ValueError as exc:
            raise ToolInputError("product_id must be an id returned by search_catalog") from exc
        with ctx.db() as conn:
            row = conn.execute(
                text("SELECT title, price_min, price_max, available FROM products WHERE id = :id"),
                {"id": product_id},
            ).first()
        if row is None:
            raise ToolInputError("no such product")
        return json.dumps(
            {
                "title": row.title,
                "price_min": str(row.price_min) if row.price_min is not None else None,
                "price_max": str(row.price_max) if row.price_max is not None else None,
                "in_stock": row.available,
            }
        )
    if name == "verify_customer":
        return _verify_customer(ctx, str(args["order_number"]), str(args["email"]))
    if name == "get_order":
        number = ctx._verified(str(args["order_number"]))
        order = _find(ctx, number)
        if order is None:
            raise ToolInputError("the order could not be loaded; offer a handoff")
        return json.dumps(
            {
                "order_number": order.number,
                "placed_at": order.created_at,
                "payment_status": order.financial_status,
                "fulfillment_status": order.fulfillment_status,
                "total": f"{order.total} {order.currency}",
                "items": order.items,
                "tracking": order.tracking,
            }
        )
    if name == "propose_action":
        return _propose(ctx, args)
    if name == "handoff":
        ctx.handoff_reason = str(args["reason"])
        return json.dumps({"status": "handed_off"})
    raise ToolInputError(f"unknown tool {name}")


def _find(ctx: ToolContext, number: str) -> OrderDoc | None:
    if ctx.orders is None:
        raise ToolInputError("order lookup is not available for this store; offer a handoff")
    try:
        return ctx.orders.find_order(number)
    except StoreError as exc:
        raise ToolInputError(
            "the store could not be reached; try again or offer a handoff"
        ) from exc


def _verify_customer(ctx: ToolContext, order_number: str, email: str) -> str:
    # Per conversation first, then per client across conversations; both answer the same way.
    if ctx.verify_attempts >= MAX_VERIFY_ATTEMPTS or (
        ctx.verify_limiter is not None and not ctx.verify_limiter.allow()
    ):
        raise ToolInputError("too many verification attempts; offer a handoff instead")
    ctx.verify_attempts += 1
    number = normalize_order_number(order_number)
    given = email.strip().lower()
    order = _find(ctx, number) if given else None
    # Same answer for "no such order" and "wrong email", so orders cannot be probed. An order
    # with no email on it (a POS or draft order) never verifies: "" must not match "".
    if order is None or not order.email.strip() or order.email.strip().lower() != given:
        return json.dumps({"verified": False, "message": "Those details did not match an order."})
    ctx.verified_orders.add(number)
    return json.dumps({"verified": True, "order_number": number})


def lock_proposals(conn: Connection, tenant_id: uuid.UUID, kind: str, order_number: str) -> None:
    """Hold the right to add a proposal of ``kind`` for the order until the transaction ends."""
    conn.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": f"proposal:{tenant_id}:{kind}:{order_number}"},
    )


def _propose(ctx: ToolContext, args: dict[str, Any]) -> str:
    number = ctx._verified(str(args["order_number"]))
    kind = str(args["kind"])
    if kind not in ("refund", "return", "cancel"):
        raise ToolInputError("kind must be refund, return, or cancel")
    if ctx.conversation_id is None or ctx.tenant_id is None:
        raise ToolInputError("requests cannot be recorded here; offer a handoff")
    with ctx.db() as conn:
        # One pending request per order and kind: a shopper who asks again, in this or another
        # conversation, must not put the same refund in front of the merchant twice. Two
        # conversations asking at the same moment take turns, so both cannot miss the other.
        lock_proposals(conn, ctx.tenant_id, kind, number)
        pending = conn.execute(
            text(
                "SELECT id FROM action_proposals WHERE tenant_id = :t AND kind = :kind "
                "AND order_ref = :order AND status = 'pending' LIMIT 1"
            ),
            {"t": ctx.tenant_id, "kind": kind, "order": number},
        ).scalar()
        if pending is not None:
            return json.dumps(
                {
                    "status": "pending_review",
                    "message": "This request is already waiting for the store team to review.",
                }
            )
        proposal_id: uuid.UUID = conn.execute(
            text(
                """
                INSERT INTO action_proposals
                    (tenant_id, conversation_id, kind, order_ref, reason, policy_sources)
                VALUES (:t, :c, :kind, :order, :reason, CAST(:sources AS jsonb))
                RETURNING id
                """
            ),
            {
                "t": ctx.tenant_id,
                "c": ctx.conversation_id,
                "kind": kind,
                "order": number,
                "reason": str(args["reason"])[:1000],
                "sources": json.dumps([str(s) for s in args.get("policy_sources") or []]),
            },
        ).scalar_one()
    ctx.proposals.append(proposal_id)
    return json.dumps(
        {
            "status": "pending_review",
            "message": "Recorded. A member of the store team will review this request.",
        }
    )
