from pathlib import Path

import pytest

from dwelly.models import Case
from dwelly.store import Store


def test_store(tmp_path: Path) -> None:
    path = str(tmp_path / "db")
    s = Store(path, "a")
    c = Case(topic="lock")
    c.pause("reason")
    with s.db:
        s.save(c)
    s.db.close()
    s = Store(path, "a")
    assert s.get(1) == c
    s.decide(1, 1, c.hold, "answer")
    with pytest.raises(ValueError):
        s.decide(1, 1, c.hold, "again")
    assert s.get(1).instruction == "answer"
    with pytest.raises(ValueError):
        Store(path, "b")


def test_staff_link_keeps_target_on_hold() -> None:
    from tests.test_agent import sample

    s = Store(":memory:", "demo")
    a, b = sample(), sample()
    b.history[0].id = "other"
    for c in (a, b):
        c.history[0].role = "tenant"
        c.pause("ambiguous")
        with s.db:
            s.save(c)
    with pytest.raises(ValueError):
        s.link(b.id, b.revision, b.hold, a.id, 99)
    s.link(b.id, b.revision, b.hold, a.id, a.revision)
    assert s.get(b.id).status == "closed"
    assert s.get(a.id).hold and len(s.get(a.id).history) == 2


def test_store_transaction_and_queries() -> None:
    from dwelly.mock.mailbox import Inbound, Mailbox
    from dwelly.models import Message
    from tests.mock.test_mailbox import MAIL

    s = Store(":memory:", "demo")
    m = Message.model_validate(Mailbox().append(Inbound.model_validate(MAIL)))
    s.ingest([m], "p1")
    with s.db:
        s.save(Case(topic="lock"))
        s.record_attempt("ref", 1, "ask_access", {"text": "question"})
    with pytest.raises(RuntimeError), s.db:
        assert s.claim(m.id)
        assert s.record_receipt("ref", "out")
        raise RuntimeError("abort")
    assert s.has_uncertain(1) and not s.has_uncertain(2)
    assert s.uncertain_ids() == {1}
    with s.db:
        assert s.claim(m.id) and not s.claim(m.id)
        assert s.record_receipt("ref", "out") and not s.record_receipt("ref", "other")
        s.event(1, "receipt", "out")
    assert not s.has_uncertain()
    assert s.events(1) == [("receipt", "out")]
    s.log_call(1, "a", {"stage": "case"})
    s.log_call(0, "b", {"stage": "triage"})
    assert s.usage(1) == [{"id": "a", "case": 1, "stage": "case"}]
    assert len(s.usage()) == 2 and len(s.usage(0)) == 1


def test_case_transitions_and_hold_revisions() -> None:
    s = Store(":memory:", "demo")
    c = Case(topic="lock")
    c.pause("review")
    with s.db:
        s.save(c)
    assert (c.status, c.ready, c.hold) == ("needs_operator", False, "1-1")
    with s.db:
        s.save(c)
    assert s.get(1).hold == "1-2"
    c.wait("owner")
    assert (c.status, c.ready, c.reason, c.hold) == ("open", False, "owner", "")
    c.pause("review")
    c.close("resolved")
    assert (c.status, c.ready, c.reason, c.hold) == ("closed", False, "resolved", "")
    c.pause("review")
    c.resume()
    assert (c.status, c.ready, c.reason, c.hold) == ("open", True, "", "")
