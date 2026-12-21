import json
import re
from datetime import UTC, datetime
from pathlib import Path

import pytest

from dwelly.mock.mailbox import MailboxError, MockMailbox, SimClock, load_scenario
from dwelly.wire import Address, ContactList, SendMessage, format_time

SPEC = json.loads((Path(__file__).parents[2] / "openapi.json").read_text())
EXAMPLES = SPEC["paths"]["/contacts"]["get"]["responses"]["200"]["content"][
    "application/json"
]["examples"]
START = datetime(2026, 4, 13, 9, 0, tzinfo=UTC)
AISHA = Address(email="aisha.rahman@example.com", name="Aisha Rahman")


class FakeMonotonic:
    def __init__(self) -> None:
        self.value = 100.0

    def __call__(self) -> float:
        return self.value


def make_mailbox() -> tuple[MockMailbox, FakeMonotonic]:
    fake = FakeMonotonic()
    scenario = load_scenario()
    clock = SimClock(START, 20, fake)
    return MockMailbox(scenario.agency, scenario.contacts, clock, run_token="t"), fake


def send_req(**kwargs) -> SendMessage:
    data = {"to": ["aisha.rahman@example.com"], "text": "Hello"} | kwargs
    return SendMessage.model_validate(data)


def test_scenario_contacts_match_spec_examples() -> None:
    contacts = {c.email: c for c in load_scenario().contacts}
    assert len(contacts) == 9
    for name in ("tenant", "landlords", "contractors"):
        for expected in ContactList.model_validate(EXAMPLES[name]["value"]).contacts:
            assert contacts[expected.email] == expected
    assert "lettings@quickref.example" not in contacts
    assert not any(email.startswith("lettings@quickref") for email in contacts)


def test_scenario_agency() -> None:
    agency = load_scenario().agency
    assert agency.email == "office@northgatelets.example"
    assert agency.name == "Northgate Lettings"


def test_clock_scales_real_time_and_advances() -> None:
    fake = FakeMonotonic()
    clock = SimClock(START, 20, fake)
    assert clock.now() == START
    fake.value += 3
    assert clock.now() == datetime(2026, 4, 13, 9, 1, tzinfo=UTC)
    clock.advance(30)
    assert clock.now() == datetime(2026, 4, 13, 9, 31, tzinfo=UTC)


@pytest.mark.parametrize("minutes", [0, -5])
def test_clock_advance_rejects_non_positive(minutes: float) -> None:
    with pytest.raises(ValueError):
        SimClock(START, 20).advance(minutes)


def test_send_creates_outbound_message_from_agency() -> None:
    box, _ = make_mailbox()
    message = box.send(send_req(subject="Hi"))
    assert message.id == "msg_t1" and message.thread_id == "thr_t1"
    assert message.direction == "outbound"
    assert message.from_.email == "office@northgatelets.example"
    assert message.to == [AISHA]
    assert message.cc == [] and message.subject == "Hi"
    assert message.date == format_time(START)
    assert message.headers.message_id == "<msg_t1@northgatelets.example>"
    assert message.headers.in_reply_to is None and message.headers.references == []


def test_send_without_subject_defaults_to_empty_and_unknown_name_missing() -> None:
    box, _ = make_mailbox()
    message = box.send(
        send_req(to=["stranger@example.org"], cc=["aisha.rahman@example.com"])
    )
    assert message.subject == ""
    assert message.to == [Address(email="stranger@example.org")]
    assert message.cc == [AISHA]


def test_receive_is_inbound_to_agency() -> None:
    box, fake = make_mailbox()
    fake.value += 3
    message = box.receive(AISHA, "Door", "Broken")
    assert message.direction == "inbound"
    assert message.from_ == AISHA
    assert [a.email for a in message.to] == ["office@northgatelets.example"]
    assert message.to[0].name == "Northgate Lettings"
    assert message.date == format_time(datetime(2026, 4, 13, 9, 1, tzinfo=UTC))


def test_receive_custom_recipients() -> None:
    box, _ = make_mailbox()
    message = box.receive(AISHA, "x", "y", to=[Address(email="other@example.org")])
    assert message.to == [Address(email="other@example.org")]


def test_reply_shares_thread_and_builds_headers() -> None:
    box, _ = make_mailbox()
    first = box.receive(AISHA, "Door", "Broken")
    second = box.send(send_req(in_reply_to=first.id))
    third = box.receive(AISHA, "Re: Door", "More", in_reply_to=second.id)
    assert second.thread_id == first.thread_id == third.thread_id
    assert second.in_reply_to == first.id
    assert second.headers.in_reply_to == first.headers.message_id
    assert second.headers.references == [first.headers.message_id]
    assert third.headers.references == [
        first.headers.message_id,
        second.headers.message_id,
    ]
    assert box.receive(AISHA, "New", "x").thread_id != first.thread_id


def test_reply_subject_default_does_not_double_re() -> None:
    box, _ = make_mailbox()
    plain = box.receive(AISHA, "Door", "x")
    assert box.send(send_req(in_reply_to=plain.id)).subject == "Re: Door"
    lowered = box.receive(AISHA, "RE: door", "x")
    assert box.send(send_req(in_reply_to=lowered.id)).subject == "RE: door"
    explicit = box.send(send_req(in_reply_to=plain.id, subject="Custom"))
    assert explicit.subject == "Custom"


def test_unknown_in_reply_to_is_404() -> None:
    box, _ = make_mailbox()
    with pytest.raises(MailboxError) as info:
        box.send(send_req(in_reply_to="msg_999"))
    assert info.value.status == 404 and info.value.code == "not_found"
    with pytest.raises(MailboxError):
        box.receive(AISHA, "s", "t", in_reply_to="msg_999")


def test_get_returns_message_or_404() -> None:
    box, _ = make_mailbox()
    message = box.receive(AISHA, "s", "t")
    assert box.get(message.id) == message
    with pytest.raises(MailboxError) as info:
        box.get("msg_404")
    assert info.value.status == 404


def fill(box: MockMailbox, count: int = 5) -> None:
    for i in range(count):
        box.receive(AISHA, f"s{i}", "t")


def test_paging_over_five_messages_limit_two() -> None:
    box, _ = make_mailbox()
    fill(box)
    first = box.page(None, None, None, limit=2)
    assert [m.id for m in first.messages] == ["msg_t1", "msg_t2"]
    assert first.cursor == "cur_t_2" and first.next_cursor == "cur_t_2"
    second = box.page(first.next_cursor, None, None, limit=2)
    assert [m.id for m in second.messages] == ["msg_t3", "msg_t4"]
    assert second.next_cursor == "cur_t_4"
    third = box.page(second.next_cursor, None, None, limit=2)
    assert [m.id for m in third.messages] == ["msg_t5"]
    assert third.cursor == "cur_t_5" and third.next_cursor is None


def test_reusing_last_cursor_returns_only_newer_mail() -> None:
    box, _ = make_mailbox()
    fill(box, 3)
    last = box.page(None, None, None)
    assert last.cursor == "cur_t_3" and last.next_cursor is None
    empty = box.page(last.cursor, None, None)
    assert (
        empty.messages == [] and empty.cursor == "cur_t_3" and empty.next_cursor is None
    )
    box.receive(AISHA, "new", "t")
    newer = box.page(last.cursor, None, None)
    assert [m.id for m in newer.messages] == ["msg_t4"]


def test_empty_mailbox_cursor() -> None:
    box, _ = make_mailbox()
    page = box.page(None, None, None)
    assert page.messages == [] and page.cursor == "cur_t_0" and page.next_cursor is None


def test_direction_filter_with_cursor_rules() -> None:
    box, _ = make_mailbox()
    box.receive(AISHA, "a", "t")
    box.send(send_req())
    box.receive(AISHA, "b", "t")
    box.send(send_req())
    inbound = box.page(None, None, "inbound", limit=1)
    assert [m.id for m in inbound.messages] == ["msg_t1"]
    assert inbound.cursor == "cur_t_1" and inbound.next_cursor == "cur_t_1"
    rest = box.page(inbound.next_cursor, None, "inbound", limit=5)
    assert [m.id for m in rest.messages] == ["msg_t3"]
    assert rest.cursor == "cur_t_4" and rest.next_cursor is None
    outbound_only = box.page("cur_t_4", None, "outbound")
    assert outbound_only.messages == [] and outbound_only.cursor == "cur_t_4"


def test_since_filter() -> None:
    box, fake = make_mailbox()
    box.receive(AISHA, "old", "t")
    fake.value += 3  # one simulated minute
    box.receive(AISHA, "new", "t")
    since = datetime(2026, 4, 13, 9, 1, tzinfo=UTC)
    page = box.page(None, since, None)
    assert [m.subject for m in page.messages] == ["new"]
    assert page.cursor == "cur_t_2"


@pytest.mark.parametrize("cursor", ["bogus", "cur_x", "cur_-1", "cur_99", "msg_t1"])
def test_bad_cursor_is_422(cursor: str) -> None:
    box, _ = make_mailbox()
    fill(box, 2)
    with pytest.raises(MailboxError) as info:
        box.page(cursor, None, None)
    assert info.value.status == 422 and info.value.code == "validation_failed"


@pytest.mark.parametrize("limit", [0, 101, -1])
def test_bad_limit_is_422(limit: int) -> None:
    box, _ = make_mailbox()
    with pytest.raises(MailboxError) as info:
        box.page(None, None, None, limit=limit)
    assert info.value.status == 422


def test_contacts_lookups() -> None:
    box, _ = make_mailbox()
    assert [c.name for c in box.contacts("AISHA.Rahman@Example.com", None)] == [
        "Aisha Rahman"
    ]
    assert box.contacts("lettings@quickref.example", None) == []
    assert len(box.contacts(None, "landlord")) == 3
    assert len(box.contacts(None, "contractor")) == 3
    assert box.contacts("aisha.rahman@example.com", "landlord") == []
    assert len(box.contacts("aisha.rahman@example.com", "tenant")) == 1


def test_contacts_without_filters_is_400() -> None:
    box, _ = make_mailbox()
    with pytest.raises(MailboxError) as info:
        box.contacts(None, None)
    assert info.value.status == 400 and info.value.code == "bad_request"


def test_receive_fills_custom_recipient_names_from_contacts() -> None:
    box, _ = make_mailbox()
    message = box.receive(
        Address(email="stranger@example.org"),
        "s",
        "t",
        to=[
            Address(email="Peter@Lindqvist.example"),
            Address(email="nobody@example.org"),
        ],
    )
    assert message.to[0].name == "Peter Lindqvist"
    assert message.to[1].name is None


def test_receive_without_subject_defaults_like_send() -> None:
    box, _ = make_mailbox()
    first = box.receive(AISHA, None, "x")
    assert first.subject == ""
    parent = box.receive(AISHA, "Door", "x")
    assert box.receive(AISHA, None, "y", in_reply_to=parent.id).subject == "Re: Door"


def test_default_run_tokens_differ_between_mailboxes() -> None:
    scenario = load_scenario()
    clock = SimClock(START, 20, FakeMonotonic())
    first = MockMailbox(scenario.agency, scenario.contacts, clock)
    second = MockMailbox(scenario.agency, scenario.contacts, clock)
    a = first.receive(AISHA, "s", "t")
    b = second.receive(AISHA, "s", "t")
    assert a.id != b.id and a.thread_id != b.thread_id
    assert re.fullmatch(r"msg_[a-z0-9]{6}1", a.id)
    token = a.id.removeprefix("msg_")[:-1]
    assert re.fullmatch(r"[a-z0-9]{6}", token)
    assert second.page(None, None, None).cursor != first.page(None, None, None).cursor
    empty = MockMailbox(scenario.agency, scenario.contacts, clock, run_token="zz")
    assert empty.page(None, None, None).cursor == "cur_zz_0"


def test_cursor_from_another_run_is_rejected() -> None:
    scenario = load_scenario()
    clock = SimClock(START, 20, FakeMonotonic())
    a = MockMailbox(scenario.agency, scenario.contacts, clock, run_token="aaaaaa")
    b = MockMailbox(scenario.agency, scenario.contacts, clock, run_token="bbbbbb")
    a.receive(AISHA, "s", "t")
    b.receive(AISHA, "s", "t")
    cursor = a.page(None, None, None).cursor
    with pytest.raises(MailboxError) as info:
        b.page(cursor, None, None)
    assert info.value.status == 422 and info.value.code == "validation_failed"


def test_message_id_header_follows_id() -> None:
    box, _ = make_mailbox()
    message = box.receive(AISHA, "s", "t")
    assert message.headers.message_id == "<msg_t1@northgatelets.example>"
