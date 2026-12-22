"""Chat API: one POST per shopper message. Returns the agent's reply with citations."""

import json
import logging
import uuid
from decimal import Decimal
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import Connection, Engine, text

from app.agent.loop import HANDOFF_MESSAGE, TurnResult, run_turn
from app.agent.model import Model, ModelError, get_model
from app.agent.tools import OrderSource, ToolContext, restore_sources
from app.chat import tokens
from app.chat.verify_limit import PostgresVerifyLimiter, client_key
from app.config import get_settings
from app.connectors.documents import OrderDoc
from app.connectors.shopify.oauth import valid_shop_domain
from app.connectors.stores import StoreClient, is_installed, load_access, read_client
from app.connectors.woocommerce.connect import valid_store_id
from app.crypto import get_cipher
from app.db import get_engine, tenant_connection
from app.rag.embedder import Embedder, get_embedder

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1", tags=["chat"])

# A busy conversation's 409 asks the client to wait at most this long: most turns end within
# seconds, well before their lease would expire.
BUSY_RETRY_AFTER_SECONDS = 5


class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=2000)
    conversation_id: uuid.UUID | None = None


class ChatResponse(BaseModel):
    conversation_id: uuid.UUID
    reply: str
    citations: list[dict[str, Any]]
    handoff: bool


def tenant_from_token(authorization: Annotated[str, Header()] = "") -> uuid.UUID:
    token = authorization.removeprefix("Bearer ").strip()
    try:
        tenant_id = tokens.verify(token, get_settings().widget_token_secret)
    except tokens.TokenError as exc:
        raise HTTPException(status_code=401, detail="invalid widget token") from exc
    # A token issued before the store uninstalled stays valid until it expires; the store's
    # assistant must not keep answering from its catalog, or fail once shop/redact erased it.
    if not is_installed(get_engine(), tenant_id):
        raise HTTPException(status_code=401, detail="invalid widget token")
    return tenant_id


def model_dependency() -> Model:
    try:
        return get_model()
    except ModelError as exc:
        raise HTTPException(status_code=503, detail="assistant is not configured") from exc


# A shopper is waiting on order lookups, so they get a tighter budget than background sync:
# at most two attempts of 8 seconds with a 2 second pause, instead of minutes of retries.
ORDER_LOOKUP_TIMEOUT_SECONDS = 8.0
ORDER_LOOKUP_RETRIES = 1
ORDER_LOOKUP_MAX_DELAY_SECONDS = 2.0


class StoreOrders:
    """Read-only order lookup for one store, built lazily from its encrypted credentials."""

    def __init__(self, tenant_id: uuid.UUID) -> None:
        self._tenant_id = tenant_id
        self._client: StoreClient | None = None

    def find_order(self, order_number: str) -> OrderDoc | None:
        if self._client is None:
            with get_engine().connect() as conn:
                access = load_access(conn, get_cipher(), tenant_id=self._tenant_id)
            if access is None:
                return None
            self._client = read_client(
                access,
                timeout=ORDER_LOOKUP_TIMEOUT_SECONDS,
                max_retries=ORDER_LOOKUP_RETRIES,
                max_delay=ORDER_LOOKUP_MAX_DELAY_SECONDS,
            )
        return self._client.find_order(order_number)

    def close(self) -> None:
        if self._client is not None:
            self._client.close()


def order_source_factory() -> Any:
    return StoreOrders


def busy_error(retry_after: int) -> HTTPException:
    """409 for a message sent while the conversation's previous turn is still running."""
    return HTTPException(
        status_code=409,
        detail={
            "code": "conversation_busy",
            "message": "The assistant is still answering the previous message in this "
            "conversation. Send this message again once that reply arrives.",
        },
        headers={"Retry-After": str(retry_after)},
    )


def _start_turn(
    conn: Connection,
    tenant_id: uuid.UUID,
    conversation_id: uuid.UUID | None,
    lease: uuid.UUID,
    lease_seconds: int,
) -> tuple[uuid.UUID, str, list[dict[str, Any]], set[str], int]:
    """Take the conversation's turn lease and load what the turn needs.

    Runs in a short transaction of its own; the row lock it takes ends with it. A conversation
    handed to a person takes no lease, because the model will not run.
    """
    lease_params = {"lease": lease, "secs": lease_seconds}
    if conversation_id is None:
        new_id: uuid.UUID = conn.execute(
            text(
                "INSERT INTO conversations (tenant_id, turn_lease_id, turn_lease_until) "
                "VALUES (:t, :lease, now() + make_interval(secs => :secs)) RETURNING id"
            ),
            {"t": tenant_id, **lease_params},
        ).scalar_one()
        return new_id, "open", [], set(), 0
    row = conn.execute(
        # RLS already scopes this to the token's store; the explicit filter is defense in depth.
        text(
            "SELECT status, verified_orders, verify_attempts, "
            "turn_lease_id IS NOT NULL AND turn_lease_until > now() AS busy, "
            "ceil(extract(epoch FROM turn_lease_until - now()))::int AS remaining "
            "FROM conversations WHERE id = :id AND tenant_id = :t FOR UPDATE"
        ),
        {"id": conversation_id, "t": tenant_id},
    ).first()
    if row is None:  # unknown, or another store's conversation (RLS hides it)
        raise HTTPException(status_code=404, detail="conversation not found")
    if row.status == "open":
        if row.busy:
            raise busy_error(max(1, min(row.remaining, BUSY_RETRY_AFTER_SECONDS)))
        conn.execute(
            text(
                "UPDATE conversations SET turn_lease_id = :lease, "
                "turn_lease_until = now() + make_interval(secs => :secs) WHERE id = :id"
            ),
            {"id": conversation_id, **lease_params},
        )
    history = [
        {"role": row.role, "content": row.content}
        for row in conn.execute(
            text("SELECT role, content FROM messages WHERE conversation_id = :id ORDER BY id"),
            {"id": conversation_id},
        )
    ]
    return conversation_id, str(row.status), history, set(row.verified_orders), row.verify_attempts


def _store_for_person(
    conn: Connection, tenant_id: uuid.UUID, conversation_id: uuid.UUID, message: str
) -> None:
    """Keep a message sent after the handoff, and move the conversation up the merchant's queue."""
    conn.execute(
        text(
            "INSERT INTO messages (tenant_id, conversation_id, role, content) "
            "VALUES (:t, :c, 'user', CAST(:content AS jsonb))"
        ),
        {"t": tenant_id, "c": conversation_id, "content": json.dumps(message)},
    )
    conn.execute(
        text("UPDATE conversations SET updated_at = now() WHERE id = :id"),
        {"id": conversation_id},
    )


def _release_lease(
    engine: Engine, tenant_id: uuid.UUID, conversation_id: uuid.UUID, lease: uuid.UUID
) -> None:
    """Give the lease back after a turn failed, so the next message need not wait for expiry."""
    try:
        with tenant_connection(engine, tenant_id) as conn:
            conn.execute(
                text(
                    "UPDATE conversations SET turn_lease_id = NULL, turn_lease_until = NULL "
                    "WHERE id = :id AND turn_lease_id = :lease"
                ),
                {"id": conversation_id, "lease": lease},
            )
    except Exception:
        # The lease still expires on its own; the turn's own error is the one to report.
        logger.exception(
            "chat.lease_release_failed", extra={"conversation_id": str(conversation_id)}
        )


def _save_turn(
    conn: Connection,
    tenant_id: uuid.UUID,
    conversation_id: uuid.UUID,
    turn: int,
    new_messages: list[dict[str, Any]],
    result: TurnResult,
    ctx: ToolContext,
    reason: str = "agent handoff",
) -> None:
    for message in new_messages:
        conn.execute(
            text(
                "INSERT INTO messages (tenant_id, conversation_id, role, content) "
                "VALUES (:t, :c, :role, CAST(:content AS jsonb))"
            ),
            {
                "t": tenant_id,
                "c": conversation_id,
                "role": message["role"],
                "content": json.dumps(message["content"]),
            },
        )
    for event in result.trace:
        conn.execute(
            text(
                """
                INSERT INTO traces (tenant_id, conversation_id, turn, kind, name, detail,
                                    latency_ms, input_tokens, output_tokens)
                VALUES (:t, :c, :turn, :kind, :name, CAST(:detail AS jsonb),
                        :latency, :tin, :tout)
                """
            ),
            {
                "t": tenant_id,
                "c": conversation_id,
                "turn": turn,
                "kind": event.kind,
                "name": event.name,
                "detail": json.dumps(event.detail),
                "latency": event.latency_ms,
                "tin": event.input_tokens,
                "tout": event.output_tokens,
            },
        )
    conn.execute(
        text(
            "UPDATE conversations SET status = :status, handoff_reason = :reason, "
            "verified_orders = :verified, verify_attempts = :attempts, updated_at = now(), "
            "turn_lease_id = NULL, turn_lease_until = NULL WHERE id = :id"
        ),
        {
            "verified": sorted(ctx.verified_orders),
            "attempts": ctx.verify_attempts,
            "status": "handoff" if result.handoff else "open",
            "reason": None if not result.handoff else reason,
            "id": conversation_id,
        },
    )


# Tokens a store has used this calendar month (UTC). Runs on every chat message while the
# monthly cap is on; the traces_tenant_created index (migration 0008) answers it on its own.
MONTH_TOKENS_SQL = text(
    "SELECT coalesce(sum(input_tokens), 0), coalesce(sum(output_tokens), 0) "
    "FROM traces WHERE tenant_id = :t "
    "AND created_at >= date_trunc('month', now() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC'"
)


def _over_limit(conn: Connection, tenant_id: uuid.UUID, conversation_id: uuid.UUID) -> str | None:
    """Name the spend limit this message would exceed, if any (architecture.md, agent loop)."""
    settings = get_settings()
    if settings.conversation_token_budget:
        used = conn.execute(
            text(
                "SELECT coalesce(sum(input_tokens + output_tokens), 0) FROM traces "
                "WHERE conversation_id = :c"
            ),
            {"c": conversation_id},
        ).scalar_one()
        if used >= settings.conversation_token_budget:
            return "conversation token budget reached"
    if settings.tenant_monthly_cost_cap_usd:
        tokens_in, tokens_out = conn.execute(MONTH_TOKENS_SQL, {"t": tenant_id}).one()
        spent = (
            tokens_in * settings.agent_input_usd_per_mtok
            + tokens_out * settings.agent_output_usd_per_mtok
        ) / Decimal(1_000_000)
        if spent >= settings.tenant_monthly_cost_cap_usd:
            return "monthly cost cap reached"
    return None


def _verify_limiter(request: Request, tenant_id: uuid.UUID) -> PostgresVerifyLimiter:
    """The per-client limit on verify_customer for this request.

    The client is request.client: the TCP peer, or behind a proxy the address uvicorn's
    --proxy-headers took from X-Forwarded-For, which it does only for proxies listed in
    FORWARDED_ALLOW_IPS. The header is never read here, so a client cannot choose its own
    address and reset the limit by sending a new one.
    """
    settings = get_settings()
    address = request.client.host if request.client else "unknown"
    return PostgresVerifyLimiter(
        get_engine(),
        tenant_id,
        client_key(address, settings.widget_token_secret),
        settings.verify_attempts_per_ip,
        settings.verify_ip_window_seconds,
    )


class SessionRequest(BaseModel):
    shop: str = Field(max_length=255)


class SessionResponse(BaseModel):
    token: str
    expires_in: int


@router.post("/widget/session", response_model=SessionResponse)
def widget_session(body: SessionRequest) -> SessionResponse:
    """Exchange an installed store's id for a short-lived widget token.

    The id is the myshopify domain, or for WooCommerce the host and path it was connected with.

    Public by design: the widget runs on the storefront, so anyone can chat with a store's
    assistant. The token only binds the session to that one store; it grants no merchant access.
    """
    if not (valid_shop_domain(body.shop) or valid_store_id(body.shop)):
        raise HTTPException(status_code=404, detail="unknown store")
    with get_engine().connect() as conn:
        tenant_id = conn.execute(
            text(
                "SELECT tenant_id FROM stores WHERE shop_domain = :shop AND uninstalled_at IS NULL"
            ),
            {"shop": body.shop},
        ).scalar()
    if tenant_id is None:
        raise HTTPException(status_code=404, detail="unknown store")
    secret = get_settings().widget_token_secret
    if not secret:
        raise HTTPException(status_code=503, detail="chat is not configured")
    token = tokens.issue(tenant_id, secret)
    return SessionResponse(token=token, expires_in=tokens.DEFAULT_TTL_SECONDS)


@router.post(
    "/chat",
    response_model=ChatResponse,
    responses={
        409: {
            "description": "`detail.code` is `conversation_busy` when another message in this "
            "conversation is still being answered (retry after `Retry-After` seconds), or "
            "`turn_superseded` when this message ran past its lease and a newer message "
            "replaced it. Neither message is stored."
        }
    },
)
def chat(
    body: ChatRequest,
    request: Request,
    tenant_id: Annotated[uuid.UUID, Depends(tenant_from_token)],
    model: Annotated[Model, Depends(model_dependency)],
    embedder: Annotated[Embedder, Depends(get_embedder)],
    make_orders: Annotated[Any, Depends(order_source_factory)],
) -> ChatResponse:
    """One shopper message. No transaction or lock is held while the model runs.

    The turn takes the conversation's lease in a short transaction, runs the agent loop with no
    connection held (each tool opens its own short transaction), and saves in a second short
    transaction only if the lease is still its own. Another message to the same conversation
    while the lease is live gets 409 ``conversation_busy``.
    """
    engine = get_engine()
    lease = uuid.uuid4()
    with tenant_connection(engine, tenant_id) as conn:
        conversation_id, status, history, verified, attempts = _start_turn(
            conn, tenant_id, body.conversation_id, lease, get_settings().chat_turn_lease_seconds
        )
        if status == "handoff":
            # A person has the conversation now: keep what the shopper says for them to read
            # in the dashboard, and leave the model out of it.
            _store_for_person(conn, tenant_id, conversation_id, body.message)
            return ChatResponse(
                conversation_id=conversation_id, reply=HANDOFF_MESSAGE, citations=[], handoff=True
            )
        limit = _over_limit(conn, tenant_id, conversation_id)
        if limit is not None:
            logger.warning("chat.limit", extra={"tenant_id": str(tenant_id), "limit": limit})
            reply = [{"type": "text", "text": HANDOFF_MESSAGE}]
            new: list[dict[str, Any]] = [
                {"role": "user", "content": body.message},
                {"role": "assistant", "content": reply},
            ]
            turn = sum(1 for m in history if m["role"] == "user" and isinstance(m["content"], str))
            ctx = ToolContext(conn, embedder, verified_orders=verified, verify_attempts=attempts)
            result = TurnResult(text=HANDOFF_MESSAGE, handoff=True)
            _save_turn(conn, tenant_id, conversation_id, turn, new, result, ctx, limit)
            return ChatResponse(
                conversation_id=conversation_id, reply=HANDOFF_MESSAGE, citations=[], handoff=True
            )

    orders: OrderSource = make_orders(tenant_id)
    ctx = ToolContext(
        None,
        embedder,
        connect=lambda: tenant_connection(engine, tenant_id),
        orders=orders,
        verify_limiter=_verify_limiter(request, tenant_id),
        conversation_id=conversation_id,
        tenant_id=tenant_id,
        verified_orders=verified,
        verify_attempts=attempts,
        sources=restore_sources(history),
    )
    try:
        try:
            result = run_turn(model, ctx, history, body.message)
        finally:
            close = getattr(orders, "close", None)
            if callable(close):
                close()
    except BaseException:
        _release_lease(engine, tenant_id, conversation_id, lease)
        raise

    turn = sum(1 for m in history if m["role"] == "user" and isinstance(m["content"], str))
    with tenant_connection(engine, tenant_id) as conn:
        ours = conn.execute(
            text(
                "SELECT 1 FROM conversations WHERE id = :id AND turn_lease_id = :lease FOR UPDATE"
            ),
            {"id": conversation_id, "lease": lease},
        ).first()
        if ours is None:
            # The turn outlived its lease and a newer message took the conversation over.
            # Saving now would interleave two turns in one transcript, so this one is dropped.
            logger.warning("chat.turn_superseded", extra={"conversation_id": str(conversation_id)})
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "turn_superseded",
                    "message": "This message took too long and a newer one replaced it. "
                    "Send it again if it still needs an answer.",
                },
            )
        _save_turn(
            conn, tenant_id, conversation_id, turn, result.messages[len(history) :], result, ctx
        )
    logger.info(
        "chat.turn",
        extra={"conversation_id": str(conversation_id), "tools": result.tool_calls},
    )
    return ChatResponse(
        conversation_id=conversation_id,
        reply=result.text,
        citations=result.citations,
        handoff=result.handoff,
    )
