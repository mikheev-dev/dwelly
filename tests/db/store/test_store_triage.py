"""`Store` triage methods on real Postgres: the untriaged queue and `apply_triage`."""

from datetime import UTC, datetime, timedelta

import pytest

from dwelly.policy import REPLY_HOURS, Urgency
from dwelly.store.records import CaseAction, Party
from dwelly.store.store import Store
from tests.support import T0, DbSchema, build_message, run_ddl

AISHA = Party("aisha.rahman@example.com", "tenant", "Aisha Rahman")


def new_case(urgency: str = "urgent", **changes: object) -> CaseAction:
    fields: dict[str, object] = {
        "case_id": None,
        "urgency": urgency,
        "title": "Front door will not lock",
        "summary": "Door broken",
        "property_id": "prop_31_orchard_2",
        "party": AISHA,
        "text": "Door broken",
    }
    return CaseAction(**(fields | changes))  # type: ignore[arg-type]


async def store_mail(store: Store, *messages: object) -> None:
    await store.insert_messages(list(messages), "cur")  # type: ignore[arg-type]


async def test_untriaged_inbound_skips_outbound_and_triaged_mail(db: DbSchema) -> None:
    async with db.store() as store:
        await store_mail(
            store,
            build_message("m1", date=T0),
            build_message("m2", direction="outbound", date=T0 + timedelta(minutes=1)),
            build_message("m3", date=T0 + timedelta(minutes=2)),
            build_message("m4", date=T0 + timedelta(minutes=3)),
        )
        await store.apply_triage("m3", [new_case()])
        pending = await store.untriaged_inbound(limit=10)
        assert [m.id for m in pending] == ["m1", "m4"]
        assert [m.id for m in await store.untriaged_inbound(limit=1)] == ["m1"]


async def test_apply_triage_creates_the_case_with_links_party_event_and_deadline(
    db: DbSchema,
) -> None:
    async with db.store() as store:
        await store_mail(store, build_message("m1", text="My door will not lock"))
        ids = await store.apply_triage("m1", [new_case()])
        assert ids is not None and len(ids) == 1
        case = await store.case(ids[0])
        assert case is not None
        assert (case.title, case.urgency, case.status) == (
            "Front door will not lock",
            "urgent",
            "open",
        )
        assert case.property_id == "prop_31_orchard_2"
        assert case.parties == [AISHA]
        assert case.thread_ids == ["thr_m1"]
        assert case.deadline == T0 + timedelta(hours=REPLY_HOURS[Urgency.URGENT])
        events = await store.case_events(ids[0])
        assert [e.kind for e in events] == ["email"]
        assert events[0].data["message_id"] == "m1"
        assert await store.untriaged_inbound(10) == []


async def test_linking_raises_urgency_but_never_lowers_it(db: DbSchema) -> None:
    async with db.store() as store:
        await store_mail(
            store,
            *[
                build_message(f"m{n}", date=T0 + timedelta(minutes=n))
                for n in range(1, 4)
            ],
        )
        case_id = await store.add_case("c", "urgent")
        await store.apply_triage("m1", [new_case("routine", case_id=case_id)])
        assert (await store.case(case_id)).urgency == "urgent"  # type: ignore[union-attr]
        await store.apply_triage("m2", [new_case("emergency", case_id=case_id)])
        assert (await store.case(case_id)).urgency == "emergency"  # type: ignore[union-attr]
        await store.apply_triage("m3", [new_case("urgent", case_id=case_id)])
        assert (await store.case(case_id)).urgency == "emergency"  # type: ignore[union-attr]


async def test_a_linked_email_reopens_a_closed_case_and_leaves_manual_ones(
    db: DbSchema,
) -> None:
    async with db.store() as store:
        await store_mail(store, build_message("m1"), build_message("m2"))
        closed = await store.add_case("old", status="closed")
        manual = await store.add_case("mine", status="manual")
        await store.apply_triage("m1", [new_case(case_id=closed)])
        await store.apply_triage("m2", [new_case(case_id=manual)])
        assert (await store.case(closed)).status == "open"  # type: ignore[union-attr]
        assert (await store.case(manual)).status == "manual"  # type: ignore[union-attr]


async def test_operator_reason_stops_the_case_for_the_agent(db: DbSchema) -> None:
    async with db.store() as store:
        await store_mail(store, build_message("m1"))
        action = new_case("emergency", operator_reason="Emergency: gas smell")
        ids = await store.apply_triage("m1", [action])
        assert ids is not None
        case = await store.case(ids[0])
        assert case is not None
        assert case.status == "needs_operator"
        assert case.waiting_for == "Emergency: gas smell"
        assert (
            await store.claim_case("run-1") is None
        )  # nobody works on it but a person
        assert "handover" in [e.kind for e in await store.case_events(ids[0])]


async def test_a_linked_email_makes_the_case_claimable_an_auto_reply_note_does_not(
    db: DbSchema,
) -> None:
    async with db.store() as store:
        await store_mail(
            store, build_message("m1"), build_message("m2", sender="p@x.com")
        )
        quiet = await store.add_case("quiet")
        await store.apply_triage(
            "m2",
            [
                CaseAction(
                    case_id=quiet, urgency="routine", kind="note", text="Out of office"
                )
            ],
        )
        assert await store.claim_case("run-0") is None
        assert [e.kind for e in await store.case_events(quiet)] == ["note"]
        await store.apply_triage("m1", [new_case()])
        claimed = await store.claim_case("run-1")
        assert claimed is not None and claimed != quiet


async def test_a_note_is_not_a_case_message(db: DbSchema) -> None:
    async with db.store() as store:
        await store_mail(store, build_message("m1"))
        case_id = await store.add_case("c")
        await store.apply_triage(
            "m1",
            [CaseAction(case_id=case_id, urgency="routine", kind="note", text="note")],
        )
        assert (await store.case(case_id)).thread_ids == []  # type: ignore[union-attr]
        assert await store.untriaged_inbound(10) == []


async def test_apply_triage_is_one_transaction(db: DbSchema) -> None:
    async with db.store() as store:
        await store_mail(store, build_message("m1"))
        actions = [
            new_case(),
            new_case(case_id=9999),
        ]  # the second names a missing case
        with pytest.raises(LookupError):
            await store.apply_triage("m1", actions)
        assert await store.open_cases_for_triage() == []
        assert [m.id for m in await store.untriaged_inbound(10)] == ["m1"]


async def test_an_email_is_applied_once(db: DbSchema) -> None:
    async with db.store() as store:
        await store_mail(store, build_message("m1"))
        assert await store.apply_triage("m1", [new_case()]) is not None
        assert await store.apply_triage("m1", [new_case()]) is None
        assert len(await store.open_cases_for_triage()) == 1


async def test_two_actions_for_one_email_make_two_cases(db: DbSchema) -> None:
    async with db.store() as store:
        await store_mail(store, build_message("m1"))
        ids = await store.apply_triage("m1", [new_case(), new_case(title="Cat")])
        assert ids is not None and len(set(ids)) == 2


async def test_refresh_deadline_after_a_reply_clears_it(db: DbSchema) -> None:
    async with db.store() as store:
        await store_mail(store, build_message("m1"))
        ids = await store.apply_triage("m1", [new_case()])
        assert ids is not None
        reply = build_message(
            "m2", direction="outbound", to=AISHA.email, date=T0 + timedelta(hours=1)
        )
        await store_mail(store, reply)
        await store.pool.execute(
            "INSERT INTO case_messages (case_id, message_id) VALUES ($1, 'm2')", ids[0]
        )
        await store.refresh_deadline(ids[0])
        assert (await store.case(ids[0])).deadline is None  # type: ignore[union-attr]


async def test_open_cases_for_triage_has_open_and_recently_closed_cases(
    db: DbSchema,
) -> None:
    async with db.store() as store:
        await store_mail(store, build_message("m1", thread_id="thr_a"))
        ids = await store.apply_triage("m1", [new_case()])
        assert ids is not None
        recent = await store.add_case("closed an hour ago", status="closed")
        old = await store.add_case("closed last week", status="closed")
        await store.pool.execute(
            "UPDATE cases SET updated_at = now() - interval '7 days' WHERE id = $1", old
        )
        manual = await store.add_case("taken by the operator", status="manual")
        views = {c.id: c for c in await store.open_cases_for_triage()}
        assert set(views) == {ids[0], recent, manual}
        first = views[ids[0]]
        assert first.parties == [AISHA]
        assert first.thread_ids == ["thr_a"]
        assert first.summary == "Door broken"


async def test_added_column_applies_on_a_phase_3_schema(db: DbSchema) -> None:
    # A phase 3 database: `messages` exists without `triaged_at`.
    await run_ddl(
        db.url,
        f"""CREATE TABLE {db.schema}.messages (
            id text PRIMARY KEY, thread_id text NOT NULL, direction text NOT NULL,
            date timestamptz NOT NULL, body jsonb NOT NULL,
            inserted_at timestamptz NOT NULL DEFAULT now())""",
    )
    async with db.store() as store:  # opening applies schema.sql, ALTER included
        await store_mail(store, build_message("m1"))
        assert [m.id for m in await store.untriaged_inbound(10)] == ["m1"]
        await store.apply_schema()  # and again: still fine


async def test_deadline_for_a_routine_case_is_24_hours(db: DbSchema) -> None:
    async with db.store() as store:
        await store_mail(
            store, build_message("m1", date=datetime(2026, 4, 13, 9, 2, tzinfo=UTC))
        )
        ids = await store.apply_triage("m1", [new_case("routine")])
        assert ids is not None
        assert (await store.case(ids[0])).deadline == T0 + timedelta(hours=24)  # type: ignore[union-attr]


async def test_record_triage_failure_counts_attempts(db: DbSchema) -> None:
    async with db.store() as store:
        await store_mail(store, build_message("m1"))
        assert await store.record_triage_failure("m1") == 1
        assert await store.record_triage_failure("m1") == 2
        assert [m.id for m in await store.untriaged_inbound(10)] == ["m1"]


async def test_apply_triage_stores_the_note_on_the_message(db: DbSchema) -> None:
    async with db.store() as store:
        await store_mail(store, build_message("m1"))
        assert await store.triage_note("m1") is None
        await store.apply_triage("m1", [], note="automatic reply, matched no case")
        assert await store.triage_note("m1") == "automatic reply, matched no case"


async def test_reopening_a_case_clears_what_it_was_waiting_for(db: DbSchema) -> None:
    async with db.store() as store:
        await store_mail(store, build_message("m1"))
        case_id = await store.add_case("c", status="waiting")
        await store.pool.execute(
            "UPDATE cases SET waiting_for = 'the landlord' WHERE id = $1", case_id
        )
        await store.apply_triage("m1", [new_case(case_id=case_id)])
        case = await store.case(case_id)
        assert case is not None and case.status == "open" and case.waiting_for is None


async def test_actions_are_applied_in_case_id_order(db: DbSchema) -> None:
    async with db.store() as store:
        await store_mail(store, build_message("m1"))
        low = await store.add_case("low")
        high = await store.add_case("high")
        ids = await store.apply_triage(
            "m1", [new_case(case_id=high), new_case(case_id=low)]
        )
        assert ids == [low, high]


async def test_suspicion_is_stored_with_the_message(db: DbSchema) -> None:
    async with db.store() as store:
        await store_mail(store, build_message("m1"), build_message("m2"))
        assert await store.suspicion("m1") == (False, None)
        await store.apply_triage(
            "m1", [new_case()], suspicious=True, risk_reason="asks for phone numbers"
        )
        await store.apply_triage("m2", [new_case()])
        assert await store.suspicion("m1") == (True, "asks for phone numbers")
        assert await store.suspicion("m2") == (False, None)


async def test_suspicion_columns_replace_risk_flags_on_an_older_schema(
    db: DbSchema,
) -> None:
    await run_ddl(
        db.url,
        f"""CREATE TABLE {db.schema}.messages (
            id text PRIMARY KEY, thread_id text NOT NULL, direction text NOT NULL,
            date timestamptz NOT NULL, body jsonb NOT NULL,
            inserted_at timestamptz NOT NULL DEFAULT now(), triaged_at timestamptz,
            risk_flags text[] NOT NULL DEFAULT '{{}}')""",
    )
    async with db.store() as store:
        columns = await store.pool.fetch(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = $1 AND table_name = 'messages'",
            db.schema,
        )
        names = {row["column_name"] for row in columns}
        assert "risk_flags" not in names and {"suspicious", "risk_reason"} <= names
        await store_mail(store, build_message("m1"))
        await store.apply_triage("m1", [new_case()], suspicious=True, risk_reason="x")
        assert await store.suspicion("m1") == (True, "x")
