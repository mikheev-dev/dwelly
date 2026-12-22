"""Which operator decisions the system carries out itself (no model): `staff_actions`."""

from dwelly.agent.staff import staff_actions
from dwelly.store.records import StoredEvent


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
    assert [e.seq for e in staff_actions(events)] == [2, 3]


def test_other_decisions_are_left_for_the_model() -> None:
    events = [
        event(1, "operator_decision", "instruction"),
        event(2, "operator_decision", "approve"),
        event(3, "operator_decision", "decline"),
        event(4, "decision"),
    ]
    assert staff_actions(events) == []


def test_a_carried_out_decision_is_not_taken_again() -> None:
    events = [
        event(2, "operator_decision", "send_text"),
        event(3, "send_started", decision_seq=2),
        event(4, "operator_decision", "close"),
        event(5, "close", decision_seq=4),
        event(6, "email"),  # a new email reopened the case later
    ]
    assert staff_actions(events) == []


def test_close_waits_for_the_model_when_news_came_after_it() -> None:
    events = [
        event(2, "operator_decision", "close"),
        event(3, "email"),
    ]
    assert staff_actions(events) == []


def test_send_text_is_still_sent_when_news_came_after_it() -> None:
    events = [
        event(2, "operator_decision", "send_text"),
        event(3, "email"),
    ]
    assert [e.seq for e in staff_actions(events)] == [2]
