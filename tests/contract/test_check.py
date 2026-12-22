"""`dwelly check` against the in-process mock (mail, contacts, models) with a canned upstream model."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from aiohttp import web
from aiohttp.test_utils import TestServer

from dwelly.check import SmokeCheck
from dwelly.core.config import ApiSettings, MockSettings
from dwelly.mail.api import MailboxApi
from dwelly.mail.webhook import WebhookReceiver
from dwelly.mock.mailbox import MockMailbox
from dwelly.mock.server import create_app

API_KEY = "test-key"
PONG = {
    "id": "msg_1",
    "object": "chat.completion",
    "model": "claude-haiku-5-5",
    "choices": [
        {
            "index": 0,
            "message": {"role": "assistant", "content": '{"ok": true}'},
            "finish_reason": "stop",
        }
    ],
    "usage": {"prompt_tokens": 40, "completion_tokens": 5},
}


async def answer_pong(request: web.Request) -> web.Response:
    return web.json_response(PONG)


@asynccontextmanager
async def mock_server(tmp_path: Path, mailbox: MockMailbox) -> AsyncIterator[str]:
    """The mock app over `mailbox`, its model proxy pointed at a canned upstream; yields its URL."""
    upstream = web.Application()
    upstream.add_routes([web.post("/v1/chat/completions", answer_pong)])
    async with TestServer(upstream) as fake:
        settings = MockSettings(
            api_key=API_KEY,
            control_key="test-control",
            ANTHROPIC_API_KEY="fake-upstream",
            upstream_url=str(fake.make_url("/v1/chat/completions")),
            DWELLY_STATE_DIR=tmp_path,
        )
        app = create_app(settings, mailbox, mailbox.clock)
        async with TestServer(app) as server:
            yield str(server.make_url("")).rstrip("/")


def settings_for(url: str, key: str = API_KEY, **extra: str) -> ApiSettings:
    return ApiSettings(BASE_URL=url, API_KEY=key, **extra)


def by_name(results: list) -> dict[str, str]:
    return {r.name: r.status for r in results}


async def test_every_check_passes_against_the_mock(
    tmp_path: Path, mailbox: MockMailbox
) -> None:
    async with mock_server(tmp_path, mailbox) as url:
        results = await SmokeCheck(settings_for(url)).run()
    assert by_name(results) == {
        "messages": "PASS",
        "contacts": "PASS",
        "models": "PASS",
        "chat": "PASS",
        "subscription": "SKIP",
        "webhook route": "SKIP",
    }
    chat = next(r for r in results if r.name == "chat")
    assert "anthropic/claude-haiku-5.5" in chat.detail
    assert "40/5 tokens" in chat.detail


async def test_a_wrong_key_fails_every_server_check_and_never_shows_the_key(
    tmp_path: Path, mailbox: MockMailbox
) -> None:
    async with mock_server(tmp_path, mailbox) as url:
        results = await SmokeCheck(settings_for(url, key="wrong-key")).run()
    statuses = by_name(results)
    for name in ("messages", "contacts", "models", "chat", "subscription"):
        assert statuses[name] == "FAIL", name
    assert all("wrong-key" not in r.line() for r in results)
    assert "401" in next(r for r in results if r.name == "messages").detail


async def test_an_unreachable_server_fails_without_raising(tmp_path: Path) -> None:
    results = await SmokeCheck(settings_for("http://127.0.0.1:9")).run()
    assert {r.status for r in results if r.name != "webhook route"} == {"FAIL"}


async def test_a_registered_webhook_and_a_live_route_pass(
    tmp_path: Path, mailbox: MockMailbox
) -> None:
    receiver = WebhookReceiver(lambda: None)
    async with (
        mock_server(tmp_path, mailbox) as url,
        receiver.serving(0, host="127.0.0.1") as port,
    ):
        webhook = f"http://127.0.0.1:{port}/webhooks/mail"
        async with MailboxApi(url, API_KEY) as api:
            assert await receiver.register(api, webhook)
        results = await SmokeCheck(settings_for(url, WEBHOOK_URL=webhook)).run()
    statuses = by_name(results)
    assert statuses["subscription"] == "PASS"
    assert statuses["webhook route"] == "PASS"


async def test_a_webhook_url_nobody_registered_fails(
    tmp_path: Path, mailbox: MockMailbox
) -> None:
    async with mock_server(tmp_path, mailbox) as url:
        webhook = "http://127.0.0.1:9/webhooks/mail"
        results = await SmokeCheck(settings_for(url, WEBHOOK_URL=webhook)).run()
    statuses = by_name(results)
    assert statuses["subscription"] == "FAIL"
    assert statuses["webhook route"] == "FAIL"
