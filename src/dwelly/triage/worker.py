"""`Triage`: the worker that triages every untriaged inbound email once (reads and writes the store)."""

import asyncio
import logging
import time
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime

import asyncpg

from dwelly.core.log import event, log_context, shorten
from dwelly.mail.api import MailboxApi
from dwelly.mail.wire import Contact, Message, parse_time
from dwelly.model.client import ModelClient
from dwelly.policy import deadline
from dwelly.store.records import CaseAction
from dwelly.store.store import Store
from dwelly.triage.classifier import TriageClassifier
from dwelly.triage.decider import TriageDecision

logger = logging.getLogger(__name__)

PARALLEL = 4  # emails triaged at the same time
BATCH = 50  # most emails read from the store per pass
# The database being away (not the email's fault): never counted, `run()` retries it.
DB_UNAVAILABLE = (
    asyncpg.InterfaceError,
    asyncpg.PostgresConnectionError,
    asyncpg.CannotConnectNowError,
    OSError,
)
DIRECTORY_TTL_S = 300  # how long the fetched contact book is reused
MAX_ATTEMPTS = 3  # failures on one email before it becomes an operator case


def triage_lines(
    message: Message, decision: TriageDecision, case_ids: list[int], sim: datetime
) -> list[tuple[str, int | None, str]]:
    """The log lines (kind, case, text) of one applied triage decision.

    `case_ids` come back from `Store.apply_triage` in the order it applies the actions (new cases first).
    """
    sender = message.from_.name or message.from_.email
    ordered = sorted(decision.actions, key=lambda a: a.case_id or 0)
    lines = [
        ("triage", case_id, action_text(action, sender, sim))
        for action, case_id in zip(ordered, case_ids, strict=False)
    ]
    if decision.auto_reply and not decision.actions:
        lines.append(("triage", None, f"auto-reply from {sender}, matched no case"))
    if decision.suspicious:
        single = case_ids[0] if len(case_ids) == 1 else None
        reason = decision.risk_reason or "suspicious"
        lines.append(("flagged", single, f"{sender}: {shorten(reason, 80)}"))
    return lines


def action_text(action: CaseAction, sender: str, sim: datetime) -> str:
    """One triage action in words: a new case, mail joining a case, or an automatic reply."""
    if action.kind == "note":
        text = f"auto-reply from {sender}"
    elif action.case_id is None:
        due = deadline(sim, action.urgency).strftime("%H:%M")
        text = f'new case "{shorten(action.title)}" · {action.urgency} · due {due}'
    else:
        text = f"mail from {sender} filed to the case"
    if action.operator_reason:
        text += f" · to a person: {shorten(action.operator_reason)}"
    return text


@dataclass(frozen=True)
class TriageTiming:
    """Pause between passes and the per-email time limit (seconds); tests use short values."""

    interval_s: float = 1.0
    email_timeout_s: float = (
        60.0  # one email's whole triage; a timeout counts as a failure
    )


class Triage:
    """The worker: triages every untriaged inbound email exactly once.

    The queue is the database (`messages.triaged_at`), so a restart loses nothing. Emails of one
    sender are handled one after another (so two quick mails do not make two cases); different
    senders run in parallel, up to `PARALLEL`. It never waits for case slots: an emergency
    reaches the operator whatever else is running.
    """

    def __init__(
        self,
        store: Store,
        api: MailboxApi,
        model: ModelClient,
        timing: TriageTiming | None = None,
    ) -> None:
        self.store = store
        self.api = api
        self.classifier = TriageClassifier(model)
        self.timing = timing or TriageTiming()
        self.book: list[Contact] | None = None
        self.book_at = 0.0

    async def run(self) -> None:
        """Triage until cancelled; database trouble is logged and retried."""
        while True:
            try:
                done = await self.triage_pending()
            except (*DB_UNAVAILABLE, asyncpg.PostgresError) as error:
                logger.warning(
                    "triage: database error (%s: %s)", type(error).__name__, error
                )
                done = 0
            if done == 0:
                await asyncio.sleep(self.timing.interval_s)

    async def triage_pending(self) -> int:
        """One pass over the waiting emails; returns how many were triaged.

        If one email's work raises, the others still finish and the first error is re-raised.
        """
        messages = await self.store.untriaged_inbound(BATCH)
        by_sender: defaultdict[str, list[Message]] = defaultdict(list)
        for message in messages:
            by_sender[message.from_.email].append(message)
        slots = asyncio.Semaphore(PARALLEL)
        results = await asyncio.gather(
            *(self.triage_sender(emails, slots) for emails in by_sender.values()),
            return_exceptions=True,
        )
        for result in results:
            if isinstance(result, BaseException):
                raise result
        return len(messages)

    async def triage_sender(
        self, messages: list[Message], slots: asyncio.Semaphore
    ) -> None:
        """One sender's emails, oldest first, in one parallel slot."""
        async with slots:
            for message in messages:
                await self.triage_one(message)

    async def triage_one(self, message: Message) -> None:
        """Triage one email; any failure is counted and never leaves this method.

        The email stays untriaged and is tried again on a later pass; at the `MAX_ATTEMPTS`th
        failure it becomes a "could not classify" operator case. So a poison email costs at most
        three model calls and can never stop the worker. A lost database connection is not the email's
        fault: it propagates to `run()`, which retries without counting.
        """
        with log_context(message_id=message.id):
            try:
                async with asyncio.timeout(self.timing.email_timeout_s):
                    await self.try_triage(message)
            except Exception as error:  # the per-email boundary: see the docstring
                # A TimeoutError is an OSError, but here it is our own time limit.
                if isinstance(error, DB_UNAVAILABLE) and not isinstance(
                    error, TimeoutError
                ):
                    raise
                logger.exception("triage: failed on this email")
                await self.count_failure(message, error)

    async def try_triage(self, message: Message) -> None:
        """Contact lookup, classify, apply and record, for one email."""
        contact = await self.find_contact(message.from_.email)
        directory = await self.contact_book()
        open_cases = await self.store.open_cases_for_triage()
        decision = await self.classifier.classify(
            message, contact, open_cases, directory
        )
        note = None
        if decision.auto_reply and not decision.actions:
            note = "automatic reply, matched no case"
        case_ids = await self.store.apply_triage(
            message.id,
            decision.actions,
            note,
            decision.suspicious,
            decision.risk_reason,
        )
        if case_ids is None:
            return
        if decision.record is not None:
            single = case_ids[0] if len(case_ids) == 1 else None
            await self.store.record_model_call(decision.record, case_id=single)
        sim = parse_time(message.date)
        for kind, case_id, text in triage_lines(message, decision, case_ids, sim):
            logger.info(text, extra=event(kind, case=case_id, sim=sim))

    async def count_failure(self, message: Message, error: Exception) -> None:
        """Count a failed attempt; on the last one make the operator case."""
        attempts = await self.store.record_triage_failure(message.id)
        logger.warning(
            "triage: attempt %d of %d failed (%r)", attempts, MAX_ATTEMPTS, error
        )
        if attempts >= MAX_ATTEMPTS:
            failed = TriageDecision.failed(message, f"{type(error).__name__}: {error}")
            await self.store.apply_triage(message.id, failed.actions)

    async def contact_book(self) -> list[Contact]:
        """Every known contact (for name-mismatch hints), fetched again after `DIRECTORY_TTL_S`."""
        now = time.monotonic()
        if self.book is None or now - self.book_at > DIRECTORY_TTL_S:
            people: list[Contact] = []
            for role in ("tenant", "landlord", "contractor"):
                people += await self.api.contacts(role=role)
            self.book, self.book_at = people, now
        return self.book

    async def find_contact(self, email: str) -> Contact | None:
        """The sender's contact record, None for an unknown address."""
        contacts = await self.api.contacts(email=email)
        return contacts[0] if contacts else None
