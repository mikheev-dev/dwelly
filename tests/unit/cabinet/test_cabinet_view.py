"""Pure view helpers of the cabinet: ordering, sim-time texts, state labels, cost."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from dwelly.cabinet.view import (
    CaseCard,
    FeedRow,
    call_title,
    deadline_badge,
    deadline_text,
    event_row,
    event_view,
    format_minutes,
    humanize,
    is_overdue,
    mail_row,
    md,
    merge_feed,
    order_cards,
    overdue_banner,
    plain_reason,
    property_text,
    state_text,
    stop_reason,
)
from dwelly.mock.model_proxy import PRICES, call_cost

NOW = datetime(2026, 4, 13, 12, 0, tzinfo=UTC)


def card(case_id: int = 1, **changes: object) -> CaseCard:
    fields: dict[str, object] = {
        "id": case_id,
        "title": "Leak",
        "urgency": "routine",
        "status": "open",
        "summary": "",
        "deadline": None,
        "waiting_for": None,
        "last_activity": None,
        "quote_amount": None,
    }
    return CaseCard(**(fields | changes))  # type: ignore[arg-type]


@pytest.mark.unit
def test_cards_need_operator_first_then_urgency_then_deadline() -> None:
    soon = NOW + timedelta(hours=1)
    later = NOW + timedelta(hours=5)
    cards = [
        card(1, urgency="emergency"),
        card(2, urgency="routine", status="needs_operator"),
        card(3, urgency="urgent", status="needs_operator", deadline=later),
        card(4, urgency="urgent", status="needs_operator", deadline=soon),
        card(5, urgency="urgent", deadline=later),
        card(6, urgency="urgent", deadline=soon),
        card(7, urgency="urgent"),
    ]
    assert [c.id for c in order_cards(cards)] == [4, 3, 2, 1, 6, 5, 7]


@pytest.mark.unit
def test_closed_cases_go_last() -> None:
    cards = [card(1, status="closed", urgency="emergency"), card(2)]
    assert [c.id for c in order_cards(cards)] == [2, 1]


@pytest.mark.unit
@pytest.mark.parametrize(
    ("minutes", "text"), [(0, "0 min"), (35, "35 min"), (60, "1 h"), (125, "2 h 5 min")]
)
def test_format_minutes(minutes: int, text: str) -> None:
    assert format_minutes(minutes) == text


@pytest.mark.unit
def test_waiting_state_names_the_party_and_uses_sim_now() -> None:
    waiting = card(
        status="waiting",
        waiting_for="peter@example.com: approval of the quote",
        waiting_party="peter@example.com",
        waiting_name="Peter Hale",
        waiting_since=NOW - timedelta(minutes=35),
    )
    assert state_text(waiting, NOW) == "Waiting for Peter Hale, 35 min"
    quoted = replace(waiting, quote_amount=290.0)
    assert (
        state_text(quoted, NOW) == "Approval of £290 — waiting for Peter Hale, 35 min"
    )
    nameless = replace(waiting, waiting_name=None)
    assert state_text(nameless, NOW) == "Waiting for peter@example.com, 35 min"


@pytest.mark.unit
def test_waiting_time_is_never_negative_when_clock_is_behind() -> None:
    waiting = card(
        status="waiting",
        waiting_party="t@example.com",
        last_activity=NOW + timedelta(minutes=5),
    )
    assert state_text(waiting, NOW) == "Waiting for t@example.com, 0 min"


@pytest.mark.unit
def test_states_in_plain_words() -> None:
    handed = NOW - timedelta(minutes=20)
    assert (
        state_text(card(status="needs_operator", handed_at=handed), NOW)
        == "Needs a person, 20 min"
    )
    assert (
        state_text(
            card(status="needs_operator", urgency="emergency", handed_at=handed), NOW
        )
        == "With a person, 20 min"
    )
    assert state_text(card(status="manual"), NOW) == "Taken over by a person"
    assert state_text(card(status="closed"), NOW) == "Closed"
    assert state_text(card(status="open"), NOW) == "Queued for the agent"
    assert (
        state_text(card(status="open", running=True), NOW)
        == "The agent is working on it now"
    )


@pytest.mark.unit
def test_deadline_text_due_and_overdue() -> None:
    assert deadline_text(card(), NOW) is None
    assert (
        deadline_text(card(deadline=NOW + timedelta(minutes=70)), NOW)
        == "due in 1 h 10 min"
    )
    assert (
        deadline_text(card(deadline=NOW - timedelta(minutes=20)), NOW)
        == "overdue by 20 min"
    )


@pytest.mark.unit
def test_an_emergency_with_a_person_is_never_overdue_noise() -> None:
    late = NOW - timedelta(minutes=20)
    emergency = card(urgency="emergency", status="needs_operator", deadline=late)
    assert deadline_text(emergency, NOW) is None
    assert deadline_text(card(status="manual", deadline=late), NOW) is None
    assert deadline_text(card(status="closed", deadline=late), NOW) is None
    assert deadline_text(card(status="needs_operator", deadline=late), NOW) == (
        "overdue by 20 min"
    )


ADDRESSES = {"prop_8_quay_5": "Flat 5, 8 Quay Street, Bristol BS1 4DJ"}


@pytest.mark.unit
def test_triage_reasons_read_in_plain_words() -> None:
    assert plain_reason(
        "Hand-over topic payment_dispute: a charge on a statement.", ADDRESSES
    ) == ("A payment dispute always goes to a person: a charge on a statement.")
    assert plain_reason("suspicious: asks for a tenant's rent.") == (
        "Looks suspicious: asks for a tenant's rent."
    )
    assert plain_reason("Emergency: water at prop_8_quay_5.", ADDRESSES) == (
        "Emergency: water at Flat 5, 8 Quay Street, Bristol BS1 4DJ."
    )
    # tool names become words, e-mail addresses stay as they are
    assert plain_reason("authorise_work was refused for jo_b@x.example") == (
        "Authorise work was refused for jo_b@x.example"
    )


@pytest.mark.unit
def test_message_ids_never_reach_the_operator() -> None:
    assert humanize("Peter approved £290 (msg_rl2gx929). See msg_a1.") == (
        "Peter approved £290. See an email."
    )


@pytest.mark.unit
def test_stop_reason_only_for_cases_that_need_a_person() -> None:
    assert stop_reason(card(status="waiting", waiting_for="x: y"), {}) is None
    assert stop_reason(card(status="needs_operator"), {}) == "No reason was recorded."


@pytest.mark.unit
def test_property_shows_the_address_or_says_it_is_unknown() -> None:
    assert property_text("prop_8_quay_5", ADDRESSES) == ADDRESSES["prop_8_quay_5"]
    assert property_text("prop_1_a", {}) == "prop 1 a (address not recorded yet)"
    assert property_text(None, ADDRESSES) is None


@pytest.mark.unit
def test_markdown_from_emails_is_escaped() -> None:
    escaped = md("**bold** <script>alert(1)</script> [l](http://x) :red[x] $1")
    assert "<script>" not in escaped
    assert escaped.startswith("\\*\\*bold\\*\\*")
    assert "\\$1" in escaped


@pytest.mark.unit
def test_tool_events_show_what_was_done_or_refused() -> None:
    ok = event_view(
        "tool", "", {"tool": "find_contact", "args": "email=k@x", "ok": True}
    )
    assert ok is not None
    assert (ok.title, ok.detail) == ("Agent used find contact", "email=k@x")
    refused = event_view(
        "tool",
        "Refused: a person has taken this case.",
        {"tool": "send_email", "ok": False},
    )
    assert refused is not None
    assert refused.title == "Refused: send email"
    assert refused.detail == "Refused: a person has taken this case."


@pytest.mark.unit
def test_operator_decisions_and_sends_in_the_conversation() -> None:
    sent = event_view(
        "operator_decision", "Hello", {"kind": "send_text", "to": "a@example.com"}
    )
    assert sent is not None
    assert sent.title == "Operator sent a reply to a@example.com"
    approved = event_view("operator_decision", "", {"kind": "approve"})
    assert approved is not None
    assert approved.title == "Operator approved the spend"
    # the email itself is shown, so its link and send events are not
    assert event_view("sent", "Sent to a", {}) is None
    assert event_view("email", "x", {}) is None
    unknown = event_view("brand_new", "t", {})
    assert unknown is not None
    assert unknown.title == "Brand new"


def agent_reply(*tools: str) -> dict:
    calls = [{"function": {"name": t, "arguments": "{}"}} for t in tools]
    return {"choices": [{"message": {"content": "", "tool_calls": calls}}]}


def json_reply(answer: dict) -> dict:
    import json

    return {"choices": [{"message": {"content": json.dumps(answer)}}]}


@pytest.mark.unit
def test_model_calls_read_as_what_the_model_decided() -> None:
    assert call_title("case_agent", agent_reply("hand_over"), 1) == (
        "New agent run. Agent chose hand over"
    )
    assert call_title("case_agent", agent_reply(), 2) == (
        "Agent answered without a tool"
    )
    triage = {
        "auto_reply": False,
        "suspicious": False,
        "issues": [{"title": "Lock", "urgency": "urgent", "topic": "maintenance"}],
    }
    assert call_title("triage", json_reply(triage), None) == (
        "Triage: Lock (urgent, maintenance)"
    )
    assert call_title("contractor_judge", json_reply({"authorises": False}), None) == (
        "Go-ahead check: not a go-ahead"
    )
    assert call_title("triage", {"choices": []}, None) == "Triage: no issue"


T1 = NOW + timedelta(seconds=1)


@pytest.mark.unit
def test_feed_rows_from_mail_and_events() -> None:
    inbound = mail_row(
        NOW,
        3,
        "inbound",
        {"subject": "Leak", "from": {"email": "l@x", "name": "Leo"}},
        True,
    )
    assert inbound.title == "Email from Leo (flagged as suspicious)"
    outbound = mail_row(
        NOW, 3, "outbound", {"subject": "Re: Leak", "to": [{"email": "l@x"}]}, False
    )
    assert outbound.title == "Agency emailed l@x"
    sorted_ = event_row(NOW, 3, "email", "Leak", {"topic": "payment_dispute"})
    assert sorted_ is not None
    assert (sorted_.group, sorted_.title) == (
        "triage",
        "Email sorted into the case (payment dispute)",
    )
    assert event_row(NOW, 3, "send_started", "", {}) is None
    decision = event_row(NOW, 3, "operator_decision", "", {"kind": "close"})
    assert decision is not None
    assert decision.group == "operator"


@pytest.mark.unit
def test_merge_feed_orders_newest_first_and_filters() -> None:
    rows = [
        FeedRow(NOW, 1, "mail", "", "a", ""),
        FeedRow(T1, 2, "tool", "", "b", ""),
        FeedRow(T1 + timedelta(seconds=1), 1, "model", "", "c", "", call_id=7),
    ]
    assert [r.title for r in merge_feed(rows)] == ["c", "b", "a"]
    assert [r.title for r in merge_feed(rows, groups=["mail", "tool"])] == ["b", "a"]
    assert [r.title for r in merge_feed(rows, case_id=1)] == ["c", "a"]
    assert [r.title for r in merge_feed(rows, limit=1)] == ["c"]


@pytest.mark.unit
def test_call_cost_uses_the_mock_price_table() -> None:
    price_in, price_out = PRICES["claude-sonnet-5-5"]
    expected = (1000 * price_in + 500 * price_out) / 1_000_000
    assert call_cost("anthropic/claude-sonnet-5.5", 1000, 500) == pytest.approx(
        expected
    )


@pytest.mark.unit
def test_call_cost_other_ids_are_priced_as_haiku_like_the_mock() -> None:
    price_in, price_out = PRICES["claude-haiku-5-5"]
    assert call_cost("openai/gpt-5.6-luna", 1_000_000, 1_000_000) == pytest.approx(
        price_in + price_out
    )


@pytest.mark.unit
def test_an_authorised_event_reads_as_work_authorised() -> None:
    # The cabinet shows the title, then the event text ("Keyline Locksmiths, £290, basis: ...").
    view = event_view("authorised", "Keyline, £290", {})
    assert view is not None
    assert (view.title, view.detail) == ("Work authorised", "Keyline, £290")


@pytest.mark.unit
def test_deadline_badge_is_red_when_overdue_orange_under_an_hour_else_grey() -> None:
    def badge(minutes: int) -> tuple[str, str] | None:
        return deadline_badge(card(deadline=NOW + timedelta(minutes=minutes)), NOW)

    assert badge(-184) == ("⏰ overdue 3 h 4 min", "red")
    assert badge(40) == ("due in 40 min", "orange")
    assert badge(59) == ("due in 59 min", "orange")
    assert badge(60) == ("due in 1 h", "gray")
    assert deadline_badge(card(), NOW) is None
    assert deadline_badge(card(deadline=NOW, status="closed"), NOW) is None


@pytest.mark.unit
def test_overdue_cases_come_first_within_their_group() -> None:
    late = card(1, urgency="routine", deadline=NOW - timedelta(minutes=5))
    soon = card(2, urgency="urgent", deadline=NOW + timedelta(minutes=5))
    person = card(3, status="needs_operator", urgency="routine")
    assert [c.id for c in order_cards([soon, late, person], NOW)] == [3, 1, 2]
    assert [c.id for c in order_cards([soon, late], NOW)] == [1, 2]
    assert is_overdue(late, NOW) and not is_overdue(soon, NOW)


@pytest.mark.unit
def test_overdue_banner_names_who_waits_and_since_when() -> None:
    due = datetime(2026, 4, 13, 13, 2, tzinfo=UTC)
    late = card(urgency="urgent", deadline=due, author="Aisha Rahman")
    assert overdue_banner(late, NOW + timedelta(hours=2)) == (
        "Aisha Rahman waits since 09:02: the reply was due at 13:02"
    )
    assert overdue_banner(late, NOW) is None  # not late yet


@pytest.mark.unit
def test_mail_rows_carry_the_full_text_for_the_arrow() -> None:
    body = {
        "id": "msg_1",
        "subject": "Leak",
        "text": "Water everywhere",
        "from": {"email": "l@x", "name": "Leo"},
        "to": [{"email": "a@agency", "name": None}],
    }
    row = mail_row(NOW, 3, "inbound", body, False)
    assert row.mail is not None
    assert (row.mail.key, row.mail.sender, row.mail.recipients) == (
        "msg_1",
        "Leo <l@x>",
        "a@agency",
    )
    assert row.mail.text == "Water everywhere"
