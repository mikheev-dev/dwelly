import pytest

from dwelly.mock.mailbox import Mailbox
from dwelly.models import Case
from dwelly.policy import render
from tests.test_agent import sample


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


def test_consent() -> None:
    c = journey("lock")
    add(c, "", "Please quote", "request_quote")
    add(c, "contractor", "£290 total")
    assert render(c, "request_approval", Mailbox().contacts)["to"] == [
        "peter@lindqvist.example"
    ]
    add(c, "", "Please approve", "request_approval")
    add(c, "landlord", "I approve £290 for the lock repair.")
    assert "£290" in render(c, "authorize", [])["text"]
    c.history[-1].text = "I approve £290 if VAT included"
    with pytest.raises(ValueError):
        render(c, "authorize", [])
    c.history[-1].text = "I approve £290"
    add(c, "contractor", "New total £320")
    with pytest.raises(ValueError):
        render(c, "authorize", [])


def test_pet_and_privacy() -> None:
    c = journey("pet")
    add(c, "", "cat?", "ask_owner")
    add(c, "landlord", "Yes")
    assert "yes" in render(c, "notify", [])["text"]
    c.history[0].role = "unknown"
    with pytest.raises(ValueError):
        render(c, "notify", [])
    assert c.address not in render(c, "refuse", [])["text"]
