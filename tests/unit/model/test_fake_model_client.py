"""`FakeModelClient`: scripted replies, recorded calls, errors."""

from typing import Any

import pytest
from openai.types.chat import ParsedChatCompletionMessage
from pydantic import BaseModel

from dwelly.model.fakes import FakeModelClient

MESSAGES: list[dict[str, Any]] = [{"role": "user", "content": "hi"}]


class Triage(BaseModel):
    case: int


async def test_scripted_replies_by_purpose_in_order() -> None:
    message = ParsedChatCompletionMessage[Any](role="assistant", content="ok")
    fake = FakeModelClient(
        {"triage": [Triage(case=1), Triage(case=2)], "agent": [message]}
    )
    first, record = await fake.json("triage", Triage, MESSAGES)
    second, _ = await fake.json("triage", Triage, MESSAGES)
    reply, _ = await fake.tools("agent", MESSAGES, [])
    assert (first, second) == (Triage(case=1), Triage(case=2))
    assert reply is message
    assert record.purpose == "triage"
    assert record.call_id


async def test_records_what_it_was_asked() -> None:
    fake = FakeModelClient({"triage": [Triage(case=1)]})
    await fake.json("triage", Triage, MESSAGES)
    (call,) = fake.calls
    assert call.purpose == "triage"
    assert call.messages == MESSAGES
    assert call.output is Triage


async def test_unscripted_purpose_fails_loudly() -> None:
    fake = FakeModelClient({})
    with pytest.raises(LookupError, match="triage"):
        await fake.json("triage", Triage, MESSAGES)


async def test_exception_reply_is_raised() -> None:
    fake = FakeModelClient({"triage": [RuntimeError("boom")]})
    with pytest.raises(RuntimeError, match="boom"):
        await fake.json("triage", Triage, MESSAGES)


async def test_a_callable_reply_sees_the_messages_and_a_tool_message_helper_builds_calls() -> (
    None
):
    from dwelly.agent.tools import Close, FindContact
    from tests.support import tool_message

    seen: list[Any] = []

    def reply(messages: list[dict[str, Any]]) -> ParsedChatCompletionMessage[Any]:
        seen.append(messages)
        return tool_message(Close(summary="done"))

    fake = FakeModelClient({"agent": [reply]})
    message, _ = await fake.tools("agent", MESSAGES, [])
    assert seen == [MESSAGES]
    (call,) = message.tool_calls or []
    assert call.function.name == "close"
    assert call.function.parsed_arguments == Close(summary="done")
    assert call.function.arguments == '{"summary":"done"}'

    two = tool_message(FindContact(email="a@x"), Close(summary="s"))
    assert [c.id for c in two.tool_calls or []] == ["call_1", "call_2"]
