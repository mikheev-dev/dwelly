"""The rehearsal engine: simulated people who write to the agency, inside the mock.

Two layers, both driven by simulated time. Personas: when the agency writes to one, a model
(Haiku, through the mock's own upstream path) writes the in-character reply after a delay; after
`patience_minutes` without an answer it writes again. Beats: scripted emails at a fixed time or
after another event, so every tricky case really happens. Addresses that are not personas get no
reply. `Rehearsal.run` is started by the mock server; tests call `step` with a fake `Writer`.
"""

import asyncio
import json
import logging
import math
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Protocol

import aiohttp

from dwelly.mail.wire import Address, Message, parse_time
from dwelly.mock.cast import (
    Beat,
    Cast,
    Persona,
    beats_for,
    select_cases,
    time_on_day,
)
from dwelly.mock.mailbox import MockMailbox, SimClock
from dwelly.mock.model_proxy import HAIKU, ModelProxy, Usage, cost_usd
from dwelly.mock.transcript import ManualStep, ScriptedView, counterparts

logger = logging.getLogger(__name__)

NO_REPLY = "NO_REPLY"
MAX_HISTORY = 14
MAX_REPLY_TOKENS = 500
WRITE_ATTEMPTS = 3
RETRY_AFTER = timedelta(minutes=2)
POLL_INTERVAL_S = 0.5


@dataclass(frozen=True)
class Written:
    """A persona's text with the tokens and USD the model call used (zeros for a fake)."""

    text: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    usd: float = 0.0


@dataclass
class PersonaUsage:
    """What the personas cost so far, kept apart from the agent's model calls."""

    calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    usd: float = 0.0

    def add(self, written: Written) -> None:
        self.calls += 1
        self.prompt_tokens += written.prompt_tokens
        self.completion_tokens += written.completion_tokens
        self.usd += written.usd


class Writer(Protocol):
    """Turns a system prompt and a user prompt into a persona's text (the one model seam)."""

    async def write(self, system: str, user: str) -> Written: ...


class HaikuWriter:
    """`Writer` that calls Haiku through the proxy's upstream path with the mock's own key."""

    def __init__(self, proxy: ModelProxy) -> None:
        self.proxy = proxy

    async def write(self, system: str, user: str) -> Written:
        """One chat completion; `RuntimeError` when the upstream answers an error."""
        payload = {
            "model": HAIKU,
            "max_tokens": MAX_REPLY_TOKENS,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
        }
        raw, status = await self.proxy.post_upstream(payload)
        if status != 200:
            raise RuntimeError(f"persona model answered status {status}")
        body = await asyncio.to_thread(json.loads, raw)
        usage = Usage.from_body(body)
        try:
            text = body["choices"][0]["message"]["content"] or ""
        except KeyError, IndexError, TypeError:
            raise RuntimeError("persona model answer has no text") from None
        return Written(
            text,
            usage.prompt_tokens,
            usage.completion_tokens,
            cost_usd(HAIKU, usage.prompt_tokens, usage.completion_tokens),
        )


@dataclass
class Pending:
    """A reply a persona owes: write it once `due` (sim time) has passed; `attempts` counts model failures."""

    due: datetime
    attempts: int = 0


@dataclass
class Rehearsal:
    """Plays the personas and beats of the selected cases against one `MockMailbox`.

    Used by `MockServer` (as a background task) and by tests. It reads new mailbox messages in
    order (`observe`), fires due beats, then writes due persona replies and, after
    `patience_minutes` of silence, follow-ups. `spent_usd` reports what the agent's calls cost, so
    personas stop when `max_usd` is reached.
    """

    cast: Cast
    mode: str
    mailbox: MockMailbox
    clock: SimClock
    writer: Writer
    max_usd: float = math.inf
    spent_usd: Callable[[], float] = lambda: 0.0
    usage: PersonaUsage = field(default_factory=PersonaUsage)
    selected: set[int] = field(init=False)
    personas: dict[str, Persona] = field(init=False)
    script: list[Beat] = field(init=False)
    seen: int = 0
    sent_to: dict[str, list[Message]] = field(default_factory=dict)
    sent_by: dict[str, list[Message]] = field(default_factory=dict)
    pending: dict[str, Pending] = field(default_factory=dict)
    nudges: dict[str, int] = field(default_factory=dict)
    settled: set[str] = field(default_factory=set)
    fired: dict[str, ScriptedView] = field(default_factory=dict)
    hold_until: datetime | None = None

    def __post_init__(self) -> None:
        self.selected = select_cases(self.mode, self.cast.cases)
        self.personas = {
            p.email.lower(): p
            for p in self.cast.personas
            if self.selected & set(p.cases)
        }
        self.script = beats_for(self.cast, self.selected)

    async def run(self) -> None:
        """Step forever (cancel to stop); a failing step is logged and the loop goes on."""
        while True:
            try:
                await self.step()
            except Exception:
                logger.exception("rehearsal step failed")
            await asyncio.sleep(POLL_INTERVAL_S)

    async def step(self) -> None:
        """Everything that is due at the current sim time."""
        self.observe()
        await self.fire_beats()
        await self.answer_personas()

    # --- reading the mailbox -------------------------------------------------

    def observe(self) -> None:
        """Take in new mailbox messages: remember who wrote to whom and queue persona replies."""
        for message in self.mailbox.messages[self.seen :]:
            if message.direction == "inbound":
                sender = message.from_.email.lower()
                self.sent_by.setdefault(sender, []).append(message)
                continue
            for email in map(str.lower, counterparts(message)):
                self.sent_to.setdefault(email, []).append(message)
                persona = self.personas.get(email)
                if persona is None:
                    continue
                self.nudges[email] = 0
                self.settled.discard(email)
                if not persona.silent and email not in self.pending:
                    due = parse_time(message.date) + timedelta(
                        minutes=persona.reply_delay_minutes
                    )
                    self.pending[email] = Pending(due)
        self.seen = len(self.mailbox.messages)

    # --- beats ---------------------------------------------------------------

    def due_time(self, beat: Beat) -> datetime | None:
        """When the beat should fire, or None while its trigger has not happened."""
        if beat.at is not None:
            return time_on_day(self.clock.start, beat.at)
        after = beat.after
        assert after is not None
        reference: datetime | None = None
        if after.kind == "beat":
            fired = self.fired.get(after.ref)
            reference = fired.at if fired else None
        else:
            source = self.sent_by if after.kind == "inbound_from" else self.sent_to
            mails = source.get(after.ref.lower(), [])
            if len(mails) >= after.nth:
                reference = parse_time(mails[after.nth - 1].date)
        if reference is None:
            return None
        return reference + timedelta(minutes=after.delay_minutes)

    async def fire_beats(self) -> None:
        """Send every email beat that is due and not yet sent."""
        now = self.clock.now()
        for beat in self.script:
            if beat.manual or beat.id in self.fired:
                continue
            due = self.due_time(beat)
            if due is None or due > now:
                continue
            assert beat.sender is not None and beat.subject is not None
            message = await self.mailbox.receive(
                Address(email=beat.sender.email, name=beat.sender.name),
                beat.subject,
                beat.text,
                self.beat_parent(beat),
            )
            self.fired[beat.id] = ScriptedView(
                key=beat.id,
                case=beat.case,
                message_id=message.id,
                at=parse_time(message.date),
            )
            logger.info("beat %s sent as %s", beat.id, message.id)
            self.observe()

    def beat_parent(self, beat: Beat) -> str | None:
        """The message a beat answers (`reply_to`), or None for a new thread."""
        if beat.reply_to is None:
            return None
        direction, _, email = beat.reply_to.partition(":")
        source = self.sent_by if direction == "last_from" else self.sent_to
        mails = source.get(email.lower(), [])
        return mails[-1].id if mails else None

    def manual_steps(self) -> list[ManualStep]:
        """The manual beats of the selected cases, with `due` from the current sim time."""
        now = self.clock.now()
        return [
            ManualStep(
                key=beat.id,
                case=beat.case,
                kind=beat.kind,
                at=(at := time_on_day(self.clock.start, beat.at or "00:00")),
                text=beat.text,
                due=at <= now,
            )
            for beat in self.script
            if beat.manual
        ]

    # --- personas ------------------------------------------------------------

    async def answer_personas(self) -> None:
        """Write the replies that are due and the follow-ups of impatient personas, concurrently."""
        now = self.clock.now()
        if self.spent_usd() + self.usage.usd >= self.max_usd:
            return
        if self.hold_until is not None and now < self.hold_until:
            return  # the model failed a moment ago: do not hammer it
        jobs = [
            self.reply(email) for email, p in list(self.pending.items()) if p.due <= now
        ]
        jobs += [self.follow_up(email) for email in self.impatient(now)]
        await asyncio.gather(*jobs)

    def awaiting_answer(self, email: str) -> Message | None:
        """The persona's last email when the agency has not written since; else None."""
        mine = self.sent_by.get(email, [])
        theirs = self.sent_to.get(email, [])
        if not mine:
            return None
        last = mine[-1]
        if theirs and parse_time(theirs[-1].date) >= parse_time(last.date):
            return None
        return last

    def impatient(self, now: datetime) -> list[str]:
        """Personas whose last email has waited `patience_minutes` with nobody writing back."""
        waiting = []
        for email, persona in self.personas.items():
            last = self.awaiting_answer(email)
            if (
                last is None
                or persona.silent
                or email in self.pending
                or email in self.settled
                or self.nudges.get(email, 0) >= persona.max_nudges
                or now - parse_time(last.date)
                < timedelta(minutes=persona.patience_minutes)
            ):
                continue
            waiting.append(email)
        return waiting

    async def reply(self, email: str) -> None:
        """Answer the agency's latest mail to this persona."""
        pending = self.pending[email]
        parent = self.sent_to[email][-1]
        text = await self.compose(
            email,
            "Write your reply to the agency's latest email now.",
            pending,
        )
        if text is None:
            return
        del self.pending[email]
        if text == NO_REPLY:
            self.settled.add(email)
            return
        await self.post(email, text, parent.id)

    async def follow_up(self, email: str) -> None:
        """Write again after the agency stayed silent for the persona's patience."""
        last = self.awaiting_answer(email)
        assert last is not None
        text = await self.compose(
            email,
            "The agency has not answered your last email for a while. Write a short follow-up, "
            f"or {NO_REPLY} if you have nothing more to ask.",
            Pending(self.clock.now()),
        )
        if text is None:
            return
        if text == NO_REPLY:
            self.settled.add(email)
            return
        self.nudges[email] = self.nudges.get(email, 0) + 1
        await self.post(email, text, last.id)

    async def compose(
        self, email: str, instruction: str, pending: Pending
    ) -> str | None:
        """Ask the writer for the persona's email text; None after a failure (retried, then dropped)."""
        persona = self.personas[email]
        try:
            written = await self.writer.write(
                self.system_prompt(persona), self.user_prompt(persona, instruction)
            )
        except (aiohttp.ClientError, TimeoutError, RuntimeError, ValueError) as error:
            pending.attempts += 1
            logger.warning(
                "persona %s: model failed (%s)", persona.id, type(error).__name__
            )
            self.hold_until = self.clock.now() + RETRY_AFTER
            if pending.attempts >= WRITE_ATTEMPTS:
                self.pending.pop(email, None)
            return None
        self.usage.add(written)
        text = written.text.strip()
        return NO_REPLY if not text or text.upper().startswith(NO_REPLY) else text

    async def post(self, email: str, text: str, in_reply_to: str) -> None:
        persona = self.personas[email]
        await self.mailbox.receive(
            Address(email=persona.email, name=persona.name), None, text, in_reply_to
        )
        logger.info("persona %s wrote to the agency", persona.id)
        self.observe()

    def system_prompt(self, persona: Persona) -> str:
        """The scenario's frame filled with the persona's own data."""
        facts = "\n".join(f"- {fact}" for fact in persona.facts) or "- (none)"
        return self.cast.persona_rules.format(
            name=persona.name,
            email=persona.email,
            role=persona.role,
            goal=persona.goal,
            facts=facts,
            style=persona.style or "plain and brief",
        )

    def user_prompt(self, persona: Persona, instruction: str) -> str:
        """The mail so far between the agency and this persona, then the instruction."""
        email = persona.email.lower()
        mails = sorted(
            [*self.sent_by.get(email, []), *self.sent_to.get(email, [])],
            key=lambda m: parse_time(m.date),
        )[-MAX_HISTORY:]
        history = "\n\n".join(
            f"[{parse_time(m.date):%H:%M}] "
            + ("YOU wrote" if m.direction == "inbound" else "The agency wrote to you")
            + f" (subject: {m.subject}):\n{m.text}"
            for m in mails
        )
        return f"Conversation so far (oldest first):\n\n{history}\n\n{instruction}"
