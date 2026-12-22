"""Safe send (D20): `send_started` before the POST, `sent` / `send_failed` after, `reconcile_sends` after a crash."""

from datetime import UTC, datetime, timedelta

from dwelly.store.records import CaseAction, Party
from dwelly.store.store import Store
from tests.support import T0, DbSchema, build_message

AISHA = Party("aisha.rahman@example.com", "tenant", "Aisha Rahman")
TEXT = "The locksmith will come at 3pm."


async def lock_case(store: Store) -> int:
    await store.insert_messages(
        [build_message("m1", text="Door will not lock", thread_id="thr_1")], "cur"
    )
    ids = await store.apply_triage(
        "m1",
        [
            CaseAction(
                case_id=None, urgency="urgent", title="Door", party=AISHA, text="Door"
            )
        ],
    )
    assert ids
    return ids[0]


async def start(store: Store, case_id: int, text: str = TEXT) -> int:
    return await store.begin_send(case_id, AISHA.email, "thr_1", "Re: Help", text)


def outbound_copy(message_id: str = "m2", text: str = TEXT, minutes: int = 5):
    return build_message(
        message_id,
        direction="outbound",
        to=AISHA.email,
        text=text,
        thread_id="thr_1",
        date=T0 + timedelta(minutes=minutes),
    )


def later() -> datetime:
    return datetime.now(UTC) + timedelta(seconds=5)


async def test_begin_send_writes_an_unfinished_send_started_event(db: DbSchema) -> None:
    async with db.store() as store:
        case_id = await lock_case(store)
        seq = await start(store, case_id)
        events = await store.case_events(case_id)
        started = [e for e in events if e.kind == "send_started"]
        assert [e.seq for e in started] == [seq]
        assert (
            started[0].data["to"] == AISHA.email
            and started[0].data["thread_id"] == "thr_1"
        )
        assert "text" not in started[0].data  # a hash, not the text


async def test_a_crash_after_the_post_is_resolved_by_the_synced_outbound_copy(
    db: DbSchema,
) -> None:
    async with db.store() as store:
        case_id = await lock_case(store)
        seq = await start(store, case_id)
        # the POST happened, the process died before `sent` was written; sync stores the copy
        await store.insert_messages([outbound_copy()], "cur2")

        result = await store.reconcile_sends(case_id)
        assert result.sent == [seq] and not result.failed and result.ready
        assert await store.case_message(case_id, "m2") is not None
        sent = [e for e in await store.case_events(case_id) if e.kind == "sent"]
        assert sent[0].data["message_id"] == "m2" and sent[0].data["send_seq"] == seq

        again = await store.reconcile_sends(case_id)  # nothing unfinished any more
        assert not again.sent and not again.failed and again.ready


async def test_no_copy_after_sync_passed_means_the_send_failed(db: DbSchema) -> None:
    async with db.store() as store:
        case_id = await lock_case(store)
        seq = await start(store, case_id)

        first = await store.reconcile_sends(
            case_id
        )  # sync may be behind: no poll since
        assert first.not_ready == [seq] and not first.ready

        await store.insert_messages(
            [], "cur3", polled_at=later()
        )  # a poll that started after
        second = await store.reconcile_sends(case_id)
        assert second.failed == [seq] and second.ready
        failed = [
            e for e in await store.case_events(case_id) if e.kind == "send_failed"
        ]
        assert failed[0].data["send_seq"] == seq


async def test_a_copy_to_someone_else_or_with_other_text_does_not_count(
    db: DbSchema,
) -> None:
    async with db.store() as store:
        case_id = await lock_case(store)
        seq = await start(store, case_id)
        other_text = outbound_copy("m2", text="Something else entirely.")
        elsewhere = build_message(
            "m3",
            direction="outbound",
            to="leo.marsh@example.com",
            text=TEXT,
            thread_id="thr_1",
            date=T0 + timedelta(minutes=6),
        )
        await store.insert_messages([other_text, elsewhere], "cur2")
        await store.reconcile_sends(case_id)  # stamps the check
        await store.insert_messages([], "cur3", polled_at=later())
        result = await store.reconcile_sends(case_id)
        assert result.failed == [seq] and not result.sent


async def test_two_identical_copies_are_unknown_not_guessed(db: DbSchema) -> None:
    async with db.store() as store:
        case_id = await lock_case(store)
        seq = await start(store, case_id)
        await store.insert_messages(
            [outbound_copy("m2"), outbound_copy("m3", minutes=6)], "cur2"
        )
        result = await store.reconcile_sends(case_id)
        assert result.unknown == [seq] and not result.ready


async def test_a_finished_send_is_not_reconciled_and_a_copy_is_used_once(
    db: DbSchema,
) -> None:
    async with db.store() as store:
        case_id = await lock_case(store)
        first = await start(store, case_id)
        message = outbound_copy("m2")
        await store.insert_messages([message], "cur2")
        await store.record_sent(case_id, message, AISHA, send_seq=first)
        second = await start(store, case_id)  # the same text again, a real second send
        result = await store.reconcile_sends(case_id)
        assert not result.sent  # m2 already belongs to the first send
        assert result.not_ready == [second]


async def test_a_rejected_post_is_recorded_as_failed(db: DbSchema) -> None:
    async with db.store() as store:
        case_id = await lock_case(store)
        seq = await start(store, case_id)
        await store.fail_send(case_id, seq, "400 invalid recipient")
        result = await store.reconcile_sends(case_id)
        assert (
            result.ready
            and not result.sent
            and not result.failed
            and not result.not_ready
        )


async def test_a_copy_already_linked_to_a_case_is_not_taken_again(db: DbSchema) -> None:
    async with db.store() as store:
        case_id = await lock_case(store)
        other = await store.add_case("Other")
        message = outbound_copy("m2")
        await store.insert_messages([message], "cur2")
        await store.record_sent(other, message, AISHA)  # belongs to another case's send
        seq = await start(store, case_id)
        result = await store.reconcile_sends(case_id)
        assert result.not_ready == [seq] and not result.sent


async def test_a_reconciled_send_keeps_the_role_and_name_of_the_recipient(
    db: DbSchema,
) -> None:
    async with db.store() as store:
        case_id = await lock_case(store)
        keyline = Party("jobs@keyline.example", "contractor", "Keyline Locksmiths")
        await store.begin_send(
            case_id,
            keyline.email,
            "thr_1",
            "Door",
            TEXT,
            role=keyline.role,
            name=keyline.name,
        )
        copy = build_message(
            "m2",
            direction="outbound",
            to=keyline.email,
            text=TEXT,
            thread_id="thr_1",
            date=T0 + timedelta(minutes=5),
        )
        await store.insert_messages([copy], "cur2")
        await store.reconcile_sends(case_id)
        case = await store.case(case_id)
        assert case is not None and keyline in case.parties
