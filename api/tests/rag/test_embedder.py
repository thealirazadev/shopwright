import json

import httpx
import pytest

from app.config import get_settings
from app.rag.embedder import (
    EMBEDDING_DIM,
    EmbeddingError,
    HashingEmbedder,
    VoyageEmbedder,
    get_embedder,
)


def vector(value: float) -> list[float]:
    return [float(value)] * EMBEDDING_DIM


def voyage(handler: object, sleeps: list[float] | None = None, **options: float) -> VoyageEmbedder:
    transport = httpx.MockTransport(handler)  # type: ignore[arg-type]
    return VoyageEmbedder(
        "vk",
        "voyage-3.5",
        httpx.Client(transport=transport),
        sleep=(sleeps if sleeps is not None else []).append,
        **options,  # type: ignore[arg-type]
    )


def reply(*vectors: list[float]) -> httpx.Response:
    data = [{"index": i, "embedding": v} for i, v in enumerate(vectors)]
    return httpx.Response(200, json={"data": data})


def test_voyage_batches_inputs_and_restores_order() -> None:
    batches: list[list[str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        batches.append(body["input"])
        assert body["output_dimension"] == EMBEDDING_DIM
        assert request.headers["authorization"] == "Bearer vk"
        data = [{"index": i, "embedding": vector(len(t))} for i, t in enumerate(body["input"])]
        return httpx.Response(200, json={"data": list(reversed(data))})

    embedder = VoyageEmbedder(
        "vk", "voyage-3.5", httpx.Client(transport=httpx.MockTransport(handler))
    )
    embedder.batch_size = 2
    vectors = embedder.embed(["a", "bb", "ccc"], input_type="document")

    assert [len(b) for b in batches] == [2, 1]
    assert vectors == [vector(1), vector(2), vector(3)]


@pytest.mark.parametrize(
    "handler",
    [
        lambda r: httpx.Response(429, json={}),
        lambda r: (_ for _ in ()).throw(httpx.ConnectError("down")),
    ],
    ids=["http-error", "unreachable"],
)
def test_voyage_failures_raise_embedding_error(handler: object) -> None:
    with pytest.raises(EmbeddingError):
        voyage(handler).embed(["a"], input_type="query")


def test_rate_limits_and_server_errors_are_retried_with_backoff() -> None:
    replies = iter(
        [
            httpx.Response(429, headers={"Retry-After": "2"}),
            httpx.Response(503),
            reply(vector(1)),
        ]
    )
    sleeps: list[float] = []

    vectors = voyage(lambda r: next(replies), sleeps).embed(["a"], input_type="query")

    assert vectors == [vector(1)]
    assert sleeps == [2.0, 1.0]


def test_a_long_retry_after_is_capped() -> None:
    replies = iter([httpx.Response(429, headers={"Retry-After": "120"}), reply(vector(1))])
    sleeps: list[float] = []

    voyage(lambda r: next(replies), sleeps, max_delay=3.0).embed(["a"], input_type="query")

    assert sleeps == [3.0]


def test_a_dropped_connection_is_retried() -> None:
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        if len(calls) == 1:
            raise httpx.ReadTimeout("slow")
        return reply(vector(1))

    assert voyage(handler).embed(["a"], input_type="query") == [vector(1)]
    assert len(calls) == 2


def test_client_errors_are_not_retried() -> None:
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(401, json={"detail": "bad key"})

    with pytest.raises(EmbeddingError, match="401"):
        voyage(handler).embed(["a"], input_type="query")
    assert len(calls) == 1


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, text="<html>oops</html>"),
        httpx.Response(200, json={"detail": "no data"}),
        httpx.Response(200, json=["not", "an", "object"]),
        reply(vector(1)),  # one vector for two inputs
        reply(vector(1), [1.0, 2.0]),  # wrong dimension
        httpx.Response(  # NaN is not valid JSON, but Python's parser accepts it
            200,
            text=json.dumps(
                {
                    "data": [
                        {"index": i, "embedding": [float("nan")] * EMBEDDING_DIM} for i in (0, 1)
                    ]
                }
            ),
        ),
        httpx.Response(
            200,
            json={"data": [{"index": 0, "embedding": vector(1)}] * 2},  # duplicate index
        ),
    ],
    ids=["not-json", "no-data", "not-object", "short", "wrong-dim", "nan", "duplicate-index"],
)
def test_a_malformed_reply_is_an_embedding_error(response: httpx.Response) -> None:
    with pytest.raises(EmbeddingError):
        voyage(lambda r: response).embed(["a", "b"], input_type="document")


def test_get_embedder_reuses_one_client_per_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VOYAGE_API_KEY", "vk-one")
    get_settings.cache_clear()
    first, again = get_embedder(), get_embedder()
    monkeypatch.setenv("VOYAGE_API_KEY", "vk-two")
    get_settings.cache_clear()
    other = get_embedder()
    get_settings.cache_clear()

    assert first is again
    assert other is not first


def test_get_embedder_uses_voyage_only_with_a_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VOYAGE_API_KEY", "")
    get_settings.cache_clear()
    assert isinstance(get_embedder(), HashingEmbedder)
    monkeypatch.setenv("VOYAGE_API_KEY", "vk")
    get_settings.cache_clear()
    assert isinstance(get_embedder(), VoyageEmbedder)
    get_settings.cache_clear()
