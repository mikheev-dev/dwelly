"""The mock's answers checked against `openapi.json`."""

import asyncio
import json
from pathlib import Path
from typing import Any

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from dwelly.mail.wire import Address
from dwelly.mock.mailbox import MockMailbox

SPEC = json.loads((Path(__file__).parents[3] / "openapi.json").read_text())
SCHEMAS = SPEC["components"]["schemas"]
EXAMPLES = SPEC["paths"]["/contacts"]["get"]["responses"]["200"]["content"][
    "application/json"
]["examples"]
SEND_EXAMPLE = SCHEMAS["SendMessage"]["example"]
AISHA = "aisha.rahman@example.com"


def missing_fields(value: Any, schema: dict[str, Any], path: str = "$") -> list[str]:
    """Paths of fields the spec marks `required` that `value` lacks, following $ref."""
    if "$ref" in schema:
        schema = SCHEMAS[schema["$ref"].rsplit("/", 1)[1]]
    missing: list[str] = []
    if isinstance(value, dict):
        for name in schema.get("required", []):
            if name not in value:
                missing.append(f"{path}.{name}")
        for name, sub in schema.get("properties", {}).items():
            if name in value:
                missing += missing_fields(value[name], sub, f"{path}.{name}")
    elif isinstance(value, list) and "items" in schema:
        for index, item in enumerate(value):
            missing += missing_fields(item, schema["items"], f"{path}[{index}]")
    return missing


def test_spec_walker_detects_missing_fields() -> None:
    assert missing_fields({}, {"$ref": "#/components/schemas/Error"}) == ["$.error"]
    assert missing_fields(
        {"error": {"code": "x"}}, {"$ref": "#/components/schemas/Error"}
    ) == ["$.error.message"]


def test_responses_carry_every_required_field(
    mock_app: web.Application, mail_auth: dict[str, str]
) -> None:
    async def go() -> None:
        async with TestClient(TestServer(mock_app)) as client:
            headers = mail_auth
            sent = await client.post(
                "/messages", json={"to": [AISHA], "text": "x"}, headers=headers
            )
            message = await sent.json()
            assert (
                missing_fields(message, {"$ref": "#/components/schemas/Message"}) == []
            )
            listed = await (await client.get("/messages", headers=headers)).json()
            assert listed["messages"]
            assert (
                missing_fields(listed, {"$ref": "#/components/schemas/MessageList"})
                == []
            )
            one = await (
                await client.get(f"/messages/{message['id']}", headers=headers)
            ).json()
            assert missing_fields(one, {"$ref": "#/components/schemas/Message"}) == []
            contacts = await (
                await client.get("/contacts?role=landlord", headers=headers)
            ).json()
            assert contacts["contacts"]
            assert (
                missing_fields(contacts, {"$ref": "#/components/schemas/ContactList"})
                == []
            )
            for response in (
                await client.get("/messages/msg_999", headers=headers),
                await client.get("/contacts", headers=headers),
                await client.get("/messages"),
            ):
                body = await response.json()
                assert (
                    missing_fields(body, {"$ref": "#/components/schemas/Error"}) == []
                )

    asyncio.run(go())


def test_contacts_match_spec_examples(
    mock_app: web.Application, mail_auth: dict[str, str]
) -> None:
    async def go() -> None:
        async with TestClient(TestServer(mock_app)) as client:
            headers = mail_auth
            tenant = await (
                await client.get(f"/contacts?email={AISHA}", headers=headers)
            ).json()
            assert tenant == EXAMPLES["tenant"]["value"]
            unknown = await (
                await client.get("/contacts?email=nobody@example.org", headers=headers)
            ).json()
            assert unknown == EXAMPLES["unknown"]["value"]
            for role, example in (
                ("landlord", "landlords"),
                ("contractor", "contractors"),
            ):
                actual = (
                    await (
                        await client.get(f"/contacts?role={role}", headers=headers)
                    ).json()
                )["contacts"]
                for expected in EXAMPLES[example]["value"]["contacts"]:
                    assert expected in actual

    asyncio.run(go())


def test_spec_send_example_is_accepted(
    mock_app: web.Application, mailbox: MockMailbox, mail_auth: dict[str, str]
) -> None:
    async def go() -> None:
        async with TestClient(TestServer(mock_app)) as client:
            parent = await mailbox.receive(Address(email=AISHA), "Door", "x")
            body = SEND_EXAMPLE | {"in_reply_to": parent.id}
            response = await client.post("/messages", json=body, headers=mail_auth)
            assert response.status == 201
            assert (
                missing_fields(
                    await response.json(), {"$ref": "#/components/schemas/Message"}
                )
                == []
            )

    asyncio.run(go())
