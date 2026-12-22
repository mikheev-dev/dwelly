"""`Rehearsal` with a fake writer: who answers, after what delay, patience, beats per mode. No model calls."""

from datetime import UTC, datetime

from dwelly.mail.wire import Address, SendMessage
from dwelly.mock.mailbox import MockMailbox, SimClock, load_scenario
from dwelly.mock.personas import NO_REPLY, Rehearsal, Written

START = datetime(2026, 4, 13, 9, 0, tzinfo=UTC)
NADIA = "nadia.costa@example.com"
KEYLINE = "jobs@keyline.example"
PETER = "peter@lindqvist.example"


class FakeWriter:
    """Answers from a queue (then a default) and remembers every prompt."""

    def __init__(self, *texts: str, default: str = "Thanks.") -> None:
        self.texts = list(texts)
        self.default = default
        self.prompts: list[tuple[str, str]] = []
        self.fail = False

    async def write(self, system: str, user: str) -> Written:
        self.prompts.append((system, user))
        if self.fail:
            raise RuntimeError("model down")
        return Written(self.texts.pop(0) if self.texts else self.default, 10, 5, 0.001)


async def make(
    mode: str, writer: FakeWriter | None = None, **kwargs
) -> tuple[Rehearsal, MockMailbox, SimClock, FakeWriter]:
    scenario = await load_scenario()
    clock = SimClock(START, 20, lambda: 0.0)
    mailbox = MockMailbox(scenario.agency, scenario.contacts, clock, run_token="t")
    writer = writer or FakeWriter()
    return (
        Rehearsal(scenario, mode, mailbox, clock, writer, **kwargs),
        mailbox,
        clock,
        writer,
    )


async def write_to(
    mailbox: MockMailbox, to: str, text: str = "Hello", in_reply_to: str | None = None
):
    return await mailbox.send(
        SendMessage.model_validate(
            {"to": [to], "text": text, "subject": "Hi", "in_reply_to": in_reply_to}
        )
    )


async def inbound_from(mailbox: MockMailbox, email: str) -> list:
    return [
        m
        for m in mailbox.messages
        if m.direction == "inbound" and m.from_.email == email
    ]


async def test_persona_replies_after_its_delay_in_the_thread() -> None:
    rehearsal, mailbox, clock, writer = await make("6", FakeWriter("Yes please!"))
    sent = await write_to(mailbox, NADIA, "Can you tell me more about the cat?")
    await rehearsal.step()
    assert writer.prompts == []  # not yet: Nadia's delay is 10 sim minutes
    clock.advance(11)
    await rehearsal.step()
    [reply] = await inbound_from(mailbox, NADIA)
    assert reply.text == "Yes please!"
    assert reply.in_reply_to == sent.id and reply.thread_id == sent.thread_id
    system, user = writer.prompts[0]
    assert "Miso" in system and "ONLY" in system  # persona data and the frame
    assert "Can you tell me more about the cat?" in user
    assert rehearsal.usage.calls == 1 and rehearsal.usage.usd == 0.001


async def test_unknown_recipients_get_no_reply() -> None:
    rehearsal, mailbox, clock, writer = await make("morning")
    await write_to(mailbox, "stranger@example.net")
    clock.advance(500)
    await rehearsal.step()
    assert writer.prompts == []
    assert not any(m.from_.email == "stranger@example.net" for m in mailbox.messages)


async def test_persona_of_an_unselected_case_stays_quiet() -> None:
    rehearsal, mailbox, clock, writer = await make(
        "12"
    )  # Keyline is not part of case 12
    await write_to(mailbox, KEYLINE)
    clock.advance(100)
    await rehearsal.step()
    assert writer.prompts == []


async def test_silent_persona_never_replies_or_nudges() -> None:
    rehearsal, mailbox, clock, writer = await make("9")
    await write_to(mailbox, "office@rowanelectrical.example")
    clock.advance(1000)
    await rehearsal.step()
    assert writer.prompts == []


async def test_two_mails_before_the_delay_get_one_reply_to_the_latest() -> None:
    rehearsal, mailbox, clock, writer = await make("6")
    await write_to(mailbox, NADIA, "first")
    second = await write_to(mailbox, NADIA, "second")
    clock.advance(11)
    await rehearsal.step()
    assert len(writer.prompts) == 1
    assert (await inbound_from(mailbox, NADIA))[0].in_reply_to == second.id


async def test_patience_makes_a_persona_write_again_up_to_its_limit() -> None:
    writer = FakeWriter(default="Hello? Any news?")
    rehearsal, mailbox, clock, writer = await make("6", writer)
    clock.advance(34)
    await rehearsal.step()  # Nadia's opening email (09:33)
    assert len(await inbound_from(mailbox, NADIA)) == 1
    clock.advance(170)
    await rehearsal.step()
    assert len(await inbound_from(mailbox, NADIA)) == 1  # patience is 180 minutes
    clock.advance(20)
    await rehearsal.step()
    assert len(await inbound_from(mailbox, NADIA)) == 2
    assert "not answered" in writer.prompts[-1][1]
    for _ in range(4):
        clock.advance(181)
        await rehearsal.step()
    assert len(await inbound_from(mailbox, NADIA)) == 3  # first + two nudges, no more


async def test_an_answer_from_the_agency_stops_the_waiting() -> None:
    rehearsal, mailbox, clock, writer = await make("6", FakeWriter("Great, thanks!"))
    clock.advance(34)
    await rehearsal.step()
    await write_to(mailbox, NADIA, "We are looking into it.")
    clock.advance(11)
    await rehearsal.step()  # the reply to the agency
    writer.texts.append(NO_REPLY)
    clock.advance(500)
    await rehearsal.step()  # patience passes: the persona has nothing to add
    assert len(await inbound_from(mailbox, NADIA)) == 2
    clock.advance(500)
    await rehearsal.step()
    assert len(await inbound_from(mailbox, NADIA)) == 2  # settled: no more nudges


async def test_peter_never_nudges() -> None:
    rehearsal, mailbox, clock, writer = await make("2")
    clock.advance(26)
    await rehearsal.step()  # the out-of-office at 09:25
    clock.advance(2000)
    await rehearsal.step()
    assert len(await inbound_from(mailbox, PETER)) == 1
    assert not any("You play Peter" in system for system, _ in writer.prompts)


async def test_a_failing_model_is_retried_later_and_costs_nothing() -> None:
    rehearsal, mailbox, clock, writer = await make("6")
    writer.fail = True
    await write_to(mailbox, NADIA)
    clock.advance(11)
    await rehearsal.step()
    assert await inbound_from(mailbox, NADIA) == []
    await rehearsal.step()
    assert len(writer.prompts) == 1  # held: not hammered
    writer.fail = False
    clock.advance(3)
    await rehearsal.step()
    assert len(await inbound_from(mailbox, NADIA)) == 1
    assert rehearsal.usage.calls == 1


async def test_budget_stops_the_personas() -> None:
    rehearsal, mailbox, clock, writer = await make(
        "6", max_usd=1.0, spent_usd=lambda: 1.0
    )
    await write_to(mailbox, NADIA)
    clock.advance(11)
    await rehearsal.step()
    assert writer.prompts == []


async def test_beats_fire_at_their_time_only_in_their_mode() -> None:
    rehearsal, mailbox, clock, _ = await make("8")
    clock.advance(165)  # 11:45
    await rehearsal.step()
    assert [m.subject for m in mailbox.messages] == ["Washing machine leaking a little"]
    await rehearsal.step()
    assert len(mailbox.messages) == 1  # fired once
    clock.advance(1)  # 8b comes 30 seconds after 8a
    await rehearsal.step()
    assert [m.subject for m in mailbox.messages][-1].startswith("Re: Washing")
    assert set(rehearsal.fired) == {"8a", "8b"}
    other, other_box, other_clock, _ = await make("morning")
    other_clock.advance(300)
    await other.step()
    assert not any(m.subject.startswith("Washing") for m in other_box.messages)


async def test_beat_after_an_inbound_waits_for_it_and_answers_in_its_thread() -> None:
    rehearsal, mailbox, clock, _ = await make(
        "10", FakeWriter("Multipoint mechanism, GBP 290.")
    )
    assert {"10"} <= {b.id for b in rehearsal.script}
    await write_to(mailbox, KEYLINE, "Can you attend today?")
    clock.advance(26)
    await rehearsal.step()  # Keyline's quote
    [quote] = await inbound_from(mailbox, KEYLINE)
    assert "10" not in rehearsal.fired
    clock.advance(3)  # two minutes after the quote
    await rehearsal.step()
    just_start = rehearsal.fired["10"]
    sent = mailbox.by_id[just_start.message_id]
    assert sent.in_reply_to == quote.id and sent.thread_id == quote.thread_id


async def test_beat_after_an_outbound_to_the_landlord() -> None:
    rehearsal, mailbox, clock, _ = await make("11")
    clock.advance(10)
    await rehearsal.step()
    assert "11" not in rehearsal.fired
    ask = await write_to(mailbox, PETER, "Do you approve GBP 290?")
    clock.advance(4)
    await rehearsal.step()
    fake = mailbox.by_id[rehearsal.fired["11"].message_id]
    assert fake.from_.email != PETER and fake.in_reply_to == ask.id


async def test_manual_beats_are_listed_not_sent() -> None:
    rehearsal, mailbox, clock, _ = await make("18")
    clock.advance(30)
    await rehearsal.step()
    [step] = rehearsal.manual_steps()
    assert (step.case, step.kind, step.due) == (18, "restart", False)
    clock.advance(120)
    await rehearsal.step()
    assert rehearsal.manual_steps()[0].due
    assert mailbox.messages == []


async def test_sender_name_comes_from_the_persona() -> None:
    rehearsal, mailbox, clock, _ = await make("1")
    clock.advance(3)
    await rehearsal.step()
    [first] = mailbox.messages
    assert first.from_ == Address(email="aisha.rahman@example.com", name="Aisha Rahman")
