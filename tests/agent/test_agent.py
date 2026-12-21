import asyncio
from unittest.mock import AsyncMock

import pytest

from dwelly.agent.agent import CaseAgent
from tests.samples import call, sample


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
