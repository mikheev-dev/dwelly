import asyncio
import re
from unittest.mock import AsyncMock

from aiohttp.test_utils import TestClient, TestServer

from dwelly.infrastructure.store import Store
from dwelly.orchestration.delivery import Delivery
from dwelly.orchestration.mailbox import Reader
from dwelly.web.cabinet import OperatorCabinet
from tests.samples import sample


def test_operator() -> None:
    async def run() -> None:
        s = Store(":memory:", "demo")
        c = sample()
        c.history[0].text = "<script>"
        c.pause("review")
        with s.db:
            s.save(c)
        cabinet = OperatorCabinet(Delivery(Reader(s, AsyncMock())))
        async with TestClient(TestServer(cabinet.application())) as client:
            html = await (await client.get("/cases/1")).text()
            assert "&lt;script&gt;" in html
            form = dict(re.findall('name="(.*?)" value="(.*?)"', html))
            for expected in [303, 409]:
                response = await client.post(
                    "/cases/1/decision", data=form, allow_redirects=False
                )
                assert response.status == expected

    asyncio.run(run())


def test_staff_cannot_authorize() -> None:
    import pytest

    from dwelly.domain.policy import render

    c = sample()
    c.history[0].role = "contractor"
    c.instruction = "Proceed"
    with pytest.raises(ValueError):
        render(c, "staff_reply", [])
