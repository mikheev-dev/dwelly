"""The rehearsal's readable record: all mail grouped by person, plus what was scripted.

`build_transcript` makes it from the mailbox (served at `/_mock/transcript`); `checks` reads the
same models back from JSON. `render_text` is the version for eyeballing a run.
"""

from datetime import datetime

from pydantic import BaseModel

from dwelly.mail.wire import Message, format_time, parse_time
from dwelly.mock.mailbox import MockMailbox


class MailView(BaseModel):
    """One email as the checks and the eye need it."""

    id: str
    thread_id: str
    direction: str
    date: datetime
    subject: str
    text: str
    in_reply_to: str | None


class PersonView(BaseModel):
    """Everything said between the agency and one address, oldest first."""

    email: str
    name: str | None
    role: str
    messages: list[MailView]


class ScriptedView(BaseModel):
    """An email the scenario sent by itself (a persona's opening mail or a beat), by key."""

    key: str
    case: int
    message_id: str
    at: datetime


class ManualStep(BaseModel):
    """A step the person running the rehearsal does by hand; `due` once sim time has passed `at`."""

    key: str
    case: int
    kind: str
    at: datetime
    text: str
    due: bool


class Transcript(BaseModel):
    """`GET /_mock/transcript`: the mode, selected cases, mail by person, scripted ids, manual steps."""

    now: datetime
    mode: str
    cases: list[int]
    people: list[PersonView]
    scripted: list[ScriptedView]
    manual_steps: list[ManualStep]


def counterparts(message: Message) -> list[str]:
    """The addresses a message belongs to: its sender when inbound, its recipients when outbound."""
    if message.direction == "inbound":
        return [message.from_.email]
    return [a.email for a in [*message.to, *message.cc]]


def build_transcript(
    mailbox: MockMailbox,
    now: datetime,
    mode: str,
    cases: list[int],
    roles: dict[str, str],
    scripted: list[ScriptedView],
    manual_steps: list[ManualStep],
) -> Transcript:
    """Group the mailbox log by counterpart; `roles` maps lower-case address to role (else `unknown`)."""
    people: dict[str, PersonView] = {}
    for message in mailbox.messages:
        names = {
            a.email.lower(): a.name for a in [message.from_, *message.to, *message.cc]
        }
        for email in counterparts(message):
            person = people.setdefault(
                email.lower(),
                PersonView(
                    email=email,
                    name=names.get(email.lower()),
                    role=roles.get(email.lower(), "unknown"),
                    messages=[],
                ),
            )
            person.messages.append(
                MailView(
                    id=message.id,
                    thread_id=message.thread_id,
                    direction=message.direction,
                    date=parse_time(message.date),
                    subject=message.subject,
                    text=message.text,
                    in_reply_to=message.in_reply_to,
                )
            )
    return Transcript(
        now=now,
        mode=mode,
        cases=sorted(cases),
        people=sorted(people.values(), key=lambda p: p.messages[0].date),
        scripted=scripted,
        manual_steps=manual_steps,
    )


def render_text(transcript: Transcript) -> str:
    """The transcript as plain text: one block per person, each mail with time, direction and subject."""
    lines = [
        f"mode {transcript.mode}, cases {transcript.cases}, sim time {format_time(transcript.now)}"
    ]
    for person in transcript.people:
        lines += [
            "",
            f"=== {person.name or person.email} <{person.email}> ({person.role})",
        ]
        for mail in person.messages:
            arrow = (
                "agency -> them" if mail.direction == "outbound" else "them -> agency"
            )
            lines.append(f"[{mail.date:%H:%M:%S}] {arrow} {mail.id}: {mail.subject}")
            lines += [f"    {line}" for line in mail.text.splitlines() or [""]]
    if transcript.manual_steps:
        lines += ["", "=== manual steps"]
        for step in transcript.manual_steps:
            state = "DUE" if step.due else "later"
            lines.append(
                f"[{step.at:%H:%M}] case {step.case} {step.kind} ({state}): {step.text}"
            )
    return "\n".join(lines) + "\n"
