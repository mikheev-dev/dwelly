"""Row dataclasses of the store: what `Store` methods take and return (no database code here)."""

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

from dwelly.mail.wire import Message
from dwelly.model.client import CallRecord


@dataclass(frozen=True)
class CaseRun:
    """A claimed case; `last_seq` is the newest run-event it had at the claim."""

    id: int
    title: str
    urgency: str
    deadline: datetime | None
    last_seq: int


@dataclass(frozen=True)
class Party:
    """A person involved in a case; `role` and `name` are None for an unknown sender."""

    email: str
    role: str | None = None
    name: str | None = None


@dataclass(frozen=True)
class CaseView:
    """A case as triage and the cabinet read it: header, people and the threads it spans."""

    id: int
    title: str
    urgency: str
    status: str
    summary: str
    parties: list[Party]
    property_id: str | None
    thread_ids: list[str]
    deadline: datetime | None
    waiting_for: str | None


@dataclass(frozen=True)
class StoredEvent:
    """An `events` row."""

    seq: int
    case_id: int
    kind: str
    text: str
    data: dict[str, Any]


@dataclass(frozen=True)
class CaseMail:
    """A message of a case with what triage said about it (D19), for the case agent's prompt."""

    message: Message
    suspicious: bool
    risk_reason: str | None


@dataclass(frozen=True)
class StoredQuote:
    """A contractor's price the agent recorded (a `quote` event), pointing to the email it is from."""

    seq: int
    message_id: str
    contractor: str
    amount: float


@dataclass(frozen=True)
class StoredApproval:
    """A landlord's approval the agent recorded (an `approval` event), pointing to its email."""

    seq: int
    message_id: (
        str | None
    )  # None for an operator's approval (an `operator_decision` event)
    approver: str
    amount: float


@dataclass(frozen=True)
class Reconciliation:
    """What `Store.reconcile_sends` did with the unfinished sends of a case (D20); lists of `send_started` seqs.

    `sent`: found as an outbound copy, now linked. `failed`: no copy and sync has passed, recorded
    as `send_failed`. `not_ready`: no copy yet and sync may be behind, ask again later.
    `unknown`: the check cannot decide (several matching copies): a person must look.
    """

    sent: list[int] = field(default_factory=list)
    failed: list[int] = field(default_factory=list)
    not_ready: list[int] = field(default_factory=list)
    unknown: list[int] = field(default_factory=list)

    @property
    def ready(self) -> bool:
        """True when every unfinished send is resolved, so a run may start."""
        return not self.not_ready and not self.unknown


@dataclass(frozen=True)
class CaseAction:
    """One thing triage decided about an email, applied by `Store.apply_triage`.

    kind "link": the email belongs to the case (`case_id`, or a new case when None): it is
    linked, its sender added as a party, the urgency raised to `urgency` if that is higher, the
    deadline recomputed and an `email` event added (a run-event). `title`, `summary` and
    `property_id` are used only for a new case. `operator_reason` stops the case for a person.
    kind "note": only a `note` event on the existing case; the email is not linked and the case
    does not need a run (used for automatic replies).
    """

    case_id: int | None
    urgency: str
    kind: Literal["link", "note"] = "link"
    title: str = ""
    summary: str = ""
    property_id: str | None = None
    party: Party | None = None
    text: str = ""
    operator_reason: str | None = None
    data: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class StoredCall:
    """A `model_calls` row: the call record plus the case and run it was for and any error text."""

    record: CallRecord
    case_id: int | None
    error: str | None
    run_id: str | None = None
