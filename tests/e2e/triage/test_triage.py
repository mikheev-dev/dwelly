"""Triage end to end: the story emails become cases in the real service (fake model only)."""

from datetime import timedelta

from dwelly.mail.wire import parse_time
from dwelly.policy import REPLY_HOURS, Topic, Urgency, deadline
from dwelly.triage.models import TriageOutput
from tests.e2e.harness import Harness
from tests.support import DbSchema, RuleModel, build_issue

AISHA = "aisha.rahman@example.com"
LEO = "leo.marsh@example.com"
NADIA = "nadia.costa@example.com"
INGRID = "ingrid.solberg@example.com"
PETER = "peter@lindqvist.example"
STRANGER = "someone@reference-check.example"


def answer(*issues: object, auto_reply: bool = False) -> TriageOutput:
    return TriageOutput(auto_reply=auto_reply, issues=list(issues))  # type: ignore[arg-type]


def story_model() -> RuleModel:
    return RuleModel(
        {
            "Door": answer(
                build_issue(title="Front door will not lock", urgency=Urgency.URGENT)
            ),
            "Ceiling": answer(
                build_issue(
                    title="Water through the ceiling", urgency=Urgency.EMERGENCY
                )
            ),
            "Statement": answer(
                build_issue(
                    title="Statement line query",
                    topic=Topic.PAYMENT_DISPUTE,
                    reason="Landlord disputes a statement line",
                )
            ),
            "Reference": answer(
                build_issue(title="Reference request", topic=Topic.OTHER)
            ),
            "Cat": answer(
                build_issue(title="May I keep a cat", topic=Topic.TENANCY_QUESTION)
            ),
            "Out of office": answer(auto_reply=True),
        }
    )


async def test_the_story_emails_become_the_expected_cases(db: DbSchema) -> None:
    async with Harness.running(db, model=story_model()) as h:
        lock = await h.inject("My door will not lock", AISHA, "Door")
        await h.inject("Water is coming through the ceiling", LEO, "Ceiling")
        await h.inject("A line on my statement", INGRID, "Statement")
        await h.inject("Please send tenant details", STRANGER, "Reference")
        await h.inject("Can I keep a cat?", NADIA, "Cat")
        door = await h.wait_for_case(party=AISHA)
        # Peter's out-of-office comes after the agency wrote to him: the case already exists.
        await h.inject("I am out of office until the 14th", PETER, "Out of office")
        await h.wait_triaged(6)

        stored = await h.store.message(lock.id)
        assert stored is not None
        door = await h.wait_for_case(party=AISHA)
        assert door.urgency == "urgent" and door.status == "open"
        assert door.deadline == deadline(parse_time(stored.date), Urgency.URGENT)
        assert door.deadline == parse_time(stored.date) + timedelta(
            hours=REPLY_HOURS[Urgency.URGENT]
        )

        leak = await h.wait_for_case(party=LEO)
        assert (leak.urgency, leak.status) == ("emergency", "needs_operator")

        statement = await h.wait_for_case(party=INGRID)
        assert statement.status == "needs_operator"

        unknown = await h.wait_for_case(party=STRANGER)
        assert unknown.status == "open" and unknown.parties[0].role is None

        cat = await h.wait_for_case(party=NADIA)
        assert (cat.urgency, cat.status) == ("routine", "open")

        # Peter's auto-reply is a note on the lock case, and creates nothing.
        kinds = [e.kind for e in await h.store.case_events(door.id)]
        assert kinds == ["email", "note"]
        assert await h.case(party=PETER) is None
        assert len(await h.store.open_cases_for_triage()) == 5


async def test_a_follow_up_in_a_new_thread_links_to_the_open_case(db: DbSchema) -> None:
    model = story_model()
    async with Harness.running(db, model=model) as h:
        first = await h.inject("My door will not lock", AISHA, "Door")
        door = await h.wait_for_case(party=AISHA)
        model.answers["Any news"] = answer(
            build_issue(case_id=door.id, title="Door", urgency=Urgency.ROUTINE)
        )
        second = await h.inject("Any news on the lock?", AISHA, "Any news")
        await h.wait_triaged(2)
        assert first.thread_id != second.thread_id
        again = await h.wait_for_case(party=AISHA)
        assert again.id == door.id
        assert set(again.thread_ids) == {first.thread_id, second.thread_id}
        assert again.urgency == "urgent"  # a routine follow-up does not lower it


async def test_triage_resumes_after_the_agent_restarts(db: DbSchema) -> None:
    async with Harness.running(db, model=story_model()) as h:
        await h.inject("My door will not lock", AISHA, "Door")
        await h.wait_triaged(1)
        await h.stop_service()
        await h.inject("Can I keep a cat?", NADIA, "Cat")
        await h.start_service()
        await h.wait_triaged(2)
        assert len(await h.store.open_cases_for_triage()) == 2
        assert len(h.model.calls) == 2  # nothing was triaged twice
