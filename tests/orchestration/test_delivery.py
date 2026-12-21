import asyncio
from unittest.mock import AsyncMock

from dwelly.agent.schemas import Action
from dwelly.infrastructure.schemas import Message
from dwelly.infrastructure.store import Store
from dwelly.mock.mailbox import Mailbox
from dwelly.mock.models import Inbound, Outbound
from dwelly.orchestration.delivery import Delivery
from dwelly.orchestration.mailbox import Reader
from tests.mock.samples import MAIL
from tests.samples import sample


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
    payload = store.uncertain()[0]["payload"]
    m = box.append(Outbound.model_validate(payload))
    store.ingest([Message.model_validate(m.wire())], "b")
    delivery.reconcile()
    delivery.reconcile()
    assert len(store.get(1).history) == 2 and store.get(1).ready
    api.send.assert_awaited_once()


def test_staff_selects_only_exact_receipt() -> None:
    import pytest

    c = sample()
    c.pause("Uncertain delivery")
    store = Store(":memory:", "demo")
    payload = {"to": ["a@example.com"], "text": "Update ref 98"}
    with store.db:
        store.save(c)
        store.record_attempt("ref", 1, "ask_access", payload)
    box = Mailbox()
    for _i in range(2):
        box.append(Outbound.model_validate(payload))
    store.ingest(
        [Message.model_validate(m.wire()) for m in box.messages.values()], "p2"
    )
    delivery = Delivery(Reader(store, AsyncMock()))
    delivery.reconcile()
    assert store.uncertain()
    with pytest.raises(ValueError):
        delivery.select_receipt(1, c.revision, c.hold, "fake")
    delivery.select_receipt(1, c.revision, c.hold, "msg_1")
    assert not store.uncertain() and store.get(1).history[-1].id == "msg_1"
