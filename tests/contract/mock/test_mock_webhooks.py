"""The mock's subscriptions and webhook deliveries, as the spec's Webhooks section describes them."""

import json
import random
from dataclasses import dataclass, field
from datetime import UTC, datetime

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from dwelly.mail.webhook import (
    ATTEMPT_HEADER,
    EVENT_ID_HEADER,
    SIGNATURE_HEADER,
    TIMESTAMP_HEADER,
    verify,
)
from dwelly.mock.server import WEBHOOKS
from dwelly.mock.webhooks import MockWebhooks, WebhookFaults

NOW = datetime(2026, 4, 13, 9, 0, tzinfo=UTC)
AISHA = {"email": "aisha.rahman@example.com", "name": "Aisha Rahman"}


@dataclass
class Receiver:
    """A fake agent: records deliveries, answers with the next scripted status (default 200)."""

    statuses: list[int] = field(default_factory=list)
    seen: list[tuple[dict[str, str], bytes]] = field(default_factory=list)

    async def handle(self, request: web.Request) -> web.Response:
        self.seen.append((dict(request.headers), await request.read()))
        return web.Response(status=self.statuses.pop(0) if self.statuses else 200)

    def server(self) -> TestServer:
        app = web.Application()
        app.add_routes([web.post("/webhooks/mail", self.handle)])
        return TestServer(app)

    def events(self) -> list[dict[str, object]]:
        return [json.loads(body) for _, body in self.seen]


def url_of(server: TestServer) -> str:
    return f"http://127.0.0.1:{server.port}/webhooks/mail"


async def test_subscribe_pings_signs_and_replaces(
    mock_app: web.Application, mail_auth: dict[str, str]
) -> None:
    receiver = Receiver()
    async with receiver.server() as target, TestClient(TestServer(mock_app)) as client:
        empty = await (await client.get("/subscriptions", headers=mail_auth)).json()
        assert empty == {"subscription": None}
        first = await client.post(
            "/subscriptions", json={"url": url_of(target)}, headers=mail_auth
        )
        assert first.status == 201
        body = await first.json()
        assert body["ping"] == {"delivered": True, "http_status": 200, "error": None}
        secret = body["subscription"]["secret"]
        headers, raw = receiver.seen[0]
        assert receiver.events()[0]["type"] == "ping"
        assert receiver.events()[0]["data"] == {}
        assert verify(secret, headers[TIMESTAMP_HEADER], raw, headers[SIGNATURE_HEADER])
        assert headers[EVENT_ID_HEADER] == receiver.events()[0]["id"]
        assert headers[ATTEMPT_HEADER] == "1"
        again = await (
            await client.post(
                "/subscriptions", json={"url": url_of(target)}, headers=mail_auth
            )
        ).json()
        assert again["subscription"]["secret"] != secret
        assert again["subscription"]["id"] != body["subscription"]["id"]
        current = await (await client.get("/subscriptions", headers=mail_auth)).json()
        assert current["subscription"] == again["subscription"]


async def test_dead_url_is_reported_in_the_ping_result(
    mock_app: web.Application, mail_auth: dict[str, str]
) -> None:
    async with TestClient(TestServer(mock_app)) as client:
        response = await client.post(
            "/subscriptions", json={"url": "http://127.0.0.1:9/x"}, headers=mail_auth
        )
        assert response.status == 201
        ping = (await response.json())["ping"]
        assert ping["delivered"] is False
        assert ping["http_status"] is None
        assert ping["error"]


async def test_bad_url_and_missing_key_are_refused(
    mock_app: web.Application, mail_auth: dict[str, str]
) -> None:
    async with TestClient(TestServer(mock_app)) as client:
        bad = await client.post(
            "/subscriptions", json={"url": "nope"}, headers=mail_auth
        )
        assert bad.status == 422
        assert (
            await client.post("/subscriptions", json={"url": "http://x"})
        ).status == 401
        assert (await client.get("/subscriptions")).status == 401


async def test_inbound_mail_sends_message_received_but_own_mail_does_not(
    mock_app: web.Application,
    mail_auth: dict[str, str],
    control_auth: dict[str, str],
) -> None:
    receiver = Receiver()
    async with receiver.server() as target, TestClient(TestServer(mock_app)) as client:
        await client.post(
            "/subscriptions", json={"url": url_of(target)}, headers=mail_auth
        )
        receiver.seen.clear()
        inbound = await (
            await client.post(
                "/_mock/inbound",
                json={"from": AISHA, "subject": "Door", "text": "Broken"},
                headers=control_auth,
            )
        ).json()
        await client.post(
            "/messages",
            json={"to": [AISHA["email"]], "subject": "Re: Door", "text": "On it"},
            headers=mail_auth,
        )
        await mock_app[WEBHOOKS].settle()
        assert len(receiver.seen) == 1
        event = receiver.events()[0]
        assert event["type"] == "message.received"
        assert event["data"] == {
            "message_id": inbound["id"],
            "thread_id": inbound["thread_id"],
        }
        assert receiver.seen[0][0][ATTEMPT_HEADER] == "1"


class Recorder:
    """A `sleep` that records instead of waiting."""

    def __init__(self) -> None:
        self.delays: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.delays.append(seconds)


async def deliveries(
    statuses: list[int], faults: WebhookFaults | None = None
) -> tuple[Receiver, Recorder]:
    receiver = Receiver()
    sleep = Recorder()
    async with receiver.server() as target, aiohttp.ClientSession() as session:
        hooks = MockWebhooks(
            lambda: NOW, session, faults, sleep=sleep, rng=random.Random(1)
        )
        await hooks.subscribe(url_of(target))
        receiver.seen.clear()
        receiver.statuses.extend(statuses)
        hooks.notify_received("msg_1", "thr_1")
        await hooks.settle()
    return receiver, sleep


async def test_failed_delivery_is_retried_after_2_5_and_15_seconds() -> None:
    receiver, sleep = await deliveries([500, 503, 500, 200])
    assert sleep.delays == [2.0, 5.0, 15.0]
    assert [h[ATTEMPT_HEADER] for h, _ in receiver.seen] == ["1", "2", "3", "4"]
    assert len({h[EVENT_ID_HEADER] for h, _ in receiver.seen}) == 1


async def test_delivery_is_given_up_after_the_last_retry() -> None:
    receiver, sleep = await deliveries([500, 500, 500, 500, 500])
    assert len(receiver.seen) == 4
    assert sleep.delays == [2.0, 5.0, 15.0]


async def test_faults_drop_and_duplicate() -> None:
    dropped, _ = await deliveries([], WebhookFaults(drop=1))
    assert dropped.seen == []
    doubled, _ = await deliveries([], WebhookFaults(duplicate=1))
    assert len(doubled.seen) == 2
    assert len({h[EVENT_ID_HEADER] for h, _ in doubled.seen}) == 1
