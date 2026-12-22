"""Quotes and approvals of a case, read from its events: pure functions, no database.

The spend guard needs two numbers for a send to a contractor: that contractor's latest recorded
quote and the largest approval recorded after it. Both come from one list of events
(`Store.case_events`), so a check reads the events once.
"""

from dwelly.store.records import StoredApproval, StoredEvent, StoredQuote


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
    with neither it approves nothing.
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
        elif e.kind == "operator_decision" and e.data.get("kind") == "approve":
            amount = e.data.get("amount", latest_quote)
            if amount is not None:
                found.append(StoredApproval(e.seq, None, "operator", float(amount)))
    return found


def quote_and_approval_for(
    events: list[StoredEvent], contractor: str
) -> tuple[float | None, float | None]:
    """The contractor's latest quote and the largest approval recorded after it; (None, None) without a quote."""
    quotes = [
        q for q in recorded_quotes(events) if q.contractor.lower() == contractor.lower()
    ]
    if not quotes:
        return None, None
    latest = quotes[-1]
    later = [a.amount for a in effective_approvals(events) if a.seq > latest.seq]
    return latest.amount, max(later, default=None)
