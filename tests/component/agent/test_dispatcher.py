"""`Dispatcher` with a stub agent (slots, order, failures, silence) and a real mock mailbox (acknowledgement)."""

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from dwelly.agent.dispatcher import Dispatcher, DispatcherTiming
from dwelly.agent.loop import RunResult
from dwelly.mail.wire import Message, SendMessage
from dwelly.policy import CHASE_AFTER, Urgency, emergency_ack_text
from dwelly.store.records import CaseAction, Party
from dwelly.store.store import Store
from tests.component.agent.test_toolbox import AISHA, LEO, Lab, lab
from tests.support import T0, DbSchema, build_message

FAST = DispatcherTiming(interval_s=0.02, retry_backoff_s=(0.0, 0.0), ack_timeout_s=0.5)


class StubAgent:
    """A case agent that takes as long as the test says; remembers what ran and when."""

    def __init__(self, store: Store) -> None:
        self.store = store
        self.started: list[int] = []
        self.active: set[int] = set()
        self.peak = 0
        self.gates: dict[int, asyncio.Event] = {}
        self.fail: dict[int, int] = {}  # case id -> how many more runs raise
        self.postpone: set[int] = set()
        self.hold = False  # when True every run waits for `release()`
        self.gate = asyncio.Event()

    def release(self) -> None:
        self.hold = False
        self.gate.set()

    async def run(self, case_id: int, run_id: str) -> RunResult:
        assert case_id not in self.active, f"two runs of case {case_id} at once"
        self.active.add(case_id)
        self.started.append(case_id)
        self.peak = max(self.peak, len(self.active))
        try:
            # what the run saw when it began
            seen = (await self.store.load_run_snapshot(case_id)).seen_upto
            if self.hold:
                await self.gate.wait()
            if self.fail.get(case_id, 0) > 0:
                self.fail[case_id] -= 1
                raise RuntimeError("boom")
            return RunResult(handled=case_id not in self.postpone, seen_upto=seen)
        finally:
            self.active.discard(case_id)


async def new_case(
    store: Store,
    name: str,
    urgency: str = "routine",
    hours: int = 0,
    sender: str | None = None,
) -> int:
    """A case from one inbound email `hours` after T0 (its deadline follows from the urgency)."""
    sender = sender or f"{name}@example.com"
    await store.insert_messages(
        [build_message(name, sender=sender, date=T0 + timedelta(hours=hours))], "cur"
    )
    ids = await store.apply_triage(
        name,
        [
            CaseAction(
                case_id=None,
                urgency=urgency,
                title=name,
                summary="s",
                party=Party(sender, "tenant", None),
                text="hello",
            )
        ],
    )
    assert ids
    return ids[0]


def dispatcher(store: Store, agent: Any, timing: DispatcherTiming = FAST) -> Dispatcher:
    return Dispatcher(store, None, agent, timing)  # type: ignore[arg-type]


async def settle(d: Dispatcher, polls: int = 3) -> None:
    for _ in range(polls):
        await d.poll()
        await d.wait_idle()


# --- order and slots ----------------------------------------------------------------------------


async def test_cases_run_by_urgency_then_deadline(db: DbSchema) -> None:
    async with db.store() as store:
        routine = await new_case(store, "routine", "routine")
        late_urgent = await new_case(store, "late", "urgent", hours=2)
        early_urgent = await new_case(store, "early", "urgent", hours=0)
        agent = StubAgent(store)
        await settle(
            dispatcher(
                store,
                agent,
                DispatcherTiming(
                    interval_s=0.02, slots=1, reserved=0, retry_backoff_s=(0.0,)
                ),
            ),
            5,
        )
        assert agent.started == [early_urgent, late_urgent, routine]


async def test_four_slots_one_kept_for_urgent(db: DbSchema) -> None:
    async with db.store() as store:
        routines = [await new_case(store, f"r{n}", "routine") for n in range(5)]
        agent = StubAgent(store)
        agent.hold = True
        d = dispatcher(store, agent)
        await d.poll()
        await asyncio.sleep(0.05)
        assert len(agent.active) == 3  # the fourth slot is not for routine work
        urgent = await new_case(store, "u", "urgent")
        await d.poll()
        await asyncio.sleep(0.05)
        assert urgent in agent.active and len(agent.active) == 4
        await d.poll()
        assert len(agent.active) == 4  # full
        agent.release()
        await settle(d, 6)
        assert sorted(agent.started) == sorted([*routines, urgent])
        assert agent.peak == 4


async def test_a_case_never_runs_twice_at_once_and_runs_again_for_news(
    db: DbSchema,
) -> None:
    async with db.store() as store:
        case_id = await new_case(store, "a", "urgent")
        agent = StubAgent(store)
        agent.hold = True
        d = dispatcher(store, agent)
        await d.poll()
        await d.poll()
        await asyncio.sleep(0.05)
        assert agent.started == [case_id]
        await store.add_event(case_id, "email", "follow-up", {})  # arrives mid-run
        await d.poll()
        assert agent.started == [case_id]
        agent.release()
        await d.wait_idle()
        await settle(d)
        assert agent.started == [
            case_id,
            case_id,
        ]  # one more run for the news, then quiet
        await settle(d)
        assert agent.started == [case_id, case_id]


async def test_manual_cases_never_run(db: DbSchema) -> None:
    async with db.store() as store:
        case_id = await new_case(store, "a", "urgent")
        await store.pool.execute(
            "UPDATE cases SET status = 'manual' WHERE id = $1", case_id
        )
        agent = StubAgent(store)
        await settle(dispatcher(store, agent))
        assert agent.started == []


# --- failures -------------------------------------------------------------------------------------


async def test_an_exception_releases_the_claim_and_other_cases_still_run(
    db: DbSchema,
) -> None:
    async with db.store() as store:
        bad = await new_case(store, "bad", "urgent")
        good = await new_case(store, "good", "routine")
        agent = StubAgent(store)
        agent.fail[bad] = 1
        d = dispatcher(store, agent)
        await d.poll()
        await d.wait_idle()
        assert good in agent.started
        claimed = await store.pool.fetchval(
            "SELECT claimed_by FROM cases WHERE id = $1", bad
        )
        assert claimed is None
        await settle(d)
        assert agent.started.count(bad) == 2  # tried again, and this time it worked
        assert await store.claim_case("run-x") is None


async def test_a_case_that_keeps_failing_goes_to_the_operator_after_three_runs(
    db: DbSchema,
) -> None:
    async with db.store() as store:
        case_id = await new_case(store, "bad", "urgent")
        agent = StubAgent(store)
        agent.fail[case_id] = 99
        d = dispatcher(store, agent)
        await settle(d, 8)
        assert agent.started == [case_id] * 3
        case = await store.case(case_id)
        assert case is not None
        assert (case.status, case.waiting_for) == ("needs_operator", "agent failed")
        assert "handover" in [e.kind for e in await store.case_events(case_id)]
        assert (
            await store.pool.fetchval(
                "SELECT claimed_by FROM cases WHERE id = $1", case_id
            )
            is None
        )


async def test_success_resets_the_failure_count(db: DbSchema) -> None:
    async with db.store() as store:
        case_id = await new_case(store, "a", "urgent")
        agent = StubAgent(store)
        agent.fail[case_id] = 2
        d = dispatcher(store, agent)
        await settle(d, 5)
        await store.add_event(case_id, "email", "more", {})
        agent.fail[case_id] = 2
        await settle(d, 5)
        case = await store.case(case_id)
        assert (
            case is not None and case.status == "open"
        )  # never reached three in a row


async def test_a_postponed_run_releases_the_claim_and_changes_nothing_else(
    db: DbSchema,
) -> None:
    async with db.store() as store:
        case_id = await new_case(store, "a", "urgent")
        agent = StubAgent(store)
        agent.postpone.add(case_id)
        d = dispatcher(store, agent)
        await d.poll()
        await d.wait_idle()
        assert (
            await store.pool.fetchval(
                "SELECT claimed_by FROM cases WHERE id = $1", case_id
            )
            is None
        )
        assert (
            await store.pool.fetchval(
                "SELECT handled_upto FROM cases WHERE id = $1", case_id
            )
            == 0
        )
        await d.poll()
        await d.wait_idle()
        assert agent.started.count(case_id) == 2  # tried again later


async def test_cancelling_the_dispatcher_releases_running_claims(db: DbSchema) -> None:
    async with db.store() as store:
        case_id = await new_case(store, "a", "urgent")
        agent = StubAgent(store)
        agent.hold = True
        task = asyncio.create_task(dispatcher(store, agent).run())
        for _ in range(100):
            if agent.active:
                break
            await asyncio.sleep(0.02)
        assert agent.active == {case_id}
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert (
            await store.pool.fetchval(
                "SELECT claimed_by FROM cases WHERE id = $1", case_id
            )
            is None
        )


async def test_run_survives_a_poll_that_raises(
    db: DbSchema, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with db.store() as store:
        case_id = await new_case(store, "a", "urgent")
        agent = StubAgent(store)
        d = dispatcher(store, agent)
        real = store.write_due_no_reply_events
        calls = []

        async def flaky(now: Any) -> list[int]:
            calls.append(now)
            if len(calls) == 1:
                raise OSError("database went away")
            return await real(now)

        monkeypatch.setattr(store, "write_due_no_reply_events", flaky)
        task = asyncio.create_task(d.run())
        for _ in range(100):
            if agent.started:
                break
            await asyncio.sleep(0.02)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert agent.started == [case_id]


# --- silence (D21) --------------------------------------------------------------------------------


async def test_silence_writes_one_no_reply_and_the_case_runs_once_for_it(
    db: DbSchema,
) -> None:
    async with db.store() as store:
        case_id = await new_case(store, "a", "urgent")
        agent = StubAgent(store)
        d = dispatcher(store, agent)
        await settle(d)
        assert agent.started == [case_id]
        peter = "peter@lindqvist.example"
        await store.end_run(
            case_id,
            status="waiting",
            summary="s",
            waiting_for=f"{peter}: approval",
            event="wait",
            text="w",
            waiting_party=peter,
        )
        # Time passes: an email from someone else, dated well after the chase interval.
        later = T0 + timedelta(hours=CHASE_AFTER[Urgency.URGENT] + 1)
        await store.insert_messages([build_message("late", date=later)], "c2")
        await settle(d, 4)
        kinds = [e.kind for e in await store.case_events(case_id)]
        assert kinds.count("no_reply") == 1
        assert agent.started == [case_id, case_id]


# --- failures: backoff in the database --------------------------------------------------------------


async def test_a_failed_case_waits_out_its_backoff_before_the_next_try(
    db: DbSchema,
) -> None:
    async with db.store() as store:
        case_id = await new_case(store, "a", "urgent")
        agent = StubAgent(store)
        agent.fail[case_id] = 1
        d = dispatcher(
            store,
            agent,
            DispatcherTiming(interval_s=0.02, retry_backoff_s=(30.0, 60.0)),
        )
        await settle(d, 5)
        assert agent.started == [case_id]  # one try; the retry is 30 s away
        assert (
            await store.pool.fetchval(
                "SELECT run_failures FROM cases WHERE id = $1", case_id
            )
            == 1
        )
        # A new Dispatcher (a restart) still knows: the count and the delay are in the database.
        await settle(
            dispatcher(store, agent, DispatcherTiming(retry_backoff_s=(30.0,))), 3
        )
        assert agent.started == [case_id]


async def test_a_database_error_after_a_good_run_is_not_a_run_failure(
    db: DbSchema, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with db.store() as store:
        case_id = await new_case(store, "a", "urgent")
        agent = StubAgent(store)

        async def broken(*args: Any) -> bool:
            raise OSError("database went away")

        monkeypatch.setattr(store, "finish_case", broken)
        d = dispatcher(store, agent)
        await d.poll()
        await d.wait_idle()
        assert (
            await store.pool.fetchval(
                "SELECT run_failures FROM cases WHERE id = $1", case_id
            )
            == 0
        )
        assert (
            await store.pool.fetchval(
                "SELECT claimed_by FROM cases WHERE id = $1", case_id
            )
            is None
        )


# --- the emergency acknowledgement ----------------------------------------------------------------


async def emergency(h: Lab) -> int:
    """Leo's emergency in its own case, handed to the operator like triage does."""
    async with h.http.post(
        f"{h.base_url}/_mock/inbound",
        json={
            "from": {"email": LEO},
            "subject": "Leak",
            "text": "Water through the ceiling!",
        },
        headers={"Authorization": "Bearer mock-control"},
    ) as response:
        message = Message.model_validate(await response.json())
    await h.store.insert_messages([message], "cur3")
    ids = await h.store.apply_triage(
        message.id,
        [
            CaseAction(
                case_id=None,
                urgency="emergency",
                title="Leak",
                summary="s",
                party=Party(LEO, "tenant", "Leo Marsh"),
                text="Leak",
                operator_reason="Emergency: water",
            )
        ],
    )
    assert ids
    return ids[0]


async def outbox(h: Lab) -> list[Any]:
    return (await h.api.list_page(direction="outbound")).messages


async def test_an_emergency_gets_one_fixed_acknowledgement_in_the_reporters_thread(
    db: DbSchema,
) -> None:
    async with lab(db) as h:
        case_id = await emergency(h)
        agent = StubAgent(h.store)
        d = Dispatcher(h.store, h.api, agent, FAST)  # type: ignore[arg-type]
        await settle(d)
        await settle(d)  # never twice
        (mail,) = await outbox(h)
        assert mail.to[0].email == LEO
        assert mail.text == emergency_ack_text("Leo Marsh")
        reported = next(m for m in await h.store.case_mail(case_id))
        assert mail.thread_id == reported.message.thread_id
        assert mail.in_reply_to == reported.message.id
        assert agent.started == [
            h.case_id
        ]  # the lock case ran; the emergency case did not
        case = await h.store.case(case_id)
        assert case is not None and case.status == "needs_operator"
        kinds = [e.kind for e in await h.store.case_events(case_id)]
        assert "sent" in kinds


async def test_the_acknowledgement_is_not_sent_again_after_a_restart(
    db: DbSchema,
) -> None:
    async with lab(db) as h:
        await emergency(h)
        await settle(Dispatcher(h.store, h.api, StubAgent(h.store), FAST))  # type: ignore[arg-type]
        await settle(Dispatcher(h.store, h.api, StubAgent(h.store), FAST))  # type: ignore[arg-type]
        assert len(await outbox(h)) == 1


async def test_no_acknowledgement_for_other_urgencies(db: DbSchema) -> None:
    async with lab(db) as h:  # the lock case is urgent
        await settle(Dispatcher(h.store, h.api, StubAgent(h.store), FAST))  # type: ignore[arg-type]
        assert await outbox(h) == []
        assert AISHA


async def test_an_acknowledgement_that_was_posted_but_not_recorded_is_found_not_resent(
    db: DbSchema,
) -> None:
    async with lab(db) as h:
        case_id = await emergency(h)
        reported = (await h.store.case_mail(case_id))[0].message
        text = emergency_ack_text("Leo Marsh")
        await h.store.begin_send(
            case_id,
            LEO,
            reported.thread_id,
            None,
            text,
            extra={"purpose": "emergency_ack"},
        )
        # The crash came after the POST: the mail exists and sync has stored its copy.
        await h.api.send(SendMessage(to=[LEO], text=text, in_reply_to=reported.id))
        stored, _ = await h.api.list_messages()
        await h.store.insert_messages(stored, "cur4", polled_at=datetime.now(UTC))
        await settle(Dispatcher(h.store, h.api, StubAgent(h.store), FAST), 4)  # type: ignore[arg-type]
        assert len(await outbox(h)) == 1
        kinds = [e.kind for e in await h.store.case_events(case_id)]
        assert "sent" in kinds


async def test_a_hung_acknowledgement_does_not_stop_the_dispatch(
    db: DbSchema, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with lab(db) as h:
        await emergency(h)

        async def hangs(request: Any) -> Message:
            await asyncio.sleep(3600)
            raise AssertionError("unreachable")

        monkeypatch.setattr(h.api, "send", hangs)
        agent = StubAgent(h.store)
        d = Dispatcher(h.store, h.api, agent, FAST)  # type: ignore[arg-type]
        await asyncio.wait_for(d.poll(), 2)
        await asyncio.sleep(0.05)
        assert agent.started == [h.case_id]  # the lock case ran while the ack hangs
        await d.wait_idle()  # the ack times out (0.5 s) and is given up on for now


async def test_a_failing_acknowledgement_is_logged_and_the_poll_goes_on(
    db: DbSchema, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async with lab(db) as h:
        await emergency(h)

        async def broken(request: Any) -> Message:
            raise RuntimeError("boom")

        monkeypatch.setattr(h.api, "send", broken)
        agent = StubAgent(h.store)
        d = Dispatcher(h.store, h.api, agent, FAST)  # type: ignore[arg-type]
        await settle(d, 2)
        assert agent.started == [h.case_id]
        assert "acknowledgement failed" in caplog.text


async def test_an_emergency_without_any_email_is_warned_about_once(
    db: DbSchema, caplog: pytest.LogCaptureFixture
) -> None:
    async with lab(db) as h:
        await h.store.add_case("Phoned in", "emergency", status="needs_operator")
        d = Dispatcher(h.store, h.api, StubAgent(h.store), FAST)  # type: ignore[arg-type]
        await settle(d, 4)
        assert caplog.text.count("has no email") == 1


async def test_an_unknown_sender_gets_the_acknowledgement_too(db: DbSchema) -> None:
    async with lab(db) as h:
        async with h.http.post(
            f"{h.base_url}/_mock/inbound",
            json={
                "from": {"email": "who@nowhere.example"},
                "subject": "Gas!",
                "text": "I smell gas",
            },
            headers={"Authorization": "Bearer mock-control"},
        ) as response:
            message = Message.model_validate(await response.json())
        await h.store.insert_messages([message], "cur5")
        await h.store.apply_triage(
            message.id,
            [
                CaseAction(
                    case_id=None,
                    urgency="emergency",
                    title="Gas",
                    summary="s",
                    party=Party("who@nowhere.example", None, None),
                    text="Gas",
                    operator_reason="Emergency",
                )
            ],
        )
        await settle(Dispatcher(h.store, h.api, StubAgent(h.store), FAST), 3)  # type: ignore[arg-type]
        assert [m.to[0].email for m in await outbox(h)] == ["who@nowhere.example"]
