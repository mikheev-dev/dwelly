import asyncio
from unittest.mock import AsyncMock

from dwelly.dispatcher import Dispatcher
from dwelly.mailbox import Reader
from dwelly.models import Record
from dwelly.store import Store
from tests.test_agent import call, sample


def test_slots() -> None:
    async def run() -> None:
        s = Store(":memory:", "demo")
        api = AsyncMock()
        gate = asyncio.Event()

        async def hold(*args: object) -> Record:
            await gate.wait()
            return call("ask_access")

        api.chat.side_effect = hold
        deliver = AsyncMock()
        d = Dispatcher(Reader(s, api), deliver)
        with s.db:
            for _i in range(4):
                s.save(sample())
        d.schedule()
        assert len(d.running) == 3
        c = sample()
        c.urgency = "urgent"
        with s.db:
            s.save(c)
        d.schedule()
        assert 5 in d.running
        with s.db:
            s.save(c)
        gate.set()
        await asyncio.gather(*d.running.values())
        assert deliver.await_count == 3

    asyncio.run(run())
