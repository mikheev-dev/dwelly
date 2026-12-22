"""`CaseAgent` with a scripted model, a real `Store` and the mock mailbox (loopback), no network.

Each test is one run of one case: the lock case from Aisha's first email.
"""

import asyncio
import logging
from typing import Any

import pytest
from openai.types.chat import ParsedChatCompletionMessage

from dwelly.agent.judge import PURPOSE as JUDGE
from dwelly.agent.judge import ContractorJudge, JudgeVerdict
from dwelly.agent.loop import STALE, TAKEN, AgentTiming, CaseAgent, RunResult, RunState
from dwelly.agent.tools import (
    AuthoriseWork,
    Close,
    FindContact,
    HandOver,
    ListContractors,
    SendEmail,
    WaitFor,
)
from dwelly.core.log import ReadableFormatter
from dwelly.mail.wire import Message
from dwelly.model.client import CallRecord, ModelError
from dwelly.model.fakes import FakeModelClient
from dwelly.store.records import Reconciliation
from tests.component.agent.test_toolbox import AISHA, KEYLINE, PETER, Lab, lab
from tests.support import DbSchema, tool_message

PURPOSE = "case_agent"
FAST = AgentTiming(pending_wait_s=0.2, pending_poll_s=0.02)


def agent_for(h: Lab, *replies: Any) -> tuple[CaseAgent, FakeModelClient]:
    model = FakeModelClient({PURPOSE: list(replies)})
    return CaseAgent(h.store, h.api, model, FAST), model  # type: ignore[arg-type]


async def unseen(h: Lab, sender: str, text: str) -> Message:
    """An inbound email that sync stored but triage has not looked at yet."""
    async with h.http.post(
        f"{h.base_url}/_mock/inbound",
        json={"from": {"email": sender}, "subject": "Re: Door", "text": text},
        headers={"Authorization": "Bearer mock-control"},
    ) as response:
        message = Message.model_validate(await response.json())
    await h.store.insert_messages([message], "cur2")
    return message


def wait_for_aisha() -> ParsedChatCompletionMessage[Any]:
    return tool_message(WaitFor(party=AISHA, what="a reply", summary="Asked."))


async def case_state(h: Lab) -> tuple[str, str | None]:
    case = await h.store.case(h.case_id)
    assert case is not None
    return case.status, case.waiting_for


async def kinds(h: Lab) -> list[str]:
    return [e.kind for e in await h.store.case_events(h.case_id)]


def prompt_text(model: FakeModelClient, call: int = 0) -> str:
    return "\n".join(
        m["content"] for m in model.calls[call].messages if m.get("content")
    )


# --- the loop ---------------------------------------------------------------------------------


async def test_a_run_ends_on_a_terminal_tool_and_records_every_call(
    db: DbSchema,
) -> None:
    async with lab(db) as h:
        agent, model = agent_for(
            h,
            tool_message(FindContact(email=KEYLINE)),
            tool_message(
                SendEmail(to=AISHA, text="We are on it.", in_reply_to=h.first.id)
            ),
            wait_for_aisha(),
        )
        seen = (await h.store.load_run_snapshot(h.case_id)).seen_upto
        result = await agent.run(h.case_id, "run-1")
        assert result == RunResult(handled=True, seen_upto=seen)
        assert await case_state(h) == ("waiting", f"{AISHA}: a reply")
        assert len(model.calls) == 3
        calls = await h.store.model_calls()
        assert [(c.case_id, c.run_id, c.record.purpose) for c in calls] == [
            (h.case_id, "run-1", PURPOSE)
        ] * 3
        # The conversation grows by the protocol: assistant tool calls, then tool results.
        second = model.calls[1].messages
        assert [m["role"] for m in second] == ["system", "user", "assistant", "tool"]
        assert second[2]["tool_calls"][0]["id"] == second[3]["tool_call_id"]
        assert "Keyline" in second[3]["content"]
        sent = (await h.api.list_page(direction="outbound")).messages
        assert [(m.to[0].email, m.text) for m in sent] == [(AISHA, "We are on it.")]


async def test_a_run_reads_as_plain_info_lines_in_order(
    db: DbSchema, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    async with lab(db) as h:
        agent, _ = agent_for(
            h,
            tool_message(FindContact(email=KEYLINE)),
            tool_message(
                SendEmail(to=AISHA, text="We are on it.", in_reply_to=h.first.id)
            ),
            wait_for_aisha(),
        )
        await agent.run(h.case_id, "run-1")
    formatter = ReadableFormatter("plain")
    lines = [
        line[6:]  # without the sim time
        for r in caplog.records
        if r.levelno >= logging.INFO
        and r.name.startswith("dwelly.")
        and not r.name.startswith("dwelly.mock")
        for line in formatter.format(r).split("\n")
    ]
    case = f"#{h.case_id}".ljust(4)
    assert [" ".join(line.split()) for line in lines] == [
        " ".join(text.split())
        for text in [
            f"run {case} start: 1 new email",
            f"model {case} fake · 0→0 tok · 0.0 s · $0.000 → find_contact",
            f"model {case} fake · 0→0 tok · 0.0 s · $0.000 → send_email",
            f'sent {case} → Aisha Rahman "Re: Door"',
            "│ We are on it.",  # the sent text under its line
            f"model {case} fake · 0→0 tok · 0.0 s · $0.000 → wait_for",
            f"wait {case} for Aisha Rahman: a reply",
            f"run end {case} handled",
        ]
    ]
    # idle polls and API calls stay at DEBUG
    assert not any(
        "GET /messages" in r.getMessage()
        for r in caplog.records
        if r.levelno >= logging.INFO
    )


async def test_several_tool_calls_in_one_reply_run_in_order(db: DbSchema) -> None:
    async with lab(db) as h:
        agent, _ = agent_for(
            h,
            tool_message(
                SendEmail(to=AISHA, text="One.", in_reply_to=h.first.id),
                SendEmail(to=AISHA, text="Two.", in_reply_to=h.first.id),
                WaitFor(party=AISHA, what="a reply", summary="Asked twice."),
            ),
        )
        await agent.run(h.case_id, "run-1")
        sent = (await h.api.list_page(direction="outbound")).messages
        assert [m.text for m in sent] == ["One.", "Two."]
        assert (await case_state(h))[0] == "waiting"


async def test_the_run_budget_ends_in_needs_operator(db: DbSchema) -> None:
    async with lab(db) as h:
        agent, model = agent_for(
            h, *[tool_message(FindContact(email=KEYLINE)) for _ in range(8)]
        )
        result = await agent.run(h.case_id, "run-1")
        assert result.handled
        assert len(model.calls) == 8
        assert await case_state(h) == ("needs_operator", "agent did not finish")
        assert "handover" in await kinds(h)


async def test_the_fourth_send_ends_the_run_with_a_hand_over(db: DbSchema) -> None:
    async with lab(db) as h:
        sends = [
            tool_message(
                SendEmail(to=AISHA, text=f"Update {n}.", in_reply_to=h.first.id)
            )
            for n in range(1, 5)
        ]
        agent, model = agent_for(h, *sends)
        await agent.run(h.case_id, "run-1")
        outbox = (await h.api.list_page(direction="outbound")).messages
        assert [m.text for m in outbox] == ["Update 1.", "Update 2.", "Update 3."]
        status, reason = await case_state(h)
        assert status == "needs_operator" and "3 emails" in (reason or "")
        assert len(model.calls) == 4  # nothing was asked after the refused send


async def test_a_text_only_reply_and_a_bad_tool_call_get_a_nudge_not_a_crash(
    db: DbSchema,
) -> None:
    async with lab(db) as h:
        chatter = ParsedChatCompletionMessage[Any](
            role="assistant", content="I will help."
        )
        agent, model = agent_for(
            h,
            chatter,
            ModelError(PURPOSE, "tool arguments do not match the schema"),
            tool_message(Close(summary="Nothing to do.")),
        )
        await agent.run(h.case_id, "run-1")
        assert (await case_state(h))[0] == "closed"
        assert len(model.calls) == 3
        last = model.calls[2].messages[-1]
        assert last["role"] == "user" and "tool" in last["content"].lower()


async def test_an_error_from_the_model_ends_the_run_with_an_exception(
    db: DbSchema,
) -> None:
    async with lab(db) as h:
        agent, _ = agent_for(h, RuntimeError("model down"))
        try:
            await agent.run(h.case_id, "run-1")
        except RuntimeError as error:
            assert "model down" in str(error)
        else:
            raise AssertionError("the exception must reach the dispatcher")
        assert (await case_state(h))[0] == "open"


# --- start of a run: reconcile ----------------------------------------------------------------


async def test_a_send_that_cannot_be_checked_yet_postpones_the_run(
    db: DbSchema,
) -> None:
    async with lab(db) as h:
        await h.store.begin_send(h.case_id, AISHA, h.first.thread_id, None, "Lost?")
        agent, model = agent_for(h)
        result = await agent.run(h.case_id, "run-1")
        assert not result.handled
        assert model.calls == []
        assert (await case_state(h))[0] == "open"


async def test_an_unknowable_send_goes_to_the_operator(
    db: DbSchema, monkeypatch: Any
) -> None:
    async with lab(db) as h:

        async def unknown(case_id: int) -> Reconciliation:
            return Reconciliation(unknown=[1])

        monkeypatch.setattr(h.store, "reconcile_sends", unknown)
        agent, model = agent_for(h)
        result = await agent.run(h.case_id, "run-1")
        assert result.handled and model.calls == []
        status, reason = await case_state(h)
        assert status == "needs_operator" and "send outcome unknown" in (reason or "")


# --- stop signals and freshness (D11) ---------------------------------------------------------


async def test_taking_the_case_over_stops_the_run_at_the_next_step(
    db: DbSchema,
) -> None:
    async with lab(db) as h:

        async def operator_takes_over(messages: Any) -> Any:
            await h.store.pool.execute(
                "UPDATE cases SET status = 'manual' WHERE id = $1", h.case_id
            )
            return tool_message(FindContact(email=KEYLINE))

        agent, model = agent_for(h, operator_takes_over)
        result = await agent.run(h.case_id, "run-1")
        assert not result.handled  # the claim is just released
        assert len(model.calls) == 1
        assert (await case_state(h))[0] == "manual"


async def tool_events(h: Lab) -> list[tuple[str, bool, str]]:
    return [
        (e.data["tool"], e.data["ok"], e.text)
        for e in await h.store.case_events(h.case_id)
        if e.kind == "tool"
    ]


async def test_every_executed_tool_call_is_recorded_as_a_tool_event(
    db: DbSchema,
) -> None:
    async with lab(db) as h:
        agent, model = agent_for(
            h, tool_message(FindContact(email=KEYLINE)), wait_for_aisha()
        )
        await agent.run(h.case_id, "run-1")
        assert await tool_events(h) == [
            ("find_contact", True, ""),
            ("wait_for", True, ""),
        ]
        events = [e for e in await h.store.case_events(h.case_id) if e.kind == "tool"]
        assert f"email={KEYLINE}" in events[0].data["args"]
        # observability only: the model never sees tool events as case history
        assert "- tool:" not in prompt_text(model, 1)


async def test_a_refused_tool_call_is_recorded_with_the_refusal(db: DbSchema) -> None:
    async with lab(db) as h:

        async def operator_takes_over(messages: Any) -> Any:
            await h.store.pool.execute(
                "UPDATE cases SET status = 'manual' WHERE id = $1", h.case_id
            )
            return tool_message(
                SendEmail(to=AISHA, text="On it.", in_reply_to=h.first.id)
            )

        agent, _ = agent_for(h, operator_takes_over)
        await agent.run(h.case_id, "run-1")
        assert await tool_events(h) == [("send_email", False, TAKEN)]


async def test_a_follow_up_during_a_model_call_blocks_the_stale_send_and_is_seen(
    db: DbSchema,
) -> None:
    async with lab(db) as h:

        async def follow_up_arrives(messages: Any) -> Any:
            await h.inbound(
                AISHA, "It is worse now, the handle came off.", subject="Re: Door"
            )
            return tool_message(
                SendEmail(to=AISHA, text="Stale plan.", in_reply_to=h.first.id)
            )

        agent, model = agent_for(
            h,
            follow_up_arrives,
            tool_message(
                SendEmail(to=AISHA, text="Sorry to hear that.", in_reply_to=h.first.id),
                WaitFor(party=AISHA, what="a reply", summary="Told."),
            ),
        )
        result = await agent.run(h.case_id, "run-1")
        outbox = (await h.api.list_page(direction="outbound")).messages
        assert [m.text for m in outbox] == ["Sorry to hear that."]
        second = model.calls[1].messages
        refusal = next(m for m in second if m["role"] == "tool")
        assert "new" in refusal["content"].lower()
        assert "the handle came off" in second[-1]["content"]
        assert second[-1]["role"] == "user"
        # The run saw the follow-up: nothing is left over for another run.
        assert (
            result.seen_upto == (await h.store.load_run_snapshot(h.case_id)).seen_upto
        )
        assert (await case_state(h))[0] == "waiting"


async def test_a_second_send_in_the_same_step_is_also_refused_after_news(
    db: DbSchema,
) -> None:
    async with lab(db) as h:

        async def news_then_two_sends(messages: Any) -> Any:
            await h.inbound(AISHA, "Never mind, it works.", subject="Re: Door")
            return tool_message(
                SendEmail(to=AISHA, text="First.", in_reply_to=h.first.id),
                SendEmail(to=AISHA, text="Second.", in_reply_to=h.first.id),
            )

        agent, _ = agent_for(
            h, news_then_two_sends, tool_message(Close(summary="Fixed."))
        )
        await agent.run(h.case_id, "run-1")
        assert (await h.api.list_page(direction="outbound")).messages == []
        assert (await case_state(h))[0] == "closed"


async def test_a_send_waits_for_triage_of_a_party_email_then_gives_up(
    db: DbSchema,
) -> None:
    async with lab(db) as h:
        waiting = await unseen(h, AISHA, "Are you there?")  # stored, not triaged yet

        async def triage_then_hand_over(messages: Any) -> Any:
            await h.store.pool.execute(
                "UPDATE messages SET triaged_at = now() WHERE id = $1", waiting.id
            )  # a hand-over also waits for triage, so let it finish first
            return tool_message(
                HandOver(reason="Unsure", question="What now?", summary="s")
            )

        agent, model = agent_for(
            h,
            tool_message(SendEmail(to=AISHA, text="Yes.", in_reply_to=h.first.id)),
            triage_then_hand_over,
        )
        await agent.run(h.case_id, "run-1")
        assert (await h.api.list_page(direction="outbound")).messages == []
        refusal = next(m for m in model.calls[1].messages if m["role"] == "tool")
        assert "triage" in refusal["content"].lower()
        assert waiting.id


async def test_a_send_goes_ahead_once_triage_has_caught_up(db: DbSchema) -> None:
    async with lab(db) as h:
        message = await unseen(h, AISHA, "Are you there?")

        async def triage_catches_up(messages: Any) -> Any:
            async def later() -> None:
                await asyncio.sleep(0.05)
                await h.store.pool.execute(
                    "UPDATE messages SET triaged_at = now() WHERE id = $1", message.id
                )

            asyncio.create_task(later())
            return tool_message(
                SendEmail(to=AISHA, text="Yes.", in_reply_to=h.first.id)
            )

        agent, _ = agent_for(h, triage_catches_up, wait_for_aisha())
        await agent.run(h.case_id, "run-1")
        outbox = (await h.api.list_page(direction="outbound")).messages
        assert [m.text for m in outbox] == ["Yes."]


# --- operator decisions -------------------------------------------------------------------------


async def decide(h: Lab, kind: str, text: str = "", **data: Any) -> int:
    seq = await h.store.add_event(
        h.case_id, "operator_decision", text, {"kind": kind, **data}
    )
    await h.store.pool.execute(
        "UPDATE cases SET status = 'open' WHERE id = $1 AND status = 'needs_operator'",
        h.case_id,
    )
    return seq


async def test_a_close_decision_closes_by_code_with_no_model_call(db: DbSchema) -> None:
    async with lab(db) as h:
        seq = await decide(h, "close", "Solved on the phone")
        agent, model = agent_for(h)
        result = await agent.run(h.case_id, "run-1")
        assert result.handled and model.calls == []
        assert (await case_state(h))[0] == "closed"
        done = [e for e in await h.store.case_events(h.case_id) if e.kind == "close"]
        assert done and done[0].data["decision_seq"] == seq


async def test_a_send_text_decision_is_sent_verbatim_to_its_recipient_once(
    db: DbSchema,
) -> None:
    async with lab(db) as h:
        text = "Hello Aisha, a locksmith comes at 3pm.\nPlease be home. Phone 07700 900155."
        await decide(h, "send_text", text, to=AISHA)
        agent, model = agent_for(h)
        result = await agent.run(h.case_id, "run-1")
        assert result.handled and model.calls == []
        (mail,) = (await h.api.list_page(direction="outbound")).messages
        assert (mail.to[0].email, mail.text) == (AISHA, text)
        assert mail.thread_id == h.first.thread_id
        status, waiting = await case_state(h)
        assert status == "waiting" and AISHA in (waiting or "")
        # A later run (the model is asked now) does not send it again.
        again, _ = agent_for(h, wait_for_aisha())
        await again.run(h.case_id, "run-2")
        assert len((await h.api.list_page(direction="outbound")).messages) == 1


async def test_send_text_then_news_continues_with_the_model(db: DbSchema) -> None:
    async with lab(db) as h:
        await decide(h, "send_text", "Hello Aisha.", to=AISHA)
        await h.inbound(AISHA, "Thanks! One more thing.", subject="Re: Door")
        agent, model = agent_for(h, wait_for_aisha())
        await agent.run(h.case_id, "run-1")
        assert len(model.calls) == 1
        assert "already carried out" in prompt_text(model)
        assert len((await h.api.list_page(direction="outbound")).messages) == 1


async def test_an_instruction_is_shown_to_the_model_as_staff_instruction(
    db: DbSchema,
) -> None:
    async with lab(db) as h:
        await decide(h, "instruction", "Tell Aisha a locksmith is coming today")
        agent, model = agent_for(
            h,
            tool_message(
                SendEmail(
                    to=AISHA,
                    text="A locksmith is coming today.",
                    in_reply_to=h.first.id,
                ),
                WaitFor(party=AISHA, what="a reply", summary="Told."),
            ),
        )
        await agent.run(h.case_id, "run-1")
        assert "Staff instructions" in prompt_text(model)
        assert "Tell Aisha a locksmith is coming today" in prompt_text(model)
        (mail,) = (await h.api.list_page(direction="outbound")).messages
        assert mail.text == "A locksmith is coming today."


async def test_a_run_for_a_case_a_person_took_does_nothing(db: DbSchema) -> None:
    async with lab(db) as h:
        await h.store.pool.execute(
            "UPDATE cases SET status = 'manual' WHERE id = $1", h.case_id
        )
        agent, model = agent_for(h)
        result = await agent.run(h.case_id, "run-1")
        assert not result.handled and model.calls == []


async def test_send_text_goes_to_the_decisions_recipient_not_the_last_writer(
    db: DbSchema,
) -> None:
    async with lab(db) as h:
        await h.store.pool.execute(
            "INSERT INTO case_parties (case_id, email, role) VALUES ($1, $2, 'landlord')",
            h.case_id,
            PETER,
        )
        await decide(h, "send_text", "Please confirm the amount.", to=PETER)
        agent, model = agent_for(h)
        result = await agent.run(h.case_id, "run-1")
        assert result.handled and model.calls == []
        (mail,) = (await h.api.list_page(direction="outbound")).messages
        assert (mail.to[0].email, mail.text) == (PETER, "Please confirm the amount.")
        assert (await case_state(h))[1].startswith(PETER)  # type: ignore[union-attr]


async def test_send_text_to_someone_who_is_not_a_party_sends_nothing(
    db: DbSchema,
) -> None:
    async with lab(db) as h:
        for to in ("stranger@example.com", None):
            data = {} if to is None else {"to": to}
            await decide(h, "send_text", "Secret.", **data)
            await h.store.pool.execute(
                "UPDATE cases SET status = 'open' WHERE id = $1", h.case_id
            )
        agent, model = agent_for(h)
        result = await agent.run(h.case_id, "run-1")
        assert result.handled and model.calls == []
        assert (await h.api.list_page(direction="outbound")).messages == []
        status, reason = await case_state(h)
        assert status == "needs_operator" and "recipient" in (reason or "")


# --- terminal tools pass the same gate as a send ------------------------------------------------


async def test_close_after_a_new_email_is_refused_and_the_news_goes_back(
    db: DbSchema,
) -> None:
    async with lab(db) as h:

        async def news_then_close(messages: Any) -> Any:
            await h.inbound(
                AISHA, "Wait, it is not fixed after all.", subject="Re: Door"
            )
            return tool_message(Close(summary="Done."))

        agent, model = agent_for(h, news_then_close, wait_for_aisha())
        result = await agent.run(h.case_id, "run-1")
        assert (await case_state(h))[0] == "waiting"  # not closed, not stranded
        second = model.calls[1].messages
        assert "not fixed after all" in second[-1]["content"]
        assert next(m for m in second if m["role"] == "tool")["content"].startswith(
            "Refused"
        )
        assert (
            result.seen_upto == (await h.store.load_run_snapshot(h.case_id)).seen_upto
        )


async def test_wait_for_does_not_overwrite_a_hand_over_triage_made_meanwhile(
    db: DbSchema,
) -> None:
    async with lab(db) as h:

        async def triage_hands_over(messages: Any) -> Any:
            await h.store.pool.execute(
                "UPDATE cases SET status = 'needs_operator', waiting_for = 'suspicious email' "
                "WHERE id = $1",
                h.case_id,
            )
            return wait_for_aisha()

        agent, model = agent_for(h, triage_hands_over)
        result = await agent.run(h.case_id, "run-1")
        assert not result.handled and len(model.calls) == 1
        assert await case_state(h) == ("needs_operator", "suspicious email")


# --- model failures inside a run ------------------------------------------------------------------


async def test_a_reply_cut_off_by_length_is_handled_like_a_bad_call(
    db: DbSchema,
) -> None:
    from openai import LengthFinishReasonError
    from openai.types.chat import ChatCompletion

    cut = LengthFinishReasonError(
        completion=ChatCompletion(
            id="x", choices=[], created=0, model="m", object="chat.completion"
        )
    )
    async with lab(db) as h:
        agent, model = agent_for(h, cut, tool_message(Close(summary="Done.")))
        await agent.run(h.case_id, "run-1")
        assert (await case_state(h))[0] == "closed" and len(model.calls) == 2


async def test_a_call_with_invalid_arguments_is_kept_in_model_calls_with_its_error(
    db: DbSchema,
) -> None:
    async with lab(db) as h:
        record = CallRecord("c1", PURPOSE, "fake", {"messages": []}, {"x": 1}, 5, 6, 7)
        bad = ModelError(PURPOSE, "tool arguments do not match the schema", record)
        agent, _ = agent_for(h, bad, tool_message(Close(summary="Done.")))
        await agent.run(h.case_id, "run-1")
        stored = await h.store.model_calls()
        assert [bool(c.error) for c in stored] == [True, False]
        assert stored[0].run_id == "run-1" and stored[0].case_id == h.case_id


# --- phase 5d: the gate's order, staff text and the budget, known facts ---------------------------


async def started(h: Lab, agent: CaseAgent) -> RunState:
    state = await agent.start_run(h.case_id, "run-1")
    assert isinstance(state, RunState)
    return state


async def test_unread_news_refuses_every_tool_before_any_other_rule(
    db: DbSchema,
) -> None:
    async with lab(db) as h:
        agent, _ = agent_for(h)
        state = await started(h, agent)
        assert (
            await agent.gate(state, "find_contact") is None
        )  # lookups need no fresh facts
        state.queued_news.append("New since your last step: ...")
        state.toolbox.sent = 3  # over the budget too
        for tool in ("find_contact", "send_email", "close"):
            refusal = await agent.gate(state, tool)
            assert (
                refusal is not None and refusal.text == STALE and not refusal.terminal
            )


async def test_the_send_budget_is_checked_before_the_case_status(db: DbSchema) -> None:
    async with lab(db) as h:
        agent, _ = agent_for(h)
        state = await started(h, agent)
        state.toolbox.sent = 3
        await h.store.pool.execute(
            "UPDATE cases SET status = 'manual' WHERE id = $1", h.case_id
        )
        over = await agent.gate(state, "send_email")
        assert over is not None and over.terminal and "3 emails" in over.text
        taken = await agent.gate(state, "wait_for")  # not a send: no budget rule
        assert taken is not None and taken.text == TAKEN


async def test_a_taken_case_is_refused_before_news_and_news_before_pending_triage(
    db: DbSchema,
) -> None:
    async with lab(db) as h:
        agent, _ = agent_for(h)
        state = await started(h, agent)
        await unseen(h, AISHA, "Hello?")  # waits for triage the whole test
        await h.inbound(AISHA, "It is worse now.", subject="Re: Door")
        await h.store.pool.execute(
            "UPDATE cases SET status = 'manual' WHERE id = $1", h.case_id
        )
        taken = await agent.gate(state, "send_email")
        assert taken is not None and taken.text == TAKEN
        await h.store.pool.execute(
            "UPDATE cases SET status = 'open' WHERE id = $1", h.case_id
        )
        state = await started(h, agent)
        await h.inbound(AISHA, "Still there?", subject="Re: Door")
        stale = await agent.gate(state, "send_email")  # at once, no triage wait
        assert stale is not None and stale.text == STALE
        assert state.news_unread and "Still there?" in state.queued_news[0]


async def test_staff_text_does_not_use_the_models_send_budget(db: DbSchema) -> None:
    async with lab(db) as h:
        await decide(h, "send_text", "Hello Aisha, staff here.", to=AISHA)
        await h.inbound(AISHA, "Thanks! One more thing.", subject="Re: Door")
        agent, _ = agent_for(
            h,
            tool_message(
                *[
                    SendEmail(to=AISHA, text=f"Update {n}.", in_reply_to=h.first.id)
                    for n in range(1, 4)
                ],
                WaitFor(party=AISHA, what="a reply", summary="Told."),
            ),
        )
        await agent.run(h.case_id, "run-1")
        outbox = (await h.api.list_page(direction="outbound")).messages
        assert [m.text for m in outbox] == [
            "Hello Aisha, staff here.",
            "Update 1.",
            "Update 2.",
            "Update 3.",
        ]
        assert (await case_state(h))[0] == "waiting"


async def test_known_facts_are_in_the_first_prompt_and_the_landlord_needs_no_lookup(
    db: DbSchema,
) -> None:
    async with lab(db) as h:
        agent, model = agent_for(
            h,
            tool_message(
                SendEmail(
                    to=PETER,
                    subject="Front door, Flat 2",
                    text="The front door will not lock; we are arranging a locksmith.",
                ),
                WaitFor(party=PETER, what="a reply", summary="Told Peter."),
            ),
        )
        await agent.run(h.case_id, "run-1")
        first = prompt_text(model)
        assert "Known facts" in first
        assert (
            "Landlord of the property: Peter Lindqvist <peter@lindqvist.example>"
            in first
        )
        assert "spending limit £200 per request" in first
        (mail,) = (await h.api.list_page(direction="outbound")).messages
        assert mail.to[0].email == PETER


# --- authorise_work and the judge (phase 5e) ---------------------------------------------------------


async def test_the_operator_emergency_journey_authorises_a_contractor_without_a_quote(
    db: DbSchema,
) -> None:
    async with lab(db) as h:
        await h.inbound(AISHA, "Water is pouring in!", urgency="emergency")
        await decide(h, "approve", "Send Keyline now, the tenant is home.")
        agent, model = agent_for(
            h,
            tool_message(ListContractors(trade="locks")),
            tool_message(
                AuthoriseWork(
                    contractor=KEYLINE,
                    subject="Emergency at Flat 2, 31 Orchard Lane",
                    text="Please attend now; the tenant is home.",
                )
            ),
            tool_message(WaitFor(party=KEYLINE, what="arrival", summary="Sent.")),
        )
        result = await agent.run(h.case_id, "run-1")
        assert result.handled
        (mail,) = (await h.api.list_page(direction="outbound")).messages
        assert mail.to[0].email == KEYLINE
        events = [
            e for e in await h.store.case_events(h.case_id) if e.kind == "authorised"
        ]
        assert [e.data["basis"] for e in events] == ["operator_emergency"]
        assert len(model.calls) == 3


async def test_the_agent_hands_its_judge_to_the_toolbox(db: DbSchema) -> None:
    async with lab(db) as h:
        judging = FakeModelClient(
            {JUDGE: [JudgeVerdict(authorises=True, reason="It books a visit.")]}
        )
        model = FakeModelClient(
            {
                PURPOSE: [
                    tool_message(ListContractors(trade="locks")),
                    tool_message(
                        SendEmail(to=KEYLINE, text="Come at 2pm.", subject="Door")
                    ),
                    wait_for_aisha(),
                ]
            }
        )
        agent = CaseAgent(
            h.store,
            h.api,
            model,
            FAST,
            judge=ContractorJudge(judging),  # type: ignore[arg-type]
        )
        await agent.run(h.case_id, "run-1")
        assert len(judging.calls) == 1
        assert (await h.api.list_page(direction="outbound")).messages == []
        assert "use authorise_work" in prompt_text(model, 2)


async def test_news_that_arrives_while_the_judge_thinks_stops_the_send(
    db: DbSchema,
) -> None:
    async with lab(db) as h:

        class SlowJudge(ContractorJudge):
            async def judge(self, text: str, subject: str | None):  # type: ignore[no-untyped-def]
                await h.inbound(AISHA, "Actually, someone is home now.")
                return await super().judge(text, subject)

        judging = FakeModelClient(
            {JUDGE: [JudgeVerdict(authorises=False, reason="A question.")]}
        )
        model = FakeModelClient(
            {
                PURPOSE: [
                    tool_message(ListContractors(trade="locks")),
                    tool_message(
                        SendEmail(to=KEYLINE, text="Can you attend?", subject="Door")
                    ),
                    wait_for_aisha(),
                ]
            }
        )
        agent = CaseAgent(
            h.store,
            h.api,
            model,
            FAST,
            judge=SlowJudge(judging),  # type: ignore[arg-type]
        )
        await agent.run(h.case_id, "run-1")
        assert (await h.api.list_page(direction="outbound")).messages == []
        assert "someone is home now" in prompt_text(model, 2)
