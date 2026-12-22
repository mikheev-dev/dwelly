"""`Outbox`, the one safe send (D20), on a real `Store` and the mock mailbox: no guards, no budget."""

import logging
from typing import Any

import pytest

from dwelly.agent.outbox import Outbox
from dwelly.mail.api import ApiError
from dwelly.mail.wire import Message
from dwelly.store.records import Party
from tests.component.agent.test_toolbox import AISHA, KEYLINE, Lab, lab
from tests.support import DbSchema


def outbox(h: Lab) -> Outbox:
    return Outbox(h.store, h.api)


async def kinds(h: Lab) -> list[str]:
    return [e.kind for e in await h.store.case_events(h.case_id)]


async def test_a_send_is_recorded_before_and_after_the_post_and_links_the_party(
    db: DbSchema,
) -> None:
    async with lab(db) as h:
        keyline = Party(KEYLINE, "contractor", "Keyline Locksmiths")
        result = await outbox(h).send(
            h.case_id,
            keyline,
            "Can you attend?",
            subject="Door",
            extra={"purpose": "x"},
        )
        assert result.outcome == "sent" and result.sent
        (mail,) = (await h.api.list_page(direction="outbound")).messages
        assert mail.to[0].email == KEYLINE and mail.subject == "Door"
        events = await h.store.case_events(h.case_id)
        started = next(e for e in events if e.kind == "send_started")
        sent = next(e for e in events if e.kind == "sent")
        assert sent.data["send_seq"] == started.seq
        assert (started.data["role"], started.data["purpose"]) == ("contractor", "x")
        case = await h.store.case(h.case_id)
        assert case is not None and KEYLINE in {p.email for p in case.parties}


async def test_the_sent_log_line_carries_the_new_text_without_quoted_history(
    db: DbSchema, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    async with lab(db) as h:
        text = "Can you attend?\n\nOn Mon, 13 Apr at 09:00, X wrote:\n> old"
        await outbox(h).send(h.case_id, Party(KEYLINE, "contractor", "K"), text)
    (record,) = [r for r in caplog.records if getattr(r, "kind", "") == "sent"]
    assert record.body == "Can you attend?"  # type: ignore[attr-defined]


async def test_a_reply_goes_into_the_thread_of_the_email_it_answers(
    db: DbSchema,
) -> None:
    async with lab(db) as h:
        result = await outbox(h).send(
            h.case_id, Party(AISHA), "On it.", in_reply_to=h.first.id
        )
        assert result.sent
        (mail,) = (await h.api.list_page(direction="outbound")).messages
        assert (mail.thread_id, mail.in_reply_to) == (h.first.thread_id, h.first.id)


async def test_an_invalid_request_is_rejected_before_anything_is_recorded(
    db: DbSchema,
) -> None:
    async with lab(db) as h:
        result = await outbox(h).send(h.case_id, Party("not-an-address"), "Hi")
        assert result.outcome == "rejected" and "not a valid" in result.text
        assert "send_started" not in await kinds(h)


async def test_a_4xx_is_rejected_and_an_ambiguous_failure_is_unknown(
    db: DbSchema, monkeypatch: pytest.MonkeyPatch
) -> None:
    for status, outcome in ((422, "rejected"), (500, "unknown"), (None, "unknown")):
        async with lab(db) as h:

            async def broken(request: Any, status: int | None = status) -> Message:
                raise ApiError("POST /messages", status, "x", "boom")

            monkeypatch.setattr(h.api, "send", broken)
            result = await outbox(h).send(
                h.case_id, Party(AISHA), "Hi", in_reply_to=h.first.id
            )
            assert result.outcome == outcome, status
            recorded = await kinds(h)
            assert recorded.count("send_started") == 1
            assert ("send_failed" in recorded) == (outcome == "rejected")
