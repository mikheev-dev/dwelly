from datetime import UTC, datetime
from decimal import Decimal

from dwelly.domain.policy import deadline, needs_approval, urgency


def test_policy() -> None:
    day = datetime(2026, 1, 12, 9, 2, tzinfo=UTC)
    assert deadline(day, urgency("front door won't lock", day)).hour == 13
    assert deadline(day, "routine").day == 13
    for text in ("fire", "no heating", "water is coming through", "gas leak"):
        assert urgency(text, day) == "emergency"
    assert not needs_approval(Decimal(200), Decimal(200), "GBP")
    assert needs_approval(Decimal("200.01"), Decimal(200), "GBP")
    assert needs_approval(Decimal(200), Decimal(200), "EUR")


def test_triage_examples_follow_urgency_rules() -> None:
    from dwelly.agent.prompts import TRIAGE_PROMPT
    from dwelly.domain.policy import EMERGENCY, URGENT, WINTER_HEATING

    day = datetime(2026, 1, 1, tzinfo=UTC)
    for example in (*EMERGENCY, WINTER_HEATING):
        assert (
            example in TRIAGE_PROMPT and urgency(example, day, "urgent") == "emergency"
        )
    for example in URGENT:
        assert example in TRIAGE_PROMPT and urgency(example, day) == "urgent"
        assert urgency(example, day, "emergency") == "emergency"
    assert urgency(WINTER_HEATING, day.replace(month=7)) == "routine"
