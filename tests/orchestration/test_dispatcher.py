import asyncio
from unittest.mock import AsyncMock

import pytest

from dwelly.domain.models import Record
from dwelly.infrastructure.store import Store
from dwelly.orchestration.dispatcher import Dispatcher
from dwelly.orchestration.mailbox import Reader
from tests.samples import call, sample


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


def test_unexpected_error_holds_work() -> None:
    async def run() -> None:
        s = Store(":memory:", "demo")
        api = AsyncMock()
        api.chat.side_effect = AssertionError("unexpected")
        d = Dispatcher(Reader(s, api), AsyncMock())
        with s.db:
            s.save(sample())
        d.schedule()
        await d.changed.wait()
        d.schedule()
        assert s.get(1).hold and not d.running
        api.chat.assert_awaited_once()

    asyncio.run(run())


def test_sent_action_outcomes() -> None:
    from dwelly.agent.schemas import Action
    from dwelly.agent.tools import WRITES
    from dwelly.orchestration.dispatcher import stop

    for name in WRITES:
        c = sample()
        c.history[-1].action = name
        final = name in ("notify", "refuse")
        stop(
            c,
            Action(
                name="resolve" if final else "wait_for", source="m", reason="Evidence"
            ),
        )
        assert c.status == ("closed" if final else "open")
        assert not c.ready
        if name == "staff_reply":
            assert "staff follow-up" in c.reason
        elif not final:
            assert c.history[0].email in c.reason


def test_failure_logging_keeps_location_and_omits_private_data(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def run() -> None:
        s = Store(":memory:", "demo")
        api = AsyncMock()
        api.chat.side_effect = KeyError("private-email-body")
        d = Dispatcher(Reader(s, api), AsyncMock())
        c = sample()
        with s.db:
            s.save(c)
        await d.work(c)
        assert s.get(c.id).hold

    asyncio.run(run())
    assert "KeyError" in caplog.text and "dispatcher.py:" in caplog.text
    assert "private-email-body" not in caplog.text
