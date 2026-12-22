"""Wire models against the spec's examples, and the time helpers."""

import json
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest
from pydantic import ValidationError

from dwelly.mail.wire import (
    Address,
    Contact,
    ContactList,
    ErrorResponse,
    Message,
    MessageList,
    SendMessage,
    format_time,
    parse_time,
)

SPEC = json.loads((Path(__file__).parents[3] / "openapi.json").read_text())
SCHEMAS = SPEC["components"]["schemas"]
CONTACT_EXAMPLES = SPEC["paths"]["/contacts"]["get"]["responses"]["200"]["content"][
    "application/json"
]["examples"]


def message_payload() -> dict:
    return {
        "id": "msg_Tb5mX1qRd8Gu",
        "thread_id": "thr_3Fy9ZoNe6LaW",
        "direction": "inbound",
        "from": {"email": "aisha.rahman@example.com", "name": "Aisha Rahman"},
        "to": [{"email": "office@northgatelets.example"}],
        "cc": [],
        "subject": "Front door won't lock",
        "text": "Hi,\n\nThe lock is broken.",
        "date": "2026-04-13T09:02:00.000Z",
        "in_reply_to": None,
        "headers": {
            "message_id": "<msg_Tb5mX1qRd8Gu@example.com>",
            "in_reply_to": None,
            "references": [],
        },
    }


def test_message_accepts_spec_shape_and_dumps_from_alias() -> None:
    message = Message.model_validate(message_payload())
    assert message.from_.email == "aisha.rahman@example.com"
    dumped = message.model_dump(by_alias=True)
    assert "from" in dumped and "from_" not in dumped
    assert dumped["to"][0] == {"email": "office@northgatelets.example"}
    json_dumped = message.model_dump(mode="json", by_alias=True)
    assert json_dumped["to"][0] == {"email": "office@northgatelets.example"}
    assert json_dumped["from"]["name"] == "Aisha Rahman"


def test_address_parses_null_or_missing_name_and_omits_it_on_dump() -> None:
    assert Address.model_validate(
        {"email": "a@b.example", "name": None}
    ).model_dump() == {"email": "a@b.example"}
    assert Address.model_validate({"email": "a@b.example"}).model_dump() == {
        "email": "a@b.example"
    }


def test_message_keeps_extra_fields() -> None:
    payload = message_payload() | {"labels": ["x"]}
    message = Message.model_validate(payload)
    assert message.model_dump(by_alias=True)["labels"] == ["x"]


def test_message_list_and_error_response() -> None:
    page = MessageList.model_validate(
        {"messages": [message_payload()], "next_cursor": None, "cursor": "cur_1"}
    )
    assert page.next_cursor is None and len(page.messages) == 1
    error = ErrorResponse.model_validate(
        {"error": {"code": "not_found", "message": "No."}}
    )
    assert error.error.code == "not_found"


@pytest.mark.parametrize("name", ["tenant", "landlords", "contractors", "unknown"])
def test_contact_examples_round_trip(name: str) -> None:
    value = CONTACT_EXAMPLES[name]["value"]
    parsed = ContactList.model_validate(value)
    assert parsed.model_dump(by_alias=True) == value


def test_contact_requires_spec_fields() -> None:
    with pytest.raises(ValidationError):
        Contact.model_validate({"email": "a@b.example", "name": "A", "role": "tenant"})
    with pytest.raises(ValidationError):
        Contact.model_validate(
            {
                "email": "a@b.example",
                "name": "A",
                "role": "boss",
                "phone": None,
                "properties": [],
                "trades": [],
            }
        )


def test_send_message_accepts_spec_example() -> None:
    req = SendMessage.model_validate(SCHEMAS["SendMessage"]["example"])
    assert req.cc == [] and req.subject is None
    assert req.in_reply_to == "msg_Tb5mX1qRd8Gu"


@pytest.mark.parametrize(
    "overrides",
    [
        {"to": []},
        {"to": [f"user{i}@example.com" for i in range(11)]},
        {"to": ["not-an-email"]},
        {"cc": ["bad@"]},
        {"cc": [f"user{i}@example.com" for i in range(11)]},
        {"text": ""},
        {"text": "x" * 20001},
        {"subject": "s" * 301},
    ],
)
def test_send_message_rejects_invalid(overrides: dict) -> None:
    payload = {"to": ["aisha.rahman@example.com"], "text": "Hello"} | overrides
    with pytest.raises(ValidationError):
        SendMessage.model_validate(payload)


def test_format_time_uses_milliseconds_and_z() -> None:
    moment = datetime(2026, 4, 13, 9, 2, tzinfo=UTC)
    assert format_time(moment) == "2026-04-13T09:02:00.000Z"
    assert parse_time(format_time(moment)) == moment


def test_format_time_converts_offsets_to_utc() -> None:
    moment = datetime(
        2026, 4, 13, 10, 2, 3, 456000, tzinfo=timezone(timedelta(hours=1))
    )
    assert format_time(moment) == "2026-04-13T09:02:03.456Z"


def test_parse_time_accepts_z_and_offsets() -> None:
    expected = datetime(2026, 4, 13, 9, 2, tzinfo=UTC)
    assert parse_time("2026-04-13T09:02:00.000Z") == expected
    assert parse_time("2026-04-13T10:02:00+01:00") == expected
    assert parse_time("2026-04-13T09:02:00").tzinfo is not None
