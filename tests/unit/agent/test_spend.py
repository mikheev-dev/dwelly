"""Quotes, approvals and authorisations from a case's events (`agent.spend`), pure: the operator rules included."""

from dwelly.agent.spend import (
    Authorisation,
    authorisation_for,
    authorised_text,
    effective_approvals,
    is_authorised,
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


# --- authorise_work: the state check -------------------------------------------------------------

LIMIT = 200.0


def authorised(seq: int, contractor: str = KEYLINE) -> StoredEvent:
    data = {"contractor": contractor, "amount": 240.0, "basis": "landlord_approval"}
    return StoredEvent(seq, 1, "authorised", "", data)


def authorise(
    events: list[StoredEvent], limit: float | None = LIMIT, emergency: bool = False
) -> Authorisation | str:
    return authorisation_for(events, KEYLINE, limit, emergency)


def test_a_quote_within_the_limit_is_authorised() -> None:
    assert authorise([quote(1, 150.0)]) == Authorisation(150.0, "within_limit")
    assert authorise([quote(1, 200.0)]) == Authorisation(200.0, "within_limit")


def test_a_quote_over_the_limit_needs_a_covering_approval_newer_than_the_quote() -> (
    None
):
    assert authorise([quote(1, 240.0), approval(2, 240.0)]) == Authorisation(
        240.0, "landlord_approval"
    )
    assert authorise([quote(1, 240.0), decision(2, "approve")]) == Authorisation(
        240.0, "landlord_approval"
    )  # the operator's approve counts as the landlord's


def test_over_the_limit_without_an_approval_is_refused() -> None:
    refusal = authorise([quote(1, 240.0)])
    assert isinstance(refusal, str) and refusal.startswith("Refused:")
    assert "240" in refusal and "200" in refusal and "record_approval" in refusal


def test_an_approval_does_not_cover_a_revised_quote() -> None:
    older = authorise([quote(1, 240.0), approval(2, 240.0), quote(3, 290.0)])
    smaller = authorise([quote(1, 290.0), approval(2, 240.0)])
    for refusal in (older, smaller):
        assert isinstance(refusal, str) and "does not cover" in refusal
        assert "290" in refusal


def test_a_restated_quote_at_the_same_price_keeps_the_approval() -> None:
    # Rehearsal 2026-12-22: Keyline restated "£290 stands" and the agent recorded it again after
    # Peter had approved £290; the work was refused. The same price restated is the same quote.
    restated = authorise([quote(1, 290.0), approval(2, 290.0), quote(3, 290.0)])
    assert not isinstance(restated, str) and restated.basis == "landlord_approval"


def test_without_a_quote_the_price_comes_first() -> None:
    refusal = authorise([])
    assert isinstance(refusal, str) and "price first" in refusal
    other = authorise([quote(1, 90.0, contractor=ROWAN)])  # another contractor's quote
    assert isinstance(other, str) and "price first" in other


def test_an_unknown_limit_is_refused_unless_an_approval_covers_the_quote() -> None:
    refusal = authorise([quote(1, 150.0)], limit=None)
    assert isinstance(refusal, str) and "limit is unknown" in refusal
    assert authorise([quote(1, 150.0), approval(2, 150.0)], limit=None) == (
        Authorisation(150.0, "landlord_approval")
    )


def test_an_emergency_with_an_operator_approve_needs_no_quote() -> None:
    told = [decision(1, "approve")]
    assert authorise(told, emergency=True) == Authorisation(None, "operator_emergency")
    assert authorise([quote(1, 400.0), *[decision(2, "approve")]], emergency=True) == (
        Authorisation(400.0, "operator_emergency")
    )


def test_an_emergency_without_an_operator_instruction_is_refused() -> None:
    assert isinstance(authorise([], emergency=True), str)
    declined = [decision(1, "approve"), decision(2, "decline")]
    assert isinstance(authorise(declined, emergency=True), str)  # the latest decides


def test_an_operator_instruction_without_a_quote_outside_an_emergency_is_refused() -> (
    None
):
    refusal = authorise([decision(1, "instruction")])
    assert isinstance(refusal, str) and "price first" in refusal


def test_authorised_means_an_authorised_event_after_the_contractors_latest_quote() -> (
    None
):
    assert not is_authorised([quote(1, 240.0)], KEYLINE)
    assert is_authorised([quote(1, 240.0), authorised(2)], KEYLINE.upper())
    assert not is_authorised([authorised(1), quote(2, 290.0)], KEYLINE)  # a new quote
    assert not is_authorised([quote(1, 90.0), authorised(2, ROWAN)], KEYLINE)
    assert is_authorised([authorised(1)], KEYLINE)  # an emergency without a quote


def test_the_authorised_text_names_the_contractor_amount_and_basis() -> None:
    text = authorised_text("Keyline", Authorisation(290.0, "landlord_approval"))
    assert text == "Keyline, £290, basis: landlord approval"
    text = authorised_text("Brookside", Authorisation(None, "operator_emergency"))
    assert text == "Brookside, no quote, basis: operator emergency"


# --- phase 6e: decline cancels, only `approve` opens the emergency exception --------------------


def test_an_operator_decline_cancels_the_approvals_recorded_before_it() -> None:
    events = [quote(1, 240.0), approval(2, 240.0), decision(3, "decline")]
    assert effective_approvals(events) == []
    assert authorise(events) != Authorisation(240.0, "landlord_approval")
    assert isinstance(authorise(events), str)
    later = [*events, approval(4, 240.0)]  # a fresh approval after the decline counts
    assert authorise(later) == Authorisation(240.0, "landlord_approval")


def test_an_emergency_without_quote_needs_an_explicit_operator_approve() -> None:
    assert isinstance(authorise([decision(1, "instruction")], emergency=True), str)
    assert authorise([decision(1, "approve")], emergency=True) == Authorisation(
        None, "operator_emergency"
    )
    assert isinstance(authorise([decision(1, "decline")], emergency=True), str)
