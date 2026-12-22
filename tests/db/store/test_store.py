"""`Store` on real Postgres; each test has its own temporary schema."""

import asyncio
import logging
from datetime import UTC, datetime, timedelta

import asyncpg
import pytest

from dwelly.mail.wire import Address, Message, MessageHeaders
from dwelly.model.client import CallRecord
from dwelly.store.store import URGENCIES
from tests.support import DbSchema

T0 = datetime(2026, 4, 13, 9, 0, tzinfo=UTC)


def make_message(
    n: int, direction: str = "inbound", date: datetime = T0, **extra: object
) -> Message:
    sender = Address(email="aisha@example.com", name="Aisha")
    agency = Address(email="agency@example.com")
    return Message(
        id=f"msg_{n}",
        thread_id=f"thr_{n}",
        direction=direction,
        from_=sender if direction == "inbound" else agency,
        to=[agency if direction == "inbound" else sender],
        cc=[],
        subject=f"Subject {n}",
        text="Hello",
        date=date.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
        in_reply_to=None,
        headers=MessageHeaders(message_id=f"<{n}@x>", in_reply_to=None, references=[]),
        **extra,
    )


async def test_schema_applied_twice_is_a_noop(db: DbSchema) -> None:
    async with db.store() as store:
        await store.insert_messages([make_message(1)], "cur_1")
    async with db.store() as store:  # second open applies schema.sql again
        await store.apply_schema()
        assert await store.message_ids() == ["msg_1"]
        assert await store.cursor() == "cur_1"


async def test_insert_twice_stores_once_and_reports_new_inbound_only_once(
    db: DbSchema,
) -> None:
    page = [make_message(1), make_message(2, "outbound"), make_message(3)]
    async with db.store() as store:
        first = await store.insert_messages(page, "cur_3")
        second = await store.insert_messages(page, "cur_3")
        assert first == ["msg_1", "msg_3"]
        assert second == []
        assert await store.message_ids() == ["msg_1", "msg_2", "msg_3"]


async def test_message_round_trips_as_returned_by_the_api(db: DbSchema) -> None:
    original = make_message(1, vendor_flag="kept")
    async with db.store() as store:
        await store.insert_messages([original], "cur_1")
        assert await store.message("msg_1") == original
        assert await store.message("missing") is None


async def test_cursor_is_saved_in_the_same_transaction(db: DbSchema) -> None:
    async with db.store() as store:
        await store.insert_messages([make_message(1)], "cur_1")
        with pytest.raises(asyncpg.PostgresError):
            # Postgres refuses NUL in text: the failure comes after the messages are inserted.
            await store.insert_messages([make_message(2)], "bad\x00cursor")
        assert await store.cursor() == "cur_1"
        assert await store.message_ids() == ["msg_1"]


async def test_reset_cursor(db: DbSchema) -> None:
    async with db.store() as store:
        assert await store.cursor() is None
        await store.insert_messages([], "cur_0")
        await store.reset_cursor()
        assert await store.cursor() is None


async def test_sim_now_is_the_latest_message_date_and_never_decreases(
    db: DbSchema,
) -> None:
    async with db.store() as store:
        assert await store.sim_now() is None
        await store.insert_messages([make_message(1, date=T0)], "c1")
        later = T0 + timedelta(hours=2)
        await store.insert_messages([make_message(2, date=later)], "c2")
        # A restarted mock starts its clock again: older dates must not move "now" back.
        await store.insert_messages([make_message(3, date=T0)], "c3")
        assert await store.sim_now() == later


async def test_claim_finish_then_nothing_left(db: DbSchema) -> None:
    async with db.store() as store:
        quiet = await store.add_case("quiet")
        busy = await store.add_case("busy")
        await store.add_event(busy, "email", "new mail")
        await store.add_event(quiet, "note", "does not count")
        claimed = await store.claim_case("run-1")
        assert claimed == busy
        assert await store.claim_case("run-2") is None  # claimed, and quiet needs none
        seen = (await store.load_run_snapshot(busy)).seen_upto
        assert await store.finish_case(busy, "run-1", seen)
        assert await store.claim_case("run-3") is None


async def test_event_after_the_claim_makes_the_case_needed_again(db: DbSchema) -> None:
    async with db.store() as store:
        case_id = await store.add_case("c")
        await store.add_event(case_id, "email")
        claimed = await store.claim_case("run-1")
        assert claimed is not None
        seen = (await store.load_run_snapshot(case_id)).seen_upto  # what the run saw
        await store.add_event(case_id, "decision", "operator said yes")
        await store.finish_case(case_id, "run-1", seen)
        again = await store.claim_case("run-2")
        assert again == case_id


async def test_claims_are_ordered_by_urgency_then_deadline(db: DbSchema) -> None:
    async with db.store() as store:
        late = await store.add_case("urgent late", "urgent", T0 + timedelta(hours=9))
        soon = await store.add_case("urgent soon", "urgent", T0 + timedelta(hours=2))
        routine = await store.add_case("routine", "routine", T0)
        emergency = await store.add_case(
            "emergency", "emergency", T0 + timedelta(hours=1)
        )
        for case_id in (late, soon, routine, emergency):
            await store.add_event(case_id, "email")
        order = []
        for n in range(4):
            claimed = await store.claim_case(f"run-{n}")
            assert claimed is not None
            order.append(claimed)
        assert order == [emergency, soon, late, routine]


async def test_claims_skip_cases_that_are_not_the_agents(db: DbSchema) -> None:
    async with db.store() as store:
        for status in ("manual", "needs_operator", "closed"):
            case_id = await store.add_case(status, status=status)
            await store.add_event(case_id, "email")
        assert await store.claim_case("run-1") is None


async def test_concurrent_claims_return_different_cases(db: DbSchema) -> None:
    async with db.store() as store:
        ids = [await store.add_case(f"case {n}") for n in range(2)]
        for case_id in ids:
            await store.add_event(case_id, "email")
        claims = await asyncio.gather(*(store.claim_case(f"run-{n}") for n in range(5)))
        got = [c for c in claims if c is not None]
        assert sorted(got) == sorted(ids)


async def test_a_claimed_case_is_skipped_even_with_new_events(db: DbSchema) -> None:
    async with db.store() as store:
        case_id = await store.add_case("c")
        await store.add_event(case_id, "email")
        assert await store.claim_case("run-1")
        await store.add_event(case_id, "decision")
        assert await store.claim_case("run-2") is None


async def test_release_claim_makes_the_case_claimable_with_handled_upto_unchanged(
    db: DbSchema,
) -> None:
    async with db.store() as store:
        case_id = await store.add_case("c")
        seq = await store.add_event(case_id, "email")
        assert await store.claim_case("run-1")
        assert await store.release_claim(case_id, "run-1")
        again = await store.claim_case("run-2")
        assert again == case_id
        handled = await store.pool.fetchval(
            "SELECT handled_upto FROM cases WHERE id = $1", case_id
        )
        assert handled == 0 < seq  # nothing was marked handled


async def test_finish_and_release_with_a_wrong_run_id_change_nothing(
    db: DbSchema,
) -> None:
    async with db.store() as store:
        case_id = await store.add_case("c")
        seq = await store.add_event(case_id, "email")
        assert await store.claim_case("owner")
        assert not await store.finish_case(case_id, "intruder", seq)
        assert not await store.release_claim(case_id, "intruder")
        assert await store.claim_case("third") is None  # still claimed by "owner"
        assert await store.finish_case(case_id, "owner", seq)
        assert await store.claim_case("fourth") is None  # handled


async def test_release_all_claims_frees_everything(db: DbSchema) -> None:
    async with db.store() as store:
        for n in range(3):
            await store.add_event(await store.add_case(f"case {n}"), "email")
        for n in range(3):
            assert await store.claim_case(f"run-{n}")
        assert await store.claim_case("late") is None
        assert await store.release_all_claims() == 3
        assert await store.release_all_claims() == 0
        assert await store.claim_case("late") is not None


async def test_nul_characters_are_removed_before_insert_and_logged_once(
    db: DbSchema, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING)
    poison = make_message(1)
    poison.text = "before\x00after"
    async with db.store() as store:
        assert await store.insert_messages([poison], "cur_1") == ["msg_1"]
        stored = await store.message("msg_1")
        assert stored is not None and stored.text == "beforeafter"
        await store.insert_messages([poison], "cur_1")  # re-poll: no second line
    lines = [r.getMessage() for r in caplog.records if "NUL" in r.getMessage()]
    assert len(lines) == 1 and "msg_1" in lines[0]


async def test_urgency_values_are_checked_by_the_database(db: DbSchema) -> None:
    async with db.store() as store:
        for urgency in URGENCIES:
            await store.add_case(urgency, urgency)
        with pytest.raises(asyncpg.CheckViolationError):
            await store.add_case("bad", "whenever")


async def test_applying_the_schema_concurrently_is_safe(db: DbSchema) -> None:
    async with db.store() as store:
        await asyncio.gather(*(store.apply_schema() for _ in range(5)))


async def test_model_call_round_trips_jsonb(db: DbSchema) -> None:
    record = CallRecord(
        call_id="call_1",
        purpose="triage",
        model="haiku",
        request={"messages": [{"role": "user", "content": "héllo"}], "n": [1, 2]},
        response={"choices": [{"message": {"content": None}}]},
        prompt_tokens=12,
        completion_tokens=3,
        latency_ms=450,
    )
    async with db.store() as store:
        case_id = await store.add_case("c")
        await store.record_model_call(record, case_id=case_id)
        await store.record_model_call(record, error="ModelError: boom")
        first, second = await store.model_calls()
        assert first.record == record
        assert first.case_id == case_id
        assert first.error is None
        assert second.case_id is None
        assert second.error == "ModelError: boom"


async def test_an_authorisation_is_an_event_stamped_with_the_sim_time(
    db: DbSchema,
) -> None:
    async with db.store() as store:
        await store.insert_messages([make_message(1, date=T0)], "cur_1")
        case_id = await store.add_case("Door")
        seq = await store.record_authorisation(
            case_id, "jobs@keyline.example", 240.0, "within_limit", "Keyline, £240"
        )
        (event,) = [e for e in await store.case_events(case_id) if e.seq == seq]
        assert (event.kind, event.text) == ("authorised", "Keyline, £240")
        assert event.data["basis"] == "within_limit"
        stamp = await store.pool.fetchval(
            "SELECT sim_time FROM events WHERE seq = $1", seq
        )
        assert stamp == T0
