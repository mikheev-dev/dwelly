"""`Store` additions for the case agent's tools: sent mail, quotes, approvals, outcomes."""

from datetime import timedelta

from dwelly.store.records import CaseAction, Party
from dwelly.store.store import Store
from tests.support import T0, DbSchema, build_message

AISHA = Party("aisha.rahman@example.com", "tenant", "Aisha Rahman")
KEYLINE = Party("jobs@keyline.example", "contractor", "Keyline Locksmiths")


async def lock_case(store: Store) -> int:
    """Aisha's email at T0 as an urgent case; returns the case id."""
    await store.insert_messages(
        [build_message("m1", text="Door will not lock", thread_id="thr_1")], "cur"
    )
    ids = await store.apply_triage(
        "m1",
        [
            CaseAction(
                case_id=None,
                urgency="urgent",
                title="Door",
                summary="Door broken",
                property_id="prop_31_orchard_2",
                party=AISHA,
                text="Door broken",
            )
        ],
    )
    assert ids
    return ids[0]


def sent(message_id: str, to: str, minutes: int = 10, **fields: object):
    return build_message(
        message_id,
        direction="outbound",
        to=to,
        date=T0 + timedelta(minutes=minutes),
        thread_id=str(fields.pop("thread_id", "thr_1")),
    )


async def test_record_sent_links_the_message_adds_the_party_and_resets_the_deadline(
    db: DbSchema,
) -> None:
    async with db.store() as store:
        case_id = await lock_case(store)
        before = await store.case(case_id)
        assert before is not None and before.deadline == T0 + timedelta(hours=4)

        reply = sent("m2", KEYLINE.email, thread_id="thr_9")
        await store.record_sent(case_id, reply, KEYLINE)
        await store.record_sent(case_id, reply, KEYLINE)  # a repeat changes nothing

        case = await store.case(case_id)
        assert case is not None
        assert {p.email for p in case.parties} == {AISHA.email, KEYLINE.email}
        assert "thr_9" in case.thread_ids
        assert await store.message("m2") is not None
        events = [e for e in await store.case_events(case_id) if e.kind == "sent"]
        assert len(events) == 1 and events[0].data["message_id"] == "m2"
        # The agency wrote to Keyline, not to Aisha: her unanswered email still counts...
        assert case.deadline == T0 + timedelta(hours=4)

        await store.record_sent(case_id, sent("m3", AISHA.email, 20), AISHA)
        answered = await store.case(case_id)
        assert (
            answered is not None and answered.deadline is None
        )  # ...until she is answered


async def test_a_sent_message_does_not_make_the_case_need_a_run(db: DbSchema) -> None:
    async with db.store() as store:
        case_id = await lock_case(store)
        run = await store.claim_case("run-1")
        assert run is not None
        await store.finish_case(case_id, "run-1", run.last_seq)
        await store.record_sent(case_id, sent("m2", AISHA.email), AISHA)
        assert await store.claim_case("run-2") is None


async def test_a_message_that_is_synced_after_it_was_recorded_is_not_duplicated(
    db: DbSchema,
) -> None:
    async with db.store() as store:
        case_id = await lock_case(store)
        reply = sent("m2", AISHA.email)
        await store.record_sent(case_id, reply, AISHA)
        assert (
            await store.insert_messages([reply], "cur2") == []
        )  # outbound, already there
        assert await store.message_ids() == ["m1", "m2"]


async def test_thread_emails_lists_everyone_in_the_messages_thread(
    db: DbSchema,
) -> None:
    async with db.store() as store:
        case_id = await lock_case(store)
        await store.record_sent(case_id, sent("m2", AISHA.email), AISHA)
        assert await store.thread_emails("m2") == {
            AISHA.email,
            "office@northgatelets.example",
        }
        assert await store.thread_emails("nope") is None


async def test_case_message_only_finds_messages_linked_to_the_case(
    db: DbSchema,
) -> None:
    async with db.store() as store:
        case_id = await lock_case(store)
        await store.insert_messages([build_message("other")], "cur")
        found = await store.case_message(case_id, "m1")
        assert found is not None and found.id == "m1"
        assert await store.case_message(case_id, "other") is None


async def test_case_mail_is_in_time_order_with_the_triage_flag(db: DbSchema) -> None:
    async with db.store() as store:
        case_id = await lock_case(store)
        late = build_message("m3", date=T0 + timedelta(minutes=30), sender=AISHA.email)
        await store.insert_messages([late], "cur")
        await store.apply_triage(
            "m3",
            [CaseAction(case_id=case_id, urgency="urgent", text="more")],
            suspicious=True,
            risk_reason="asks to approve",
        )
        await store.record_sent(case_id, sent("m2", AISHA.email, 10), AISHA)
        mail = await store.case_mail(case_id)
        assert [m.message.id for m in mail] == ["m1", "m2", "m3"]
        assert [m.suspicious for m in mail] == [False, False, True]
        assert mail[2].risk_reason == "asks to approve"


async def test_quotes_and_approvals_are_events_pointing_to_their_email(
    db: DbSchema,
) -> None:
    async with db.store() as store:
        case_id = await lock_case(store)
        await store.record_quote(case_id, "m5", KEYLINE.email, 240.0)
        await store.record_approval(case_id, "m6", "peter@lindqvist.example", 240.0)
        await store.record_quote(case_id, "m7", KEYLINE.email, 260.0)

        quotes = await store.case_quotes(case_id)
        approvals = await store.case_approvals(case_id)
        assert [(q.message_id, q.contractor, q.amount) for q in quotes] == [
            ("m5", KEYLINE.email, 240.0),
            ("m7", KEYLINE.email, 260.0),
        ]
        assert [(a.message_id, a.approver, a.amount) for a in approvals] == [
            ("m6", "peter@lindqvist.example", 240.0)
        ]
        assert quotes[0].seq < approvals[0].seq < quotes[1].seq
        kinds = [e.kind for e in await store.case_events(case_id)]
        assert "quote" in kinds and "approval" in kinds


async def test_ending_a_run_sets_status_and_summary(db: DbSchema) -> None:
    async with db.store() as store:
        case_id = await lock_case(store)

        assert await store.set_outcome(
            case_id, "waiting", "Asked Peter", waiting_for="peter: approval of 240"
        )
        case = await store.case(case_id)
        assert case is not None
        assert (case.status, case.summary, case.waiting_for) == (
            "waiting",
            "Asked Peter",
            "peter: approval of 240",
        )

        assert await store.set_outcome(
            case_id,
            "needs_operator",
            "Bank change asked",
            waiting_for="bank details",
            event_kind="handover",
            text="bank details",
            data={"question": "Refuse?"},
        )
        case = await store.case(case_id)
        assert case is not None and case.status == "needs_operator"
        handover = [e for e in await store.case_events(case_id) if e.kind == "handover"]
        assert handover[0].data["question"] == "Refuse?"

        assert await store.set_outcome(case_id, "closed", "Done")
        case = await store.case(case_id)
        assert case is not None
        assert (case.status, case.waiting_for) == ("closed", None)


async def test_ending_a_run_does_not_override_an_operator_takeover(
    db: DbSchema,
) -> None:
    async with db.store() as store:
        case_id = await lock_case(store)
        async with store.pool.acquire() as connection:
            await connection.execute(
                "UPDATE cases SET status = 'manual' WHERE id = $1", case_id
            )
        assert not await store.set_outcome(case_id, "closed", "Done")
        case = await store.case(case_id)
        assert case is not None and case.status == "manual" and case.summary != "Done"


async def test_operator_approval_counts_as_an_approval_of_the_current_quote(
    db: DbSchema,
) -> None:
    async with db.store() as store:
        case_id = await lock_case(store)
        await store.record_quote(case_id, "m5", KEYLINE.email, 240.0)
        await store.add_event(
            case_id, "operator_decision", "Agreed by phone", {"kind": "approve"}
        )
        await store.add_event(case_id, "operator_decision", "No", {"kind": "decline"})
        await store.record_quote(case_id, "m7", KEYLINE.email, 260.0)
        await store.add_event(
            case_id,
            "operator_decision",
            "Up to 300",
            {"kind": "approve", "amount": 300},
        )
        approvals = await store.case_approvals(case_id)
        assert [(a.approver, a.amount) for a in approvals] == [
            ("operator", 240.0),
            ("operator", 300.0),
        ]
        assert approvals[0].message_id is None


async def test_an_operator_approval_without_a_quote_is_ignored(db: DbSchema) -> None:
    async with db.store() as store:
        case_id = await lock_case(store)
        await store.add_event(case_id, "operator_decision", "ok", {"kind": "approve"})
        assert await store.case_approvals(case_id) == []


async def test_an_operator_decision_makes_the_case_need_a_run(db: DbSchema) -> None:
    async with db.store() as store:
        case_id = await lock_case(store)
        run = await store.claim_case("run-1")
        assert run is not None
        await store.finish_case(case_id, "run-1", run.last_seq)
        await store.add_event(
            case_id, "operator_decision", "go", {"kind": "instruction"}
        )
        assert await store.claim_case("run-2") is not None
