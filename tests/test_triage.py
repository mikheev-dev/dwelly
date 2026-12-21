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


def test_match_without_storage() -> None:
    from dwelly.models import Message
    from dwelly.triage import Issue, match_issue
    from tests.test_agent import sample

    case = sample()
    case.id = 4
    case.property_id = "flat"
    msg = Message.model_validate(Mailbox().append(Inbound.model_validate(MAIL)))
    issue = Issue(
        topic="lock", case_id=4, urgency="urgent", excerpt="broken", review=False
    )
    tenant = {"role": "tenant"}
    valid = match_issue(issue, [case], tenant, {"id": "flat"}, msg)
    assert valid.case is case and not valid.review and not valid.neighbours
    for contact, prop in [(tenant, {"id": "wrong"}), ({}, {})]:
        rejected = match_issue(issue, [case], contact, prop, msg)
        assert not rejected.case and rejected.review and rejected.neighbours == [case]
    contractor = {"role": "contractor"}
    check = match_issue(issue, [case], contractor, {}, msg)
    assert check.case is case and check.review
    assert not issue.review and not case.hold
    msg.sender.email = case.history[0].email
    msg.thread_id = case.history[0].thread
    assert not match_issue(issue, [case], contractor, {}, msg).review
    issue.case_id = 0
    assert match_issue(issue, [case], tenant, {}, msg).review
    case.close("resolved")
    assert not match_issue(issue, [case], tenant, {}, msg).review
    issue.case_id = 999
    assert match_issue(issue, [case], tenant, {}, msg).review
