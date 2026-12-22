"""Row dataclasses of the store: what `Store` methods take and return (no database code here)."""

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal, Self

from dwelly.mail.wire import Contact, Message
from dwelly.model.client import CallRecord


@dataclass(frozen=True)
class Party:
    """A person involved in a case; `role` and `name` are None for an unknown sender.

    `phone`, `property_id`, `address` and `approval_limit` (text like "GBP 200") are the contact
    directory's answer at the time the person joined the case; the cabinet shows them.
    """

    email: str
    role: str | None = None
    name: str | None = None
    phone: str | None = None
    property_id: str | None = None
    address: str | None = None
    approval_limit: str | None = None

    @classmethod
    def from_contact(cls, contact: Contact, property_id: str | None = None) -> Self:
        """A party with the directory snapshot; the property is `property_id` if the contact has it,
        else the contact's only property (none when it is ambiguous)."""
        props = contact.properties
        chosen = next((p for p in props if p.id == property_id), None)
        if chosen is None and len(props) == 1:
            chosen = props[0]
        limit = chosen.approval_limit if chosen else None
        return cls(
            contact.email,
            contact.role,
            contact.name,
            contact.phone,
            chosen.id if chosen else None,
            chosen.address if chosen else None,
            f"{limit.currency} {limit.amount:g}" if limit else None,
        )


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
class RunSnapshot:
    """What a case agent run starts from, read in one transaction under the case row lock.

    `seen_upto` is the newest run-event among `events` (0 when none): an operator decision that
    commits under the same lock is either in `events` or gets a higher `seq`, so it is never
    marked handled unseen.
    """

    case: CaseView
    events: list[StoredEvent]  # every event of the case, oldest first
    mail: list[CaseMail]  # every linked message, oldest first
    seen_upto: int


@dataclass(frozen=True)
class CaseNews:
    """What a run has not seen yet: the case as it is now, the newer run-events and their emails."""

    case: CaseView
    events: list[StoredEvent]  # run-events after the run's `seen_upto`, oldest first
    mail: list[CaseMail]  # the emails those `email` events point to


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
