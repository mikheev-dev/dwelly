"""The hard rules of triage: `TriageDecision` (what to do with an email) and `Decider` (pure)."""

import logging
from collections.abc import Sequence
from dataclasses import dataclass

from dwelly.mail.wire import Contact, Message
from dwelly.model.client import CallRecord
from dwelly.policy import HANDOVER_TOPICS, Confidence, Urgency, more_urgent
from dwelly.store.records import CaseAction, CaseView, Party
from dwelly.triage.models import Issue, TriageOutput
from dwelly.triage.prompt import claimed_contacts, hints_for

logger = logging.getLogger(__name__)

CANDIDATES = 5  # most cases shown to the operator as options


@dataclass(frozen=True)
class TriageDecision:
    """What to do with one email: actions for `Store.apply_triage`.

    `record` is the model call behind it (None when no model was asked), for `model_calls`.
    """

    actions: list[CaseAction]
    auto_reply: bool = False
    record: CallRecord | None = None
    suspicious: bool = False
    risk_reason: str = ""

    @classmethod
    def from_output(
        cls,
        output: TriageOutput,
        message: Message,
        open_cases: list[CaseView],
        contact: Contact | None = None,
        directory: Sequence[Contact] = (),
    ) -> TriageDecision:
        """Apply the hard rules to the model's answer. Pure."""
        return Decider(message, contact, open_cases, directory).decide(output)

    @classmethod
    def failed(cls, message: Message, error: object) -> TriageDecision:
        """The email could not be classified: a case for the operator, never a silent skip."""
        subject = message.subject[:100]
        action = CaseAction(
            case_id=None,
            urgency=Urgency.URGENT,
            title=f"Could not classify: {subject}",
            summary=message.text[:300],
            party=Party(message.from_.email, None, message.from_.name),
            text="Could not classify this email",
            operator_reason=f"Triage failed: {error}",
        )
        return cls([action])


class Decider:
    """The rules that turn a `TriageOutput` into actions for one email (the body of `from_output`)."""

    def __init__(
        self,
        message: Message,
        contact: Contact | None,
        open_cases: list[CaseView],
        directory: Sequence[Contact] = (),
    ) -> None:
        self.message = message
        self.contact = contact
        self.directory = directory
        self.cases = {case.id: case for case in open_cases}
        self.sender = Party(
            message.from_.email,
            contact.role if contact else None,
            contact.name if contact else message.from_.name,
        )

    def decide(self, output: TriageOutput) -> TriageDecision:
        """Actions for the model's answer. An email is never dropped: no issue means an operator case.

        `auto_reply` counts only when the model found no issue; a flag next to issues is ignored
        (a misflagged or injected "automatic reply" must not hide a real request).
        """
        reason = self.suspicion(output)
        suspicion = f"suspicious: {reason}" if reason else None
        if output.auto_reply and not output.issues and not reason:
            return TriageDecision(self.auto_reply_notes(), auto_reply=True)
        if output.auto_reply:
            logger.warning(
                "triage: auto_reply flag ignored for %s, the model also found issues or risk",
                self.message.id,
            )
        actions = [self.issue_action(issue, suspicion) for issue in output.issues]
        if not actions and suspicion:
            actions = [self.suspicious_case(suspicion)]
        elif not actions:
            logger.warning("triage: the model found no issue in %s", self.message.id)
            actions = TriageDecision.failed(
                self.message, "the model found no issue in the email"
            ).actions
        return TriageDecision(
            actions, suspicious=bool(reason), risk_reason=reason or ""
        )

    def suspicion(self, output: TriageOutput) -> str | None:
        """Why the email is suspicious: the model's reason and/or the code's impersonation check."""
        reasons = []
        if output.suspicious:
            reasons.append(output.risk_reason or "no reason given")
        reasons += [
            f"the email claims to be {known.name} ({known.email}) but was sent from "
            f"{self.message.from_.email}"
            for known in claimed_contacts(self.message, self.directory)
        ]
        return "; ".join(reasons) or None

    def suspicious_case(self, suspicion: str) -> CaseAction:
        """A flagged email with no real issue still gets a case, so a person sees it."""
        return CaseAction(
            case_id=None,
            urgency=Urgency.ROUTINE,
            title=f"Suspicious email: {self.message.subject[:100]}",
            summary=self.message.text[:300],
            party=self.sender,
            text="Flagged email without a real issue",
            operator_reason=suspicion,
        )

    def auto_reply_notes(self) -> list[CaseAction]:
        """A note on each live case the sender belongs to (as a party or as the property's owner or tenant)."""
        text = (
            f"Automatic reply from {self.message.from_.email}: {self.message.subject}"
        )
        return [
            CaseAction(case_id=case.id, urgency=case.urgency, kind="note", text=text)
            for case in self.cases.values()
            if case.status != "closed"
            and {"sender is a party", "same property"} & set(self.hints(case))
        ]

    def hints(self, case: CaseView) -> list[str]:
        """`hints_for` this email and sender."""
        return hints_for(self.message, self.contact, case)

    def issue_action(self, issue: Issue, suspicion: str | None = None) -> CaseAction:
        """The action for one issue: link, new case or (low confidence) a new case for the operator.

        `suspicion` (from risk flags) adds an operator reason; the case and urgency stay as judged.
        """
        known = self.cases.get(issue.case_id) if issue.case_id is not None else None
        if issue.case_id is not None and known is None:
            logger.warning(
                "triage: the model named case %s which is not open; making a new case",
                issue.case_id,
            )
        reasons = self.operator_reasons(issue)
        if suspicion:
            reasons.append(suspicion)
        low = issue.confidence == Confidence.LOW
        if low:
            reasons.append(self.options_text(known))
            known = None  # the email is not guessed into a case; a person decides
        text = issue.summary
        if known is not None and issue.confidence == Confidence.MEDIUM:
            text += f" (linked with medium confidence: {issue.reason})"
        urgency = more_urgent(known.urgency, issue.urgency) if known else issue.urgency
        return CaseAction(
            case_id=known.id if known else None,
            urgency=urgency,
            title=issue.title,
            summary=issue.summary,
            property_id=self.property_id(),
            party=self.sender,
            text=text,
            operator_reason="; ".join(reasons) or None,
            data={
                "confidence": issue.confidence,
                "topic": issue.topic,
                "reason": issue.reason,
            },
        )

    def operator_reasons(self, issue: Issue) -> list[str]:
        """Why a person must see this issue: an emergency or a hand-over topic (may be empty)."""
        reasons = []
        if issue.urgency == Urgency.EMERGENCY:
            reasons.append(f"Emergency: {issue.reason}")
        if issue.topic in HANDOVER_TOPICS:
            reasons.append(f"Hand-over topic {issue.topic}: {issue.reason}")
        return reasons

    def options_text(self, guess: CaseView | None) -> str:
        """For a low-confidence email: the cases it might belong to, the model's guess first."""
        candidates = [guess] if guess else []
        candidates += [
            case
            for case in self.cases.values()
            if case is not guess and self.hints(case) and case.status != "closed"
        ]
        if not candidates:
            return "Not sure this email is a new case; no open case looks related"
        listed = "; ".join(f"#{c.id} {c.title}" for c in candidates[:CANDIDATES])
        return f"Not sure which case this belongs to. Candidates: {listed}"

    def property_id(self) -> str | None:
        """The sender's property for a new case, when it is unambiguous."""
        if self.contact is not None and len(self.contact.properties) == 1:
            return self.contact.properties[0].id
        return None
