"""Quotes and approvals from a case's events (`agent.spend`), pure: the operator-approval rule included."""

from dwelly.agent.spend import (
    effective_approvals,
    quote_and_approval_for,
    recorded_quotes,
)
from dwelly.store.records import StoredEvent

KEYLINE = "jobs@keyline.example"
ROWAN = "office@rowanelectrical.example"
PETER = "peter@lindqvist.example"


def quote(seq: int, amount: float, contractor: str = KEYLINE) -> StoredEvent:
    data = {"message_id": f"m{seq}", "contractor": contractor, "amount": amount}
    return StoredEvent(seq, 1, "quote", "", data)


def approval(seq: int, amount: float) -> StoredEvent:
    data = {"message_id": f"m{seq}", "approver": PETER, "amount": amount}
    return StoredEvent(seq, 1, "approval", "", data)


def decision(seq: int, kind: str, **data: object) -> StoredEvent:
    return StoredEvent(seq, 1, "operator_decision", "", {"kind": kind, **data})


def test_quotes_and_landlord_approvals_come_from_their_events_in_order() -> None:
    events = [quote(5, 240.0), approval(6, 240.0), quote(7, 260.0)]
    assert [(q.message_id, q.amount) for q in recorded_quotes(events)] == [
        ("m5", 240.0),
        ("m7", 260.0),
    ]
    assert [
        (a.message_id, a.approver, a.amount) for a in effective_approvals(events)
    ] == [("m6", PETER, 240.0)]


def test_operator_approval_counts_as_an_approval_of_the_current_quote() -> None:
    events = [
        quote(5, 240.0),
        decision(6, "approve"),
        decision(7, "decline"),
        quote(8, 260.0),
        decision(9, "approve", amount=300),
    ]
    approvals = effective_approvals(events)
    assert [(a.approver, a.amount) for a in approvals] == [
        ("operator", 240.0),
        ("operator", 300.0),
    ]
    assert approvals[0].message_id is None


def test_an_operator_approval_without_a_quote_is_ignored() -> None:
    assert effective_approvals([decision(1, "approve")]) == []


def test_quote_and_approval_for_take_the_contractors_latest_quote_and_a_later_approval() -> (
    None
):
    events = [
        quote(1, 240.0),
        approval(2, 240.0),
        quote(3, 260.0),  # a new quote: the old approval no longer covers it
        quote(4, 90.0, contractor=ROWAN),
    ]
    assert quote_and_approval_for(events, KEYLINE.upper()) == (260.0, None)
    assert quote_and_approval_for([*events, approval(5, 300.0)], KEYLINE) == (
        260.0,
        300.0,
    )
    assert quote_and_approval_for(events, ROWAN) == (90.0, None)
    assert quote_and_approval_for(events, "nobody@example.com") == (None, None)
