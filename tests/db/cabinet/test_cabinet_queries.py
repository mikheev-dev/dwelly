"""Cabinet reads and decision writes on real Postgres (temporary schema)."""

from datetime import UTC, datetime, timedelta

import pytest

from dwelly.cabinet.queries import CabinetQueries
from dwelly.mail.wire import ApprovalLimit, Contact, Property
from dwelly.mock.model_proxy import call_cost
from dwelly.model.client import CallRecord
from dwelly.store.records import CaseAction, Party
from dwelly.store.store import Store
from tests.db.store.test_store import make_message
from tests.support import DbSchema

T0 = datetime(2026, 4, 13, 9, 0, tzinfo=UTC)


def call(model: str, purpose: str, p: int, c: int) -> CallRecord:
    return CallRecord("call_1", purpose, model, {"m": 1}, {"r": 2}, p, c, 50)


async def seed_case(store: Store, status: str = "needs_operator") -> int:
    await store.insert_messages([make_message(1, date=T0)], "cur")
    case_id = await store.add_case("Leak", "urgent", status=status)
    await store.pool.execute(
        "INSERT INTO case_messages (case_id, message_id) VALUES ($1, 'msg_1')", case_id
    )
    return case_id


async def case_row(store: Store, case_id: int) -> dict[str, object]:
    return dict(await store.pool.fetchrow("SELECT * FROM cases WHERE id = $1", case_id))


async def last_event(store: Store, case_id: int, kind: str):
    events = [e for e in await store.case_events(case_id) if e.kind == kind]
    return events[-1]


@pytest.mark.db
@pytest.mark.parametrize(
    ("kind", "text", "amount"),
    [
        ("instruction", "Tell her we are on it", None),
        ("approve", "agreed by phone", 290.0),
        ("approve", "", None),
        ("decline", "too expensive", None),
        ("close", "", None),
    ],
)
async def test_decision_writes_the_contract(
    db: DbSchema, kind: str, text: str, amount: float | None
) -> None:
    async with db.store() as store:
        case_id = await seed_case(store)
        await store.pool.execute(
            "UPDATE cases SET waiting_for = 'agent stopped' WHERE id = $1", case_id
        )
        queries = CabinetQueries(db.url, db.schema)
        await queries.decide(case_id, kind, text, amount)
        event = await last_event(store, case_id, "operator_decision")
        assert event.text == text
        assert event.data == (
            {"kind": kind} if amount is None else {"kind": kind, "amount": amount}
        )
        row = await case_row(store, case_id)
        assert row["status"] == "open"
        assert row["waiting_for"] is None
        # a run-event: the dispatcher can claim the case
        claimed = await store.claim_case("run_1")
        assert claimed is not None
        assert claimed == case_id


AISHA = "aisha@example.com"


async def add_party(store: Store, case_id: int, email: str = AISHA) -> None:
    await store.pool.execute(
        "INSERT INTO case_parties (case_id, email, role) VALUES ($1, $2, 'tenant')",
        case_id,
        email,
    )


@pytest.mark.db
async def test_send_text_carries_the_recipient_picked_from_the_parties(
    db: DbSchema,
) -> None:
    async with db.store() as store:
        case_id = await seed_case(store)
        await add_party(store, case_id)
        await CabinetQueries(db.url, db.schema).decide(
            case_id, "send_text", "Hello Aisha", to=AISHA.upper()
        )
        event = await last_event(store, case_id, "operator_decision")
        assert event.data == {"kind": "send_text", "to": AISHA}
        assert (await case_row(store, case_id))["status"] == "open"


@pytest.mark.db
@pytest.mark.parametrize("to", [None, "", "stranger@example.com"])
async def test_send_text_needs_a_recipient_who_is_a_party(
    db: DbSchema, to: str | None
) -> None:
    async with db.store() as store:
        case_id = await seed_case(store)
        await add_party(store, case_id)
        with pytest.raises(ValueError, match="party"):
            await CabinetQueries(db.url, db.schema).decide(
                case_id, "send_text", "Hello", to=to
            )
        assert await store.case_events(case_id) == []
        assert (await case_row(store, case_id))["status"] == "needs_operator"


@pytest.mark.db
async def test_send_targets_are_the_parties_with_the_first_writer_as_default(
    db: DbSchema,
) -> None:
    async with db.store() as store:
        case_id = await seed_case(store)  # msg_1 from aisha, linked
        await add_party(store, case_id, "peter@lindqvist.example")
        await add_party(store, case_id)
        targets, default = await CabinetQueries(db.url, db.schema).send_targets(case_id)
        assert targets == [AISHA, "peter@lindqvist.example"]
        assert default == AISHA


@pytest.mark.db
async def test_decision_uses_sim_time(db: DbSchema) -> None:
    async with db.store() as store:
        case_id = await seed_case(store)
        await CabinetQueries(db.url, db.schema).decide(case_id, "instruction", "x")
        assert (await last_event(store, case_id, "operator_decision")).data == {
            "kind": "instruction"
        }
        stamp = await store.pool.fetchval(
            "SELECT sim_time FROM events WHERE kind = 'operator_decision'"
        )
        assert stamp == T0


@pytest.mark.db
async def test_decision_on_manual_case_is_refused(db: DbSchema) -> None:
    async with db.store() as store:
        case_id = await seed_case(store, status="manual")
        with pytest.raises(ValueError, match="manual"):
            await CabinetQueries(db.url, db.schema).decide(case_id, "approve", "")
        assert (await case_row(store, case_id))["status"] == "manual"
        assert await store.case_events(case_id) == []


@pytest.mark.db
async def test_unknown_decision_kind_is_refused(db: DbSchema) -> None:
    async with db.store() as store:
        case_id = await seed_case(store)
        with pytest.raises(ValueError, match="kind"):
            await CabinetQueries(db.url, db.schema).decide(case_id, "explode", "")


@pytest.mark.db
async def test_take_over_makes_the_case_manual_and_unclaimable(db: DbSchema) -> None:
    async with db.store() as store:
        case_id = await seed_case(store, status="open")
        await store.add_event(case_id, "email")
        await CabinetQueries(db.url, db.schema).take_over(case_id)
        assert (await case_row(store, case_id))["status"] == "manual"
        assert await store.claim_case("run_1") is None
        assert (await last_event(store, case_id, "take_over")).data == {}


@pytest.mark.db
async def test_return_to_agent_reopens_with_an_instruction(db: DbSchema) -> None:
    async with db.store() as store:
        case_id = await seed_case(store, status="manual")
        await CabinetQueries(db.url, db.schema).return_to_agent(case_id, "carry on")
        assert (await case_row(store, case_id))["status"] == "open"
        event = await last_event(store, case_id, "operator_decision")
        assert (event.text, event.data) == ("carry on", {"kind": "instruction"})
        claimed = await store.claim_case("run_1")
        assert claimed is not None
        assert claimed == case_id


@pytest.mark.db
async def test_return_to_agent_only_from_manual(db: DbSchema) -> None:
    async with db.store() as store:
        case_id = await seed_case(store, status="open")
        with pytest.raises(ValueError, match="manual"):
            await CabinetQueries(db.url, db.schema).return_to_agent(case_id, "")


@pytest.mark.db
async def test_not_suspicious_clears_the_flag_and_writes_the_event(
    db: DbSchema,
) -> None:
    async with db.store() as store:
        case_id = await seed_case(store)
        await store.apply_triage(
            "msg_1", [], suspicious=True, risk_reason="asks for data"
        )
        await CabinetQueries(db.url, db.schema).not_suspicious(case_id, "msg_1")
        assert await store.suspicion("msg_1") == (False, "asks for data")
        event = await last_event(store, case_id, "not_suspicious")
        assert event.data["message_id"] == "msg_1"
        assert event.data["by"] == "operator"


@pytest.mark.db
async def test_overview_has_cards_and_sim_now(db: DbSchema) -> None:
    async with db.store() as store:
        case_id = await seed_case(store)
        await store.pool.execute(
            "UPDATE cases SET waiting_for = 'could not classify' WHERE id = $1", case_id
        )
        await store.add_event(
            case_id, "handover", "stuck", sim_time=T0 + timedelta(minutes=5)
        )
        overview = await CabinetQueries(db.url, db.schema).overview()
        assert overview.now == T0
        (card,) = overview.cards
        assert (card.id, card.status, card.waiting_for) == (
            case_id,
            "needs_operator",
            "could not classify",
        )
        assert card.last_activity == T0 + timedelta(minutes=5)


@pytest.mark.db
async def test_overview_without_mail_has_no_now(db: DbSchema) -> None:
    async with db.store():
        overview = await CabinetQueries(db.url, db.schema).overview()
        assert overview.now is None
        assert overview.cards == []


@pytest.mark.db
async def test_case_detail_merges_mail_and_events_in_time_order(db: DbSchema) -> None:
    async with db.store() as store:
        await store.insert_messages(
            [
                make_message(1, date=T0),
                make_message(2, "outbound", date=T0 + timedelta(minutes=10)),
            ],
            "cur",
        )
        case_id = await store.add_case("Leak", "urgent")
        for message_id in ("msg_1", "msg_2"):
            await store.pool.execute(
                "INSERT INTO case_messages (case_id, message_id) VALUES ($1, $2)",
                case_id,
                message_id,
            )
        await store.apply_triage("msg_1", [], suspicious=True, risk_reason="odd")
        await store.add_event(case_id, "email", "link", sim_time=T0)
        await store.add_event(
            case_id, "mystery_kind", "hm", {"x": 1}, sim_time=T0 + timedelta(minutes=5)
        )
        await store.pool.execute(
            "INSERT INTO case_parties (case_id, email, role, name) "
            "VALUES ($1, 'aisha@example.com', 'tenant', 'Aisha')",
            case_id,
        )
        await store.record_model_call(
            call("anthropic/claude-haiku-5.5", "triage", 5, 1), case_id
        )
        detail = await CabinetQueries(db.url, db.schema).case_detail(case_id)
        assert detail is not None
        kinds = [item.kind for item in detail.timeline]
        # the `email` link event is shown as the email itself, not twice
        assert kinds == ["inbound", "mystery_kind", "outbound"]
        assert detail.timeline[0].risk_reason == "odd"
        assert detail.timeline[1].data == {"x": 1}
        assert [p.email for p in detail.parties] == ["aisha@example.com"]
        assert not hasattr(detail, "calls")  # loaded on demand, not on every refresh
        calls = await CabinetQueries(db.url, db.schema).case_calls(case_id)
        assert [c.purpose for c in calls] == ["triage"]
        assert calls[0].request == {"m": 1}


@pytest.mark.db
async def test_case_detail_missing_case(db: DbSchema) -> None:
    async with db.store():
        assert await CabinetQueries(db.url, db.schema).case_detail(999) is None


@pytest.mark.db
async def test_usage_totals_equal_the_sum_of_model_calls(db: DbSchema) -> None:
    async with db.store() as store:
        await store.record_model_call(
            call("anthropic/claude-haiku-5.5", "triage", 100, 10)
        )
        await store.record_model_call(
            call("anthropic/claude-haiku-5.5", "triage", 50, 5)
        )
        await store.record_model_call(
            call("anthropic/claude-sonnet-5.5", "case", 1000, 200)
        )
        rows = await CabinetQueries(db.url, db.schema).usage()
        assert sum(r.calls for r in rows) == 3
        assert sum(r.prompt_tokens for r in rows) == 1150
        assert sum(r.completion_tokens for r in rows) == 215
        assert len(rows) == 2


@pytest.mark.db
@pytest.mark.parametrize("kind", ["send_text", "instruction"])
@pytest.mark.parametrize("text", ["", "   \n\t"])
async def test_text_decisions_need_text(db: DbSchema, kind: str, text: str) -> None:
    async with db.store() as store:
        case_id = await seed_case(store)
        with pytest.raises(ValueError, match="text"):
            await CabinetQueries(db.url, db.schema).decide(case_id, kind, text)
        assert await store.case_events(case_id) == []
        assert (await case_row(store, case_id))["status"] == "needs_operator"


@pytest.mark.db
async def test_return_to_agent_text_stays_optional(db: DbSchema) -> None:
    async with db.store() as store:
        case_id = await seed_case(store, status="manual")
        await CabinetQueries(db.url, db.schema).return_to_agent(case_id, "  ")
        assert (await case_row(store, case_id))["status"] == "open"


@pytest.mark.db
async def test_close_manual_closes_directly_without_a_run(db: DbSchema) -> None:
    async with db.store() as store:
        case_id = await seed_case(store, status="manual")
        await store.add_event(case_id, "email")
        await CabinetQueries(db.url, db.schema).close_manual(case_id, "solved by phone")
        assert (await case_row(store, case_id))["status"] == "closed"
        event = await last_event(store, case_id, "operator_closed")
        assert event.text == "solved by phone"
        assert await store.claim_case("run_1") is None
        kinds = [e.kind for e in await store.case_events(case_id)]
        assert "operator_decision" not in kinds


@pytest.mark.db
@pytest.mark.parametrize("status", ["open", "needs_operator", "closed"])
async def test_close_manual_only_from_manual(db: DbSchema, status: str) -> None:
    async with db.store() as store:
        case_id = await seed_case(store, status=status)
        with pytest.raises(ValueError, match="manual"):
            await CabinetQueries(db.url, db.schema).close_manual(case_id, "")
        assert (await case_row(store, case_id))["status"] == status


@pytest.mark.db
async def test_pending_quote_is_shown_until_it_is_approved(db: DbSchema) -> None:
    async with db.store() as store:
        case_id = await seed_case(store, status="waiting")
        queries = CabinetQueries(db.url, db.schema)

        async def amount() -> float | None:
            (card,) = (await queries.overview()).cards
            return card.quote_amount

        assert await amount() is None
        await store.record_quote(case_id, "msg_1", "contractor@example.com", 290.0)
        assert await amount() == 290.0
        await store.record_approval(case_id, "msg_1", "landlord@example.com", 290.0)
        assert await amount() is None
        await store.record_quote(case_id, "msg_1", "contractor@example.com", 400.0)
        assert await amount() == 400.0
        await queries.decide(case_id, "approve", "")
        assert await amount() is None


# --- phase 6b: plain card fields, addresses, live strip and feed --------------------------------


@pytest.mark.db
async def test_card_knows_author_awaited_party_handover_and_running(
    db: DbSchema,
) -> None:
    async with db.store() as store:
        case_id = await seed_case(store, status="waiting")
        await store.pool.execute(
            "INSERT INTO case_parties (case_id, email, role, name) "
            "VALUES ($1, 'peter@example.com', 'landlord', 'Peter')",
            case_id,
        )
        await store.pool.execute(
            "UPDATE cases SET waiting_party = 'peter@example.com', waiting_since = $2, "
            "claimed_by = 'run_1', property_id = 'prop_8_quay_5' WHERE id = $1",
            case_id,
            T0,
        )
        await store.add_event(case_id, "handover", "x", sim_time=T0)
        (card,) = (await CabinetQueries(db.url, db.schema).overview()).cards
        assert card.author == "Aisha"
        assert card.waiting_name == "Peter"
        assert card.waiting_since == T0
        assert card.handed_at == T0
        assert card.property_id == "prop_8_quay_5"
        assert card.running is True


def tenant_contact() -> Contact:
    return Contact(
        email="aisha@example.com",
        name="Aisha",
        role="tenant",
        phone="07700 900123",
        properties=[
            Property(
                id="prop_8_quay_5",
                address="Flat 5, 8 Quay St",
                approval_limit=ApprovalLimit(amount=200, currency="GBP"),
            )
        ],
        trades=[],
    )


@pytest.mark.db
async def test_contact_snapshot_stored_by_triage_is_read_by_the_cabinet(
    db: DbSchema,
) -> None:
    async with db.store() as store:
        await store.insert_messages([make_message(1, date=T0)], "cur")
        action = CaseAction(
            case_id=None,
            urgency="urgent",
            title="Leak",
            property_id="prop_8_quay_5",
            party=Party.from_contact(tenant_contact()),
        )
        [case_id] = await store.apply_triage("msg_1", [action]) or []
        other = await store.add_case("Rent", "routine")
        await store.pool.execute(
            "UPDATE cases SET property_id = 'prop_2_x' WHERE id = $1", other
        )
        queries = CabinetQueries(db.url, db.schema)
        assert (await queries.overview()).addresses == {
            "prop_8_quay_5": "Flat 5, 8 Quay St"
        }
        detail = await queries.case_detail(case_id)
        assert detail is not None
        assert detail.addresses == {"prop_8_quay_5": "Flat 5, 8 Quay St"}
        [party] = detail.parties
        assert (party.phone, party.approval_limit) == ("07700 900123", "GBP 200")


@pytest.mark.db
async def test_live_strip_counts_queues_running_cases_and_cost(db: DbSchema) -> None:
    async with db.store() as store:
        await store.insert_messages(
            [make_message(1, date=T0), make_message(2, date=T0 + timedelta(minutes=5))],
            "cur",
        )
        queued = await store.add_case("Queued", "routine")
        await store.add_event(queued, "email", "", {"message_id": "msg_1"})
        running = await store.add_case("Running", "urgent")
        await store.add_event(running, "email", "", {"message_id": "msg_2"})
        await store.pool.execute(
            "UPDATE cases SET claimed_by = 'run_1' WHERE id = $1", running
        )
        idle = await store.add_case("Idle", "routine", status="needs_operator")
        await store.add_event(idle, "email", "", {"message_id": "msg_2"})
        await store.pool.execute(  # one deadline passed, one still to come
            "UPDATE cases SET deadline = $2 WHERE id = $1", queued, T0
        )
        await store.pool.execute(
            "UPDATE cases SET deadline = $2 WHERE id = $1",
            running,
            T0 + timedelta(hours=4),
        )
        await store.record_model_call(
            call("anthropic/claude-sonnet-5.5", "triage", 1000, 10)
        )
        strip = await CabinetQueries(db.url, db.schema).live_strip()
        assert strip.sim_now == T0 + timedelta(minutes=5)
        assert strip.untriaged == 2
        assert strip.queued == 1
        assert strip.running == [running]
        assert strip.overdue == 1
        assert strip.cost["triage"] == pytest.approx(
            call_cost("anthropic/claude-sonnet-5.5", 1000, 10)
        )


@pytest.mark.db
async def test_feed_is_newest_first_filtered_and_limited(db: DbSchema) -> None:
    async with db.store() as store:
        case_id = await seed_case(store)
        other = await store.add_case("Other", "routine")
        await store.add_event(case_id, "email", "Leak", {"topic": "maintenance"})
        await store.add_event(case_id, "send_started", "Sending")
        await store.record_tool_call(case_id, "send_email", "to=a", False, "Refused: x")
        await store.record_model_call(
            CallRecord("c1", "case_agent", "m", {"big": "prompt"}, {}, 5, 2, 9),
            case_id,
            run_id="run_1",
        )
        await store.add_event(other, "note", "elsewhere")
        queries = CabinetQueries(db.url, db.schema)
        rows = await queries.feed(case_id=case_id)
        titles = [r.title for r in rows]
        # newest first; the send is shown by its email, not by its events
        assert titles == [
            "New agent run. Agent answered without a tool",
            "Refused: send email",
            "Email sorted into the case (maintenance)",
            "Email from Aisha",
        ]
        assert rows[0].call_id is not None
        assert [r.title for r in await queries.feed(groups=["tool"])] == [
            "Refused: send email"
        ]
        assert [r.title for r in await queries.feed(limit=1)] == ["Note"]
        call_row = await queries.call(rows[0].call_id)
        assert call_row is not None
        assert call_row.request == {"big": "prompt"}
        assert await queries.call(999) is None


@pytest.mark.db
async def test_tool_events_are_written_for_ok_and_refused_calls(db: DbSchema) -> None:
    async with db.store() as store:
        case_id = await seed_case(store)
        await store.record_tool_call(case_id, "find_contact", "email=k@x", True)
        await store.record_tool_call(case_id, "send_email", "to=a", False, "Refused: x")
        tools = [e for e in await store.case_events(case_id) if e.kind == "tool"]
        assert [(e.text, e.data) for e in tools] == [
            ("", {"tool": "find_contact", "args": "email=k@x", "ok": True}),
            ("Refused: x", {"tool": "send_email", "args": "to=a", "ok": False}),
        ]
        # never a run-event: a tool event makes no run
        await store.pool.execute(
            "UPDATE cases SET status = 'open', handled_upto = "
            "(SELECT max(seq) FROM events) - 2 WHERE id = $1",
            case_id,
        )
        assert await store.claim_case("run_1") is None
