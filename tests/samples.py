"""Reusable case and model inputs for agent tests."""

from datetime import UTC, datetime

from dwelly.domain.models import Case, Entry, Record
from dwelly.infrastructure.schemas import Message
from dwelly.mock.mailbox import Mailbox
from dwelly.mock.models import Inbound
from tests.mock.samples import MAIL


def incoming_message() -> Message:
    return Message.model_validate(Mailbox().append(Inbound.model_validate(MAIL)).wire())


def call(name: str) -> Record:
    return {
        "tool_calls": [
            {
                "id": "c",
                "function": {
                    "name": name,
                    "arguments": '{"source":"m","reason":"evidence"}',
                },
            }
        ]
    }


def sample() -> Case:
    return Case(
        topic="lock",
        history=[
            Entry(
                id="m",
                thread="t",
                email="a@example.com",
                text="lock",
                date=datetime.now(UTC),
            )
        ],
    )


def journey(topic: str) -> Case:
    c = sample()
    c.topic = topic
    if topic == "pet":
        c.history[0].text = "may I keep a cat?"
    c.history[0].role = "tenant"
    c.property_id = "prop_31_orchard_2"
    c.address = "Flat 2"
    c.limit = "200"
    return c


def add(c: Case, role: str, text: str, action: str = "") -> None:
    c.history.append(
        c.history[0].model_copy(
            update={
                "role": role,
                "text": text,
                "id": str(len(c.history)),
                "parent": c.history[-1].id,
                "action": action,
            }
        )
    )
