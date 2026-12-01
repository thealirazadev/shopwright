"""The stored transcript must stay valid for the next turn, whatever the model does.

These tests need no database: the tools they call do not query it, and the connection is a
stand-in that only records savepoints.
"""

import json
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from itertools import pairwise
from typing import Any

from app.agent.loop import HANDOFF_MESSAGE, MAX_TOOL_CALLS, run_turn
from app.agent.model import ModelError, ModelReply
from app.agent.tools import ToolContext
from app.connectors.shopify.client import OrderDoc
from app.rag.embedder import HashingEmbedder


class SavepointConn:
    """Records each savepoint and whether it was rolled back."""

    def __init__(self) -> None:
        self.savepoints: list[str] = []

    @contextmanager
    def begin_nested(self) -> Iterator[None]:
        try:
            yield
        except BaseException:
            self.savepoints.append("rolled back")
            raise
        self.savepoints.append("released")


class BrokenOrders:
    def find_order(self, order_number: str) -> OrderDoc | None:
        raise RuntimeError("connection pool exhausted")


def context(orders: Any = None) -> tuple[ToolContext, SavepointConn]:
    conn = SavepointConn()
    return ToolContext(conn, HashingEmbedder(), orders=orders), conn  # type: ignore[arg-type]


def check_transcript(messages: Sequence[dict[str, Any]]) -> None:
    """The rules the Messages API enforces on a conversation it is sent."""
    roles = [m["role"] for m in messages]
    assert all(a != b for a, b in pairwise(roles)), roles
    for index, message in enumerate(messages):
        content = message["content"]
        assert content, f"message {index} is empty"
        if message["role"] != "assistant" or isinstance(content, str):
            continue
        calls = {b["id"] for b in content if b.get("type") == "tool_use"}
        if not calls:
            continue
        assert index + 1 < len(messages), "the transcript ends on unanswered tool calls"
        answered = {
            b["tool_use_id"]
            for b in messages[index + 1]["content"]
            if isinstance(b, dict) and b.get("type") == "tool_result"
        }
        assert calls == answered, f"tool calls {calls - answered} have no result"


class ScriptedModel:
    """Checks every transcript it is sent, like the API does, then replies in order."""

    def __init__(self, *replies: ModelReply) -> None:
        self.replies = list(replies)
        self.seen: list[list[dict[str, Any]]] = []

    def create(
        self, system: str, messages: Sequence[dict[str, Any]], tools: Sequence[dict[str, Any]]
    ) -> ModelReply:
        try:
            check_transcript(messages)
        except AssertionError as exc:
            raise ModelError(f"invalid request: {exc}") from exc
        self.seen.append(list(messages))
        return self.replies.pop(0)


def call(name: str, args: dict[str, Any], call_id: str) -> dict[str, Any]:
    return {"type": "tool_use", "id": call_id, "name": name, "input": args}


def say(text: str) -> dict[str, Any]:
    return {"type": "text", "text": text}


def test_calls_past_the_tool_limit_are_answered_and_the_turn_hands_off() -> None:
    calls = [
        call("get_order", {"order_number": str(n)}, f"t{n}") for n in range(MAX_TOOL_CALLS + 2)
    ]
    ctx, _ = context()

    result = run_turn(ScriptedModel(ModelReply("tool_use", calls)), ctx, [], "where are they?")

    assert result.handoff is True
    assert len(result.tool_calls) == MAX_TOOL_CALLS
    check_transcript(result.messages)
    skipped = [r for r in result.messages[-1]["content"] if r["content"].startswith("Not run")]
    assert len(skipped) == 2


def test_a_tool_call_cut_off_by_max_tokens_is_dropped_not_run() -> None:
    partial = call("get_order", {"order_number": "10"}, "t1")
    ctx, conn = context()
    model = ScriptedModel(ModelReply("max_tokens", [say("Let me check that order."), partial]))

    result = run_turn(model, ctx, [], "status of 10?")

    assert (result.text, result.handoff, result.tool_calls) == (
        "Let me check that order.",
        False,
        [],
    )
    assert conn.savepoints == []
    assert result.messages[-1] == {
        "role": "assistant",
        "content": [say("Let me check that order.")],
    }
    check_transcript(result.messages)


def test_a_reply_with_nothing_to_say_hands_off_with_a_valid_transcript() -> None:
    ctx, _ = context()
    model = ScriptedModel(ModelReply("max_tokens", [call("handoff", {"reason": "x"}, "t1")]))

    result = run_turn(model, ctx, [], "hello")

    assert (result.text, result.handoff) == (HANDOFF_MESSAGE, True)
    assert result.messages[-1]["content"] == [say(HANDOFF_MESSAGE)]
    check_transcript(result.messages)


def test_tool_use_without_any_tool_call_is_a_final_answer() -> None:
    ctx, _ = context()

    result = run_turn(ScriptedModel(ModelReply("tool_use", [say("Hi!")])), ctx, [], "hi")

    assert (result.text, result.handoff) == ("Hi!", False)
    check_transcript(result.messages)


def test_an_unexpected_tool_failure_goes_back_to_the_model_and_rolls_back_its_savepoint() -> None:
    ctx, conn = context(BrokenOrders())
    model = ScriptedModel(
        ModelReply(
            "tool_use",
            [call("verify_customer", {"order_number": "10", "email": "a@b.co"}, "t1")],
        ),
        ModelReply("end_turn", [say("Sorry, I can't check orders right now.")]),
    )

    result = run_turn(model, ctx, [], "is my order ok?")

    tool_result = model.seen[1][-1]["content"][0]
    assert tool_result["is_error"] is True
    assert "connection pool" not in tool_result["content"]
    assert conn.savepoints == ["rolled back"]
    assert (result.text, result.handoff) == ("Sorry, I can't check orders right now.", False)
    assert [e.detail["error"] for e in result.trace if e.kind == "tool"] == [True]


def test_a_successful_tool_call_releases_its_savepoint() -> None:
    ctx, conn = context()
    model = ScriptedModel(ModelReply("tool_use", [call("handoff", {"reason": "asked"}, "t1")]))

    result = run_turn(model, ctx, [], "a person please")

    assert result.handoff is True
    assert conn.savepoints == ["released"]
    assert json.loads(result.messages[-1]["content"][0]["content"]) == {"status": "handed_off"}


def test_the_shopper_can_carry_on_after_a_reply_cut_off_mid_tool_call() -> None:
    ctx, _ = context()
    cut_off = ModelReply("max_tokens", [say("One moment."), call("get_order", {}, "t1")])
    first = run_turn(ScriptedModel(cut_off), ctx, [], "where is my order?")
    model = ScriptedModel(ModelReply("end_turn", [say("Could you share the order number?")]))

    result = run_turn(model, ctx, first.messages, "hello?")

    assert (result.text, result.handoff) == ("Could you share the order number?", False)
