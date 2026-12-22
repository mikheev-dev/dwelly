"""The agent's webhook route: signature check, answers, wake."""

import json

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from dwelly.mail.webhook import (
    SIGNATURE_HEADER,
    TIMESTAMP_HEADER,
    WEBHOOK_PATH,
    WebhookReceiver,
    discover_tunnel_url,
    sign,
)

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
    assert await post(receiver, b"nope", {}) == 400


async def test_tunnel_hostname_is_read_from_the_metrics_endpoint() -> None:
    answers = [
        web.json_response({"hostname": ""}),
        web.json_response({"hostname": "a-b.trycloudflare.com"}),
    ]

    async def quicktunnel(request: web.Request) -> web.Response:
        return answers.pop(0)

    app = web.Application()
    app.add_routes([web.get("/quicktunnel", quicktunnel)])
    async with TestServer(app) as server:
        url = await discover_tunnel_url(f"http://127.0.0.1:{server.port}", delay_s=0.01)
    assert url == "https://a-b.trycloudflare.com/webhooks/mail"


async def test_unreachable_metrics_give_none() -> None:
    assert (
        await discover_tunnel_url("http://127.0.0.1:9", attempts=2, delay_s=0.01)
        is None
    )
