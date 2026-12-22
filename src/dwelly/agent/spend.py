"""Quotes, approvals and authorisations of a case, read from its events: pure functions, no database.

The spend rules work on one list of events (`Store.case_events`): a contractor's latest recorded
quote, the largest approval recorded after it, and `authorisation_for`, the state check of the
`authorise_work` tool (may this contractor be told to do the work now?). `is_authorised` tells the
toolbox whether ordinary mail to a contractor still needs the go-ahead judge.
"""

from dataclasses import dataclass
from typing import Literal

from dwelly.agent.guards import format_amount
from dwelly.policy import approval_covers, spend_needs_approval
from dwelly.store.records import StoredApproval, StoredEvent, StoredQuote

Basis = Literal["within_limit", "landlord_approval", "operator_emergency"]


@dataclass(frozen=True)
class Authorisation:
    """Why work may go ahead: the amount authorised (None in an emergency without a quote) and the basis."""

    amount: float | None
    basis: Basis


def recorded_quotes(events: list[StoredEvent]) -> list[StoredQuote]:
    """The `quote` events as quotes, oldest first."""
    return [
        StoredQuote(e.seq, e.data["message_id"], e.data["contractor"], e.data["amount"])
        for e in events
        if e.kind == "quote"
    ]


def effective_approvals(events: list[StoredEvent]) -> list[StoredApproval]:
    """Every approval that counts, oldest first: the landlord's `approval` events and the operator's.

    Product decision: an operator `approve` decision is staff approving (e.g. the landlord agreed
    by phone). It approves its `amount`, or without one the quote recorded most recently before it;
    with neither it approves nothing. An operator `decline` cancels every approval recorded before it.
    """
    found: list[StoredApproval] = []
    latest_quote: float | None = None
    for e in events:
        if e.kind == "quote":
            latest_quote = e.data["amount"]
        elif e.kind == "approval":
            found.append(
                StoredApproval(
                    e.seq, e.data["message_id"], e.data["approver"], e.data["amount"]
                )
            )
        elif e.kind == "operator_decision" and e.data.get("kind") == "decline":
            found.clear()
        elif e.kind == "operator_decision" and e.data.get("kind") == "approve":
            amount = e.data.get("amount", latest_quote)
            if amount is not None:
                found.append(StoredApproval(e.seq, None, "operator", float(amount)))
    return found


def latest_quote_of(events: list[StoredEvent], contractor: str) -> StoredQuote | None:
    """The contractor's current quote, or None: the latest price, as first recorded.

    A quote restated at the same price (e.g. "£290 stands") is the same quote, so an approval or an
    authorisation given after its first recording still holds. A different price is a new quote.
    """
    quotes = [
        q for q in recorded_quotes(events) if q.contractor.lower() == contractor.lower()
    ]
    if not quotes:
        return None
    current = quotes[-1]
    for earlier in reversed(quotes[:-1]):
        if earlier.amount != current.amount:
            break
        current = earlier
    return current


def quote_and_approval_for(
    events: list[StoredEvent], contractor: str
) -> tuple[float | None, float | None]:
    """The contractor's latest quote and the largest approval recorded after it; (None, None) without a quote."""
    latest = latest_quote_of(events, contractor)
    if latest is None:
        return None, None
    later = [a.amount for a in effective_approvals(events) if a.seq > latest.seq]
    return latest.amount, max(later, default=None)


def operator_approves(events: list[StoredEvent]) -> bool:
    """The latest operator decision is an explicit `approve` (an `instruction` is not one)."""
    decisions = [e for e in events if e.kind == "operator_decision"]
    return bool(decisions) and decisions[-1].data.get("kind") == "approve"


def authorisation_for(
    events: list[StoredEvent], contractor: str, limit: float | None, emergency: bool
) -> Authorisation | str:
    """May `contractor` be told to do the work now? An `Authorisation`, or the refusal text for the model.

    Allowed: an emergency whose latest operator decision is an explicit `approve` (no quote needed);
    the contractor's latest quote within `limit`; or an approval recorded after that quote that
    covers it (the landlord's, or an operator `approve`).
    """
    quote, approved = quote_and_approval_for(events, contractor)
    if emergency and operator_approves(events):
        return Authorisation(quote, "operator_emergency")
    if quote is None:
        return (
            f"Refused: no quote from {contractor} is recorded, so the cost is unknown. Ask for "
            "the price first (send_email), then record_quote; authorise the work after that."
        )
    if limit is not None and not spend_needs_approval(quote, limit):
        return Authorisation(quote, "within_limit")
    if approved is not None and approval_covers(approved, quote):
        return Authorisation(quote, "landlord_approval")
    if limit is None:
        return (
            "Refused: the property's approval limit is unknown, so work cannot be "
            "authorised. Use hand_over."
        )
    given = [a.amount for a in effective_approvals(events)]
    if given:
        return (
            f"Refused: the recorded approval of £{format_amount(max(given))} does not cover "
            f"the current quote of £{format_amount(quote)} (the quote is newer or higher). "
            "Ask the landlord to approve the current quote, then record_approval."
        )
    return (
        f"Refused: the quote of £{format_amount(quote)} is above the property's limit of "
        f"£{format_amount(limit)} and no approval is recorded. Do not authorise the work yet: "
        "ask the landlord, then record_approval."
    )


def is_authorised(events: list[StoredEvent], contractor: str) -> bool:
    """An `authorised` event for the contractor exists after its latest quote (any, without a quote)."""
    latest = latest_quote_of(events, contractor)
    since = latest.seq if latest else 0
    return any(
        e.kind == "authorised"
        and e.seq > since
        and e.data.get("contractor", "").lower() == contractor.lower()
        for e in events
    )


def authorised_text(name: str, authorisation: Authorisation) -> str:
    """The `authorised` event text: "Keyline, £290, basis: landlord approval"."""
    amount = authorisation.amount
    price = f"£{format_amount(amount)}" if amount is not None else "no quote"
    return f"{name}, {price}, basis: {authorisation.basis.replace('_', ' ')}"
