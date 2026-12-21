import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, patch

from aiohttp.test_utils import TestClient, TestServer

from dwelly.mock.budget import Budget
from dwelly.mock.chat import MODELS
from dwelly.mock.server import application
from tests.mock.test_mailbox import AUTH, CTRL, MAIL


def test_budget(tmp_path: Path) -> None:
    path = tmp_path / "ledger"
    b = Budget(path)
    for i in range(36):
        assert b.reserve(str(i))
    assert not Budget(path).reserve("blocked")
    assert not b.settle("1", {})
    for i in ("1", "2"):
        assert b.settle(i, {"prompt_tokens": 150, "completion_tokens": 10})
    assert b.totals()["input"] == 300
    assert b.totals()["reserved_or_spent_usd"] == 17.0004
    assert Budget(path).reserve("ok")


def test_provider(tmp_path: Path) -> None:
    async def run() -> None:
        budget = Budget(tmp_path / "ledger")
        fake = AsyncMock(
            return_value=(
                200,
                {"usage": {"prompt_tokens": 100, "completion_tokens": 20}},
            )
        )
        with patch("dwelly.mock.transport.claude", fake):
            async with TestClient(
                TestServer(
                    application("mail", "control", provider=("sentinel", budget))
                )
            ) as c:
                await c.post("/_mock/inbound", json=MAIL, headers=CTRL)
                fake.assert_not_called()
                r = await c.post(
                    "/v1/chat/completions",
                    json={"model": MODELS[0], "messages": [{}]},
                    headers=AUTH,
                )
                assert r.status == 200 and budget.totals()["output"] == 20
                assert fake.call_args.args[0] == "sentinel"

    asyncio.run(run())


def test_sonnet_cost(tmp_path: Path) -> None:
    from dwelly.mock.budget import SONNET

    b = Budget(tmp_path / "ledger")
    assert b.reserve("case", SONNET)
    assert b.totals()["reserved_or_spent_usd"] == 6.1
    assert b.settle("case", {"prompt_tokens": 100, "completion_tokens": 20})
    assert b.totals()["reserved_or_spent_usd"] == 0.0006
