"""Data of the rehearsal: personas, scripted beats and the case list, loaded from `scenario.json`.

Pure data and mode selection, no I/O. `Cast` (in `personas`) plays it; `checks` reads the same
case ids and keys. Persona prompts are data here (goal, facts, style), not code.
"""

import re
from datetime import datetime, timedelta
from typing import Literal

from pydantic import BaseModel, Field, model_validator

MORNING_CASES = frozenset(range(1, 7))
TIME_OF_DAY = re.compile(r"(\d{1,2}):(\d{2})")
MANUAL_KINDS = ("restart", "operator", "advance")


class FirstEmail(BaseModel):
    """The email a persona opens with, sent at sim time `at` (HH:MM) for case `case`."""

    case: int
    at: str
    subject: str
    text: str


class Persona(BaseModel):
    """A simulated correspondent a model plays: replies in character, shares only what is asked.

    `cases` are the cases it takes part in (it is active when one is selected). `patience_minutes`
    of silence after its last email make it write again, up to `max_nudges` times in a row.
    A `silent` persona never replies (a contractor who goes quiet).
    """

    id: str
    name: str
    email: str
    role: str
    goal: str
    facts: list[str] = Field(default_factory=list)
    style: str = ""
    cases: list[int]
    first_email: FirstEmail | None = None
    reply_delay_minutes: float = 10
    patience_minutes: float = 120
    max_nudges: int = 2
    silent: bool = False


class After(BaseModel):
    """A beat's trigger: the `nth` time `kind` happened for `ref`, plus a delay.

    kind `beat`: beat `ref` fired; `inbound_from`: the nth email from address `ref` arrived;
    `outbound_to`: the agency wrote to address `ref` for the nth time.
    """

    kind: Literal["beat", "inbound_from", "outbound_to"]
    ref: str
    nth: int = 1
    delay_minutes: float = 0


class Sender(BaseModel):
    email: str
    name: str | None = None


class Beat(BaseModel):
    """A scripted event at a fixed sim time (`at`, HH:MM) or after another event (`after`).

    kind `email` sends `text` from `sender`; `reply_to` is `last_from:<email>` (answer the
    latest email from that address) or `last_to:<email>` (the latest agency email to it), else a
    new thread. kinds `restart`, `operator` and `advance` are manual steps for the person
    running the rehearsal: the mock only lists them (`text` is the instruction).
    """

    id: str
    case: int
    kind: Literal["email", "restart", "operator", "advance"] = "email"
    at: str | None = None
    after: After | None = None
    sender: Sender | None = None
    subject: str | None = None
    text: str = ""
    reply_to: str | None = None

    @model_validator(mode="after")
    def check_shape(self) -> Beat:
        if (self.at is None) == (self.after is None):
            raise ValueError(f"beat {self.id}: give exactly one of `at` and `after`")
        if self.kind == "email" and (self.sender is None or self.subject is None):
            raise ValueError(f"beat {self.id}: an email beat needs sender and subject")
        return self

    @property
    def manual(self) -> bool:
        return self.kind in MANUAL_KINDS


class CaseInfo(BaseModel):
    """One numbered case of the scenario; `requires` are cases that must run for it to make sense."""

    id: int
    title: str
    requires: list[int] = Field(default_factory=list)


class Cast(BaseModel):
    """The `personas`, `beats` and `cases` blocks of `scenario.json`; `persona_rules` frames every persona prompt."""

    persona_rules: str = ""
    personas: list[Persona] = Field(default_factory=list)
    beats: list[Beat] = Field(default_factory=list)
    cases: list[CaseInfo] = Field(default_factory=list)


def select_cases(mode: str, cases: list[CaseInfo]) -> set[int]:
    """The case ids a mode runs: `morning`, `stress`, or a list like `7,10`, plus what they require.

    `off` selects nothing. Raises `ValueError` for an unknown id or word.
    """
    known = {case.id: case for case in cases}
    if mode == "off":
        return set()
    if mode == "morning":
        wanted = set(MORNING_CASES)
    elif mode == "stress":
        wanted = set(known)
    else:
        try:
            wanted = {int(part) for part in mode.split(",")}
        except ValueError:
            raise ValueError(
                f"unknown scenario mode {mode!r}: use off, morning, stress or case ids"
            ) from None
        if not wanted <= set(known):
            raise ValueError(f"unknown case ids: {sorted(wanted - set(known))}")
    pending = list(wanted)
    while pending:
        for needed in known[pending.pop()].requires:
            if needed not in wanted:
                wanted.add(needed)
                pending.append(needed)
    return wanted


def beats_for(cast: Cast, selected: set[int]) -> list[Beat]:
    """Every scripted item of the selected cases: persona opening emails (as beats) and the beats."""
    items = [
        Beat(
            id=f"{p.id}:first",
            case=p.first_email.case,
            at=p.first_email.at,
            sender=Sender(email=p.email, name=p.name),
            subject=p.first_email.subject,
            text=p.first_email.text,
        )
        for p in cast.personas
        if p.first_email is not None
    ]
    items += cast.beats
    return [item for item in items if item.case in selected]


def time_on_day(start: datetime, hhmm: str) -> datetime:
    """`HH:MM` on the simulated day that `start` falls on."""
    match = TIME_OF_DAY.fullmatch(hhmm)
    if match is None:
        raise ValueError(f"bad time of day: {hhmm!r}")
    midnight = start.replace(hour=0, minute=0, second=0, microsecond=0)
    return midnight + timedelta(hours=int(match[1]), minutes=int(match[2]))
