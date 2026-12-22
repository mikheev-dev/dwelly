"""`Store` additions for the case agent's loop and the dispatcher (phase 5b)."""

import asyncio
from datetime import timedelta
from typing import Any

import pytest

from dwelly.model.client import CallRecord
from dwelly.policy import CHASE_AFTER, MAX_SILENCES, Urgency
from dwelly.store.records import CaseAction, Party
from dwelly.store.store import Store
from tests.support import T0, DbSchema, build_message

AISHA = Party("aisha.rahman@example.com", "tenant", "Aisha Rahman")


async def new_case(
    store: Store, message_id: str, urgency: str = "urgent", sender: str = AISHA.email
) -> int:
    """A case from one inbound email at T0 (the email event makes it need a run)."""
    await store.insert_messages(
        [build_message(message_id, sender=sender, thread_id=f"thr_{message_id}")], "cur"
    )
    ids = await store.apply_triage(
        message_id,
        [
            CaseAction(
                case_id=None,
                urgency=urgency,
                title=f"Case {message_id}",
                summary="s",
                party=Party(sender, "tenant", None),
                text="hello",
            )
        ],
    )
    assert ids
    return ids[0]


# --- claim with a reserved slot ---------------------------------------------------------------


async def test_claim_urgent_only_skips_routine_cases(db: DbSchema) -> None:
    async with db.store() as store:
        routine = await new_case(store, "m1", "routine")
        assert await store.claim_case("run-1", urgent_only=True) is None
        urgent = await new_case(store, "m2", "urgent")
        claimed = await store.claim_case("run-2", urgent_only=True)
        assert claimed == urgent
        again = await store.claim_case("run-3")
        assert again == routine


# --- run snapshot and news -------------------------------------------------------------------


async def test_the_run_snapshot_has_the_case_events_mail_and_newest_run_event(
    db: DbSchema,
) -> None:
    async with db.store() as store:
        case_id = await new_case(store, "m1")
        await store.insert_messages(
            [build_message("other", sender="leo@example.com")], "cur"
        )  # not linked to the case
        snapshot = await store.load_run_snapshot(case_id)
        assert (snapshot.case.id, snapshot.case.status) == (case_id, "open")
        assert [e.kind for e in snapshot.events] == ["email"]
        assert [m.message.id for m in snapshot.mail] == ["m1"]
        assert snapshot.seen_upto == snapshot.events[-1].seq
        with pytest.raises(LookupError):
            await store.load_run_snapshot(9999)


async def test_the_snapshot_seen_upto_is_the_newest_run_event_and_waits_for_a_decision(
    db: DbSchema,
) -> None:
    async with db.store() as store:
        case_id = await new_case(store, "m1")
        first = (await store.load_run_snapshot(case_id)).seen_upto
        assert first > 0
        # A quiet event is not a run-event.
        await store.add_event(case_id, "quote", "q", {})
        later = await store.load_run_snapshot(case_id)
        assert later.seen_upto == first and later.events[-1].kind == "quote"
        # A decision that holds the row lock is waited for, then seen.
        async with store.pool.acquire() as connection, connection.transaction():
            await connection.fetchval(
                "SELECT id FROM cases WHERE id = $1 FOR UPDATE", case_id
            )
            waiting = asyncio.create_task(store.load_run_snapshot(case_id))
            await asyncio.sleep(0.1)
            assert not waiting.done()
            seq = await connection.fetchval(
                "INSERT INTO events (case_id, kind) VALUES ($1, 'operator_decision') "
                "RETURNING seq",
                case_id,
            )
        assert (await asyncio.wait_for(waiting, 5)).seen_upto == seq


async def test_news_after_lists_only_newer_run_events(db: DbSchema) -> None:
    async with db.store() as store:
        case_id = await new_case(store, "m1")
        start = (await store.load_run_snapshot(case_id)).seen_upto
        await store.add_event(case_id, "quote", "q", {})
        decision = await store.add_event(
            case_id, "operator_decision", "go", {"kind": "instruction"}
        )
        news = await store.news_after(case_id, start)
        assert [(e.seq, e.kind) for e in news.events] == [
            (decision, "operator_decision")
        ]
        assert news.mail == [] and news.case.id == case_id
        assert (await store.news_after(case_id, decision)).events == []


async def test_news_after_reads_the_new_emails_with_their_flags_in_one_query(
    db: DbSchema, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with db.store() as store:
        case_id = await new_case(store, "m1")
        start = (await store.load_run_snapshot(case_id)).seen_upto
        for message_id, suspicious in (("m2", False), ("m3", True)):
            await store.insert_messages(
                [build_message(message_id, thread_id="thr_m1")], "cur"
            )
            await store.apply_triage(
                message_id,
                [CaseAction(case_id=case_id, urgency="urgent", text="more")],
                suspicious=suspicious,
                risk_reason="asks for data" if suspicious else "",
            )
        mail_reads: list[list[str] | None] = []
        real = store.fetch_mail

        async def counted(db: Any, case: int, ids: list[str] | None = None) -> Any:
            mail_reads.append(ids)
            return await real(db, case, ids)

        monkeypatch.setattr(store, "fetch_mail", counted)
        news = await store.news_after(case_id, start)
        assert [e.kind for e in news.events] == ["email", "email"]
        assert [(m.message.id, m.suspicious) for m in news.mail] == [
            ("m2", False),
            ("m3", True),
        ]
        assert mail_reads == [["m2", "m3"]]  # one query for all new mail, no N+1
        assert [p.email for p in news.case.parties] == [AISHA.email]


async def test_waiting_mail_from_case_parties_is_counted(db: DbSchema) -> None:
    async with db.store() as store:
        await new_case(store, "m1")
        await store.insert_messages(
            [build_message("m2", sender="peter@lindqvist.example")], "cur"
        )
        assert await store.count_untriaged_from([AISHA.email]) == 0
        assert await store.count_untriaged_from(["PETER@lindqvist.example"]) == 1
        assert await store.count_untriaged_from([]) == 0


# --- silence (D21): no_reply -------------------------------------------------------------------

PETER = "peter@lindqvist.example"


async def waiting_case(store: Store, party: str = PETER, name: str = "m1") -> int:
    """An urgent case whose run ended in `wait_for(party)` at sim time T0 (newest message)."""
    case_id = await new_case(store, name, "urgent")
    claimed = await store.claim_case("run-1")
    assert claimed is not None
    await store.end_run(
        case_id,
        status="waiting",
        summary="s",
        waiting_for=f"{party}: approval",
        event="wait",
        text="w",
        waiting_party=party,
    )
    await store.finish_case(
        case_id, "run-1", (await store.load_run_snapshot(case_id)).seen_upto
    )
    return case_id


async def test_no_reply_is_written_once_per_chase_interval(db: DbSchema) -> None:
    async with db.store() as store:
        case_id = await waiting_case(store)
        chase = timedelta(hours=CHASE_AFTER[Urgency.URGENT])
        assert await store.claim_case("run-2") is None
        assert (
            await store.write_due_no_reply_events(T0 + chase - timedelta(minutes=1))
            == []
        )
        assert await store.write_due_no_reply_events(T0 + chase) == [case_id]
        assert (
            await store.write_due_no_reply_events(T0 + chase) == []
        )  # once per interval
        (event,) = [e for e in await store.case_events(case_id) if e.kind == "no_reply"]
        assert PETER in event.text and event.data["party"] == PETER
        assert await store.claim_case("run-3") is not None  # a run-event: claimable
        await store.release_claim(case_id, "run-3")
        assert (
            await store.write_due_no_reply_events(T0 + chase * 2 - timedelta(minutes=1))
            == []
        )
        assert await store.write_due_no_reply_events(T0 + chase * 2) == [
            case_id
        ]  # the next interval
        kinds = [e.kind for e in await store.case_events(case_id)]
        assert kinds.count("no_reply") == 2


async def test_a_new_wait_for_starts_a_new_clock(db: DbSchema) -> None:
    async with db.store() as store:
        case_id = await waiting_case(store)
        chase = timedelta(hours=CHASE_AFTER[Urgency.URGENT])
        assert await store.write_due_no_reply_events(T0 + chase) == [case_id]
        # The agent chased and waits again, later: the clock restarts from the newest mail.
        await store.insert_messages([build_message("late", date=T0 + chase)], "c2")
        await store.end_run(
            case_id,
            status="waiting",
            summary="s",
            waiting_for=f"{PETER}: approval",
            event="wait",
            text="w",
            waiting_party=PETER,
        )
        assert (
            await store.write_due_no_reply_events(T0 + chase * 2 - timedelta(minutes=1))
            == []
        )
        assert await store.write_due_no_reply_events(T0 + chase * 2) == [case_id]


async def test_no_reply_is_not_written_when_the_awaited_party_answered(
    db: DbSchema,
) -> None:
    async with db.store() as store:
        case_id = await waiting_case(store)
        answer = build_message(
            "m2", sender=PETER, date=T0 + timedelta(minutes=30), thread_id="thr_p"
        )
        await store.insert_messages([answer], "c2")
        await store.apply_triage(
            "m2",
            [
                CaseAction(
                    case_id=case_id, urgency="urgent", party=Party(PETER), text="ok"
                )
            ],
        )
        assert await store.write_due_no_reply_events(T0 + timedelta(days=2)) == []


async def test_no_reply_ignores_cases_a_person_or_a_run_has(db: DbSchema) -> None:
    async with db.store() as store:
        plain = await waiting_case(store)
        for n in range(3):
            await new_case(store, f"x{n}")  # open cases: nobody is awaited
        for status in ("needs_operator", "manual", "closed"):
            other = await waiting_case(store, name=f"w_{status}")
            await store.pool.execute(
                "UPDATE cases SET status = $2 WHERE id = $1", other, status
            )
        busy = await waiting_case(store, name="busy")
        await store.pool.execute(
            "UPDATE cases SET claimed_by = 'x' WHERE id = $1", busy
        )
        assert await store.write_due_no_reply_events(T0 + timedelta(days=2)) == [plain]


async def test_an_email_of_the_awaited_party_in_another_case_does_not_answer(
    db: DbSchema,
) -> None:
    async with db.store() as store:
        waiting = await waiting_case(store)
        other = await new_case(store, "other", sender=PETER)  # Peter writes, elsewhere
        answer = build_message(
            "m2", sender=PETER, date=T0 + timedelta(minutes=30), thread_id="thr_o"
        )
        await store.insert_messages([answer], "c2")
        await store.apply_triage(
            "m2",
            [CaseAction(case_id=other, urgency="urgent", party=Party(PETER), text="x")],
        )
        chase = timedelta(hours=CHASE_AFTER[Urgency.URGENT])
        assert waiting in await store.write_due_no_reply_events(T0 + chase)


async def test_the_third_silence_hands_the_case_over_instead_of_a_new_run(
    db: DbSchema,
) -> None:
    async with db.store() as store:
        case_id = await waiting_case(store)
        chase = timedelta(hours=CHASE_AFTER[Urgency.URGENT])
        for n in range(1, MAX_SILENCES):
            assert await store.write_due_no_reply_events(T0 + chase * n) == [case_id]
            claimed = await store.claim_case(f"run-{n}")
            assert claimed == case_id
            await store.release_claim(case_id, f"run-{n}")
        assert await store.write_due_no_reply_events(T0 + chase * MAX_SILENCES) == []
        case = await store.case(case_id)
        assert case is not None and case.status == "needs_operator"
        assert PETER in (case.waiting_for or "") and "silent" in (
            case.waiting_for or ""
        )
        kinds = [e.kind for e in await store.case_events(case_id)]
        assert kinds.count("no_reply") == MAX_SILENCES - 1 and "handover" in kinds


# --- run failures live in the database --------------------------------------------------------


async def test_failures_are_counted_delay_the_claim_and_reset_on_success(
    db: DbSchema,
) -> None:
    async with db.store() as store:
        case_id = await new_case(store, "m1", "urgent")
        claimed = await store.claim_case("run-1")
        assert claimed is not None
        assert await store.count_run_failure(case_id) == 1
        await store.delay_retry(case_id, 60.0)
        await store.release_claim(case_id, "run-1")
        assert await store.claim_case("run-2") is None  # waiting out the backoff
        await store.delay_retry(case_id, 0.0)
        again = await store.claim_case("run-3")
        assert again is not None
        assert await store.count_run_failure(case_id) == 2
        await store.finish_case(
            case_id, "run-3", (await store.load_run_snapshot(case_id)).seen_upto
        )
        assert (
            await store.count_run_failure(case_id) == 1
        )  # finished: counting restarted


# --- emergency acknowledgement ----------------------------------------------------------------


async def test_emergency_cases_to_ack_until_an_ack_is_sent(db: DbSchema) -> None:
    async with db.store() as store:
        fire = await new_case(store, "m1", "emergency")
        await new_case(store, "m2", "urgent")
        assert await store.emergency_cases_to_ack() == [fire]

        seq = await store.begin_send(
            fire, AISHA.email, None, "Hello", "text", extra={"purpose": "emergency_ack"}
        )
        # Started but unresolved: it is still to be reconciled, so still listed.
        assert await store.emergency_cases_to_ack() == [fire]
        reply = build_message(
            "o1",
            direction="outbound",
            to=AISHA.email,
            text="text",
            date=T0 + timedelta(minutes=1),
        )
        await store.record_sent(fire, reply, AISHA, send_seq=seq)
        assert await store.emergency_cases_to_ack() == []


async def test_failed_acks_are_retried_three_times_then_given_up(db: DbSchema) -> None:
    async with db.store() as store:
        fire = await new_case(store, "m1", "emergency")
        for attempt in range(3):
            assert await store.emergency_cases_to_ack() == [fire], attempt
            seq = await store.begin_send(
                fire, AISHA.email, None, "Hi", "t", extra={"purpose": "emergency_ack"}
            )
            await store.fail_send(fire, seq, "rejected")
        assert await store.emergency_cases_to_ack() == []


async def test_a_closed_emergency_is_not_acknowledged(db: DbSchema) -> None:
    async with db.store() as store:
        fire = await new_case(store, "m1", "emergency")
        await store.pool.execute(
            "UPDATE cases SET status = 'closed' WHERE id = $1", fire
        )
        assert await store.emergency_cases_to_ack() == []


# --- model calls keep the run ------------------------------------------------------------------


async def test_a_model_call_keeps_its_run_id(db: DbSchema) -> None:
    async with db.store() as store:
        case_id = await new_case(store, "m1")
        record = CallRecord("c1", "case_agent", "fake", {"messages": []}, {}, 1, 2, 3)
        await store.record_model_call(record, case_id=case_id, run_id="run-7")
        (call,) = await store.model_calls()
        assert (call.case_id, call.run_id) == (case_id, "run-7")
