"""A chat turn holds no database connection while the model runs.

A turn takes a short lease on its conversation, runs the model and tools outside any
transaction, and saves only while the lease is still its own. A second message to the same
conversation meanwhile gets 409 conversation_busy; a lease left by a crashed turn expires.
"""

import threading
import uuid
from collections.abc import Iterator, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine, text

from app.agent.model import ModelReply
from app.chat import tokens
from app.chat.router import model_dependency
from app.config import get_settings
from app.main import app
from app.rag.embedder import HashingEmbedder, InputType, get_embedder

pytestmark = pytest.mark.usefixtures("clean_catalog")

SECRET = "lease-test-secret"
WAIT = 10.0


class SlowModel:
    """Blocks inside the model call until released, so a test can look around meanwhile."""

    def __init__(self) -> None:
        self.release = threading.Event()
        self.lock = threading.Lock()
        self.inside = 0
        self.entered = threading.Condition(self.lock)
        self.calls = 0

    def create(
        self, system: str, messages: Sequence[dict[str, Any]], tools: Sequence[dict[str, Any]]
    ) -> ModelReply:
        with self.lock:
            self.inside += 1
            self.calls += 1
            self.entered.notify_all()
        try:
            assert self.release.wait(WAIT), "the test never released the model"
        finally:
            with self.lock:
                self.inside -= 1
        last = messages[-1]["content"]
        return ModelReply("end_turn", [{"type": "text", "text": f"You said: {last}"}], 5, 2)

    def wait_inside(self, count: int) -> None:
        with self.lock:
            assert self.entered.wait_for(lambda: self.inside >= count, WAIT), self.inside


@pytest.fixture
def model() -> SlowModel:
    return SlowModel()


@pytest.fixture
def small_pool(app_engine: Engine) -> Iterator[Engine]:
    """One pooled connection, no overflow: a turn that kept its connection would starve others."""
    engine = create_engine(app_engine.url, pool_size=1, max_overflow=0, pool_timeout=2)
    yield engine
    engine.dispose()


@pytest.fixture
def client(
    monkeypatch: pytest.MonkeyPatch, model: SlowModel, small_pool: Engine
) -> Iterator[TestClient]:
    monkeypatch.setenv("WIDGET_TOKEN_SECRET", SECRET)
    monkeypatch.setattr("app.chat.router.get_engine", lambda: small_pool)
    get_settings.cache_clear()
    app.dependency_overrides[model_dependency] = lambda: model
    app.dependency_overrides[get_embedder] = HashingEmbedder
    yield TestClient(app)
    model.release.set()
    app.dependency_overrides.clear()
    get_settings.cache_clear()


def auth(tenant: uuid.UUID) -> dict[str, str]:
    return {"Authorization": f"Bearer {tokens.issue(tenant, SECRET)}"}


def new_conversation(admin_engine: Engine, tenant: uuid.UUID) -> uuid.UUID:
    with admin_engine.begin() as conn:
        conversation_id: uuid.UUID = conn.execute(
            text("INSERT INTO conversations (tenant_id) VALUES (:t) RETURNING id"), {"t": tenant}
        ).scalar_one()
    return conversation_id


def idle_in_transaction(admin_engine: Engine) -> int:
    with admin_engine.connect() as conn:
        count: int = conn.execute(
            text(
                "SELECT count(*) FROM pg_stat_activity "
                "WHERE usename = 'shopwright_isolation_test' AND state LIKE 'idle in transaction%'"
            )
        ).scalar_one()
    return count


def message_count(admin_engine: Engine, conversation_id: uuid.UUID) -> int:
    with admin_engine.connect() as conn:
        count: int = conn.execute(
            text("SELECT count(*) FROM messages WHERE conversation_id = :c"),
            {"c": conversation_id},
        ).scalar_one()
    return count


def test_concurrent_turns_hold_no_connection_while_the_model_runs(
    client: TestClient,
    model: SlowModel,
    small_pool: Engine,
    admin_engine: Engine,
    tenants: tuple[uuid.UUID, uuid.UUID],
) -> None:
    headers = auth(tenants[0])
    with ThreadPoolExecutor(max_workers=3) as pool:
        turns = [
            pool.submit(client.post, "/v1/chat", headers=headers, json={"message": f"hi {n}"})
            for n in range(3)
        ]
        # Three turns are inside the model at once on a pool of one connection.
        model.wait_inside(3)
        checked_out = small_pool.pool.checkedout()  # type: ignore[attr-defined]
        open_transactions = idle_in_transaction(admin_engine)
        model.release.set()
        responses = [t.result(WAIT) for t in turns]

    assert checked_out == 0
    assert open_transactions == 0
    assert [r.status_code for r in responses] == [200, 200, 200]
    assert sorted(r.json()["reply"] for r in responses) == [
        "You said: hi 0",
        "You said: hi 1",
        "You said: hi 2",
    ]


def test_a_second_message_while_a_turn_runs_gets_409_and_is_not_stored(
    client: TestClient,
    model: SlowModel,
    admin_engine: Engine,
    tenants: tuple[uuid.UUID, uuid.UUID],
) -> None:
    conversation_id = new_conversation(admin_engine, tenants[0])
    body = {"message": "first", "conversation_id": str(conversation_id)}
    with ThreadPoolExecutor(max_workers=1) as pool:
        first: Future[Any] = pool.submit(
            client.post, "/v1/chat", headers=auth(tenants[0]), json=body
        )
        model.wait_inside(1)
        busy = client.post(
            "/v1/chat",
            headers=auth(tenants[0]),
            json={"message": "second", "conversation_id": str(conversation_id)},
        )
        model.release.set()
        done = first.result(WAIT)

    assert busy.status_code == 409
    assert busy.json()["detail"]["code"] == "conversation_busy"
    assert int(busy.headers["Retry-After"]) >= 1
    assert done.status_code == 200
    assert model.calls == 1
    assert message_count(admin_engine, conversation_id) == 2

    after = client.post(
        "/v1/chat",
        headers=auth(tenants[0]),
        json={"message": "third", "conversation_id": str(conversation_id)},
    )
    assert after.status_code == 200
    assert after.json()["reply"] == "You said: third"


def set_lease(admin_engine: Engine, conversation_id: uuid.UUID, seconds: int) -> uuid.UUID:
    lease = uuid.uuid4()
    with admin_engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE conversations SET turn_lease_id = :lease, "
                "turn_lease_until = now() + make_interval(secs => :s) WHERE id = :id"
            ),
            {"lease": lease, "s": seconds, "id": conversation_id},
        )
    return lease


def test_a_lease_left_by_a_crashed_turn_expires(
    client: TestClient,
    model: SlowModel,
    admin_engine: Engine,
    tenants: tuple[uuid.UUID, uuid.UUID],
) -> None:
    model.release.set()
    live = new_conversation(admin_engine, tenants[0])
    expired = new_conversation(admin_engine, tenants[0])
    set_lease(admin_engine, live, 60)
    set_lease(admin_engine, expired, -1)

    blocked = client.post(
        "/v1/chat", headers=auth(tenants[0]), json={"message": "hi", "conversation_id": str(live)}
    )
    recovered = client.post(
        "/v1/chat",
        headers=auth(tenants[0]),
        json={"message": "hi", "conversation_id": str(expired)},
    )

    assert blocked.status_code == 409
    assert recovered.status_code == 200
    with admin_engine.connect() as conn:
        lease = conn.execute(
            text("SELECT turn_lease_id, turn_lease_until FROM conversations WHERE id = :id"),
            {"id": expired},
        ).one()
    assert tuple(lease) == (None, None)


def test_a_turn_whose_lease_was_taken_over_saves_nothing(
    client: TestClient,
    model: SlowModel,
    admin_engine: Engine,
    tenants: tuple[uuid.UUID, uuid.UUID],
) -> None:
    conversation_id = new_conversation(admin_engine, tenants[0])
    body = {"message": "slow", "conversation_id": str(conversation_id)}
    with ThreadPoolExecutor(max_workers=1) as pool:
        slow: Future[Any] = pool.submit(
            client.post, "/v1/chat", headers=auth(tenants[0]), json=body
        )
        model.wait_inside(1)
        # The slow turn ran past its lease and another turn took the conversation over.
        set_lease(admin_engine, conversation_id, 60)
        model.release.set()
        late = slow.result(WAIT)

    assert late.status_code == 409
    assert late.json()["detail"]["code"] == "turn_superseded"
    assert message_count(admin_engine, conversation_id) == 0


class Broken:
    def create(
        self, system: str, messages: Sequence[dict[str, Any]], tools: Sequence[dict[str, Any]]
    ) -> ModelReply:
        raise RuntimeError("bug in the turn")


def test_a_turn_that_fails_releases_its_lease(
    client: TestClient, admin_engine: Engine, tenants: tuple[uuid.UUID, uuid.UUID]
) -> None:
    conversation_id = new_conversation(admin_engine, tenants[0])
    app.dependency_overrides[model_dependency] = Broken
    body = {"message": "hi", "conversation_id": str(conversation_id)}

    with pytest.raises(RuntimeError):
        client.post("/v1/chat", headers=auth(tenants[0]), json=body)

    with admin_engine.connect() as conn:
        lease = conn.execute(
            text("SELECT turn_lease_id FROM conversations WHERE id = :id"), {"id": conversation_id}
        ).scalar()
    assert lease is None


class ProductLookup:
    """Looks up one product with a tool, then repeats what the tool returned."""

    def __init__(self, product_id: uuid.UUID) -> None:
        self.product_id = product_id

    def create(
        self, system: str, messages: Sequence[dict[str, Any]], tools: Sequence[dict[str, Any]]
    ) -> ModelReply:
        last = messages[-1]["content"]
        if isinstance(last, str):
            call = {"product_id": str(self.product_id)}
            return ModelReply(
                "tool_use", [{"type": "tool_use", "id": "p1", "name": "get_product", "input": call}]
            )
        return ModelReply("end_turn", [{"type": "text", "text": str(last[0]["content"])}])


def test_tools_read_in_their_own_transactions_scoped_to_the_store(
    client: TestClient, admin_engine: Engine, tenants: tuple[uuid.UUID, uuid.UUID]
) -> None:
    with admin_engine.begin() as conn:
        product_id = conn.execute(
            text(
                "INSERT INTO products (tenant_id, external_id, title, price_min, price_max) "
                "VALUES (:t, 'gid://shopify/Product/7', 'Canvas Tote', 20, 20) RETURNING id"
            ),
            {"t": tenants[0]},
        ).scalar_one()

    app.dependency_overrides[model_dependency] = lambda: ProductLookup(product_id)
    own = client.post("/v1/chat", headers=auth(tenants[0]), json={"message": "tote?"})
    other = client.post("/v1/chat", headers=auth(tenants[1]), json={"message": "tote?"})

    assert '"title": "Canvas Tote"' in own.json()["reply"]
    assert other.json()["reply"] == "Invalid tool input: no such product"


class CatalogSearch:
    """Searches the catalog once, then answers."""

    def create(
        self, system: str, messages: Sequence[dict[str, Any]], tools: Sequence[dict[str, Any]]
    ) -> ModelReply:
        if isinstance(messages[-1]["content"], str):
            call = {
                "type": "tool_use",
                "id": "s1",
                "name": "search_catalog",
                "input": {"query": "hat"},
            }
            return ModelReply("tool_use", [call])
        return ModelReply("end_turn", [{"type": "text", "text": "Found it."}])


class PoolWatchingEmbedder(HashingEmbedder):
    """Notes how many pooled connections are checked out while a query is embedded."""

    def __init__(self, engine: Engine) -> None:
        self.engine = engine
        self.checked_out: list[int] = []

    def embed(self, texts: Sequence[str], *, input_type: InputType) -> list[list[float]]:
        if input_type == "query":
            self.checked_out.append(self.engine.pool.checkedout())  # type: ignore[attr-defined]
        return super().embed(texts, input_type=input_type)


def test_a_catalog_search_embeds_the_query_with_no_connection_held(
    client: TestClient, small_pool: Engine, tenants: tuple[uuid.UUID, uuid.UUID]
) -> None:
    embedder = PoolWatchingEmbedder(small_pool)
    app.dependency_overrides[model_dependency] = CatalogSearch
    app.dependency_overrides[get_embedder] = lambda: embedder

    response = client.post("/v1/chat", headers=auth(tenants[0]), json={"message": "a hat?"})

    assert response.status_code == 200
    assert embedder.checked_out == [0]
