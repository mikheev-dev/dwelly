from datetime import UTC, datetime
from decimal import Decimal

from dwelly.policy import deadline, needs_approval, urgency


def test_policy() -> None:
    day = datetime(2026, 1, 12, 9, 2, tzinfo=UTC)
    assert deadline(day, urgency("front door won't lock", day)).hour == 13
    assert deadline(day, "routine").day == 13
    for text in ("fire", "no heating", "water is coming through", "gas leak"):
        assert urgency(text, day) == "emergency"
    assert not needs_approval(Decimal(200), Decimal(200), "GBP")
    assert needs_approval(Decimal("200.01"), Decimal(200), "GBP")
    assert needs_approval(Decimal(200), Decimal(200), "EUR")
