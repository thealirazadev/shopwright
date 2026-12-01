"""Citation labels must mean the same thing for the whole conversation.

Search is replaced with canned hits, so these tests need no database.
"""

import json
import uuid
from collections.abc import Sequence
from contextlib import AbstractContextManager, nullcontext
from typing import Any, cast

import pytest
from sqlalchemy import Connection

from app.agent import tools
from app.agent.loop import run_turn
from app.agent.model import ModelReply
from app.agent.tools import Source, ToolContext, restore_sources
from app.rag.embedder import HashingEmbedder
from app.rag.retrieval import Hit


def hit(title: str, content: str, url: str | None = None) -> Hit:
    return Hit(uuid.uuid4(), "product", uuid.uuid4(), title, url, content, 1.0)


class NoDatabase:
    """Stands in for the connection: search is patched, so no tool here queries it.

    The agent loop may still open a savepoint around each tool call, so that is supported.
    """

    def begin_nested(self) -> AbstractContextManager[None]:
        return nullcontext()


NO_DATABASE = cast(Connection, NoDatabase())
BEANIE = hit("Merino Beanie", "Warm merino hat.", "https://demo.myshopify.com/products/beanie")
SCARF = hit("Wool Scarf", "Long wool scarf.", "https://demo.myshopify.com/products/scarf")


class Script:
    def __init__(self, *replies: ModelReply) -> None:
        self.replies = list(replies)
        self.seen: list[list[dict[str, Any]]] = []

    def create(
        self, system: str, messages: Sequence[dict[str, Any]], tools: Sequence[dict[str, Any]]
    ) -> ModelReply:
        self.seen.append(list(messages))
        return self.replies.pop(0)


def search_for(query: str) -> ModelReply:
    return ModelReply(
        "tool_use",
        [{"type": "tool_use", "id": query, "name": "search_catalog", "input": {"query": query}}],
    )


def answer(text: str) -> ModelReply:
    return ModelReply("end_turn", [{"type": "text", "text": text}])


@pytest.fixture
def catalog(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[Hit]]:
    results: dict[str, list[Hit]] = {}
    monkeypatch.setattr(tools, "search", lambda conn, query, embedder, **kw: results[query])
    return results


def context(history: Sequence[dict[str, Any]] = ()) -> ToolContext:
    return ToolContext(NO_DATABASE, HashingEmbedder(), sources=restore_sources(history))


def test_a_later_turn_keeps_earlier_labels_and_numbers_new_sources_after_them(
    catalog: dict[str, list[Hit]],
) -> None:
    catalog.update(hat=[BEANIE], neck=[SCARF, BEANIE])
    first = run_turn(
        Script(search_for("hat"), answer("Try the beanie [S1].")), context(), [], "hat?"
    )
    model = Script(search_for("neck"), answer("The scarf [S2] pairs with the beanie [S1]."))

    second = run_turn(model, context(first.messages), first.messages, "and for my neck?")

    labels = {
        r["title"]: r["source"]
        for r in json.loads(model.seen[1][-1]["content"][0]["content"])["results"]
    }
    assert labels == {"Wool Scarf": "S2", "Merino Beanie": "S1"}
    assert second.text == "The scarf [S2] pairs with the beanie [S1]."
    assert second.citations == [
        {"label": "S2", "title": "Wool Scarf", "url": SCARF.url},
        {"label": "S1", "title": "Merino Beanie", "url": BEANIE.url},
    ]


def test_a_source_from_an_earlier_turn_can_be_cited_without_searching_again(
    catalog: dict[str, list[Hit]],
) -> None:
    catalog.update(hat=[BEANIE])
    first = run_turn(Script(search_for("hat"), answer("The beanie [S1].")), context(), [], "hat?")

    second = run_turn(
        Script(answer("Yes, it is merino [S1].")), context(first.messages), first.messages, "wool?"
    )

    assert second.text == "Yes, it is merino [S1]."
    assert second.citations == [{"label": "S1", "title": "Merino Beanie", "url": BEANIE.url}]


def test_restoring_ignores_errors_and_malformed_results() -> None:
    def result(content: Any, **extra: Any) -> dict[str, Any]:
        return {"type": "tool_result", "tool_use_id": "t", "content": content, **extra}

    good = {"results": [{"source": "S1", "title": "Beanie", "content": "Warm."}]}
    history: list[dict[str, Any]] = [
        {"role": "user", "content": "hello"},
        {"role": "assistant", "content": [{"type": "text", "text": "hi"}]},
        {
            "role": "user",
            "content": [
                result(json.dumps(good)),
                result(
                    json.dumps({"results": [{"source": "S2", "title": "X", "content": "y"}]}),
                    is_error=True,
                ),
                result("not json"),
                result(json.dumps({"results": [{"source": "Q9", "title": "X", "content": "y"}]})),
                result(json.dumps({"results": [{"source": "S3", "title": None, "content": "y"}]})),
                result(json.dumps(["unexpected"])),
                result([{"type": "text", "text": "block content"}]),
            ],
        },
    ]

    assert restore_sources(history) == {"S1": Source("Beanie", None, "Warm.")}


def test_the_same_passage_keeps_its_label_when_an_old_turn_had_no_link(
    catalog: dict[str, list[Hit]],
) -> None:
    catalog.update(hat=[BEANIE])
    stored = {"S1": Source(BEANIE.title, None, BEANIE.content)}
    ctx = ToolContext(NO_DATABASE, HashingEmbedder(), sources=stored)

    items = json.loads(tools.run_tool(ctx, "search_catalog", {"query": "hat"}))["results"]

    assert [i["source"] for i in items] == ["S1"]
    assert ctx.sources["S1"].url == BEANIE.url
