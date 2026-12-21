import asyncio
from unittest.mock import AsyncMock

from dwelly.infrastructure.store import Store
from dwelly.mock.chat import scripted
from dwelly.mock.mailbox import Mailbox
from dwelly.mock.models import Inbound
from dwelly.orchestration.mailbox import Reader
from tests.mock.samples import MAIL
from tests.samples import incoming_message


def test_threads() -> None:
    s = Store(":memory:", "test")
    box = Mailbox()
    api = AsyncMock()
    api.contacts.return_value = [box.contacts[0].wire()]
    api.chat.side_effect = lambda stage, payload, cid: scripted(payload)
    reader = Reader(s, api)
    for payload in [
        dict(MAIL, text="lock broken"),
        dict(MAIL, text="lock follow up"),
        dict(MAIL, text="cat", in_reply_to="msg_1"),
    ]:
        box.append(Inbound.model_validate(payload))
        api.page.return_value = {
            "messages": [m.wire() for m in box.messages.values()],
            "cursor": "end",
            "next_cursor": None,
        }
        asyncio.run(reader.sync())
    assert len(s.cases()) == 2 and len(s.get(1).history) == 2
    assert not s.mail(True)


def test_match_without_storage() -> None:
    from dwelly.agent.schemas import Issue
    from dwelly.orchestration.triage import match_issue
    from tests.samples import sample

    case = sample()
    case.id = 4
    case.property_id = "flat"
    msg = incoming_message()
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
