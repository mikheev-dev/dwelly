"""The case agent end to end: real mock, real service (sync, triage, dispatcher, agent), scripted models.

The people are scripted too: they answer when the agency's email appears. Asserts are on the
mock's mailbox and the agent's state, never on prompts.
"""

import asyncio
import re
from typing import Any

from dwelly.agent.tools import (
    AuthoriseWork,
    Close,
    HandOver,
    LandlordOf,
    ListContractors,
    RecordApproval,
    RecordQuote,
    SendEmail,
    WaitFor,
)
from dwelly.cabinet.queries import CabinetQueries
from dwelly.mail.wire import parse_time
from dwelly.model.fakes import FakeModelClient
from dwelly.policy import Urgency
from tests.e2e.harness import Correspondent, Harness
from tests.support import DbSchema, RuleModel, build_issue, tool_message

PURPOSE = "case_agent"
AISHA = "aisha.rahman@example.com"
PETER = "peter@lindqvist.example"
KEYLINE = "jobs@keyline.example"
PROPERTY = "prop_31_orchard_2"
DOOR = "My front door will not lock. Please can someone fix it today?"


def email_id(messages: list[dict[str, Any]], sender: str) -> str:
    """The id of the newest inbound email from `sender` shown in the prompt."""
    text = "\n".join(str(m["content"]) for m in messages if m.get("content"))
    found = re.findall(
        rf'<email id="([^"]+)" direction="inbound" from="{re.escape(sender)}"', text
    )
    assert found, f"no email from {sender} in the prompt"
    return found[-1]


def script(*replies: Any) -> FakeModelClient:
    return FakeModelClient({PURPOSE: list(replies)})


async def start_case(h: Harness, model: RuleModel) -> int:
    """Aisha writes; wait for her case, and let triage link every later email to it."""
    model.default = build_issue(
        urgency=Urgency.URGENT, title="Front door will not lock"
    )
    await h.inject(DOOR, AISHA, "Door")
    case = await h.wait_for_case(party=AISHA)
    model.default = build_issue(case_id=case.id, urgency=Urgency.URGENT, title="Door")
    return case.id


async def wait_status(
    h: Harness, case_id: int, status: str, timeout_s: float = 10.0
) -> None:
    async def reached() -> bool:
        case = await h.store.case(case_id)
        return case is not None and case.status == status

    await h.wait_until(reached, timeout_s)


async def wait_outbox(h: Harness, count: int) -> list[Any]:
    async def enough() -> bool:
        return len(await h.outbox()) >= count

    await h.wait_until(enough)
    return await h.outbox()


# --- the golden journey ------------------------------------------------------------------------------


async def test_the_lock_case_from_aishas_email_to_close(db: DbSchema) -> None:
    triage = RuleModel()
    case_model = script(
        # run 1: Aisha's email -> a locksmith is asked, Aisha is told
        tool_message(ListContractors(trade="locks")),
        lambda m: tool_message(
            SendEmail(
                to=KEYLINE,
                subject="Lock repair needed",
                text="A tenant's front door will not lock. Can you attend today, and what would it cost?",
            ),
            SendEmail(
                to=AISHA,
                in_reply_to=email_id(m, AISHA),
                text="Thanks Aisha, we are arranging a locksmith and will update you.",
            ),
        ),
        tool_message(
            WaitFor(party=KEYLINE, what="a quote", summary="Locksmith asked.")
        ),
        # run 2: Keyline's quote is above the limit -> the landlord is asked, Keyline gets no go-ahead
        lambda m: tool_message(
            RecordQuote(
                message_id=email_id(m, KEYLINE), contractor=KEYLINE, amount=240
            ),
            LandlordOf(property_id=PROPERTY),
        ),
        tool_message(
            SendEmail(
                to=PETER,
                subject="Approval needed for the lock repair",
                text="The locksmith quotes 240 pounds for a new cylinder, above the 200 pound limit. Do you approve?",
            )
        ),
        tool_message(
            WaitFor(party=PETER, what="approval", summary="Quote above limit.")
        ),
        # run 3: "All right, approved." -> Keyline is booked in its own thread, Aisha is told
        lambda m: tool_message(
            RecordApproval(message_id=email_id(m, PETER), amount=240)
        ),
        lambda m: tool_message(
            AuthoriseWork(
                contractor=KEYLINE,
                in_reply_to=email_id(m, KEYLINE),
                text="Please go ahead and book the cylinder replacement for today.",
            ),
            SendEmail(
                to=AISHA,
                in_reply_to=email_id(m, AISHA),
                text="The locksmith is booked for today and will call you before arriving.",
            ),
        ),
        tool_message(
            WaitFor(party=KEYLINE, what="booking confirmation", summary="Booked.")
        ),
        # run 4: Keyline confirms -> nobody is waiting on the agency
        tool_message(Close(summary="Locksmith booked, tenant told.")),
    )
    async with Harness.running(db, model=triage, case_model=case_model) as h:
        case_id = await start_case(h, triage)
        h.play(
            Correspondent(
                KEYLINE,
                [
                    "A new cylinder is £240. I can come at 3pm today.",
                    "Booked for 3pm today.",
                ],
            ),
            Correspondent(PETER, ["All right, approved."]),
        )
        await wait_status(h, case_id, "closed")

        outbox = await h.outbox()
        assert [m.to[0].email for m in outbox] == [
            KEYLINE,
            AISHA,
            PETER,
            KEYLINE,
            AISHA,
        ]
        inbound = (await h.api.list_page(direction="inbound")).messages
        first = next(m for m in inbound if m.from_.email == AISHA)
        quote = next(m for m in inbound if m.from_.email == KEYLINE)
        approval = next(m for m in inbound if m.from_.email == PETER)
        # Replies sit in the right threads; Keyline's booking is in Keyline's own thread.
        assert outbox[0].thread_id == quote.thread_id != first.thread_id
        assert outbox[1].thread_id == first.thread_id == outbox[4].thread_id
        assert outbox[3].thread_id == quote.thread_id
        assert outbox[3].in_reply_to == quote.id
        # No go-ahead to Keyline before Peter's approval: the booking is later than his email.
        assert parse_time(outbox[3].date) > parse_time(approval.date)
        assert all(parse_time(m.date) < parse_time(approval.date) for m in outbox[:3])
        assert (
            case_model.script[PURPOSE] == []
        )  # every scripted step was used, none more
        calls = await h.store.model_calls()
        runs = {c.run_id for c in calls if c.record.purpose == PURPOSE}
        assert len(runs) == 4
        events = [e.kind for e in await h.store.case_events(case_id)]
        assert events.count("sent") == 5 and "approval" in events
        assert "authorised" in events


# --- resilience -------------------------------------------------------------------------------------


async def test_a_follow_up_during_a_run_blocks_the_stale_send_and_causes_no_extra_run(
    db: DbSchema,
) -> None:
    triage = RuleModel()
    holder: dict[str, Any] = {}

    async def follow_up_arrives(messages: Any) -> Any:
        h: Harness = holder["h"]
        await h.inject("It is worse: the handle came off.", AISHA, "Door again")
        await h.wait_triaged(2)
        return tool_message(
            SendEmail(
                to=AISHA, text="Stale plan.", in_reply_to=email_id(messages, AISHA)
            )
        )

    case_model = script(
        follow_up_arrives,
        lambda m: tool_message(
            SendEmail(
                to=AISHA,
                text="Sorry, we will send someone today.",
                in_reply_to=email_id(m, AISHA),
            ),
            WaitFor(party=AISHA, what="a reply", summary="Told."),
        ),
    )
    async with Harness.running(db, model=triage, case_model=case_model) as h:
        holder["h"] = h
        case_id = await start_case(h, triage)
        await wait_status(h, case_id, "waiting")
        await asyncio.sleep(
            0.4
        )  # an extra run would show up as a third model call (and a failure)
        assert [m.text for m in await h.outbox()] == [
            "Sorry, we will send someone today."
        ]
        assert len(case_model.calls) == 2
        assert (await h.store.case(case_id)).status == "waiting"  # type: ignore[union-attr]


async def test_a_restart_in_the_middle_of_a_case_continues_without_duplicate_mail(
    db: DbSchema,
) -> None:
    triage = RuleModel()
    stuck = asyncio.Event()

    async def hangs(messages: Any) -> Any:
        stuck.set()
        await asyncio.Event().wait()  # the process dies here

    case_model = script(
        lambda m: tool_message(
            SendEmail(to=AISHA, text="We are on it.", in_reply_to=email_id(m, AISHA))
        ),
        hangs,
        lambda m: tool_message(WaitFor(party=AISHA, what="a reply", summary="Told.")),
    )
    async with Harness.running(db, model=triage, case_model=case_model) as h:
        case_id = await start_case(h, triage)
        await asyncio.wait_for(stuck.wait(), 10)
        await h.restart_service()
        await wait_status(h, case_id, "waiting")
        assert [m.text for m in await h.outbox()] == ["We are on it."]
        kinds = [e.kind for e in await h.store.case_events(case_id)]
        assert kinds.count("send_started") == 1 and kinds.count("sent") == 1


async def test_a_repeated_poll_of_the_same_email_causes_no_second_reply(
    db: DbSchema,
) -> None:
    triage = RuleModel()
    case_model = script(
        lambda m: tool_message(
            SendEmail(to=AISHA, text="We are on it.", in_reply_to=email_id(m, AISHA)),
            WaitFor(party=AISHA, what="a reply", summary="Told."),
        ),
    )
    async with Harness.running(db, model=triage, case_model=case_model) as h:
        case_id = await start_case(h, triage)
        await wait_status(h, case_id, "waiting")
        await h.store.reset_cursor()  # sync reads the whole mailbox again
        await asyncio.sleep(0.4)
        assert len(await h.outbox()) == 1
        assert len(case_model.calls) == 1
        assert len(await h.store.open_cases_for_triage()) == 1


# --- the operator ---------------------------------------------------------------------------------------


def hand_over() -> Any:
    return tool_message(
        HandOver(reason="Needs advice", question="Who fixes it?", summary="Door.")
    )


async def test_a_free_text_decision_is_followed_by_the_agent(db: DbSchema) -> None:
    triage = RuleModel()
    case_model = script(
        hand_over(),
        lambda m: tool_message(
            SendEmail(
                to=AISHA,
                text="A locksmith is coming today.",
                in_reply_to=email_id(m, AISHA),
            ),
            WaitFor(party=AISHA, what="a reply", summary="Told."),
        ),
    )
    async with Harness.running(db, model=triage, case_model=case_model) as h:
        case_id = await start_case(h, triage)
        await wait_status(h, case_id, "needs_operator")
        await CabinetQueries(db.url, db.schema).decide(
            case_id, "instruction", "Tell Aisha a locksmith is coming today"
        )
        await wait_status(h, case_id, "waiting")
        assert [m.text for m in await h.outbox()] == ["A locksmith is coming today."]
        prompt = "\n".join(str(m["content"]) for m in case_model.calls[1].messages)
        assert "Tell Aisha a locksmith is coming today" in prompt


async def test_send_text_is_sent_verbatim_and_close_by_code(db: DbSchema) -> None:
    triage = RuleModel()
    case_model = script(hand_over())
    text = "Hi Aisha,\nthe locksmith is booked for 3pm.\nRegards, Northgate"
    async with Harness.running(db, model=triage, case_model=case_model) as h:
        case_id = await start_case(h, triage)
        await wait_status(h, case_id, "needs_operator")
        queries = CabinetQueries(db.url, db.schema)
        await queries.decide(case_id, "send_text", text, to=AISHA)
        (mail,) = await wait_outbox(h, 1)
        assert (mail.to[0].email, mail.text) == (AISHA, text)
        await wait_status(h, case_id, "waiting")
        await queries.decide(case_id, "close", "Done by phone")
        await wait_status(h, case_id, "closed")
        assert len(case_model.calls) == 1  # neither decision asked the model
        assert len(await h.outbox()) == 1


async def test_take_over_stops_agent_mail_and_return_resumes_it(db: DbSchema) -> None:
    triage = RuleModel()
    case_model = script(
        hand_over(),
        lambda m: tool_message(
            SendEmail(to=AISHA, text="Thanks, noted.", in_reply_to=email_id(m, AISHA)),
            WaitFor(party=AISHA, what="a reply", summary="Told."),
        ),
    )
    async with Harness.running(db, model=triage, case_model=case_model) as h:
        case_id = await start_case(h, triage)
        await wait_status(h, case_id, "needs_operator")
        queries = CabinetQueries(db.url, db.schema)
        await queries.take_over(case_id)
        await h.inject("Any news?", AISHA, "Door again")
        await h.wait_triaged(2)
        await asyncio.sleep(0.4)
        assert await h.outbox() == [] and len(case_model.calls) == 1  # a person has it
        await queries.return_to_agent(case_id, "Carry on")
        await wait_status(h, case_id, "waiting")
        assert [m.text for m in await h.outbox()] == ["Thanks, noted."]
