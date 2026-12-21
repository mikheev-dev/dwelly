import pytest
from pydantic import ValidationError

from dwelly.mock.mailbox import Mailbox
from dwelly.mock.models import Contact, Inbound, MessageList, Outbound, Query
from tests.mock.samples import MAIL


def test_response_round_trip() -> None:
    box = Mailbox()
    first = box.append(Inbound.model_validate(MAIL))
    reply = box.append(
        Outbound(to=[first.sender.email], text="Access?", in_reply_to=first.id)
    )
    page = box.page(Query())
    data = page.wire()
    assert data["messages"][0]["from"] == MAIL["from"]
    assert "sender" not in data["messages"][0]
    assert data["messages"][0]["in_reply_to"] is None
    assert data["messages"][1]["headers"]["in_reply_to"] == first.headers.message_id
    assert data["messages"][1]["date"] == box.now.isoformat()
    assert data["next_cursor"] is None
    assert MessageList.model_validate(data).messages == [first, reply]


def test_reject_invalid_contracts() -> None:
    box = Mailbox()
    contact = box.contacts[0].wire()
    contact["properties"][0]["approval_limit"].pop("currency")
    with pytest.raises(ValidationError):
        Contact.model_validate(contact)
    page = box.page(Query()).wire()
    page.pop("next_cursor")
    with pytest.raises(ValidationError):
        MessageList.model_validate(page)
