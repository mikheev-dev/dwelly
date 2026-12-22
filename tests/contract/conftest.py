"""Shared fixtures for contract tests: a mock app with a fake clock and auth headers."""

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime

import pytest
from aiohttp import web

from dwelly.core.config import MockSettings
from dwelly.mock.mailbox import MockMailbox, SimClock, load_scenario
from dwelly.mock.server import create_app

API_KEY = "test-key"
CONTROL_KEY = "test-control"
START = datetime(2026, 4, 13, 9, 0, tzinfo=UTC)


class FakeMonotonic:
    """A monotonic clock the test moves by hand."""

    def __init__(self) -> None:
        self.value = 100.0

    def __call__(self) -> float:
        return self.value


@pytest.fixture
def monotonic() -> FakeMonotonic:
    return FakeMonotonic()


@pytest.fixture
def tick(monotonic: FakeMonotonic) -> Callable[[float], None]:
    """Let `seconds` of real time pass for the mock's simulated clock."""

    def move(seconds: float) -> None:
        monotonic.value += seconds

    return move


@pytest.fixture
def mailbox(monotonic: FakeMonotonic) -> MockMailbox:
    scenario = asyncio.run(load_scenario())
    clock = SimClock(START, 20, monotonic)
    return MockMailbox(scenario.agency, scenario.contacts, clock)


@pytest.fixture
def mock_app(mailbox: MockMailbox) -> web.Application:
    """A fresh mock server app over `mailbox`; build a TestServer from it."""
    settings = MockSettings(
        api_key=API_KEY, control_key=CONTROL_KEY, ANTHROPIC_API_KEY="fake-upstream"
    )
    return create_app(settings, mailbox, mailbox.clock)


@pytest.fixture
def mail_auth() -> dict[str, str]:
    """Headers with the valid mail API key."""
    return {"Authorization": f"Bearer {API_KEY}"}


@pytest.fixture
def control_auth() -> dict[str, str]:
    """Headers with the valid `/_mock/*` control key."""
    return {"Authorization": f"Bearer {CONTROL_KEY}"}


@pytest.fixture
def bearer() -> Callable[[str], dict[str, str]]:
    """Build headers for any key, e.g. a wrong one."""

    def make(key: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {key}"}

    return make
