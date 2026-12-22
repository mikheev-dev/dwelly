"""Pure decisions of the mailbox sync: what to do when a poll fails."""

import pytest

from dwelly.mail.api import ApiError
from dwelly.mail.sync import Decision, SyncTiming, backoff_delay, decide_failure

TIMING = SyncTiming(interval_s=2.0, backoff_base_s=2.0, backoff_cap_s=30.0)


def error(status: int | None, code: str) -> ApiError:
    return ApiError("GET /messages", status, code, "message")


def test_422_with_a_saved_cursor_means_resync_now() -> None:
    decision = decide_failure(error(422, "validation_failed"), True, 1, TIMING)
    assert decision == Decision("resync", 0)


def test_422_without_a_cursor_is_retried_with_backoff() -> None:
    decision = decide_failure(error(422, "validation_failed"), False, 1, TIMING)
    assert decision == Decision("retry", 2.0)


@pytest.mark.parametrize("status", [401, 403])
def test_auth_errors_are_fatal(status: int) -> None:
    decision = decide_failure(error(status, "unauthorized"), True, 1, TIMING)
    assert decision.action == "fatal"


@pytest.mark.parametrize(
    "failing",
    [error(200, "bad_response"), error(503, "unavailable"), error(None, "transport")],
)
def test_other_failures_are_retried(failing: ApiError) -> None:
    assert decide_failure(failing, True, 1, TIMING).action == "retry"


def test_backoff_doubles_and_is_capped() -> None:
    failing = error(503, "unavailable")
    delays = [
        decide_failure(failing, True, n, TIMING).delay_s for n in (1, 2, 3, 4, 5, 6)
    ]
    assert delays == [2.0, 4.0, 8.0, 16.0, 30.0, 30.0]


def test_a_422_without_a_cursor_in_use_is_retried() -> None:
    # `has_cursor` is the cursor the failed poll used, so the handler needs no database read.
    assert decide_failure(
        error(422, "validation_failed"), False, 3, TIMING
    ) == Decision("retry", 8.0)


def test_backoff_delay_is_shared_with_database_errors() -> None:
    assert [backoff_delay(n, TIMING) for n in (1, 2, 6)] == [2.0, 4.0, 30.0]
