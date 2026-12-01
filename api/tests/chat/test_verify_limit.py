"""The per-client limit on verify_customer, which holds across conversations."""

import uuid
from collections.abc import Iterator, Sequence
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

from app.agent.model import ModelReply
from app.agent.tools import ToolContext, ToolInputError, run_tool
from app.chat import tokens
from app.chat.router import model_dependency, order_source_factory
from app.chat.verify_limit import PostgresVerifyLimiter, client_key
from app.config import get_settings
from app.connectors.shopify.client import OrderDoc
from app.main import app
from app.rag.embedder import HashingEmbedder, get_embedder

pytestmark = pytest.mark.usefixtures("clean_catalog", "clean_attempts")

SECRET = "verify-limit-secret"
WINDOW = 3600


@pytest.fixture
def clean_attempts(admin_engine: Engine) -> Iterator[None]:
    with admin_engine.begin() as conn:
        conn.execute(text("TRUNCATE verify_attempts"))
    yield
    with admin_engine.begin() as conn:
        conn.execute(text("TRUNCATE verify_attempts"))


def limiter(engine: Engine, tenant: uuid.UUID, client: str, limit: int) -> PostgresVerifyLimiter:
    return PostgresVerifyLimiter(engine, tenant, client, limit, WINDOW)


def count(admin_engine: Engine) -> int:
    with admin_engine.connect() as conn:
        return int(conn.execute(text("SELECT count(*) FROM verify_attempts")).scalar_one())


def test_a_client_gets_limit_attempts_then_is_refused(
    app_engine: Engine, admin_engine: Engine, tenants: tuple[uuid.UUID, uuid.UUID]
) -> None:
    attacker = limiter(app_engine, tenants[0], "client-a", 3)

    assert [attacker.allow() for _ in range(5)] == [True, True, True, False, False]
    # Refused attempts are not recorded, so a blocked client does not extend its own block.
    assert count(admin_engine) == 3


def test_the_limit_is_per_client_and_per_store(
    app_engine: Engine, tenants: tuple[uuid.UUID, uuid.UUID]
) -> None:
    for _ in range(2):
        limiter(app_engine, tenants[0], "client-a", 2).allow()

    assert not limiter(app_engine, tenants[0], "client-a", 2).allow()
    assert limiter(app_engine, tenants[0], "client-b", 2).allow()
    assert limiter(app_engine, tenants[1], "client-a", 2).allow()


def test_attempts_outside_the_window_do_not_count_and_are_pruned(
    app_engine: Engine, admin_engine: Engine, tenants: tuple[uuid.UUID, uuid.UUID]
) -> None:
    with admin_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO verify_attempts (tenant_id, client_key, attempted_at) "
                "SELECT :t, 'client-a', now() - interval '2 hours' FROM generate_series(1, 5)"
            ),
            {"t": tenants[0]},
        )

    assert limiter(app_engine, tenants[0], "client-a", 2).allow()
    assert count(admin_engine) == 1


def test_a_zero_limit_turns_the_check_off(
    app_engine: Engine, admin_engine: Engine, tenants: tuple[uuid.UUID, uuid.UUID]
) -> None:
    assert all(limiter(app_engine, tenants[0], "client-a", 0).allow() for _ in range(5))
    assert count(admin_engine) == 0


def test_client_keys_hide_the_address_and_depend_on_the_secret() -> None:
    key = client_key("203.0.113.7", "secret-one")

    assert "203.0.113.7" not in key
    assert key == client_key("203.0.113.7", "secret-one")
    assert key != client_key("203.0.113.7", "secret-two")
    assert key != client_key("203.0.113.8", "secret-one")


ORDER = OrderDoc(
    external_id="gid://shopify/Order/9",
    number="1042",
    email="sam@example.com",
    created_at="2026-11-01T10:00:00Z",
    financial_status="PAID",
    fulfillment_status="FULFILLED",
    total="45.00",
    currency="USD",
    items=[],
    tracking=[],
)


class FakeOrders:
    def __init__(self) -> None:
        self.lookups = 0

    def find_order(self, order_number: str) -> OrderDoc | None:
        self.lookups += 1
        return ORDER if order_number == "1042" else None


class Refuse:
    def allow(self) -> bool:
        return False


def test_a_refused_client_gets_no_order_lookup(
    app_engine: Engine, tenants: tuple[uuid.UUID, uuid.UUID]
) -> None:
    orders = FakeOrders()
    with app_engine.connect() as conn:
        ctx = ToolContext(conn, HashingEmbedder(), orders=orders, verify_limiter=Refuse())
        with pytest.raises(ToolInputError, match="too many verification attempts"):
            run_tool(ctx, "verify_customer", {"order_number": "1042", "email": "sam@example.com"})

    assert (orders.lookups, ctx.verify_attempts, ctx.verified_orders) == (0, 0, set())


class GuessingModel:
    """Tries one guess per conversation and keeps the tool result it got back."""

    def __init__(self) -> None:
        self.results: list[str] = []

    def create(
        self, system: str, messages: Sequence[dict[str, Any]], tools: Sequence[dict[str, Any]]
    ) -> ModelReply:
        last = messages[-1]["content"]
        if isinstance(last, str):
            guess = {"order_number": "1042", "email": f"{uuid.uuid4().hex}@example.com"}
            block = {"type": "tool_use", "id": "v1", "name": "verify_customer", "input": guess}
            return ModelReply("tool_use", [block])
        self.results.append(str(last[0]["content"]))
        return ModelReply("end_turn", [{"type": "text", "text": "Those did not match."}], 5, 2)


@pytest.fixture
def model(monkeypatch: pytest.MonkeyPatch, app_engine: Engine) -> Iterator[GuessingModel]:
    monkeypatch.setenv("WIDGET_TOKEN_SECRET", SECRET)
    monkeypatch.setenv("VERIFY_ATTEMPTS_PER_IP", "2")
    monkeypatch.setattr("app.chat.router.get_engine", lambda: app_engine)
    get_settings.cache_clear()
    guessing = GuessingModel()
    app.dependency_overrides[model_dependency] = lambda: guessing
    app.dependency_overrides[get_embedder] = HashingEmbedder
    app.dependency_overrides[order_source_factory] = lambda: lambda tenant: FakeOrders()
    yield guessing
    app.dependency_overrides.clear()
    get_settings.cache_clear()


def guess_in_new_conversation(client: TestClient, tenant: uuid.UUID, forwarded: str) -> None:
    response = client.post(
        "/v1/chat",
        headers={
            "Authorization": f"Bearer {tokens.issue(tenant, SECRET)}",
            "X-Forwarded-For": forwarded,
        },
        json={"message": "where is my order 1042?"},
    )
    assert response.status_code == 200


def test_new_conversations_and_forged_forwarded_headers_do_not_reset_the_limit(
    model: GuessingModel, tenants: tuple[uuid.UUID, uuid.UUID]
) -> None:
    attacker = TestClient(app, client=("198.51.100.4", 50000))
    neighbour = TestClient(app, client=("198.51.100.5", 50000))

    for n in range(3):
        guess_in_new_conversation(attacker, tenants[0], f"10.0.0.{n}")
    guess_in_new_conversation(neighbour, tenants[0], "10.0.0.9")

    assert ["did not match" in r for r in model.results] == [True, True, False, True]
    assert "too many verification attempts" in model.results[2]
