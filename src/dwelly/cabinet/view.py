"""Pure helpers of the cabinet: card ordering, sim-time texts, state labels and model cost.

No Streamlit and no database here, so unit tests import it freely. "Now" is always the
simulated time (`Store.sim_now`), never the wall clock.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime

from dwelly.mock.model_proxy import HAIKU, MAPPED_MODELS, cost_usd
from dwelly.store import URGENCIES

EVENT_LABELS = {
    "handover": "Agent stopped",
    "note": "Note",
    "operator_decision": "Operator decision",
    "take_over": "Operator took over",
    "not_suspicious": "Marked not suspicious",
    "quote": "Quote recorded",
    "approval": "Approval recorded",
    "send_started": "Sending started",
    "sent": "Email sent",
    "send_failed": "Send failed",
    "tool_refused": "Tool refused",
}


@dataclass(frozen=True)
class CaseCard:
    """One case as the overview shows it. `last_activity` is the sim time of its latest event."""

    id: int
    title: str
    urgency: str
    status: str
    summary: str
    deadline: datetime | None
    waiting_for: str | None
    last_activity: datetime | None
    quote_amount: float | None


@dataclass(frozen=True)
class UsageRow:
    """Model calls summed for one model and purpose, with the estimated cost in USD."""

    model: str
    purpose: str
    calls: int
    prompt_tokens: int
    completion_tokens: int
    cost: float


def order_cards(cards: Iterable[CaseCard]) -> list[CaseCard]:
    """Needs a person first, then urgency, then the nearest deadline; closed cases last."""

    def key(card: CaseCard) -> tuple[int, int, int, int, float, int]:
        return (
            int(card.status == "closed"),
            int(card.status != "needs_operator"),
            URGENCIES.index(card.urgency),
            int(card.deadline is None),
            card.deadline.timestamp() if card.deadline else 0.0,
            card.id,
        )

    return sorted(cards, key=key)


def minutes_between(now: datetime, then: datetime) -> int:
    """Whole minutes from `then` to `now`, never negative (the sim clock may restart)."""
    return max(0, int((now - then).total_seconds() // 60))


def format_minutes(minutes: int) -> str:
    """`35 min`, `1 h`, `2 h 5 min`."""
    hours, rest = divmod(minutes, 60)
    if hours == 0:
        return f"{rest} min"
    return f"{hours} h" if rest == 0 else f"{hours} h {rest} min"


def ago_text(now: datetime | None, then: datetime | None) -> str:
    """`N min ago`, or an empty string when either time is unknown."""
    if now is None or then is None:
        return ""
    return f"{format_minutes(minutes_between(now, then))} ago"


def waiting_text(card: CaseCard, now: datetime | None) -> str | None:
    """`waiting for landlord, 35 min` for a waiting case; None otherwise."""
    if card.status != "waiting" or not card.waiting_for:
        return None
    since = (
        minutes_between(now, card.last_activity) if now and card.last_activity else 0
    )
    return f"waiting for {card.waiting_for}, {format_minutes(since)}"


def deadline_text(card: CaseCard, now: datetime | None) -> str | None:
    """`due in 1 h 10 min` or `overdue by 20 min`; None without a deadline or a clock."""
    if card.deadline is None or now is None:
        return None
    if card.deadline >= now:
        return f"due in {format_minutes(minutes_between(card.deadline, now))}"
    return f"overdue by {format_minutes(minutes_between(now, card.deadline))}"


def state_label(card: CaseCard) -> str:
    """A short state for the card: who has the case and what it waits for."""
    if card.status == "needs_operator":
        return "Handed to a person"
    if card.status == "manual":
        return "Taken over by a person"
    if card.status == "closed":
        return "Closed"
    if card.status == "waiting":
        if card.quote_amount is not None and card.waiting_for == "landlord":
            return f"Approval of £{card.quote_amount:g}"
        return "Question sent"
    return "Agent is working"


def event_label(kind: str) -> str:
    """A friendly name for an event kind; an unknown kind is shown as it is."""
    return EVENT_LABELS.get(kind, kind)


def call_cost(model: str, prompt_tokens: int, completion_tokens: int) -> float:
    """Estimated USD of one call, from the mock's price table (other ids are priced as Haiku, as the mock serves them)."""
    return cost_usd(MAPPED_MODELS.get(model, HAIKU), prompt_tokens, completion_tokens)


def aggregate_usage(calls: Iterable[tuple[str, str, int, int]]) -> list[UsageRow]:
    """Sum (model, purpose, prompt tokens, completion tokens) rows per model and purpose."""
    totals: dict[tuple[str, str], list[int]] = {}
    for model, purpose, prompt, completion in calls:
        entry = totals.setdefault((model, purpose), [0, 0, 0])
        entry[0] += 1
        entry[1] += prompt
        entry[2] += completion
    return [
        UsageRow(
            model, purpose, n, prompt, completion, call_cost(model, prompt, completion)
        )
        for (model, purpose), (n, prompt, completion) in sorted(totals.items())
    ]
