"""Which operator decisions the system carries out itself (no model): `pending_code_decisions`.

Also `inbound_mail`, which picks the thread a system email (staff text, acknowledgement) answers.
"""

from datetime import timedelta

from dwelly.agent.outbox import inbound_mail
from dwelly.agent.staff import pending_code_decisions
from dwelly.store.records import CaseMail, StoredEvent
from tests.support import T0, build_message


def event(
    seq: int, kind: str, decision: str | None = None, **data: object
) -> StoredEvent:
    if decision is not None:
        data["kind"] = decision
    return StoredEvent(seq, 1, kind, f"text {seq}", dict(data))


def test_send_text_and_close_decisions_are_taken_in_order() -> None:
    events = [
        event(1, "email"),
        event(2, "operator_decision", "send_text"),
        event(3, "operator_decision", "close"),
    ]
    assert [e.seq for e in pending_code_decisions(events)] == [2, 3]


def test_other_decisions_are_left_for_the_model() -> None:
    events = [
        event(1, "operator_decision", "instruction"),
        event(2, "operator_decision", "approve"),
        event(3, "operator_decision", "decline"),
        event(4, "decision"),
    ]
    assert pending_code_decisions(events) == []


def test_a_carried_out_decision_is_not_taken_again() -> None:
    events = [
        event(2, "operator_decision", "send_text"),
        event(3, "send_started", decision_seq=2),
        event(4, "operator_decision", "close"),
        event(5, "close", decision_seq=4),
        event(6, "email"),  # a new email reopened the case later
    ]
    assert pending_code_decisions(events) == []


def test_close_waits_for_the_model_when_news_came_after_it() -> None:
    events = [
        event(2, "operator_decision", "close"),
        event(3, "email"),
    ]
    assert pending_code_decisions(events) == []


def test_send_text_is_still_sent_when_news_came_after_it() -> None:
    events = [
        event(2, "operator_decision", "send_text"),
        event(3, "email"),
    ]
    assert [e.seq for e in pending_code_decisions(events)] == [2]


# --- the thread a system email answers ------------------------------------------------------------


def test_inbound_mail_is_oldest_first_and_filtered_by_sender() -> None:
    mail = [
        CaseMail(build_message("a1", sender="aisha@example.com", date=T0), False, None),
        CaseMail(
            build_message("o1", direction="outbound", to="aisha@example.com"),
            False,
            None,
        ),
        CaseMail(
            build_message(
                "p1", sender="peter@example.com", date=T0 + timedelta(minutes=1)
            ),
            False,
            None,
        ),
        CaseMail(
            build_message(
                "a2", sender="aisha@example.com", date=T0 + timedelta(minutes=2)
            ),
            False,
            None,
        ),
    ]
    assert [m.id for m in inbound_mail(mail)] == ["a1", "p1", "a2"]
    assert [m.id for m in inbound_mail(mail, "AISHA@example.com")] == ["a1", "a2"]
    assert inbound_mail(mail, "nobody@example.com") == []
