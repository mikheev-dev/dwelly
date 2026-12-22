"""`dwelly check` against a running server (the mock or the live one): never part of the default run.

Run: `BASE_URL=http://127.0.0.1:8090 API_KEY=mocked uv run pytest -q -m smoke tests/smoke`.
One cheap chat call (the triage model, Haiku by default).
"""

import os

import pytest

from dwelly.check import SmokeCheck
from dwelly.core.config import ApiSettings


async def test_the_server_answers_every_check() -> None:
    if not os.environ.get("BASE_URL") or not os.environ.get("API_KEY"):
        pytest.fail("set BASE_URL and API_KEY (the smoke test talks to a real server)")
    results = await SmokeCheck(ApiSettings.load()).run()
    failed = [r.line() for r in results if r.status == "FAIL"]
    assert not failed, "\n".join(failed)
