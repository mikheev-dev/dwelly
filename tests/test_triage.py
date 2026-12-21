import asyncio
from unittest.mock import AsyncMock

from dwelly.mailbox import Reader
from dwelly.mock.chat import scripted
from dwelly.mock.mailbox import Inbound, Mailbox
from dwelly.store import Store
from tests.mock.test_mailbox import MAIL


def test_threads() -> None:
    s = Store(":memory:", "test")
    box = Mailbox()
    api = AsyncMock()
    api.contacts.return_value = [box.contacts[0]]
    api.chat.side_effect = lambda stage, payload, cid: scripted(payload)
    reader = Reader(s, api)
    for payload in [
        dict(MAIL, text="lock broken"),
        dict(MAIL, text="lock follow up"),
        dict(MAIL, text="cat", in_reply_to="msg_1"),
    ]:
        box.append(Inbound.model_validate(payload))
        api.page.return_value = {
            "messages": list(box.messages.values()),
            "cursor": "end",
            "next_cursor": None,
        }
        asyncio.run(reader.sync())
    assert len(s.cases()) == 2 and len(s.get(1).history) == 2
    assert not s.mail(True)
