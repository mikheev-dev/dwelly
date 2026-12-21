import asyncio
import logging
import socket
from collections.abc import Awaitable, Callable

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from dwelly.api import ApiError, MailboxApi
from dwelly.mock.mailbox import MockMailbox
from dwelly.wire import Address, SendMessage

AISHA = Address(email="aisha.rahman@example.com", name="Aisha Rahman")


def run(
    app: web.Application,
    scenario: Callable[[MailboxApi], Awaitable[None]],
    api_key: str = "test-key",
) -> None:
    async def go() -> None:
        async with (
            TestServer(app) as server,
            MailboxApi(str(server.make_url("")), api_key) as api,
        ):
            await scenario(api)

    asyncio.run(go())


def test_send_then_get(mock_app: web.Application) -> None:
    async def scenario(api: MailboxApi) -> None:
        sent = await api.send(
            SendMessage(to=["aisha.rahman@example.com"], subject="Hi", text="Hello")
        )
        assert sent.direction == "outbound"
        assert await api.get_message(sent.id) == sent

    run(mock_app, scenario)


def test_list_pages_and_incremental_cursor(
    mock_app: web.Application, mailbox: MockMailbox
) -> None:
    for number in range(5):
        mailbox.receive(AISHA, f"S{number}", "text", None, None)

    async def scenario(api: MailboxApi) -> None:
        first = await api.list_page(limit=2)
        assert len(first.messages) == 2
        assert first.next_cursor is not None

        messages, cursor = await api.list_messages()
        assert [m.subject for m in messages] == [f"S{n}" for n in range(5)]

        again, cursor = await api.list_messages(cursor)
        assert again == []

        fresh = mailbox.receive(AISHA, "New", "text", None, None)
        newer, _ = await api.list_messages(cursor)
        assert [m.id for m in newer] == [fresh.id]

    run(mock_app, scenario)


def test_contacts_by_email_and_role(mock_app: web.Application) -> None:
    async def scenario(api: MailboxApi) -> None:
        found = await api.contacts(email="aisha.rahman@example.com")
        assert [c.email for c in found] == ["aisha.rahman@example.com"]
        landlords = await api.contacts(role="landlord")
        assert landlords
        assert {c.role for c in landlords} == {"landlord"}

    run(mock_app, scenario)


def test_wrong_key_is_unauthorized(mock_app: web.Application) -> None:
    async def scenario(api: MailboxApi) -> None:
        with pytest.raises(ApiError) as caught:
            await api.list_page()
        error = caught.value
        assert (error.status, error.code) == (401, "unauthorized")
        assert error.operation == "GET /messages"
        assert "wrong-key" not in str(error)

    run(mock_app, scenario, api_key="wrong-key")


def test_not_found_keeps_code(mock_app: web.Application) -> None:
    async def scenario(api: MailboxApi) -> None:
        with pytest.raises(ApiError) as caught:
            await api.get_message("nope")
        assert caught.value.status == 404
        assert caught.value.code == "not_found"
        assert caught.value.operation == "GET /messages/{id}"

    run(mock_app, scenario)


def test_validation_error_keeps_code(mock_app: web.Application) -> None:
    async def scenario(api: MailboxApi) -> None:
        with pytest.raises(ApiError) as caught:
            await api.list_page(limit=0)
        assert (caught.value.status, caught.value.code) == (422, "validation_failed")

    run(mock_app, scenario)


def test_closed_port_is_transport_error() -> None:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]

    async def go() -> None:
        async with MailboxApi(f"http://127.0.0.1:{port}", "key") as api:
            with pytest.raises(ApiError) as caught:
                await api.list_page()
        assert caught.value.status is None
        assert caught.value.code == "transport"
        assert "key" not in str(caught.value).replace("GET /messages", "")

    asyncio.run(go())


def test_non_json_body_is_bad_response() -> None:
    async def html(request: web.Request) -> web.Response:
        return web.Response(text="<html>oops</html>", content_type="text/html")

    app = web.Application()
    app.add_routes([web.get("/messages", html)])

    async def scenario(api: MailboxApi) -> None:
        with pytest.raises(ApiError) as caught:
            await api.list_page()
        assert caught.value.code == "bad_response"
        assert caught.value.status == 200
        assert "oops" in caught.value.body

    run(app, scenario)


def test_request_is_logged_without_key(
    mock_app: web.Application, caplog: pytest.LogCaptureFixture
) -> None:
    async def scenario(api: MailboxApi) -> None:
        await api.list_page()

    with caplog.at_level(logging.INFO, logger="dwelly.api"):
        run(mock_app, scenario)
    lines = [r.getMessage() for r in caplog.records if r.name == "dwelly.api"]
    assert len(lines) == 1
    assert lines[0].startswith("api GET /messages -> 200 in ")
    assert "test-key" not in lines[0]
