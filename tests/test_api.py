import asyncio

import aiohttp
from aiohttp.test_utils import TestServer

from dwelly.agent import CaseAgent
from dwelly.api import API
from dwelly.mailbox import Reader
from dwelly.mock.chat import MODELS
from dwelly.mock.server import application
from dwelly.store import Store
from tests.mock.test_mailbox import CTRL, MAIL


def test_api() -> None:
    async def run() -> None:
        async with (
            TestServer(application("mail", "control")) as server,
            aiohttp.ClientSession() as session,
        ):
            s = Store(":memory:", "demo")
            api = API(session, str(server.make_url("/")), "mail", s, *MODELS)
            await api.verify()
            await session.post(
                server.make_url("/_mock/inbound"),
                json=dict(MAIL, text="lock broken"),
                headers=CTRL,
            )
            await Reader(s, api).sync()
            action = await CaseAgent(api).run(s.get(1))
            assert action.name == "ask_access"
            assert s.db.execute("SELECT COUNT(*) FROM usage").fetchone()[0] == 3

    asyncio.run(run())
