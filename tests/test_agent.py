import asyncio
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

from dwelly.agent import CaseAgent
from dwelly.models import Case, Entry, Record


def call(name: str) -> Record:
    return {
        "tool_calls": [
            {
                "id": "c",
                "function": {
                    "name": name,
                    "arguments": '{"source":"m","reason":"evidence"}',
                },
            }
        ]
    }


def sample() -> Case:
    return Case(
        topic="lock",
        history=[
            Entry(
                id="m",
                thread="t",
                email="a@example.com",
                text="lock",
                date=datetime.now(UTC),
            )
        ],
    )


def test_tools() -> None:
    api = AsyncMock()
    api.chat.side_effect = [call("read_history"), call("ask_access")]
    assert asyncio.run(CaseAgent(api).run(sample())).name == "ask_access"
    assert api.chat.call_args.args[1]["messages"][-1]["tool_call_id"] == "c"
    for tool in ("send", "read_history"):
        api.chat.side_effect = [call(tool), call(tool)]
        with pytest.raises(ValueError):
            asyncio.run(CaseAgent(api).run(sample()))


def test_staff_decision_precedes_new_reasoning() -> None:
    c = sample()
    c.instruction = "Our emergency team is reviewing your report."
    api = AsyncMock()
    assert asyncio.run(CaseAgent(api).run(c)).name == "staff_reply"
    api.chat.assert_not_called()
