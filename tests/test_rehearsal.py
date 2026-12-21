import asyncio
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from dwelly.agent.schemas import Issue, Routing
from dwelly.domain.policy import render
from dwelly.infrastructure.schemas import Message
from dwelly.infrastructure.store import Store
from dwelly.mock.chat import scripted
from dwelly.mock.mailbox import Mailbox
from dwelly.mock.models import Inbound, Query
from dwelly.orchestration.mailbox import Reader
from dwelly.orchestration.triage import TriageService
from tests.mock.samples import MAIL
from tests.samples import add, journey


def test_consent_evidence() -> None:
    c = journey("lock")
    add(c, "", "Please quote", "request_quote")
    add(c, "contractor", "£290 total")
    add(c, "", "Please approve", "request_approval")
    c.history[-1].email = "peter@lindqvist.example"
    s = Store(":memory:", "demo")
    with s.db:
        s.save(c)
    box = Mailbox()
    box.now = datetime(2027, 1, 1, tzinfo=UTC)
    owner = box.contacts[1].wire()
    msg = Message.model_validate(
        box.append(
            Inbound.model_validate(
                {
                    "from": {"email": owner["email"]},
                    "subject": "Re",
                    "text": "I decline.\n> I approve £290",
                }
            )
        ).wire()
    )
    msg.in_reply_to = c.history[-1].id
    s.ingest([msg], "p1")
    issue = Issue(
        case_id=1,
        topic="lock",
        urgency="routine",
        excerpt="I approve £290",
        review=False,
    )
    TriageService(s, AsyncMock()).apply(msg, owner, Routing(issues=[issue]))
    with pytest.raises(ValueError):
        render(s.get(1), "authorize", [])


def test_mixed_mail() -> None:
    s = Store(":memory:", "demo")
    box = Mailbox()
    api = AsyncMock()
    api.chat.side_effect = lambda stage, payload, cid: scripted(payload)
    api.contacts.side_effect = lambda email: [
        c.wire() for c in box.contacts if c.email == email
    ]
    for email, text in [
        (MAIL["from"]["email"], "My front door lock is broken"),
        (MAIL["from"]["email"], "Can I keep a cat?"),
        ("peter@lindqvist.example", "Explain my statement"),
        ("peter@lindqvist.example", "I dispute a payment"),
        ("unknown@example.com", "Rent for a reference"),
        ("auto@example.com", "Out of office"),
    ]:
        box.append(
            Inbound.model_validate(
                {"from": {"email": email}, "subject": "Enquiry", "text": text}
            )
        )
    api.page.return_value = box.page(Query()).wire()
    asyncio.run(Reader(s, api).sync())
    cases = {c.topic: c for c in s.cases()}
    assert len(cases) == 5 and cases["dispute"].hold and not cases["lock"].hold
    assert "rent" not in render(cases["reference"], "refuse", [])["text"].lower()
    assert not s.mail(True)


def test_rule_change(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from dwelly.domain.policy import HOURS, deadline

    path = str(tmp_path / "rules")
    store = Store(path, "new")
    c = journey("lock")
    c.urgency = "urgent"
    c.unanswered_since = datetime(2026, 4, 13, 9, 2, tzinfo=UTC)
    c.deadline = deadline(c.unanswered_since, c.urgency)
    assert c.deadline.hour == 13
    c.pause("review")
    with store.db:
        store.save(c)
    store.db.close()
    monkeypatch.setitem(HOURS, "urgent", 2)
    updated = Store(path, "new").get(1)
    assert (
        updated.deadline.hour == 11 and updated.hold and updated.revision > c.revision
    )
