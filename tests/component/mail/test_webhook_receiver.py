"""The agent's webhook route: signature check, answers, wake."""

import asyncio
import json
from typing import Any

import pytest
from aiohttp.test_utils import TestClient, TestServer

from dwelly.mail.api import ApiError
from dwelly.mail.poller import PollTiming
from dwelly.mail.webhook import (
    SIGNATURE_HEADER,
    TIMESTAMP_HEADER,
    WEBHOOK_PATH,
    WebhookReceiver,
    sign,
)
from dwelly.mail.wire import PingResult, Subscribed, Subscription

SECRET = "whsec_test"


def event(kind: str = "message.received") -> bytes:
    data = {"message_id": "msg_1", "thread_id": "thr_1"} if kind != "ping" else {}
    body = {"id": "evt_1", "type": kind, "created_at": "2026-04-13T09:00:00.000Z"}
    return json.dumps(body | {"data": data}).encode()


def signed(body: bytes, secret: str = SECRET) -> dict[str, str]:
    return {
        TIMESTAMP_HEADER: "1767225600",
        SIGNATURE_HEADER: sign(secret, "1767225600", body),
    }


async def post(receiver: WebhookReceiver, body: bytes, headers: dict[str, str]) -> int:
    async with TestClient(TestServer(receiver.build())) as client:
        response = await client.post(WEBHOOK_PATH, data=body, headers=headers)
        return response.status


async def test_good_signature_wakes_and_answers_200() -> None:
    woken: list[bool] = []
    receiver = WebhookReceiver(lambda: woken.append(True))
    receiver.secret = SECRET
    body = event()
    assert await post(receiver, body, signed(body)) == 200
    assert woken == [True]


async def test_bad_signature_is_401_and_does_not_wake() -> None:
    woken: list[bool] = []
    receiver = WebhookReceiver(lambda: woken.append(True))
    receiver.secret = SECRET
    body = event()
    assert await post(receiver, body, signed(body, "whsec_wrong")) == 401
    assert await post(receiver, body, {}) == 401
    assert woken == []


async def test_ping_is_200_without_waking() -> None:
    woken: list[bool] = []
    receiver = WebhookReceiver(lambda: woken.append(True))
    receiver.secret = SECRET
    body = event("ping")
    assert await post(receiver, body, signed(body)) == 200
    assert woken == []


async def test_before_registration_ping_passes_and_mail_event_is_retried() -> None:
    woken: list[bool] = []
    receiver = WebhookReceiver(lambda: woken.append(True))
    assert await post(receiver, event("ping"), {}) == 200
    assert await post(receiver, event(), {}) == 503
    assert woken == []


async def test_garbage_body_is_400() -> None:
    receiver = WebhookReceiver(lambda: None)
    receiver.secret = SECRET
    assert await post(receiver, b"nope", signed(b"nope")) == 400


async def test_an_unknown_event_type_is_200_and_wakes_nothing() -> None:
    woken: list[bool] = []
    receiver = WebhookReceiver(lambda: woken.append(True))
    receiver.secret = SECRET
    body = event("message.deleted")
    assert await post(receiver, body, signed(body)) == 200
    assert woken == []


async def test_a_bad_signature_is_401_even_when_the_body_is_garbage() -> None:
    receiver = WebhookReceiver(lambda: None)
    receiver.secret = SECRET
    assert await post(receiver, b"nope", {}) == 401  # signature first, parse after


URL = "http://agent:8091/webhooks/mail"


def subscription(url: str = URL, secret: str = "whsec_1") -> Subscription:
    return Subscription(
        id="sub_1", url=url, secret=secret, created_at="2026-04-13T09:00:00.000Z"
    )


class FakeSubscriptions:
    """Stands in for `MailboxApi`'s subscription calls; `failures` are raised first, in order."""

    def __init__(
        self,
        current: Subscription | None = None,
        failures: list[ApiError] | None = None,
    ) -> None:
        self.current = current
        self.failures = failures or []
        self.posted: list[str] = []

    async def current_subscription(self) -> Subscription | None:
        if self.failures:
            raise self.failures.pop(0)
        return self.current

    async def subscribe(self, url: str) -> Subscribed:
        self.posted.append(url)
        self.current = subscription(url, f"whsec_new{len(self.posted)}")
        return Subscribed(
            subscription=self.current,
            ping=PingResult(delivered=True, http_status=200, error=None),
        )


def api_error(status: int | None) -> ApiError:
    return ApiError("GET /subscriptions", status, "unavailable", "scripted")


async def test_register_reuses_a_subscription_with_the_same_url() -> None:
    api: Any = FakeSubscriptions(current=subscription())
    receiver = WebhookReceiver(lambda: None)
    assert await receiver.register(api, URL)
    assert receiver.secret == "whsec_1"
    assert api.posted == []


async def test_register_makes_a_new_subscription_for_a_new_url() -> None:
    api: Any = FakeSubscriptions(current=subscription("http://old/webhooks/mail"))
    receiver = WebhookReceiver(lambda: None)
    assert await receiver.register(api, URL)
    assert api.posted == [URL]
    assert receiver.secret == "whsec_new1"


async def test_register_returns_false_on_an_api_error_and_never_raises() -> None:
    api: Any = FakeSubscriptions(failures=[api_error(503)])
    receiver = WebhookReceiver(lambda: None)
    assert not await receiver.register(api, URL)
    assert receiver.secret is None


async def test_run_retries_registration_after_an_api_error() -> None:
    api: Any = FakeSubscriptions(failures=[api_error(503), api_error(None)])
    receiver = WebhookReceiver(lambda: None)
    timing = PollTiming(backoff_base_s=0.01, backoff_cap_s=0.02)
    task = asyncio.create_task(receiver.run(api, URL, 0, timing))
    try:
        async with asyncio.timeout(2):
            while receiver.secret is None:
                await asyncio.sleep(0.01)
    finally:
        task.cancel()
    assert api.failures == []  # both failures were met, then it worked
    assert api.posted == [URL]


@pytest.mark.parametrize("status", [401, 403])
async def test_run_does_not_retry_a_rejected_key(status: int) -> None:
    api: Any = FakeSubscriptions(failures=[api_error(status)])
    receiver = WebhookReceiver(lambda: None)
    timing = PollTiming(backoff_base_s=0.01, backoff_cap_s=0.02)
    task = asyncio.create_task(receiver.run(api, URL, 0, timing))
    try:
        await asyncio.sleep(0.15)
        assert not task.done()  # the route stays up
        assert receiver.secret is None
        assert api.posted == []
    finally:
        task.cancel()
