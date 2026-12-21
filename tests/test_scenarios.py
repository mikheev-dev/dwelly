import pytest

from dwelly.domain.policy import render
from dwelly.mock.mailbox import Mailbox
from tests.samples import add, journey


def test_consent() -> None:
    c = journey("lock")
    add(c, "", "Please quote", "request_quote")
    add(c, "contractor", "£290 total")
    assert render(
        c, "request_approval", [contact.wire() for contact in Mailbox().contacts]
    )["to"] == ["peter@lindqvist.example"]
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
