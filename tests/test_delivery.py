import asyncio
import json
from unittest.mock import AsyncMock

from dwelly.delivery import Delivery
from dwelly.mailbox import Reader
from dwelly.mock.mailbox import Inbound, Mailbox, Outbound
from dwelly.models import Message
from dwelly.store import Store
from dwelly.tools import Action
from tests.mock.test_mailbox import MAIL
from tests.test_agent import sample


def test_recovery() -> None:
    c = sample()
    c.history[0].role = "tenant"
    c.history[0].id = "msg_1"
    store = Store(":memory:", "demo")
    with store.db:
        store.save(c)
    api = AsyncMock()
    api.page.return_value = {"messages": [], "cursor": "a", "next_cursor": None}
    api.send.side_effect = TimeoutError()
    delivery = Delivery(Reader(store, api))
    asyncio.run(
        delivery.send(c, Action(name="ask_access", source="msg_1", reason="access"))
    )
    assert store.get(1).hold
    box = Mailbox()
    box.append(Inbound.model_validate(MAIL))
    payload = json.loads(store.uncertain()[0]["payload"])
    m = box.append(Outbound.model_validate(payload))
    store.ingest([Message.model_validate(m)], "b")
    delivery.reconcile()
    delivery.reconcile()
    assert len(store.get(1).history) == 2 and store.get(1).ready
    api.send.assert_awaited_once()
