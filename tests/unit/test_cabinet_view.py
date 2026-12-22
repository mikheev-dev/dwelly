"""Pure view helpers of the cabinet: ordering, sim-time texts, state labels, cost."""

from datetime import UTC, datetime, timedelta

import pytest

from dwelly.cabinet.view import (
    CaseCard,
    UsageRow,
    aggregate_usage,
    call_cost,
    deadline_text,
    format_minutes,
    order_cards,
    state_label,
    waiting_text,
)
from dwelly.mock.model_proxy import PRICES

NOW = datetime(2026, 4, 13, 12, 0, tzinfo=UTC)


def card(case_id: int = 1, **changes: object) -> CaseCard:
    fields: dict[str, object] = {
        "id": case_id,
        "title": "Leak",
        "urgency": "routine",
        "status": "open",
        "summary": "",
        "deadline": None,
        "waiting_for": None,
        "last_activity": None,
        "quote_amount": None,
    }
    return CaseCard(**(fields | changes))  # type: ignore[arg-type]


@pytest.mark.unit
def test_cards_need_operator_first_then_urgency_then_deadline() -> None:
    soon = NOW + timedelta(hours=1)
    later = NOW + timedelta(hours=5)
    cards = [
        card(1, urgency="emergency"),
        card(2, urgency="routine", status="needs_operator"),
        card(3, urgency="urgent", status="needs_operator", deadline=later),
        card(4, urgency="urgent", status="needs_operator", deadline=soon),
        card(5, urgency="urgent", deadline=later),
        card(6, urgency="urgent", deadline=soon),
        card(7, urgency="urgent"),
    ]
    assert [c.id for c in order_cards(cards)] == [4, 3, 2, 1, 6, 5, 7]


@pytest.mark.unit
def test_closed_cases_go_last() -> None:
    cards = [card(1, status="closed", urgency="emergency"), card(2)]
    assert [c.id for c in order_cards(cards)] == [2, 1]


@pytest.mark.unit
@pytest.mark.parametrize(
    ("minutes", "text"), [(0, "0 min"), (35, "35 min"), (60, "1 h"), (125, "2 h 5 min")]
)
def test_format_minutes(minutes: int, text: str) -> None:
    assert format_minutes(minutes) == text


@pytest.mark.unit
def test_waiting_text_uses_sim_now() -> None:
    waiting = card(
        status="waiting",
        waiting_for="landlord",
        last_activity=NOW - timedelta(minutes=35),
    )
    assert waiting_text(waiting, NOW) == "waiting for landlord, 35 min"
    assert waiting_text(card(), NOW) is None


@pytest.mark.unit
def test_waiting_text_never_negative_when_clock_is_behind() -> None:
    waiting = card(
        status="waiting", waiting_for="tenant", last_activity=NOW + timedelta(minutes=5)
    )
    assert waiting_text(waiting, NOW) == "waiting for tenant, 0 min"


@pytest.mark.unit
def test_deadline_text_due_and_overdue() -> None:
    assert deadline_text(card(), NOW) is None
    assert (
        deadline_text(card(deadline=NOW + timedelta(minutes=70)), NOW)
        == "due in 1 h 10 min"
    )
    assert (
        deadline_text(card(deadline=NOW - timedelta(minutes=20)), NOW)
        == "overdue by 20 min"
    )


@pytest.mark.unit
def test_state_labels() -> None:
    assert state_label(card(status="needs_operator")) == "Handed to a person"
    assert state_label(card(status="manual")) == "Taken over by a person"
    assert state_label(card(status="closed")) == "Closed"
    assert state_label(card(status="open")) == "Agent is working"
    assert state_label(card(status="waiting", waiting_for="tenant")) == "Question sent"
    assert (
        state_label(card(status="waiting", waiting_for="landlord", quote_amount=290))
        == "Approval of £290"
    )


@pytest.mark.unit
def test_call_cost_uses_the_mock_price_table() -> None:
    price_in, price_out = PRICES["claude-sonnet-5-5"]
    expected = (1000 * price_in + 500 * price_out) / 1_000_000
    assert call_cost("anthropic/claude-sonnet-5.5", 1000, 500) == pytest.approx(
        expected
    )


@pytest.mark.unit
def test_call_cost_other_ids_are_priced_as_haiku_like_the_mock() -> None:
    price_in, price_out = PRICES["claude-haiku-5-5"]
    assert call_cost("openai/gpt-5.6-luna", 1_000_000, 1_000_000) == pytest.approx(
        price_in + price_out
    )


@pytest.mark.unit
def test_aggregate_usage_groups_by_model_and_purpose() -> None:
    rows = aggregate_usage(
        [
            ("anthropic/claude-haiku-5.5", "triage", 100, 10),
            ("anthropic/claude-haiku-5.5", "triage", 200, 20),
            ("anthropic/claude-sonnet-5.5", "case", 1000, 100),
        ]
    )
    assert rows == [
        UsageRow(
            "anthropic/claude-haiku-5.5",
            "triage",
            2,
            300,
            30,
            call_cost("anthropic/claude-haiku-5.5", 300, 30),
        ),
        UsageRow(
            "anthropic/claude-sonnet-5.5",
            "case",
            1,
            1000,
            100,
            call_cost("anthropic/claude-sonnet-5.5", 1000, 100),
        ),
    ]
