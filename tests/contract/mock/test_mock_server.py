"""The mock's HTTP routes: auth, errors, control routes, request logging."""

import asyncio
import json
from collections.abc import Awaitable, Callable
from typing import Any

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from dwelly.core.config import MockSettings
from dwelly.mock import build_app

AISHA = {"email": "aisha.rahman@example.com", "name": "Aisha Rahman"}


def run(
    app: web.Application, scenario: Callable[[TestClient], Awaitable[None]]
) -> None:
    async def go() -> None:
        async with TestClient(TestServer(app)) as client:
            await scenario(client)

    asyncio.run(go())


async def inbound(
    client: TestClient, control_auth: dict[str, str], **body: Any
) -> dict[str, Any]:
    payload = {"from": AISHA, "subject": "Door", "text": "Broken"} | body
    response = await client.post("/_mock/inbound", json=payload, headers=control_auth)
    assert response.status == 201
    return await response.json()


def error_code(body: dict[str, Any]) -> str:
    return body["error"]["code"]


def test_inbound_then_read_and_list(
    mock_app: web.Application,
    mail_auth: dict[str, str],
    control_auth: dict[str, str],
    bearer: Callable[[str], dict[str, str]],
    tick: Callable[[float], None],
) -> None:
    async def scenario(client: TestClient) -> None:
        message = await inbound(client, control_auth)
        assert message["direction"] == "inbound"
        assert message["from"] == AISHA
        response = await client.get(f"/messages/{message['id']}", headers=mail_auth)
        assert response.status == 200
        assert await response.json() == message
        response = await client.get("/messages", headers=mail_auth)
        listed = await response.json()
        assert [m["id"] for m in listed["messages"]] == [message["id"]]
        assert listed["next_cursor"] is None

    run(mock_app, scenario)


def test_send_creates_outbound_and_reply_keeps_thread(
    mock_app: web.Application,
    mail_auth: dict[str, str],
    control_auth: dict[str, str],
    bearer: Callable[[str], dict[str, str]],
    tick: Callable[[float], None],
) -> None:
    async def scenario(client: TestClient) -> None:
        first = await inbound(client, control_auth)
        response = await client.post(
            "/messages",
            json={"to": [AISHA["email"]], "text": "On it", "in_reply_to": first["id"]},
            headers=mail_auth,
        )
        assert response.status == 201
        sent = await response.json()
        assert sent["direction"] == "outbound"
        assert sent["thread_id"] == first["thread_id"]
        assert sent["subject"] == "Re: Door"
        assert sent["to"] == [AISHA]

    run(mock_app, scenario)


def test_inbound_without_subject_defaults(
    mock_app: web.Application,
    mail_auth: dict[str, str],
    control_auth: dict[str, str],
    bearer: Callable[[str], dict[str, str]],
    tick: Callable[[float], None],
) -> None:
    async def scenario(client: TestClient) -> None:
        first = await inbound(client, control_auth)
        reply = await client.post(
            "/_mock/inbound",
            json={"from": AISHA, "text": "More", "in_reply_to": first["id"]},
            headers=control_auth,
        )
        assert (await reply.json())["subject"] == "Re: Door"
        fresh = await client.post(
            "/_mock/inbound",
            json={"from": AISHA, "text": "New"},
            headers=control_auth,
        )
        assert (await fresh.json())["subject"] == ""

    run(mock_app, scenario)


def test_inbound_custom_recipients(
    mock_app: web.Application,
    mail_auth: dict[str, str],
    control_auth: dict[str, str],
    bearer: Callable[[str], dict[str, str]],
    tick: Callable[[float], None],
) -> None:
    async def scenario(client: TestClient) -> None:
        message = await inbound(client, control_auth, to=[{"email": "x@example.org"}])
        assert message["to"] == [{"email": "x@example.org"}]

    run(mock_app, scenario)


def test_cursor_paging_and_polling(
    mock_app: web.Application,
    mail_auth: dict[str, str],
    control_auth: dict[str, str],
    bearer: Callable[[str], dict[str, str]],
    tick: Callable[[float], None],
) -> None:
    async def scenario(client: TestClient) -> None:
        for n in range(3):
            await inbound(client, control_auth, subject=f"s{n}")
        response = await client.get("/messages?limit=2", headers=mail_auth)
        page = await response.json()
        assert len(page["messages"]) == 2
        assert page["next_cursor"] is not None
        response = await client.get(
            f"/messages?limit=2&cursor={page['next_cursor']}", headers=mail_auth
        )
        last = await response.json()
        assert [m["subject"] for m in last["messages"]] == ["s2"]
        assert last["next_cursor"] is None
        await inbound(client, control_auth, subject="s3")
        response = await client.get(
            f"/messages?cursor={last['cursor']}", headers=mail_auth
        )
        newer = await response.json()
        assert [m["subject"] for m in newer["messages"]] == ["s3"]

    run(mock_app, scenario)


def test_since_and_direction_filters(
    mock_app: web.Application,
    mail_auth: dict[str, str],
    control_auth: dict[str, str],
    bearer: Callable[[str], dict[str, str]],
    tick: Callable[[float], None],
) -> None:
    async def scenario(client: TestClient) -> None:
        await inbound(client, control_auth, subject="old")
        response = await client.post(
            "/_mock/advance", json={"minutes": 60}, headers=control_auth
        )
        now = (await response.json())["now"]
        await inbound(client, control_auth, subject="new")
        await client.post(
            "/messages",
            json={"to": [AISHA["email"]], "text": "hi"},
            headers=mail_auth,
        )
        response = await client.get(
            "/messages", params={"since": now}, headers=mail_auth
        )
        subjects = [m["subject"] for m in (await response.json())["messages"]]
        assert subjects == ["new", ""]
        response = await client.get("/messages?direction=outbound", headers=mail_auth)
        listed = (await response.json())["messages"]
        assert [m["direction"] for m in listed] == ["outbound"]

    run(mock_app, scenario)


def test_contacts_lookup(
    mock_app: web.Application,
    mail_auth: dict[str, str],
    control_auth: dict[str, str],
    bearer: Callable[[str], dict[str, str]],
    tick: Callable[[float], None],
) -> None:
    async def scenario(client: TestClient) -> None:
        response = await client.get(
            "/contacts", params={"email": AISHA["email"]}, headers=mail_auth
        )
        assert response.status == 200
        contacts = (await response.json())["contacts"]
        assert [c["email"] for c in contacts] == [AISHA["email"]]
        response = await client.get("/contacts?role=contractor", headers=mail_auth)
        assert {c["role"] for c in (await response.json())["contacts"]} == {
            "contractor"
        }

    run(mock_app, scenario)


def test_clock_and_advance(
    mock_app: web.Application,
    mail_auth: dict[str, str],
    control_auth: dict[str, str],
    bearer: Callable[[str], dict[str, str]],
    tick: Callable[[float], None],
) -> None:
    async def scenario(client: TestClient) -> None:
        response = await client.get("/_mock/clock", headers=control_auth)
        assert (await response.json()) == {"now": "2026-04-13T09:00:00.000Z"}
        response = await client.post(
            "/_mock/advance", json={"minutes": 90}, headers=control_auth
        )
        assert (await response.json()) == {"now": "2026-04-13T10:30:00.000Z"}
        tick(3)
        response = await client.get("/_mock/clock", headers=control_auth)
        assert (await response.json()) == {"now": "2026-04-13T10:31:00.000Z"}

    run(mock_app, scenario)


def test_unknown_message_is_404_in_error_shape(
    mock_app: web.Application,
    mail_auth: dict[str, str],
    control_auth: dict[str, str],
    bearer: Callable[[str], dict[str, str]],
    tick: Callable[[float], None],
) -> None:
    async def scenario(client: TestClient) -> None:
        response = await client.get("/messages/msg_999", headers=mail_auth)
        assert response.status == 404
        assert await response.json() == {
            "error": {"code": "not_found", "message": "No message with this id."}
        }
        response = await client.post(
            "/messages",
            json={"to": [AISHA["email"]], "text": "x", "in_reply_to": "msg_999"},
            headers=mail_auth,
        )
        assert response.status == 404

    run(mock_app, scenario)


def test_auth_rules(
    mock_app: web.Application,
    mail_auth: dict[str, str],
    control_auth: dict[str, str],
    bearer: Callable[[str], dict[str, str]],
    tick: Callable[[float], None],
) -> None:
    async def scenario(client: TestClient) -> None:
        for headers in ({}, bearer("wrong"), {"Authorization": "Basic abc"}):
            response = await client.get("/messages", headers=headers)
            assert response.status == 401
            assert error_code(await response.json()) == "unauthorized"
        response = await client.get("/messages", headers=control_auth)
        assert response.status == 401
        response = await client.get("/_mock/clock", headers=mail_auth)
        assert response.status == 401
        response = await client.get("/_mock/clock")
        assert response.status == 401
        response = await client.post("/_mock/inbound", json={}, headers=mail_auth)
        assert response.status == 401

    run(mock_app, scenario)


def test_validation_errors_are_422_and_name_fields_only(
    mock_app: web.Application,
    mail_auth: dict[str, str],
    control_auth: dict[str, str],
    bearer: Callable[[str], dict[str, str]],
    tick: Callable[[float], None],
) -> None:
    async def scenario(client: TestClient) -> None:
        response = await client.post(
            "/messages",
            json={"to": ["not-an-email-SECRET"], "text": ""},
            headers=mail_auth,
        )
        body = await response.json()
        assert response.status == 422
        assert error_code(body) == "validation_failed"
        assert "text" in body["error"]["message"]
        assert "SECRET" not in body["error"]["message"]
        response = await client.post("/messages", data=b"{not json", headers=mail_auth)
        assert response.status == 422
        assert error_code(await response.json()) == "validation_failed"
        for query in (
            "since=yesterday",
            "direction=sideways",
            "limit=0",
            "limit=abc",
            "cursor=bad",
        ):
            response = await client.get(f"/messages?{query}", headers=mail_auth)
            assert response.status == 422, query
            assert error_code(await response.json()) == "validation_failed"
        response = await client.get("/contacts?role=wizard", headers=mail_auth)
        assert response.status == 422
        response = await client.post(
            "/_mock/advance", json={"minutes": -1}, headers=control_auth
        )
        assert response.status == 422
        response = await client.post(
            "/_mock/inbound", json={"from": AISHA}, headers=control_auth
        )
        assert response.status == 422

    run(mock_app, scenario)


def test_contacts_without_parameters_is_400(
    mock_app: web.Application,
    mail_auth: dict[str, str],
    control_auth: dict[str, str],
    bearer: Callable[[str], dict[str, str]],
    tick: Callable[[float], None],
) -> None:
    async def scenario(client: TestClient) -> None:
        response = await client.get("/contacts", headers=mail_auth)
        assert response.status == 400
        assert error_code(await response.json()) == "bad_request"

    run(mock_app, scenario)


def test_unknown_route_uses_error_shape(
    mock_app: web.Application,
    mail_auth: dict[str, str],
    control_auth: dict[str, str],
    bearer: Callable[[str], dict[str, str]],
    tick: Callable[[float], None],
) -> None:
    async def scenario(client: TestClient) -> None:
        response = await client.get("/nope", headers=mail_auth)
        assert response.status == 404
        assert error_code(await response.json()) == "not_found"

    run(mock_app, scenario)


def test_non_ascii_authorization_is_401(
    mock_app: web.Application,
    bearer: Callable[[str], dict[str, str]],
) -> None:
    async def scenario(client: TestClient) -> None:
        for path in ("/messages", "/_mock/clock"):
            response = await client.get(path, headers=bearer("é"))
            assert response.status == 401, path
            assert error_code(await response.json()) == "unauthorized"

    run(mock_app, scenario)


def test_invalid_utf8_authorization_is_401(mock_app: web.Application) -> None:
    async def go() -> None:
        async with TestServer(mock_app) as server:
            reader, writer = await asyncio.open_connection(server.host, server.port)
            writer.write(
                b"GET /messages HTTP/1.1\r\nHost: x\r\n"
                b"Authorization: Bearer \xff\r\nConnection: close\r\n\r\n"
            )
            await writer.drain()
            raw = await reader.read()
            writer.close()
        head, _, body = raw.partition(b"\r\n\r\n")
        assert head.startswith(b"HTTP/1.1 401")
        assert json.loads(body)["error"]["code"] == "unauthorized"

    asyncio.run(go())


async def test_build_app_serves_the_scenario() -> None:
    settings = MockSettings(
        api_key="build-key", control_key="build-control", ANTHROPIC_API_KEY="fake"
    )
    app = await build_app(settings)
    async with TestClient(TestServer(app)) as client:
        headers = {"Authorization": "Bearer build-key"}
        response = await client.get(
            "/contacts?email=aisha.rahman@example.com", headers=headers
        )
        assert response.status == 200
        assert (await response.json())["contacts"][0]["name"] == "Aisha Rahman"
