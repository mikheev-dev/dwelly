"""`MailboxApi` against a stub server: requests sent, errors mapped to `ApiError`."""

import asyncio
import logging
import socket
from collections.abc import Awaitable, Callable

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from dwelly.mail.api import ApiError, MailboxApi
from dwelly.mail.wire import Address, SendMessage
from dwelly.mock.mailbox import MockMailbox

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
        asyncio.run(mailbox.receive(AISHA, f"S{number}", "text", None, None))

    async def scenario(api: MailboxApi) -> None:
        first = await api.list_page(limit=2)
        assert len(first.messages) == 2
        assert first.next_cursor is not None

        messages, cursor = await api.list_messages()
        assert [m.subject for m in messages] == [f"S{n}" for n in range(5)]

        again, cursor = await api.list_messages(cursor)
        assert again == []

        fresh = await mailbox.receive(AISHA, "New", "text", None, None)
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

    with caplog.at_level(logging.DEBUG, logger="dwelly.mail.api"):
        run(mock_app, scenario)
    lines = [r.getMessage() for r in caplog.records if r.name == "dwelly.mail.api"]
    assert len(lines) == 1
    assert lines[0].startswith("api GET /messages -> 200 in ")
    assert "test-key" not in lines[0]


def test_list_messages_follows_pages_past_the_max_page_size(
    mock_app: web.Application,
    mailbox: MockMailbox,
    caplog: pytest.LogCaptureFixture,
) -> None:
    for number in range(120):
        asyncio.run(mailbox.receive(AISHA, f"S{number}", "text"))

    async def scenario(api: MailboxApi) -> None:
        messages, cursor = await api.list_messages()
        assert [m.subject for m in messages] == [f"S{n}" for n in range(120)]
        again, cursor = await api.list_messages(cursor)
        assert again == []
        fresh = await mailbox.receive(AISHA, "New", "text")
        newer, _ = await api.list_messages(cursor)
        assert [m.id for m in newer] == [fresh.id]

    with caplog.at_level(logging.DEBUG, logger="dwelly.mail.api"):
        run(mock_app, scenario)
    lines = [r.getMessage() for r in caplog.records if r.name == "dwelly.mail.api"]
    # 120 messages at the default page size of 50: three requests, then an empty poll, then one new.
    assert len(lines) == 5


def test_get_message_id_cannot_reach_another_route(
    mock_app: web.Application, mailbox: MockMailbox
) -> None:
    real = asyncio.run(mailbox.receive(AISHA, "S", "text"))

    async def scenario(api: MailboxApi) -> None:
        for sneaky in (f"x/../{real.id}", "../contacts?role=tenant"):
            with pytest.raises(ApiError) as caught:
                await api.get_message(sneaky)
            assert (caught.value.status, caught.value.code) == (404, "not_found")

    run(mock_app, scenario)


def test_list_messages_stops_when_cursor_makes_no_progress() -> None:
    async def stuck(request: web.Request) -> web.Response:
        return web.json_response({"messages": [], "next_cursor": "c1", "cursor": "c1"})

    app = web.Application()
    app.add_routes([web.get("/messages", stuck)])

    async def scenario(api: MailboxApi) -> None:
        with pytest.raises(ApiError) as caught:
            await api.list_messages()
        assert caught.value.code == "bad_response"
        assert caught.value.operation == "GET /messages"

    run(app, scenario)


def test_bad_response_reports_real_status() -> None:
    async def created(request: web.Request) -> web.Response:
        return web.json_response({"id": "msg_x"}, status=201)

    app = web.Application()
    app.add_routes([web.post("/messages", created)])

    async def scenario(api: MailboxApi) -> None:
        with pytest.raises(ApiError) as caught:
            await api.send(SendMessage(to=["a@example.com"], text="Hi"))
        assert caught.value.code == "bad_response"
        assert caught.value.status == 201
        assert caught.value.operation == "POST /messages"

    run(app, scenario)


def test_slow_server_is_transport_error() -> None:
    async def slow(request: web.Request) -> web.Response:
        await asyncio.sleep(1)
        return web.json_response({})

    app = web.Application()
    app.add_routes([web.get("/messages", slow)])

    async def go() -> None:
        async with (
            TestServer(app) as server,
            MailboxApi(str(server.make_url("")), "key", timeout_s=0.05) as api,
        ):
            with pytest.raises(ApiError) as caught:
                await api.list_page()
        assert caught.value.status is None
        assert caught.value.code == "transport"

    asyncio.run(go())


def test_log_shows_real_path_but_error_keeps_template(
    mock_app: web.Application, caplog: pytest.LogCaptureFixture
) -> None:
    async def scenario(api: MailboxApi) -> None:
        with pytest.raises(ApiError) as caught:
            await api.get_message("msg_x")
        assert caught.value.operation == "GET /messages/{id}"

    with caplog.at_level(logging.DEBUG, logger="dwelly.mail.api"):
        run(mock_app, scenario)
    lines = [r.getMessage() for r in caplog.records if r.name == "dwelly.mail.api"]
    assert lines[0].startswith("api GET /messages/msg_x -> 404 in ")
    assert all("test-key" not in line for line in lines)
